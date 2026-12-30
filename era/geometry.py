"""Absolute physical screen rectangles; crops never change the coordinate system."""
from __future__ import annotations

import math


def region(value, within=None):
    if value is None:
        return tuple(within) if within is not None else None
    if not isinstance(value, (list, tuple)) or len(value) != 4:
        raise ValueError("region: нужны [left, top, width, height] в экранных пикселях")
    if any(isinstance(n, bool) or not isinstance(n, (int, float)) or not math.isfinite(n) for n in value):
        raise ValueError("region должен содержать конечные числа")
    l, t, w, h = map(round, value)
    if w <= 0 or h <= 0 or w > 16000 or h > 16000:
        raise ValueError("неверный размер region")
    if within is not None:
        a, b, c, d = within
        right, bottom = min(l+w, a+c), min(t+h, b+d)
        l, t = max(l, a), max(t, b)
        w, h = right-l, bottom-t
        if w <= 0 or h <= 0:
            raise ValueError("region находится за пределами выбранного окна")
    return l, t, w, h


def around(box, padding=40, within=None):
    if isinstance(padding, bool) or not isinstance(padding, (int, float)) or not 0 <= padding <= 1000:
        raise ValueError("padding должен быть в пределах 0..1000")
    p = round(padding)
    return region((box["x0"]-p, box["y0"]-p,
                   box["x1"]-box["x0"]+2*p, box["y1"]-box["y0"]+2*p), within)
