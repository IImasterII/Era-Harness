"""One call's PCM stream, segmented on the sample clock, without audio devices or files."""
from __future__ import annotations

from collections import deque

import numpy as np

from era.speech_detection import SpeechDetector

_RATE = 16_000
_MS = SpeechDetector.FRAME_MS
_SAMPLES = _RATE * _MS // 1000
_BYTES = _SAMPLES * 2
_PREROLL = SpeechDetector.PREROLL_MS // _MS


class Utterance:
    """Accept mono PCM16LE. One instance belongs to one active phone call."""

    def __init__(self, audio_cfg: dict):
        self._use_vad = audio_cfg.get("vad_enabled", True)
        self._threshold = float(audio_cfg.get("vad_threshold", .55))
        self._energy = max(1e-5, float(audio_cfg.get("energy_threshold", .004)))
        # Shorter than the desktop's default pause. Arrival jitter must not split a word.
        self._pause = max(16, min(18, round(audio_cfg.get("silence_ms", 780) / _MS)))
        self._limit = max(32, min(60_000, int(audio_cfg.get("max_ms", 30_000))) // _MS)
        pre = max(_PREROLL, int(audio_cfg.get("pre_ms", 300)) // _MS)
        self._recent = deque(maxlen=min(pre, 1200 // _MS, self._limit // 2))
        self._floor = deque(maxlen=48)
        self._ambient = deque(maxlen=32)
        self._ready = deque()
        self.reset()

    @property
    def speaking(self) -> bool:
        return bool(self._speech)

    def reset(self) -> None:
        """Drop all audio and recurrent context on mute, disconnect or a PCM gap."""
        self._detector = None
        self._tail = b""
        self._floor.clear()
        self._ambient.clear()
        self._ready.clear()
        self._clear_phrase()

    def _clear_phrase(self) -> None:
        self._recent.clear()
        self._speech = []
        self._hits = self._voiced = self._quiet = self._boosted = 0
        self._interrupt = self._continuation = False
        self._levels = []

    def _voice(self, frame: np.ndarray) -> bool:
        # Some phones return very low PCM even after the platform's gain control.
        # Measure only non-speech between turns. Never raise the ambient floor
        # during a word, and leave unvarying noise at its original level.
        rms = float(np.sqrt(np.mean(frame * frame)))
        sample = frame
        if len(self._ambient) >= 4 and .00024 < rms < .02:
            noise = sorted(self._ambient)[len(self._ambient) // 4]
            if rms > noise * (1.5 if self.speaking else 2.0):
                peak = float(np.max(np.abs(frame)))
                if peak < .02:
                    # SpeechDetector already applies up to 4x, targeting a peak of .08.
                    sample = frame * min(12., .02 / peak)
        active = bool(self._detector.feed(sample, _RATE, self.speaking))
        if active and sample is not frame:
            self._boosted += 1
        elif not active and not self.speaking:
            self._ambient.append(rms)
            self._boosted = 0
        return active

    def _active(self, frame: np.ndarray) -> bool:
        if self._use_vad:
            try:
                if self._detector is None:
                    # Shared CPU-only session, per-call state. Never load anything on import.
                    self._detector = SpeechDetector(self._threshold, self._energy)
                return self._voice(frame)
            except Exception:
                # Don't repeatedly retry a broken local provider on every 32 ms block.
                self._detector = None
                self._use_vad = False

        # Backup for an unavailable or disabled detector. Estimate the room level
        # only between utterances, so long words cannot raise their own threshold.
        rms = float(np.sqrt(np.mean(frame * frame)))
        threshold = self._energy
        if len(self._floor) >= 12:
            threshold = max(threshold, sorted(self._floor)[len(self._floor)//5] * 2.5)
        active = rms > threshold * (.7 if self.speaking else 1)
        if not self.speaking and not active:
            self._floor.append(rms)
        if not self._continuation and len(self._levels) < 12:
            if not active:
                if not self.speaking:
                    self._levels.clear()
            else:
                self._levels.append(rms)
                if len(self._levels) == 12 and max(self._levels) < min(self._levels) * 1.35:
                    # A loud, steady fan at call start would otherwise hold the mic open.
                    self._floor.clear()
                    self._floor.extend(self._levels)
                    self._clear_phrase()
                    return False
        return active

    def _step(self, frame: np.ndarray, interrupt: bool) -> None:
        voiced = self._active(frame)
        if not self.speaking:
            self._recent.append(frame)
            self._hits = self._hits + 1 if voiced else 0
            # Playback can end between the two onset frames of a stop command.
            self._interrupt = voiced and (interrupt or self._interrupt)
            if self._hits < 2:
                return
            self._speech = list(self._recent)
            self._recent.clear()
            self._voiced = self._hits
        else:
            self._speech.append(frame)
            self._voiced += int(voiced)
        self._quiet = 0 if voiced else self._quiet + 1
        # Once playback has drained, a listener talking across the boundary
        # can finish a full question without a forced 2.3-second cut.
        limit = min(self._limit, 2300 // _MS) if interrupt else self._limit
        pause = 12 if self._interrupt else self._pause
        # Near the length limit, prefer an existing pause to cutting a syllable.
        ended = self._quiet >= pause or (len(self._speech) >= limit - 4 and self._quiet >= 5)
        if not ended and len(self._speech) < limit:
            return
        minimum = 2 if self._interrupt else 3
        if not self._use_vad:
            minimum += 1
        if self._voiced >= (1 if self._continuation else minimum):
            pcm = np.concatenate(self._speech)
            if self._use_vad and self._boosted >= 3:
                # One gain for the complete confirmed phrase, never a compressor
                # or a framewise noise pump on the signal heard by STT.
                peak = float(np.max(np.abs(pcm)))
                if 0 < peak < .04:
                    pcm *= min(8., .04 / peak)
            self._ready.append(pcm)
        if ended:
            # Preserve quiet consonants near the boundary without replaying the last word.
            tail = self._speech[-min(self._quiet, 8):]
            self._clear_phrase()
            self._recent.extend(tail)
        else:
            # Keep a little more for a short stop command straddling two windows.
            # No more output unless at least one NEW voiced frame arrives.
            overlap = min(limit // 2, (1100 if interrupt else 320) // _MS)
            self._speech = self._speech[-overlap:]
            self._voiced = self._boosted = 0
            self._continuation = True

    def feed(self, data: bytes, interrupt: bool = False) -> np.ndarray | None:
        """Return one float32 utterance at 16 kHz. feed(b"") drains extra completed turns."""
        raw = self._tail + data
        stop = len(raw) - len(raw) % _BYTES
        self._tail = raw[stop:]
        for offset in range(0, stop, _BYTES):
            frame = np.frombuffer(raw, dtype="<i2", count=_SAMPLES, offset=offset).astype(np.float32)
            frame *= 1 / 32768
            self._step(frame, interrupt)
        return self._ready.popleft() if self._ready else None
