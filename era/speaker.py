"""Голосовые отпечатки: Эра узнаёт свой голос и голос владельца.

Два механизма на одном ECAPA-энкодере (speechbrain):
- VoiceGate — отпечаток Эры строится из её же озвучки (reply.wav обновляется
  при каждом ответе); сходство выше порога = эхо/самопрослушивание, игнорируем.
  Работает до STT — экономит время и отсекает самопрослушивание даже когда
  текст фильтра эха не сработал.
- OwnerVoice — отпечаток владельца (uv run era --enroll-owner); сходство ниже
  порога = говорит не владелец, фраза игнорируется. Это удобная биометрия,
  а не стойкая аутентификация: очень похожий голос может пройти.
"""
from __future__ import annotations

import threading

# проверенный снимок (из локального кэша HF): speechbrain грузит чекпоинты через
# pickle — без пина подмена репозитория означала бы RCE при первой загрузке
_SPKREC_MODEL = "speechbrain/spkrec-ecapa-voxceleb"
_SPKREC_REVISION = "0f99f2d0ebe89ac095bcc5903c4dd8f72b367286"

_ENCODER = None
_ENCODER_LOCK = threading.Lock()
_GPU_RETRY_AT = 0.0  # monotonic-время, до которого GPU считается занятой (после сбоя)


def _shared_encoder():
    """ECAPA-энкодер один на процесс: VoiceGate и OwnerVoice не грузят его дважды."""
    global _ENCODER
    with _ENCODER_LOCK:
        if _ENCODER is None:
            from pathlib import Path

            from era import config

            savedir = Path(config.CACHE_DIR) / "spkrec"
            files = ("hyperparams.yaml", "embedding_model.ckpt", "classifier.ckpt",
                     "mean_var_norm_emb.ckpt", "label_encoder.txt")
            if not all((savedir / name).is_file() for name in files):
                from huggingface_hub import snapshot_download

                snapshot_download(
                    _SPKREC_MODEL, local_dir=str(savedir),
                    revision=_SPKREC_REVISION, allow_patterns=list(files),
                )
            from speechbrain.inference.speaker import EncoderClassifier

            # на GPU: ECAPA на CPU по умолчанию хватает все ядра и заставляет
            # звук заикаться, пока Эра говорит; на GPU это миллисекунды
            import torch

            # В YAML pretrained_path указывает на HF. Читаем все файлы из
            # локального снимка без создания label_encoder.ckpt через symlink.
            def load_encoder(device):
                root = savedir.as_posix()
                return EncoderClassifier.from_hparams(
                    source=root, overrides={"pretrained_path": root},
                    savedir=None, run_opts={"device": device})

            try:
                device = f"cuda:{torch.cuda.current_device()}" if torch.cuda.is_available() else "cpu"
                _ENCODER = load_encoder(device)
            except (RuntimeError, torch.cuda.OutOfMemoryError):
                # VRAM занята LM Studio: ECAPA на CPU, но с двумя потоками
                # (см. _embed) — иначе один прогон душит все ядра и звук рвётся
                _ENCODER = load_encoder("cpu")
        return _ENCODER


def encoder_on_gpu() -> bool:
    """Энкодер загружен и живёт на GPU? False = CPU/не загружен."""
    enc = _ENCODER
    try:
        return enc is not None and next(enc.parameters()).device.type == "cuda"
    except Exception:  # noqa: BLE001
        return False


def _trim_silence(pcm, sr: int = 16000):
    """Обрезает тишину по краям записи.

    Короткие фразы с хвостом тишины (речь в первых 0.5 с, дальше нули) давали
    эмбеддинг «из ничего» и сходство около нуля даже для голоса владельца.
    """
    import numpy as np

    x = np.asarray(pcm, dtype=np.float32).reshape(-1)
    if len(x) < sr // 2:
        return x
    win = sr // 10  # окно 100 мс
    n = len(x) // win
    if not n:
        return x
    rms = np.sqrt((x[:n * win].reshape(n, win) ** 2).mean(axis=1))
    if not np.isfinite(rms).all():
        return x
    peak = float(rms.max())
    if peak <= 0:
        return x
    keep = np.nonzero(rms > max(0.002, peak * 0.05))[0]
    if not len(keep):
        return x
    a = max(0, int(keep[0]) * win - win)          # поля по 100 мс с краёв
    b = min(len(x), (int(keep[-1]) + 2) * win)
    return x[a:b]


