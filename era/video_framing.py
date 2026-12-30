"""One protected rectangle, projected into several delivery formats.

The author supplies the union of the subjects' positions throughout the take.
No object detector or content-dependent crop is applied to old timelines.
"""
from __future__ import annotations

import math
import tempfile
from pathlib import Path

from . import videomake as vm


def display(video):
    """Use the same orientation FFmpeg applies before the filter chain."""
    width, height = int(video.get("width") or 0), int(video.get("height") or 0)
    try:
        a, b = map(int, video.get("sample_aspect_ratio", "1:1").split(":"))
        sar = a / b if a > 0 and b > 0 else 1.
    except (ValueError, AttributeError):
        sar = 1.
    angle = next((r["rotation"] for r in video.get("side_data_list", []) if "rotation" in r),
                 video.get("tags", {}).get("rotate") or 0)
    if round(float(angle)) % 180 == 90:
        width, height, sar = height, width, 1 / sar
    return width, height, sar


def window(info, spec, protect, focus=None):
    """Largest picture on screen whose visible source contains every protected pixel."""
    if not isinstance(protect, (list, tuple)) or len(protect) != 4 or not all(
            type(val) in (int, float) and 0 <= val <= 1 for val in protect):
        raise vm.VideoError("protect требует четыре координаты от 0 до 1")
    left, top, right, bottom = protect
    if left >= right or top >= bottom:
        raise vm.VideoError("Границы protect идут слева направо и сверху вниз")
    w, h = info["w"], info["h"]
    if min(w, h) < 2:
        raise vm.VideoError("Недостаточны размеры кадра для protect")
    sw, sh = spec["w"], spec["h"]
    sar = info.get("sar", 1)
    ratio = sw / sh / sar
    fx, fy = focus or ((left + right) / 2, (top + bottom) / 2)

    def axis(size, a, b, centre, natural):
        start, end = math.floor(a * size), math.ceil(b * size)
        length = min(size, max(2, round(natural), end - start))
        lower, upper = max(0, end - length), min(size - length, start)
        return min(upper, max(lower, round(centre * size - length / 2))), length

    x, cw = axis(w, left, right, fx, h * ratio)
    y, ch = axis(h, top, bottom, fy, w / ratio)
    scale = min(sw / (cw * sar), sh / ch)
    dw, dh = max(2, 2 * round(cw * sar * scale / 2)), max(2, 2 * round(ch * scale / 2))
    if abs(cw - ratio * ch) <= max(1, ratio) * .51:
        dw, dh = sw, sh
    return dict(visible=[x, y, x + cw, y + ch], source=[w, h], screen=[sw, sh],
                content=[dw, dh], background_pct=round(100 * (1 - dw * dh / (sw * sh)), 2))


def filters(plan):
    x, y, x1, y1 = plan["visible"]
    sw, sh = plan["screen"]
    dw, dh = plan["content"]
    front = f"crop={x1-x}:{y1-y}:{x}:{y}:exact=1,scale={dw}:{dh}:flags=lanczos,setsar=1"
    if (dw, dh) == (sw, sh):
        return front
    return (f"split=2[back][front];[back]{vm._cover(sw, sh)},crop={sw}:{sh},"
            f"gblur=sigma={max(16,sw//26)},eq=brightness=-0.14,setsar=1[soft];"
            f"[front]{front}[main];[soft][main]overlay=({sw}-w)/2:({sh}-h)/2:shortest=1")


def preview(src: Path, info, out, formats, protect, focus):
    """Show the actual render filters on a few frames. No movie, GPU or chat needed."""
    from PIL import Image, ImageDraw, ImageFont

    if info["kind"] not in ("photo", "video"):
        raise vm.VideoError("Для protect нужен видеоклип или фото")
    moments = [0.]
    if info["kind"] == "video" and info["dur"] > .4:
        last = max(0., info["dur"] - max(.12, 2 / max(info["fps"], 1)))
        moments = [0., last / 2, last]
    cols = len(formats)
    width, height = (456, 384) if cols < 4 else (326, 308)
    board = Image.new("RGB", (cols * width, len(moments) * height + 48), "#131720")
    draw = ImageDraw.Draw(board)
    font = ImageFont.truetype("segoeui.ttf", 18) if (vm._FONT_DIR / "segoeui.ttf").is_file() else ImageFont.load_default()
    notes = []
    with tempfile.TemporaryDirectory(dir=out.parent) as tmp:
        for n, (fmt, spec) in enumerate(formats.items()):
            plan = window(info, spec, protect, focus)
            note = f"{fmt}   {plan['background_pct']:g}%"
            notes.append(f"{fmt} — видимая область {plan['visible']}, фон {plan['background_pct']:g}%")
            draw.text((n * width + 12, 12), note, font=font, fill="#f6d7ac")
            for i, moment in enumerate(moments):
                frame = Path(tmp) / f"shot-{n}-{i}.jpg"
                seek = ["-ss", f"{moment:.4f}"] if moment else []
                vm._ff([*seek, "-i", str(src), "-an", "-vf", filters(plan), "-frames:v", "1",
                        "-update", "1", "-q:v", "2", frame.name], Path(tmp))
                if not frame.is_file():
                    raise vm.VideoError(f"Не удалось прочитать кадр на {moment:.2f} с")
                with Image.open(frame) as image:
                    image.thumbnail((width - 12, height - 12), Image.Resampling.LANCZOS)
                    board.paste(image.convert("RGB"), (width * n + (width - image.width) // 2,
                                                      48 + height * i + (height - image.height) // 2))
    board.save(out, quality=93, subsampling=0)
    return " · ".join(notes)
