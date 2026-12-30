"""Inspect authored lettering in decoded output. Diagnostics only, never change the edit."""
from __future__ import annotations

import re
from pathlib import Path
import tempfile

import numpy as np
from PIL import Image

from . import runtime, video_layers, videomake as vm


def _words(value):
    return re.sub(r"[^\w]", "", value.casefold().replace("ё", "е"))


def _recognize(image, path):
    """The OCR engine reads only the provided crop. It never captures the desktop."""
    try:
        from .screen import _ocr_raw
        image.thumbnail((1600, 900))
        image.save(path)
        lines = _ocr_raw(str(path))
        if lines is None:
            return None
        return " ".join(line["text"] for line in lines)[:600]
    except runtime.Cancelled:
        raise
    except Exception:
        return None  # Optional Windows language pack, or a non-Windows installation.


def _edges(rgb, mask, distance):
    """Compare real video pixels inside glyphs to nearby pixels outside the same glyph."""
    srgb = rgb.astype(np.float32) / 255
    linear = np.where(srgb <= .04045, srgb / 12.92, ((srgb + .055) / 1.055) ** 2.4)
    y = linear @ np.array([.2126, .7152, .0722], np.float32) + .05
    contrasts = []
    for axis in (0, 1):
        for d in (-distance, distance):
            outer = np.roll(mask, d, axis=axis)
            selected = (mask > 192) & (outer < 50)
            if d > 0:
                selected.swapaxes(axis, 0)[:distance] = False
            else:
                selected.swapaxes(axis, 0)[-distance:] = False
            a, b = y[selected], np.roll(y, d, axis=axis)[selected]
            contrasts.append(np.maximum(a, b) / np.minimum(a, b))
    return np.concatenate(contrasts)


def measure(frame, part, row, scratch, *, recognize=True):
    tile, x, y, _, _, move, delay = part
    outline = row.get("outline")
    letters = tile.info.get("letters")
    if letters is None:
        letters = tile.getchannel("A")
        maximum = letters.getextrema()[1]
        if 0 < maximum < 255:
            letters = letters.point(lambda v: min(255, v * 255 / maximum))
    offset = max(2, round(frame.height / 420))
    pad = max(12, round(frame.height / 40))
    l, t = max(0, x-pad), max(0, y-pad)
    r, b = min(frame.width, x+tile.width+pad), min(frame.height, y+tile.height+pad)
    result = dict(text=str(row["text"])[:180], box=[x, y, x+tile.width, y+tile.height],
                  delay=round(delay, 3), move=round(move, 3), color=row.get("color", "auto"),
                  outline=outline, bold=bool(row.get("bold")), warnings=[])
    if x < 0 or y < 0 or x+tile.width > frame.width or y+tile.height > frame.height:
        result["warnings"].append("буквы за краем кадра")
    if l >= r or t >= b:
        return result
    crop = frame.crop((l, t, r, b)).convert("RGB")
    mask = Image.new("L", crop.size)
    mask.paste(letters, (x-l, y-t))
    contrast = _edges(np.asarray(crop), np.asarray(mask), offset)
    if len(contrast) >= 30:
        result.update(contrast=round(float(np.median(contrast)), 2),
                      weak_pct=round(float(np.mean(contrast < 3)) * 100, 1))
        if result["weak_pct"] >= 25:
            result["warnings"].append("слабая граница букв с фоном, проверь контур, цвет или положение")
    else:
        result["warnings"].append("мало видимых штрихов для проверки")
    if recognize:
        text = _recognize(crop, scratch)
        if text is not None:
            result.update(ocr=text[:180], match=bool(_words(str(row["text"]))) and
                          _words(str(row["text"])) in _words(text))
    return result


def inspect(movie, tl, spec, facts, *, limit=12):
    """Sample a settled caption, avoiding adjacent transitions. Bound work for long edits."""
    pending = []
    for row, info in zip(tl.get("scenes", []), facts["scenes"]):
        if any(item.get("text") for item in row.get("layers", [])):
            pending.append((row, info))
    if not pending:
        return {}
    summary = dict(samples=[], warnings=[], scenes=len(pending),
                   metric="weak_pct — доля проверенных границ с контрастом ниже 3 к 1. OCR может ошибаться.")
    if len(pending) > limit:
        pending = [pending[i] for i in np.linspace(0, len(pending)-1, limit, dtype=int)]
    budget = 36
    with tempfile.TemporaryDirectory(dir=movie.parent, prefix=".letters-") as temp:
        image_path, ocr = Path(temp) / "frame.png", Path(temp) / "read.png"
        for row, info in pending:
            if budget <= 0:
                break
            runtime.checkpoint()
            index = info["n"]
            canvas = video_layers.Canvas(dict(row, index=index), spec)
            parts = [(layer, part) for layer, part in zip(row["layers"], canvas.parts) if layer.get("text")]
            finish = info["duration"] - max(.09, facts.get("overlap", 0))
            latest = max(part[-1] + part[-2] for _, part in parts)
            moment = min(finish, max(info["duration"] * .55, latest + .08))
            if moment < 0:
                summary["warnings"].append(f"Сцена {index} короче интервала проверки титров")
                continue
            at = round(info["start"] + moment, 3)
            image_path.unlink(missing_ok=True)
            vm._ff(["-ss", str(at), "-i", str(movie.resolve()), "-an", "-frames:v", "1",
                    "-update", "1", image_path.name], Path(temp))
            if not image_path.is_file():
                summary["warnings"].append(f"Нет кадра для проверки титра на {at} с")
                continue
            with Image.open(image_path) as frame:
                for layer, part in parts[:budget]:
                    budget -= 1
                    result = measure(frame, part, layer, ocr, recognize=budget >= 24)
                    if part[-1]+part[-2] > moment:
                        result["warnings"].append("слой не успевает завершить появление")
                    for message in result.pop("warnings"):
                        summary["warnings"].append(f"Сцена {index}, {at} с, «{result['text'][:40]}» — {message}")
                    summary["samples"].append(dict(scene=index, at=at, **result))
    summary["warnings"] = summary["warnings"][:8]
    return summary