def _wav_to_16k(wav_path: str):
    """Wav-файл → тензор (1, время) 16 кГц моно, без тишины по краям."""
    import numpy as np
    import soundfile as sf
    import torch
    import torchaudio

    data, sr = sf.read(str(wav_path), dtype="float32", always_2d=True)
    wav = torch.from_numpy(data.mean(axis=1)).unsqueeze(0)
    if sr != 16000:
        wav = torchaudio.functional.resample(wav, sr, 16000)
    x = _trim_silence(wav.squeeze(0).numpy())
    return torch.from_numpy(np.ascontiguousarray(x)).unsqueeze(0)


def _pcm_to_16k(pcm):
    """float32-массив 16 кГц моно → тензор (1, время), без тишины по краям."""
    import numpy as np
    import torch

    flat = _trim_silence(np.ascontiguousarray(np.asarray(pcm, dtype=np.float32)))
    return torch.from_numpy(flat).unsqueeze(0)


def _encode(enc, wav, dev):
    """Один прогон энкодера. На CPU — не больше двух потоков: иначе ECAPA
    забирает все ядра у синтеза/плеера, и речь заикается."""
    import torch

    if dev.type == "cpu":
        saved = torch.get_num_threads()
        try:
            torch.set_num_threads(max(1, min(2, saved)))
            with torch.no_grad():
                return enc.encode_batch(wav.cpu())
        finally:
            torch.set_num_threads(saved)
    with torch.no_grad():
        return enc.encode_batch(wav.to(dev))


def _studio_exclusive() -> bool:
    """Студия держит карту целиком (тяжёлая генерация): ECAPA сидит тихо на CPU
    и не лезет в чужую память. Одна аккуратная проверка — сбой модуля студии
    ничего не меняет в голосовом стеке."""
    try:
        from era.studio import gpu as studio_gpu

        return bool(studio_gpu.exclusive_active())
    except (ImportError, AttributeError, OSError, RuntimeError):
        return False


def _embed(wav):
    import time

    import torch

    global _GPU_RETRY_AT
    enc = _shared_encoder()
    dev = next(enc.parameters()).device
    if (dev.type == "cpu" and torch.cuda.is_available()
            and time.monotonic() >= _GPU_RETRY_AT
            and not _studio_exclusive()):
        try:  # VRAM могла освободиться — возвращаем энкодер на GPU
            enc.to("cuda")
            dev = next(enc.parameters()).device
        except (torch.cuda.OutOfMemoryError, RuntimeError):
            _GPU_RETRY_AT = time.monotonic() + 120.0
    try:
        emb = _encode(enc, wav, dev)
    except (torch.cuda.OutOfMemoryError, RuntimeError):
        if dev.type == "cpu":
            raise
        # VRAM занята большой моделью — этот прогон считаем на CPU, но
        # энкодер потом снова пытаемся вернуть на GPU. Раньше он оставался
        # на CPU НАВСЕГДА и каждый звонок similarity/enroll душил все ядра —
        # ровно во время речи синтез и плеер голодали, звук заикался.
        _GPU_RETRY_AT = time.monotonic() + 120.0
        enc.cpu()
        emb = _encode(enc, wav, torch.device("cpu"))
    return emb.squeeze(0).squeeze(0).cpu()


def _cosine(a, b) -> float:
    import torch

    return float(torch.nn.functional.cosine_similarity(
        a.unsqueeze(0), b.unsqueeze(0)).item())


