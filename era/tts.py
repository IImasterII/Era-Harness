"""TTS-движок Эры: TeraTTSv2 (ONNX, CPU), настройки из config.yaml."""
from __future__ import annotations

import hashlib
import os
import re
import sys
import wave
from dataclasses import dataclass, field, replace
from pathlib import Path

import numpy as np

from era import spoken_stress, voice_profiles

# teratts_ruaccent.py лежит рядом — импортер transformers должен его найти
_BASE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if _BASE not in sys.path:
    sys.path.insert(0, _BASE)

# косметика речи: одинаковая громкость фраз и чистые стыки между предложениями
_NORM_RMS = 0.08      # целевая средняя громкость (RMS): все фразы одинаково слышны
_NORM_CAP = 8.0       # потолок усиления: тихий синтез — это речь, а не шум
_EDGE_TRIM_REL = 0.005  # край режем только по настоящей тишине (−46 дБ от пика)
_PAUSE_REL = 0.006    # не считать тихую шипящую тишиной
_MAX_PAUSE_MS = 560   # ограничиваем только аномальные провалы внутри фразы
_KEEP_PAUSE_MS = 240
_FADE_MS = 3          # микрофейд: 10 мс на каждом стыке давали слышимый провал


def _rms(a: np.ndarray) -> float:
    return float(np.sqrt(np.mean(a * a))) if a.size else 0.0


def _int_words(n: int) -> str:
    """Совместимость с подготовкой текста для видеостудии."""
    from num2words import num2words

    return num2words(n, lang="ru")


def _numbers_to_words(text: str) -> str:
    from era.spoken_numbers import expand

    return expand(text)


def sanitize_text(text: str) -> str:
    """Числа, параметры моделей и технические обозначения произносятся по-русски."""
    from era.spoken import prepare

    text = prepare(str(text or ""))
    text = text.replace("\u2014", ", ").replace("\u2013", ", ")  # — –
    text = re.sub(r"[<>]", " ", text)
    text = re.sub(r"\.{2,}", "…", text)
    text = re.sub(r"\s*,(?:\s*,)*", ",", text)
    text = re.sub(r"!{2,}", "!", text)
    text = re.sub(r"\?{2,}", "?", text)
    text = re.sub(r"\s+", " ", text)
    return text.strip()


def _parts(text: str, limit: int = 180):
    """Сохранён для вызовов, которым нужны только границы фраз."""
    from era.prosody import parts

    yield from parts(text, limit)


def _trim_edge(a: np.ndarray, win: int, thr: float) -> np.ndarray:
    """Срезать тишину по краям, оставив 20 мс запаса (не режем атаку слова)."""
    n = a.size // win
    if n == 0:
        return a
    rms = np.sqrt((a[:n * win].reshape(n, win) ** 2).mean(axis=1))
    loud = np.nonzero(rms >= thr)[0]
    if not len(loud):
        return a[:0]
    s = max(0, int(loud[0]) * win - win)
    e = min(a.size, (int(loud[-1]) + 1) * win + win)
    return a[s:e]


