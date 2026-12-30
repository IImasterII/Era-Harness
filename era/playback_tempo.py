"""Pitch-preserving tempo for local speech. Keep the audio in memory."""
from __future__ import annotations

import logging
import shutil
import subprocess
from functools import lru_cache

import numpy as np


@lru_cache(maxsize=1)
def _av():
    try:
        import av
        return av
    except (ImportError, OSError):
        return None


def warmup() -> None:
    """Import the codec libraries while the speech models are warming up."""
    _av()


def _filter(av, pcm, rate, speed):
    # A separate graph per utterance isolates filter delay after a stop or a
    # change of speed. Flush so the last consonant isn't stuck in the filter.
    graph = av.filter.Graph()
    if hasattr(graph, "threads"):
        graph.threads = 1
    source = graph.add_abuffer(sample_rate=rate, format="s16", layout="mono")
    tempo = graph.add("atempo", str(speed))
    sink = graph.add("abuffersink")
    source.link_to(tempo)
    tempo.link_to(sink)
    graph.configure()
    chunks = []
    step = 16384
    for start in range(0, len(pcm) + step, step):
        if start < len(pcm):
            frame = av.AudioFrame.from_ndarray(pcm[None, start:start+step],
                                               format="s16", layout="mono")
            frame.sample_rate = rate
            frame.pts = start
            source.push(frame)
        else:
            source.push(None)
        try:
            while True:
                chunks.append(sink.pull().to_ndarray().reshape(-1))
        except (BlockingIOError, EOFError):
            pass
    return np.concatenate(chunks)


def _external(pcm, rate, speed):
    exe = shutil.which("ffmpeg")
    if not exe:
        raise FileNotFoundError("ffmpeg")
    proc = subprocess.run(
        [exe, "-nostdin", "-v", "error", "-f", "s16le", "-ar", str(rate),
         "-ac", "1", "-i", "pipe:0", "-af", f"atempo={speed}",
         "-f", "s16le", "pipe:1"],
        input=pcm.tobytes(), capture_output=True, check=True, timeout=5,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    return np.frombuffer(proc.stdout, dtype="<i2")


@lru_cache(maxsize=1)
def _warn_once():
    logging.getLogger(__name__).warning(
        "Фильтр atempo недоступен в PyAV и FFmpeg. Воспроизведение с обычной скоростью.")


def change_tempo(audio, rate: int, speed: float) -> np.ndarray:
    """Return mono float32 at the input rate, within the player's 0.5–2× range."""
    data = np.asarray(audio, dtype=np.float32).reshape(-1)
    speed = max(.5, min(2., float(speed)))
    if speed == 1. or data.size < rate // 20:
        return data
    # Match WAV/PCM16 previews made by libsndfile and FFmpeg.
    pcm = np.clip(np.floor(data * 32768.), -32768, 32767).astype("<i2")
    av = _av()
    if av is not None:
        try:
            return _filter(av, pcm, rate, speed).astype(np.float32) / 32768.
        except Exception:
            # Some packaged PyAV builds omit libavfilter or its atempo filter.
            logging.getLogger(__name__).debug("PyAV atempo", exc_info=True)
    try:
        output = _external(pcm, rate, speed)
        if output.size:
            return output.astype(np.float32) / 32768.
    except (OSError, ValueError, subprocess.SubprocessError):
        pass
    _warn_once()
    return data