class VoiceGate:
    _ENROLL_INTERVAL_S = 20.0  # голос TTS стабилен (seed закреплён) — чаще незачем

    def __init__(self, threshold: float = 0.70) -> None:
        self.threshold = threshold
        self._lock = threading.Lock()
        self._print = None  # тензор-отпечаток голоса Эры
        self._last_enroll = 0.0

    @property
    def ready(self) -> bool:
        """Отпечаток построен — можно отличать её голос от чужого."""
        return self._print is not None

    def light_mode(self) -> bool:
        """Энкодер не на GPU: тяжёлые проверки В РЕАЛЬНОМ ВРЕМЕНИ отключаем.

        ECAPA на CPU отбирает ядра у синтеза и вывода звука — это и есть
        заикание. Отпечаток (ready) и проверки вне живого тракта остаются.
        """
        return not encoder_on_gpu()

    def enroll_self(self, wav_path: str) -> None:
        """Обновить отпечаток голоса Эры из свежей озвучки (сглаженно).

        Не чаще раза в _ENROLL_INTERVAL_S: раньше звалось на КАЖДОЕ предложение
        стрима — на GPU миллисекунды, но стоило энкодеру упасть на CPU, и этот
        прогон душил ядра ровно во время речи (заикание)."""
        import time

        now = time.monotonic()
        with self._lock:
            if (self._print is not None
                    and now - self._last_enroll < self._ENROLL_INTERVAL_S):
                return  # отпечаток свежий — тяжёлый прогон не нужен
            self._last_enroll = now
        try:
            e = _embed(_wav_to_16k(wav_path))
            with self._lock:
                self._print = e if self._print is None else 0.3 * self._print + 0.7 * e
        except Exception:  # noqa: BLE001 — отпечаток не критичен для речи
            pass

    def enroll_pcm(self, pcm_16k) -> None:
        """Отпечаток из уже озвученных сэмплов (16 кГц моно) — без файла.

        Голос TTS стабилен (seed закреплён), поэтому строится ОДИН раз за
        сессию из первого же предложения: никаких ECAPA-прогонов в тракте
        речи после этого.
        """
        try:
            e = _embed(_pcm_to_16k(pcm_16k))
            with self._lock:
                self._print = e if self._print is None else 0.3 * self._print + 0.7 * e
        except Exception:  # noqa: BLE001 — отпечаток не критичен для речи
            pass

    def similarity(self, pcm) -> float | None:
        """Сходство записи (float32 16 кГц моно) с голосом Эры; None если нет отпечатка."""
        if self._print is None:
            return None
        try:
            return _cosine(_embed(_pcm_to_16k(pcm)), self._print)
        except Exception:  # noqa: BLE001
            return None

    def is_self(self, pcm, threshold: float | None = None) -> bool:
        sim = self.similarity(pcm)
        return sim is not None and sim >= (self.threshold if threshold is None else threshold)

    def warmup(self) -> None:
        """Прогреть энкодер в фоне на старте: первый прогон на GPU ~12 с."""
        try:
            import torch

            _embed(torch.zeros(1, 16000))
        except Exception:  # noqa: BLE001 — прогрев не критичен
            pass


class OwnerVoice:
    """Отпечаток владельца: Эра отвечает только ему (audio.owner_voice в config.yaml).

    Отпечаток — среднее ECAPA-эмбеддингов фраз владельца, хранится в
    data/state/owner_voice.npy. Запись: `uv run era --enroll-owner`.
    """

    def __init__(self, threshold: float = 0.60) -> None:
        self.threshold = threshold
        self._lock = threading.Lock()
        self._print = None
        self._samples = 0
        from era import config

        self.path = config.path_in_data("state", "owner_voice.npy")

    def enrolled(self) -> bool:
        with self._lock:
            return self._print is not None

    def sample_count(self) -> int:
        with self._lock:
            return self._samples

    def load(self) -> bool:
        """Подхватить сохранённый отпечаток; False если его ещё нет."""
        import os

        import numpy as np
        import torch

        if not os.path.exists(self.path):
            return False
        with self._lock:
            self._print = torch.from_numpy(np.load(self.path))
            self._samples = max(self._samples, 1)
        return True

    def save(self) -> None:
        import numpy as np

        with self._lock:
            if self._print is None:
                raise RuntimeError("отпечаток не построен — нечего сохранять")
            np.save(self.path, self._print.numpy())

    def add_pcm(self, pcm) -> float:
        """Добавить фразу владельца (float32 16 кГц моно) к отпечатку.

        Возвращает сходство с прежним отпечатком (1.0 для первой фразы).
        """
        return self.add_pcm_tensor(_pcm_to_16k(pcm))

    def add_wav(self, wav_path: str) -> float:
        """Добавить готовую wav-запись владельца; возвращает сходство с прежним."""
        return self.add_pcm_tensor(_wav_to_16k(wav_path))

    def add_pcm_tensor(self, wav) -> float:
        e = _embed(wav)
        with self._lock:
            if self._print is None:
                self._print = e
                sim = 1.0
            else:
                sim = _cosine(e, self._print)
                self._print = (self._print * self._samples + e) / (self._samples + 1)
            self._samples += 1
        return sim

    def similarity(self, pcm) -> float | None:
        """Сходство записи (float32 16 кГц моно) с голосом владельца; None если нет отпечатка."""
        with self._lock:
            if self._print is None:
                return None
        try:
            return _cosine(_embed(_pcm_to_16k(pcm)), self._print)
        except Exception:  # noqa: BLE001 — сбой энкодера не должен ронять ход
            return None
