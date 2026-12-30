"""Streaming speech activity detection using the local faster-whisper Silero model.

The ONNX session is shared, but the 64-sample context and the recurrent state
belong to a single recording. Never call the model from a PortAudio callback.
"""
from __future__ import annotations

from functools import lru_cache
from importlib.util import find_spec
from pathlib import Path

import numpy as np


@lru_cache(maxsize=1)
def _session():
    import onnxruntime as ort

    spec = find_spec("faster_whisper")
    if spec is None or not spec.origin:
        raise RuntimeError("Нет установленного пакета faster-whisper")
    path = Path(spec.origin).parent / "assets" / "silero_vad_v6.onnx"
    options = ort.SessionOptions()
    options.inter_op_num_threads = options.intra_op_num_threads = 1
    options.enable_cpu_mem_arena = False
    return ort.InferenceSession(str(path), sess_options=options, providers=["CPUExecutionProvider"])


class SpeechDetector:
    """One 32 ms decision at a time. None means that more samples are needed."""

    FRAME_MS = 32
    # The initial consonants in short commands can precede the first voiced
    # sound by 350–450 ms. Include two decisions and a small safety margin.
    PREROLL_MS = 640

    def __init__(self, threshold: float, energy: float):
        self.session = _session()
        self.threshold = min(0.95, max(0.15, float(threshold)))
        self.energy = max(1e-5, float(energy))
        self._state = np.zeros((1, 1, 128), dtype=np.float32)
        self._cell = np.zeros_like(self._state)
        self._window = np.zeros((1, 576), dtype=np.float32)
        self._tail = np.empty(0, dtype=np.float32)
        self._resample = None

    def _downsample(self, block: np.ndarray, rate: int) -> np.ndarray:
        # The stream rate and 20 ms frame size are fixed for one recording.
        # Keep the anti-alias filter state across blocks, including at 44.1 kHz.
        if rate == 16000:
            return block
        if self._resample is None:
            from scipy.signal import butter, sosfilt

            sos = butter(6, 7000, fs=rate, output="sos")
            self._resample = sosfilt, sos, np.zeros((len(sos), 2))
        apply, sos, state = self._resample
        filtered, state = apply(sos, block, zi=state)
        self._resample = apply, sos, state
        size = round(len(block) * 16000 / rate)
        return np.interp(np.arange(size) * (rate / 16000), np.arange(len(block)),
                         filtered).astype(np.float32)

    def feed(self, block: np.ndarray, rate: int, speaking: bool) -> bool | None:
        """Process a 20 ms block. Do not modify the original samples sent to STT."""
        samples = np.concatenate((self._tail, self._downsample(block, rate)))
        if len(samples) < 512:
            self._tail = samples
            return None
        self._tail = samples[512:]
        frame = samples[:512]
        # Quiet sources benefit from a little gain for classification. Never
        # amplify the recording itself or clip a loud phoneme in the detector.
        peak = float(np.max(np.abs(frame)))
        gain = min(4.0, max(1.0, 0.08 / max(peak, 1e-5)))
        self._window[0, 64:] = frame * gain
        probability, self._state, self._cell = self.session.run(None, {
            "input": self._window, "h": self._state, "c": self._cell,
        })
        self._window[0, :64] = self._window[0, -64:]
        score = float(probability[0])
        # Stop any stationary noise from keeping a phrase open. Hysteresis
        # lets the end of a sentence be quieter than its first vowel.
        threshold = max(0.1, self.threshold - 0.20) if speaking else self.threshold
        # The configured RMS was originally the only trigger. Here it is a
        # secondary check, since speech also requires consecutive VAD hits.
        floor = self.energy * (0.16 if speaking else 0.35)
        return score >= threshold and float(np.mean(frame * frame)) >= floor ** 2
