"""Measurements of generated local audio. No transcription or background model."""
from __future__ import annotations

import math
from pathlib import Path

import numpy as np
import soundfile as sf

from era import runtime


def measure(path: Path, *, requested=None, kind="music") -> dict:
    """Measure to the last sample above -48 dBFS rather than trusting the container."""
    gate = 10 ** (-48 / 20)
    start, end, offset, peak, hot = None, 0, 0, 0., 0
    with sf.SoundFile(str(path)) as source:
        rate, channels = source.samplerate, source.channels
        for block in source.blocks(65536, dtype="float32", always_2d=True):
            runtime.checkpoint()
            level = np.max(np.abs(block), axis=1)
            if not np.isfinite(level).all():
                raise ValueError("В дорожке есть некорректные отсчёты")
            peak = max(peak, float(np.max(level, initial=0)))
            hot += int(np.count_nonzero(level >= .99995))
            active = np.flatnonzero(level > gate)
            if active.size:
                if start is None:
                    start = int(offset + active[0])
                end = int(offset + active[-1] + 1)
            offset += len(level)
    if not offset or start is None:
        raise ValueError("В дорожке нет слышимого сигнала выше −48 dBFS")
    duration = offset / rate
    tail = (offset - end) / rate
    warnings = []
    if requested and abs(duration - requested) > .25:
        warnings.append(f"Файл длится {duration:.2f} с, ожидалось {requested:g} с")
    if kind in ("song", "music") and tail > max(1., min(3., duration * .1)):
        warnings.append(f"Звук заканчивается на {end/rate:.2f} с. В конце {tail:.2f} с тишины")
    if hot >= 3:
        warnings.append("Пики у предела цифровой шкалы, проверь искажения")
    return dict(duration_s=round(duration, 4), signal_start_s=round(start / rate, 4),
                signal_end_s=round(end / rate, 4), tail_s=round(tail, 4), rate_hz=rate,
                channels=channels, peak_dbfs=round(20 * math.log10(peak), 2),
                full_scale_frames=hot, warnings=warnings)
