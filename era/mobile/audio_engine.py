"""Bounded local audio for the phone worker. Importing this module performs no inference."""
from __future__ import annotations

import os
import tempfile
import wave
from pathlib import Path

RATE = 16_000
FRAME = 512  # Silero 32 ms
MAX_BYTES = 512 * 1024 * 1024
MAX_DICTATION = 180
MAX_LECTURE = 3 * 3600
MAX_TEXT = 8_000


class AudioError(ValueError):
    """An error that is safe to display to the paired user."""


def _cpu_only():
    # This process is separate from VoiceLoop and Forge. Set before importing torch or HF.
    os.environ.update(CUDA_VISIBLE_DEVICES="-1", HF_HUB_OFFLINE="1", TRANSFORMERS_OFFLINE="1",
                      HF_HUB_DISABLE_TELEMETRY="1", TOKENIZERS_PARALLELISM="false")
    for name in ("OMP_NUM_THREADS", "MKL_NUM_THREADS", "OPENBLAS_NUM_THREADS"):
        os.environ[name] = "2"


def _load_tts(settings):
    from era.tts import TTS

    # Era's TeraTTSv2 backend explicitly uses CPUExecutionProvider.
    return TTS.from_config(dict(settings, device="cpu", allow_download=False))


def synthesize(text: str, output: Path, *, progress=None) -> dict:
    """Read the full message using the desktop voice and pitch-preserving tempo."""
    if not isinstance(text, str) or not text.strip() or len(text) > MAX_TEXT:
        raise AudioError("Нужен текст длиной от 1 до 8 000 знаков.")
    _cpu_only()
    import numpy as np

    from era import config
    from era.playback_tempo import change_tempo
    from era.speech_reply import reading_chunks, reading_text

    report = progress or (lambda percent: None)
    output = Path(output)
    work = None
    try:
        settings = config.load()["tts"]
        chunks = list(reading_chunks(reading_text(text, "verbatim")))
        report(2)
        voice = _load_tts(settings)
        speed = float(settings.get("playback_speed", 1.0))
        rate = voice.sample_rate
        frames = 0
        output.parent.mkdir(parents=True, exist_ok=True)
        with tempfile.NamedTemporaryFile(dir=output.parent, suffix=".part", delete=False) as tmp:
            work = Path(tmp.name)
            with wave.open(tmp, "wb") as wav:
                wav.setparams((1, 2, rate, 0, "NONE", "not compressed"))
                for index, part in enumerate(chunks, 1):
                    audio = change_tempo(voice.speech(part), rate, speed)
                    if not np.isfinite(audio).all():
                        raise AudioError("Повреждённый звук при синтезе. Повтори попытку.")
                    if audio.size and np.max(np.abs(audio)) > 1e-5:
                        wav.writeframesraw((np.clip(audio, -1, 1) * 32767).astype("<i2").tobytes())
                        frames += len(audio)
                    report(5 + 93 * index // len(chunks))
        if not frames:
            raise AudioError("Не удалось произнести текст. Проверь, есть ли в нём слова.")
        work.replace(output)
        report(100)
        return {"seconds": round(frames / rate, 3), "rate": rate}
    except AudioError:
        raise
    except Exception as exc:
        raise AudioError("Синтез недоступен. Проверь локальную модель речи и профиль Эры.") from exc
    finally:
        if work is not None:
            work.unlink(missing_ok=True)


def _container(data: bytes) -> str:
    # Select only file demuxers. Do not let FFmpeg auto-open playlists, URLs or device inputs.
    if data[4:8] == b"ftyp":
        return "mov"
    if data.startswith(b"RIFF") and data[8:12] == b"WAVE":
        return "wav"
    for magic, fmt in ((b"\x1a\x45\xdf\xa3", "matroska"), (b"OggS", "ogg"),
                       (b"fLaC", "flac"), (b"ID3", "mp3")):
        if data.startswith(magic):
            return fmt
    if len(data) >= 2 and data[0] == 255 and (data[1] & 0xe0) == 0xe0:
        return "aac" if data[1] & 0xf6 == 0xf0 else "mp3"
    raise AudioError("Нужна аудиозапись M4A, WebM, OGG, WAV, FLAC, AAC или MP3.")


def _decode(source, pcm, limit, report):
    """Decode one input stream to a temporary mono PCM file, with an actual sample ceiling."""
    import av

    count = 0

    def write(frames):
        nonlocal count
        for frame in frames:
            count += frame.samples
            if count > (limit + (2 if fmt in ("mov", "aac") else 0)) * RATE:
                raise AudioError(f"Запись длиннее допустимых {limit // 60} минут.")
            pcm.write(frame.to_ndarray().astype("<i2", copy=False).tobytes())

    try:
        size = source.stat().st_size
        if not 0 < size <= MAX_BYTES:
            raise AudioError("Запись пуста или превышает 512 МБ.")
        with source.open("rb") as raw:
            fmt = _container(raw.read(16))
            raw.seek(0)
            options = {"protocol_whitelist": "pipe", "probesize": "1048576"}
            if fmt == "mov":
                options.update(enable_drefs="0", use_absolute_path="0")
            with av.open(raw, mode="r", format=fmt, options=options) as container:
                if len(container.streams.audio) != 1 or container.streams.video:
                    raise AudioError("Выбери запись с одной звуковой дорожкой без видео.")
                stream = container.streams.audio[0]
                codec = stream.codec_context
                if not 1 <= codec.channels <= 8 or not 8_000 <= codec.sample_rate <= 192_000:
                    raise AudioError("Не поддерживается число каналов или частота записи.")
                codec.thread_count = 1
                resample = av.AudioResampler(format="s16", layout="mono", rate=RATE)
                previous = 0
                for frame in container.decode(stream):
                    frame.pts = None
                    write(resample.resample(frame))
                    level = min(15, raw.tell() * 15 // size)
                    if level > previous:
                        previous = level
                        report(level)
                write(resample.resample(None))
    except AudioError:
        raise
    except (OSError, ValueError, RuntimeError, OverflowError, EOFError, TypeError) as exc:
        raise AudioError("Не удалось декодировать запись. Проверь формат и целостность файла.") from exc
    if count < RATE // 8:
        raise AudioError("Слишком короткая запись.")
    if count > limit * RATE:
        count = limit * RATE
        pcm.truncate(count * 2)
    return count


def _samples(pcm, start, end):
    import numpy as np

    pcm.seek(start * 2)
    return np.frombuffer(pcm.read((end - start) * 2), dtype="<i2").astype(np.float32) / 32768.0


def _detector():
    from era.speech_detection import SpeechDetector

    return SpeechDetector(.52, .002)


def _regions(pcm, count, speakers, report):
    """Speech intervals in samples. Silence closes a turn, with shorter pauses for dialogue."""
    import numpy as np

    detector = None
    intervals = []
    start = last = hits = 0
    gap = 9 if speakers else 20
    block = 128 * FRAME
    previous = 15
    for pos in range(0, count, block):
        part = _samples(pcm, pos, min(count, pos + block))
        if detector is None and np.max(np.abs(part)) >= .001:
            detector = _detector()
        if detector is not None:
            for offset in range(0, len(part), FRAME):
                frame = part[offset:offset + FRAME]
                if len(frame) < FRAME:
                    frame = np.pad(frame, (0, FRAME - len(frame)))
                now = pos + offset
                if detector.feed(frame, RATE, bool(hits)):
                    if not hits:
                        start = now
                    last = min(now + FRAME, count)
                    hits += 1
                elif hits and now + FRAME - last >= gap * FRAME:
                    if hits >= 3:
                        intervals.append((start, last))
                    hits = 0
        level = 15 + 18 * min(count, pos + block) // count
        if level > previous:
            previous = level
            report(level)
    if hits >= 3:
        intervals.append((start, last))
    return intervals


def _split(pcm, regions, speakers):
    """Split continuous speech close to the quietest 60 ms window, never at a fixed syllable."""
    import numpy as np

    bounds = []
    max_samples = (7 if speakers else 18) * RATE
    for start, end in regions:
        while end - start > max_samples:
            left = start + max_samples * 2 // 3
            right = start + max_samples - RATE // 2
            portion = _samples(pcm, left, right)
            hop = RATE // 100
            power = np.square(portion[:len(portion) // hop * hop].reshape(-1, hop)).mean(axis=1)
            low = np.convolve(power, np.ones(6), mode="valid")
            cut = left + (int(np.argmin(low)) + 3) * hop
            bounds.append((start, cut))
            start = cut
        bounds.append((start, end))
    return bounds


def _load_stt(path):
    """Use the same recognition engines as the desktop, with an isolated GigaAM scratch WAV."""
    from era import config
    from era.stt import GigaAMSTT, WhisperSTT
    from era.studio import root

    cfg = config.load()["stt"]
    engine = cfg.get("engine", "gigaam").lower()
    local = root() / "models" / "aux" / "GigaAM-v4"
    choices = []
    if engine == "gigaam-v4" and (local / "model.safetensors").is_file():
        choices.append((str(local), "main"))
    if engine in ("gigaam", "gigaam-v3", "gigaam-v4"):
        fallback = cfg.get("gigaam", cfg)
        choices.append((fallback.get("model", "ai-sage/GigaAM-v3"), fallback.get("revision", "e2e_rnnt")))
    for model, revision in choices:
        try:
            import torch
            from transformers import AutoModel

            torch.set_num_threads(2)
            net = AutoModel.from_pretrained(model, revision=revision, trust_remote_code=True, local_files_only=True)
            return GigaAMSTT(net.float().cpu().eval(), str(path))
        except Exception:
            continue
    return WhisperSTT.from_config(dict(cfg.get("whisper", cfg), device="cpu", compute_type="int8",
                                       allow_download=False))


def encoder_available():
    """Check only the shared model files, without reading personal voice profiles."""
    from era import config

    folder = Path(config.CACHE_DIR) / "spkrec"
    required = ("hyperparams.yaml", "embedding_model.ckpt", "classifier.ckpt",
                "mean_var_norm_emb.ckpt", "label_encoder.txt")
    return all((folder / name).is_file() for name in required)


def _load_encoder():
    """Never download weights or read any enrolled owner's voice."""
    from era import config

    folder = Path(config.CACHE_DIR) / "spkrec"
    if not encoder_available():
        raise FileNotFoundError("ECAPA")
    import torch
    from speechbrain.inference.speaker import EncoderClassifier

    from era.speaker import _pcm_to_16k

    torch.set_num_threads(2)
    model = EncoderClassifier.from_hparams(
        source=folder.as_posix(), overrides={"pretrained_path": folder.as_posix()},
        savedir=None, run_opts={"device": "cpu"})

    def encode(samples):
        with torch.inference_mode():
            return model.encode_batch(_pcm_to_16k(samples)).flatten().cpu().numpy()

    return encode


def _cluster(embeddings):
    """Bounded cosine clustering. Numbers are local to one recording, in order of first speech."""
    import numpy as np

    centers, sums = [], []
    labels = [0] * len(embeddings)
    for i, embedding in enumerate(embeddings):
        if embedding is None:
            continue
        v = np.asarray(embedding, dtype=np.float32).reshape(-1)
        norm = np.linalg.norm(v)
        if not np.isfinite(norm) or norm < 1e-6:
            continue
        v = v / norm
        similarity = [float(v @ c) for c in centers]
        if not similarity or max(similarity) < .46:
            if len(centers) >= 16:
                continue
            centers.append(v)
            sums.append(v)
            labels[i] = len(centers)
        else:
            match = int(np.argmax(similarity))
            sums[match] = sums[match] + v
            centers[match] = sums[match] / np.linalg.norm(sums[match])
            labels[i] = match + 1
    return labels


def _label(pcm, spans, report):
    # ECAPA only gets active speech samples, without padding or neighbouring voices.
    try:
        encode = _load_encoder()
    except Exception:
        return [0] * len(spans), "Модель разделения голосов ECAPA недоступна. Текст сохранён без меток."
    vectors = []
    previous = 33
    for i, (left, right) in enumerate(spans, 1):
        vector = None
        if right - left >= int(RATE * .8):
            try:
                vector = encode(_samples(pcm, left, right))
            except Exception:
                vector = None
        vectors.append(vector)
        level = 33 + 19 * i // len(spans)
        if level > previous:
            previous = level
            report(level)
    labels = _cluster(vectors)
    note = ("Голоса разделены приблизительно. Короткие или неразборчивые реплики могут остаться без метки."
            if any(labels) else "Недостаточно различимой речи для разделения голосов.")
    return labels, note


def _combine(spans, labels):
    """Restore context for recognition when a series of short turns belongs to the same speaker."""
    units = []
    for (start, end), label in zip(spans, labels):
        if units:
            left, right, previous = units[-1]
            if label == previous and start - right <= RATE // 2 and end - left <= 16 * RATE:
                units[-1] = (left, end, label)
                continue
        units.append((start, end, label))
    return units


def _recognize(pcm, count, units, reader, report):
    segments, renumber = [], {}
    previous = 52
    for i, (start, end, speaker) in enumerate(units):
        # Protect initial consonants. Mid-silence boundaries prevent duplicate or stolen words.
        prior = (units[i - 1][1] + start) // 2 if i else 0
        after = (units[i + 1][0] + end) // 2 if i + 1 < len(units) else count
        samples = _samples(pcm, max(prior, start - RATE * 2 // 5), min(after, end + RATE // 4))
        text = reader.transcribe(samples, RATE).strip()
        if text:
            label = renumber.setdefault(speaker, len(renumber) + 1) if speaker else 0
            segments.append({"start": round(start / RATE, 3), "end": round(end / RATE, 3),
                             "text": text, "speaker": label})
        level = 52 + 47 * (i + 1) // len(units)
        if level > previous:
            previous = level
            report(level)
    return segments, len(renumber)


def transcribe(source: Path, *, lecture=False, speakers=False, progress=None) -> dict:
    """Decode an audio file, gate speech, optionally label voices, and recognize on CPU."""
    _cpu_only()
    from era import config

    report = progress or (lambda percent: None)
    limit = MAX_LECTURE if lecture else MAX_DICTATION
    try:
        # Anonymous temporary PCM is disk-backed. A three-hour lecture never needs a
        # three-hour numpy allocation or a shared desktop microphone scratch path.
        cache = Path(config.CACHE_DIR)
        cache.mkdir(parents=True, exist_ok=True)
        with tempfile.TemporaryDirectory(prefix="mobile-speech-", dir=cache) as work, \
                tempfile.TemporaryFile(dir=work) as pcm:
            count = _decode(Path(source), pcm, limit, report)
            ranges = _regions(pcm, count, speakers, report)
            if not ranges:
                raise AudioError("Не обнаружена речь. Поднеси телефон ближе и повтори запись.")
            spans = _split(pcm, ranges, speakers)
            labels, warning = _label(pcm, spans, report) if speakers else ([0] * len(spans), "")
            units = _combine(spans, labels)
            reader = _load_stt(Path(work) / "segment.wav")
            report(52)
            segments, voices = _recognize(pcm, count, units, reader, report)
        if not segments:
            raise AudioError("Не удалось разобрать слова. Проверь уровень записи и язык речи.")
        report(100)
        return {"text": ("\n" if lecture else " ").join(s["text"] for s in segments),
                "seconds": round(count / RATE, 3), "segments": segments,
                "speakers": voices, "warning": warning}
    except AudioError:
        raise
    except Exception as exc:
        raise AudioError("Распознавание недоступно. Проверь локальные модели речи и свободное место.") from exc
