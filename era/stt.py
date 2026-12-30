"""Распознавание русской речи в GigaAM-v4, GigaAM-v3 и faster-whisper."""
from __future__ import annotations

import numpy as np

# Не подсказываем конкретное имя. Профиль голоса может меняться на ходу.
STT_PROMPT = (
    "Разговорный русский язык. Короткие команды и вопросы. "
    "Технические названия на русском и английском."
)


def _resample_16k(audio: np.ndarray, sr: int) -> np.ndarray:
    if sr != 16000:  # простая линейная передискретизация, на практике 16 кГц всегда
        n = int(len(audio) * 16000 / sr)
        return np.interp(np.linspace(0, len(audio) - 1, n), np.arange(len(audio)), audio)
    return audio


def _speech_shaped(audio: np.ndarray) -> bool:
    """Есть ли слоговый ритм: у речи 2-6 горбов огибающей в секунду, у
    широкополосного шума (глитчи микрофона) модуляции нет. Проверяем только
    фразы длиннее 2 с — короткие слова («да») ритм могут не показать."""
    if audio.size < 32000:
        return True
    win = 800  # 50 мс
    env = np.abs(audio)[:audio.size // win * win].reshape(-1, win).max(axis=1)
    thr = env.mean() * 1.6
    if thr <= 0:
        return False
    peaks = ((env[1:-1] > env[:-2]) & (env[1:-1] > env[2:])
             & (env[1:-1] > thr)).sum()
    if peaks / (audio.size / 16000) >= 0.5:
        return True
    # A quiet command in steady hiss can have a flat amplitude envelope.
    # Don't veto a positive local speech detection purely on this heuristic.
    try:
        from era.speech_detection import SpeechDetector

        detector = SpeechDetector(0.55, 0.004)
        run = 0
        for start in range(0, audio.size, 320):
            speech = detector.feed(audio[start:start + 320], 16000, run >= 2)
            if speech is not None:
                run = run + 1 if speech else 0
            if run >= 3:
                return True
    except Exception:  # Keep the original test when the VAD backend is unavailable.
        pass
    return False


def _model_level(audio: np.ndarray) -> np.ndarray:
    """Поднять фразу к пику 0.95: GigaAM чувствителен к уровню записи.

    На тихом сигнале распознавание может пропускать и заменять слова.
    Участки тишины оставляем без усиления."""
    peak = float(np.max(np.abs(audio))) if audio.size else 0.0
    if peak < 1e-3:
        return audio  # тишина/щелчок — не усиливаем шум
    gain = min(0.95 / peak, 20.0)
    if gain <= 1.04:
        return audio  # уже на уровне модели
    return np.clip(audio * gain, -1.0, 1.0).astype(np.float32)


def _rms_level(audio: np.ndarray) -> np.ndarray:
    """Нормализация по телу речи (RMS), а не по пику.

    Второй шанс для фраз, которые модель вернула пустыми: один громкий
    щелчок съедает весь пиковый gain, речь остаётся на уровне шума —
    RMS-уровень поднимает именно речь, щелчок уходит в клип."""
    if audio.size < 1600:
        return audio
    rms = float(np.sqrt(np.mean(audio ** 2)))
    if rms < 1e-4:
        return audio
    return np.clip(audio * min(0.1 / rms, 30.0), -0.95, 0.95).astype(np.float32)


class GigaAMSTT:
    """GigaAM через transformers. Для v4 сначала берём текст с пунктуацией."""

    def __init__(self, model, wav_path: str) -> None:
        self.model = model
        self.wav_path = wav_path
        self.device = "cpu"

    @property
    def on_gpu(self) -> bool:
        """Модель на GPU? CPU-распознавание в реальном времени рвёт звук."""
        return str(getattr(self, "device", "")).startswith("cuda")

    @classmethod
    def from_config(cls, cfg: dict) -> "GigaAMSTT":
        import torch
        from transformers import AutoModel

        from era import config

        model = AutoModel.from_pretrained(
            cfg.get("model", "ai-sage/GigaAM-v3"),
            revision=cfg.get("revision", "e2e_rnnt"),
            trust_remote_code=True,
            local_files_only=not bool(cfg.get("allow_download", False)),
        )
        device = cfg.get("device", "cuda")
        if device.startswith("cuda") and not torch.cuda.is_available():
            device = "cpu"
        try:
            model = model.float().to(device).eval()
        except (RuntimeError, torch.cuda.OutOfMemoryError):  # VRAM занята LM Studio
            model = model.float().cpu().eval()
            device = "cpu"
        stt = cls(model, config.path_in_data("cache", "stt_in.wav"))
        stt.device = device
        stt._warmup()  # прогрев ядер: без него первая фраза длилась бы ~17 с
        print(f"[stt] {cfg.get('model', 'GigaAM-v3')} на {device}", flush=True)
        return stt

    def _warmup(self) -> None:
        try:
            self.transcribe(np.zeros(16000, dtype=np.float32))
        except Exception:  # noqa: BLE001 — прогрев не критичен
            pass

    def transcribe(self, audio: np.ndarray, sr: int = 16000) -> str:
        import soundfile as sf

        audio = _resample_16k(audio, sr)
        if not _speech_shaped(audio):
            # глитч микрофона/широкополосный шум: модель вернёт пустоту на
            # любом уровне — не тратим на неё проходы, причина — в журнал
            try:
                from era.tlog import log as _tlog

                _tlog("sttskip: шум без речевого ритма — модель не зовём")
            except Exception:  # noqa: BLE001
                pass
            return ""

        def recognize(feed: np.ndarray) -> str:
            sf.write(self.wav_path, np.asarray(feed, dtype=np.float32), 16000)
            result = self.model.transcribe(self.wav_path)
            if isinstance(result, dict):
                for key in ("e2e", "raw", "text"):
                    item = result.get(key)
                    text = item.get("text") if isinstance(item, dict) else getattr(item, "text", item)
                    if isinstance(text, str) and text.strip():
                        return text.strip()
                return ""
            text = getattr(result, "text", result)
            return text.strip() if isinstance(text, str) else ""

        text = recognize(_model_level(audio))
        if not text and len(audio) >= 6400:  # 0.4 с и больше — не щелчок
            # модель назвала фразу пустой: пробуем RMS-уровень — возможно,
            # щелчок в записи съел пиковое усиление и речь осталась тихой
            text = recognize(_rms_level(audio))
            if text:
                try:
                    from era.tlog import log as _tlog

                    _tlog(f"stt: пустой результат спасён RMS-уровнем: «{text[:60]}»")
                except Exception:  # noqa: BLE001 — журнал не должен рвать STT
                    pass
        return text


class WhisperSTT:
    """Фолбэк: faster-whisper (CTranslate2), русский."""

    def __init__(self, model, language: str = "ru", beam_size: int = 5) -> None:
        self.model = model
        self.language = language
        self.beam_size = beam_size
        self.device = "cpu"

    @property
    def on_gpu(self) -> bool:
        return False

    @classmethod
    def from_config(cls, cfg: dict) -> "WhisperSTT":
        from faster_whisper import WhisperModel

        model = WhisperModel(
            cfg.get("model", "small"),
            device=cfg.get("device", "cpu"),
            compute_type=cfg.get("compute_type", "int8"),
            local_files_only=not bool(cfg.get("allow_download", False)),
        )
        return cls(model, language=cfg.get("language", "ru"), beam_size=cfg.get("beam_size", 5))

    def transcribe(self, audio: np.ndarray, sr: int = 16000) -> str:
        segments, _info = self.model.transcribe(
            _resample_16k(audio, sr).astype(np.float32),
            language=self.language,
            beam_size=self.beam_size,
            vad_filter=True,
            condition_on_previous_text=False,
            initial_prompt=STT_PROMPT,
            no_speech_threshold=0.6,   # тишину — в пустоту, а не в галлюцинации
            log_prob_threshold=-1.0,
            compression_ratio_threshold=2.4,
            without_timestamps=True,
        )
        return " ".join(s.text.strip() for s in segments).strip()


def make_stt(cfg: dict):
    """Локальный GigaAM-v4 → настроенный GigaAM-v3 → faster-whisper."""
    engine = str(cfg.get("engine", "gigaam")).lower()
    if engine == "gigaam-v4":
        from era.studio import root

        location = root() / "models" / "aux" / "GigaAM-v4"
        if (location / "model.safetensors").is_file():
            try:
                return GigaAMSTT.from_config(dict(model=str(location), device="cpu", revision="main"))
            except Exception as exc:  # noqa: BLE001 — на компьютере может быть только v3
                print(f"[stt] GigaAM-v4 недоступна ({str(exc)[:120]}). Пробую v3", flush=True)
    if engine in ("gigaam", "gigaam-v3", "gigaam-v4"):
        try:
            fallback = dict(cfg.get("gigaam", cfg))
            if engine == "gigaam-v4":
                fallback.setdefault("device", "cpu")
            return GigaAMSTT.from_config(fallback)
        except Exception as e:  # noqa: BLE001 — фолбэк лучше мёртвого цикла
            print(f"[stt] GigaAM не поднялся ({type(e).__name__}: {str(e)[:120]}) — "
                  "уходим на faster-whisper", flush=True)
    return WhisperSTT.from_config(cfg.get("whisper", cfg))


# совместимость со старым кодом: STT.from_config(cfg["stt"])
class _STTFactory:
    @classmethod
    def from_config(cls, cfg: dict):
        return make_stt(cfg)


STT = _STTFactory  # noqa: N999
