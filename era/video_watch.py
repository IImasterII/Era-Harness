"""Full-stream freeze scan plus lightweight hints about unusually soft passages."""

from __future__ import annotations

import math
import re
from statistics import median

from . import videomake as vm


def spans(duration, timing):
    """Parts of the timeline shown without an overlap, in playback order."""
    previous_end = 0
    for i, s in enumerate(timing):
        start = max(previous_end, s["start"])
        previous_end = s["start"] + s["duration"]
        end = min(previous_end, timing[i+1]["start"] if i+1 < len(timing) else duration, duration)
        if end > start:
            yield start, end


def _changes(log, duration, timing):
    """Compare to the same shot. Light, defocus and camera movement can be intentional."""
    readings = []
    for entry in re.split(r"\bpts_time:", log)[1:]:
        at = re.match(r"[0-9.+eE-]+", entry)
        blur = re.search(r"lavfi\.blur=([0-9.]+)", entry)
        if not at or not blur:
            continue
        try:
            t, value = float(at.group()), float(blur[1])
        except ValueError:
            continue
        if 0 <= t < duration and math.isfinite(value) and value > 0:
            readings.append((t,value))
    rows = []
    for a,b in list(spans(duration, timing)) or [(0., duration)]:
        sample = [(t,v) for t,v in readings if a <= t < b]
        if len(sample) < 6:
            continue
        base = median(v for _, v in sample)
        limit = max(3.6, base*1.22)
        # Ignore isolated spikes from a cut or a noisy frame.
        candidates = [(t,v) for k,(t,v) in enumerate(sample)
                      if v > limit and any(0 < abs(t-t2) < .25 and v2 > limit
                                           for t2,v2 in sample[max(0,k-1):k+2])]
        if candidates:
            at, peak = max(candidates, key=lambda p:p[1])
            rows.append(dict(at=at, blur=round(peak,2), typical=round(base,2)))
    return sorted(rows, key=lambda x:x["blur"]/x["typical"], reverse=True)[:9]


def scan(path, work, total, timing=(), *, focus=True):
    # Keep the full-resolution freeze detector. Limit the metadata rate and memory
    # for arbitrary user-supplied videos. No filter is applied to the actual output.
    basic = "freezedetect=n=0.001:d=2.5"
    extra = (",fps=6,scale=448:448:force_original_aspect_ratio=decrease:force_divisible_by=2,"
             "format=yuv420p,blurdetect=block_width=32:block_height=32:block_pct=80,metadata=print:key=lavfi.blur")
    enhanced = focus and total <= 1200
    def run(filters):
        return vm._ff(["-xerror", "-nostats", "-i", str(path.resolve()), "-an",
                       "-vf", filters, "-f", "null", "-"], work)
    try:
        log = run(basic + extra if enhanced else basic)
    except vm.VideoError as exc:
        if not enhanced or not any(k in str(exc).lower() for k in ("blurdetect","no such filter","option not found")):
            raise
        log, enhanced = run(basic), False
    warnings = []
    frozen = re.findall(r"freeze_duration:\s*([\d.]+)", log)
    began = re.findall(r"freeze_start:\s*([\d.]+)", log)
    for dur, at in list(zip(frozen, began))[:3]:
        warnings.append(f"Мало движения {float(dur):.1f} с с отметки {float(at):.1f} с. Возможна пауза для чтения")
    if len(began) > len(frozen) and total - float(began[-1]) >= 2.5:
        warnings.append(f"Неподвижный финал с {float(began[-1]):.1f} с. Проверь, нужна ли пауза")
    out = dict(warnings=warnings)
    if enhanced:
        out["focus_points"] = _changes(log, total, timing)
    return out


def report(scan, facts):
    facts["warnings"].extend(scan["warnings"])
    if points := scan.get("focus_points"):
        facts["focus_points"] = points
        marks = ", ".join(f"{p['at']:.2f}" for p in points[:4])
        facts["warnings"].append(f"Проверь снижение резкости на {marks} с. Эффект света или движения может быть намеренным.")
