"""Match a still to a local H3 canvas. Keep planning and graph building in sync."""
from __future__ import annotations

import math


# Near-identical ratios differ slightly because H3 sizes are multiples of 32.
# Do not silently sacrifice a large part of an illustration to fill the frame.
AUTO_CROP_LIMIT = .02
FITS = ("auto", "contain", "cover")
ORIENTATIONS = ("landscape", "portrait", "square")


def canvas(width: int, height: int, orientation: str | None, reference=None):
    if orientation is None:
        orientation = "landscape"
        if reference:
            w, h = reference
            orientation = "square" if w == h else ("portrait" if w < h else "landscape")
    if orientation not in ORIENTATIONS:
        raise ValueError("orientation — landscape, portrait или square")
    if orientation == "portrait":
        width, height = height, width
    elif orientation == "square":
        # Keep token count close to the tested wide resolution.
        width = height = round(math.sqrt(width * height) / 32) * 32
    return width, height, orientation


def framing(source: tuple[int, int], width: int, height: int, fit: str) -> dict:
    """The same integer rectangle as ComfyUI common_upscale / ResizeAndPadImage."""
    if fit not in FITS:
        raise ValueError("fit — auto, contain или cover")
    w, h = source
    box = [0, 0, w, h]
    result = dict(source_size=[w, h], visible_box=box, fit="exact", crop_percent=0.0)
    if w * height == width * h:
        return result
    old, new = w / h, width / height
    x = round((w - w * (new / old)) / 2) if old > new else 0
    y = round((h - h * (old / new)) / 2) if old < new else 0
    loss = 1 - (w - 2 * x) * (h - 2 * y) / (w * h)
    if fit == "cover" or (fit == "auto" and loss <= AUTO_CROP_LIMIT):
        return dict(result, fit="cover", visible_box=[x, y, w - x, h - y],
                    crop_percent=round(100 * loss, 3))
    scale = min(width / w, height / h)
    rw, rh = int(w * scale), int(h * scale)
    if min(rw, rh) < 1:
        raise ValueError("Слишком узкое изображение для этого кадра")
    left, top = (width - rw) // 2, (height - rh) // 2
    return dict(result, fit="contain", padding=[left, top, width - rw - left, height - rh - top],
                avoided_crop_percent=round(100 * loss, 3))


def frame_node(src, dims, width, height, fit):
    method = framing(dims, width, height, fit)["fit"]
    if method == "exact":
        return None
    if method == "contain":
        return {"class_type": "ResizeAndPadImage", "inputs": dict(
            image=[src, 0], target_width=width, target_height=height,
            interpolation="lanczos", padding_color="black")}
    return {"class_type": "ImageScale", "inputs": dict(
        image=[src, 0], width=width, height=height, upscale_method="lanczos", crop="center")}