def _cap_pauses(a: np.ndarray, win: int, thr: float) -> np.ndarray:
    """Сжать внутренние паузы длиннее _MAX_PAUSE_MS до _KEEP_PAUSE_MS.

    Удаляется середина длинного тихого участка, оставляя запас для согласных
    по обе стороны паузы.
    """
    n = a.size // win
    if n < 2:
        return a
    rms = np.sqrt((a[:n * win].reshape(n, win) ** 2).mean(axis=1))
    silent = rms < thr
    max_win = max(1, int(_MAX_PAUSE_MS / 20))
    keep_win = max(1, int(_KEEP_PAUSE_MS / 20))
    drops: list[tuple[int, int]] = []
    i = 0
    while i < n:
        if not silent[i]:
            i += 1
            continue
        j = i
        while j < n and silent[j]:
            j += 1
        if (j - i) >= max_win and (j - i) > keep_win:
            drops.append(((i + keep_win // 2) * win, (j - (keep_win + 1) // 2) * win))
        i = j
    if not drops:
        return a
    parts: list[np.ndarray] = []
    prev = 0
    for s, e in drops:
        if s > prev:
            parts.append(a[prev:s])
        prev = e
    if prev < a.size:
        parts.append(a[prev:])
    return np.concatenate(parts) if parts else a[:0]


def postprocess(audio: np.ndarray, sr: int) -> np.ndarray:
    """Подрезать тишину, сжать паузы, выровнять громкость, микрофейды.

    TeraTTS от фразы к фразе плавает по громкости, краевой тишине и длине
    пауз. В потоке предложений это слышится как заикание и «прыгающий»
    голос: длинные паузы на запятых, обрезанные тихие согласные, щелчки на
    стыках. Здесь всё это приводится к одному ритму.
    """
    a = np.asarray(audio, dtype=np.float32).reshape(-1)
    if a.size == 0:
        return a
    a = np.nan_to_num(a, nan=0.0, posinf=0.0, neginf=0.0)
    win = max(1, int(sr * 0.02))  # шаг анализа: окна по 20 мс
    peak = float(np.max(np.abs(a)))
    if peak <= 1e-6:
        return a[:0]
    a = _trim_edge(a, win, max(peak * _EDGE_TRIM_REL, 1e-5))
    if a.size < win:
        return a
    a = _cap_pauses(a, win, max(peak * _PAUSE_REL, 1e-4))
    if a.size < win:
        return a
    rms = _rms(a)
    peak = float(np.max(np.abs(a)))
    if rms > 1e-5 and peak > 1e-6:
        # потолок усиления — по пику: громкая фраза не клиппует и не хрипит
        gain = min(_NORM_CAP, _NORM_RMS / rms, 0.95 / peak)
        a = np.clip(a * gain, -1.0, 1.0)
    fade = max(1, int(sr * _FADE_MS / 1000))
    if a.size > 2 * fade:
        ramp = np.linspace(0.0, 1.0, fade, dtype=np.float32)
        a = a.copy()
        a[:fade] *= ramp
        a[-fade:] *= ramp[::-1]
    return a


@dataclass
class TTS:
    tts: object
    voice: str
    guidance: float
    duration_scale: float
    seed: int
    sampler: str = "teacher"
    cache_tag: str = ""
    sample_rate: int = 44100
    timbre: str = ""
    pronunciations: dict[str, str] = field(default_factory=dict)
    spellings: dict[str, str] = field(default_factory=dict)

    @classmethod
    def from_config(cls, cfg: dict) -> "TTS":
        from transformers import AutoModel

        if cfg.get("engine") != "teratts_v2":
            raise ValueError("Поддерживается только teratts_v2")
        model_ref = str(cfg["model"])
        # закреп на проверенном снимке: обновление репо на HF может сломать загрузку
        # и исполнить чужой код (trust_remote_code) — тихого отката на «latest» нет
        snapshot = str(cfg.get("snapshot", ""))
        revision: str | None = None
        if snapshot:
            local = (Path.home() / ".cache/huggingface/hub"
                     / f"models--{model_ref.replace('/', '--')}" / "snapshots" / snapshot)
            if local.exists():
                model_ref = str(local)
            else:
                revision = snapshot  # упадём с ясной ошибкой, если снимка нет нигде
        else:
            print("[tts] внимание: tts.snapshot не задан — грузится последняя ревизия",
                  flush=True)
        sampler = str(cfg.get("sampler", "teacher"))
        ruaccent_mode = str(cfg.get("ruaccent_mode", "full"))
        # не отдаём синтезу ВСЕ ядра: колбэк звуковой карты и плеер должны
        # успевать даже в момент тяжёлого сэмплирования (иначе — недогрузы)
        threads = max(1, min(6, (os.cpu_count() or 6) - 2))
        tts = AutoModel.from_pretrained(
            model_ref,
            **({"revision": revision} if revision else {}),
            trust_remote_code=True,
            provider="CPUExecutionProvider",
            threads=threads,
            diffusion_model=sampler,
            ruaccent_mode=ruaccent_mode,
        )
        return cls(
            tts=tts,
            voice=cfg.get("voice", "ru_f1"),
            guidance=cfg.get("guidance", 3.0),
            duration_scale=cfg.get("duration_scale", 1.08),
            seed=cfg.get("seed", 777),
            sampler=sampler,
            timbre=cfg.get("timbre", ""),
            pronunciations=spoken_stress.pronunciations(cfg.get("pronunciations")),
            spellings=spoken_stress.spellings(cfg.get("spellings")),
            cache_tag=f"{model_ref}|{snapshot}|{ruaccent_mode}",
        )

    def with_profile(self, key: str) -> "TTS":
        """Reuse the loaded model, taking a snapshot of the settings for this utterance."""
        return replace(self, **voice_profiles.PROFILES[key].settings(key))

    def speak_text(self, text: str) -> np.ndarray:
        """Синтез с той же дикцией и границами, что у голосового помощника."""
        return self.speech(text)

    def _intonation(self, phrase: str) -> "TTS":
        """Leave room for Russian consonants and a question's pitch contour."""
        if self.voice != "ru_m5":
            return self
        if phrase.endswith("?"):
            return replace(self, duration_scale=round(self.duration_scale + .055, 4),
                           guidance=round(self.guidance * .88, 4))
        elif phrase.endswith("!"):
            extra = .015
        elif len(phrase) > 85 or re.search(r"[шщжч].{0,10}[шщжч]", phrase, re.I):
            extra = .06
        elif len(phrase.split()) <= 2 and phrase.endswith("."):
            return self
        else:
            extra = .03
        return replace(self, duration_scale=round(self.duration_scale + extra, 4))

    def _synthesize(self, clean: str) -> np.ndarray:
        for attempt in range(2):
            try:
                raw = self.tts.generate_speech(
                    spoken_stress.tagged(clean, self.tts), voice=self.voice, duration_scale=self.duration_scale,
                    guidance=self.guidance, seed=self.seed + attempt)
                audio = np.asarray(raw, dtype=np.float32).reshape(-1)
                if not audio.size or not np.isfinite(audio).all() or np.max(np.abs(audio)) < 1e-5:
                    raise ValueError("Синтезатор вернул пустой или повреждённый звук")
                return audio
            except ValueError:
                if attempt:
                    raise
                clean = re.sub(r"[^а-яёА-ЯЁ\u0301\s.,!?-]", " ", clean).strip()

    def speech(self, text: str, profile: str = "") -> np.ndarray:
        """Синтез с кэшем и постобработкой — то, что нужно проиграть.

        Кэш на диске: повторные фразы («Слушаю.», «Готова к работе») не
        синтезируются заново — при конвейерной озвучке это мгновенный ответ.
        Ключ включает голос, сэмплер и параметры синтеза; сама постобработка
        применяется всегда (константы могут поменяться без чистки кэша).
        """
        if profile:
            return self.with_profile(profile).speech(text)
        from era.prosody import phrases

        audio = []
        pause = 0
        for part, gap in phrases(str(text or "")):
            marked = spoken_stress.mark(part, self.pronunciations)
            spoken = spoken_stress.diction(marked, self.spellings)
            clip = self._intonation(part)._cached_part(spoken)
            if not clip.size:
                continue
            if pause:
                audio.append(np.zeros(int(pause * self.sample_rate), dtype=np.float32))
            audio.append(clip)
            pause = gap
        if not audio:
            return np.zeros(0, dtype=np.float32)
        # Оставляем запас последней согласной при воспроизведении и монтаже.
        return np.pad(np.concatenate(audio), (0, int(.11 * self.sample_rate)))

    def _cached_part(self, clean: str) -> np.ndarray:
        from era import config

        key = hashlib.md5(("|".join(map(str, (
            clean, self.voice, self.guidance, self.duration_scale, self.seed,
            self.sampler, self.cache_tag,
        )))).encode("utf-8")).hexdigest()
        cdir = Path(config.CACHE_DIR) / "tts"
        cpath = cdir / f"{key}.npy"
        raw: np.ndarray | None = None
        if cpath.exists():
            try:
                raw = np.asarray(np.load(cpath), dtype=np.float32).reshape(-1)
                if not raw.size or not np.isfinite(raw).all() or np.max(np.abs(raw)) < 1e-5:
                    raw = None
            except Exception:  # noqa: BLE001 — битый кэш пересинтезируем
                raw = None
        if raw is None:
            raw = self._synthesize(clean)
            if raw.size:
                try:
                    cdir.mkdir(parents=True, exist_ok=True)
                    np.save(cpath, raw)
                except Exception:  # noqa: BLE001 — кэш не критичен
                    pass
        return postprocess(raw, self.sample_rate)

    def save_wav(self, path: str, audio: np.ndarray) -> None:
        self.tts.save_wav(path, audio)

    def say(self, text: str, path: str | None = None, profile: str = "") -> str:
        """Синтез + сохранение wav. Возвращает путь к файлу."""
        if path is None:
            from era import config

            path = config.path_in_data("cache", "era_answer.wav")
        audio = self.speech(text, profile)
        pcm = (np.clip(audio, -1, 1) * 32767).astype("<i2")
        with wave.open(str(path), "wb") as f:
            f.setnchannels(1)
            f.setsampwidth(2)
            f.setframerate(self.sample_rate)
            f.writeframes(pcm.tobytes())
        return path
