"""Bounded local EBU R128 and silence reports for audio files and video tracks."""
from __future__ import annotations

import math
from pathlib import Path
import re
import tempfile

from . import videomake as vm

INPUT = ["-protocol_whitelist", "file", "-format_whitelist",
         "mov,mp4,m4a,3gp,3g2,mj2,matroska,webm,avi,mpegts,mp3,wav,flac,ogg,aac"]


def stream(path):
    info = vm._probe_json(path)
    track = next((s for s in info["streams"] if s["codec_type"] == "audio"), None)
    if not track:
        raise ValueError("В файле нет звуковой дорожки.")
    duration = vm._num(track.get("duration"), vm._num(info.get("format", {}).get("duration")))
    if not math.isfinite(duration) or duration <= 0:
        raise ValueError("Неизвестная длительность звуковой дорожки.")
    return dict(duration_s=duration, channels=int(track.get("channels") or 0),
                rate_hz=int(track.get("sample_rate") or 0), codec=track["codec_name"])


def _metric(text, pattern):
    value = vm._last(text, pattern)
    return float(value) if value and math.isfinite(float(value)) else None


def measure(path, *, target=None):
    """Report decoded levels. Keep silence, low level and a missing track distinct."""
    facts = stream(path)
    dur = facts["duration_s"]
    with tempfile.TemporaryDirectory(prefix="era-level-") as work:
        result = vm._ff(["-xerror", *INPUT, "-i", str(Path(path).resolve()),
                         "-map","0:a:0", "-vn","-sn","-dn","-af",
                         "silencedetect=n=-48dB:d=0.35,ebur128=framelog=quiet:peak=true,volumedetect",
                         "-f","null","-"], Path(work))
    loudness = _metric(result, r"I:\s*(-?[\d.]+) LUFS")
    peak = _metric(result, r"Peak:\s*(-?[\d.]+) dBFS")
    sample = _metric(result, r"max_volume:\s*(-?[\d.]+) dB")
    spread = _metric(result, r"LRA:\s*([\d.]+) LU")
    if sample is None:
        raise ValueError("Не удалось измерить звук в файле.")
    starts = [float(s) for s in re.findall(r"silence_start:\s*([-\d.e+]+)",result)]
    ends = [float(s) for s in re.findall(r"silence_end:\s*([-\d.e+]+)",result)]
    pauses = [[round(max(a,0.),3),round(min(b,dur),3)]
              for a,b in zip(starts, ends+[dur]) if b-a >= .349 and a < dur]
    warnings = []
    if sample <= -90 or peak is None:
        warnings.append("В дорожке нет различимого сигнала.")
    elif sample < -35:
        warnings.append("Очень тихая дорожка. Проверь на слух до сведения.")
    if peak is not None and peak > -.3:
        warnings.append("Мало запаса по пикам. Возможны искажения при кодировании.")
    if target is not None and (loudness is None or loudness <= -69.9 or abs(loudness-target) > 1):
        warnings.append("Измеренная громкость отличается от цели или фрагмент слишком короткий для LUFS.")
    if pauses and abs(pauses[-1][1]-dur) <= .05 and dur-pauses[-1][0] > 1:
        warnings.append(f"В конце около {dur-pauses[-1][0]:.2f} с ниже −48 дБ.")
    return {**facts, "duration_s":round(dur,6), "integrated_lufs":loudness if loudness is not None and loudness > -69.9 else None,
            "range_lu":spread, "true_peak_dbtp":peak, "peak_dbfs":sample, "silences":pauses[:16],
            "silence_count":len(pauses), "warnings":warnings}
