"""Free composition in frame percentages. No model calls or generated code at render time."""
from __future__ import annotations

import math
import wave
from functools import lru_cache
from pathlib import Path

from PIL import Image, ImageColor, ImageDraw, ImageFont

from . import videomake as vm


def active(timeline):
    return any(isinstance(row, dict) and "layers" in row for row in timeline.get("scenes") or [])


def prepare(timeline):
    """Keep explicit artwork intact, including for edits, reopens and queued exports."""
    return {"preset": "wide", "transition": "cut", "pace": "speech", "music": "none",
            "subtitles": False, **timeline, "direction": "exact"}


def render(timeline, *, out, build, roots, voice=None, on_stage=print):
    """Render a self-contained scene list without opening a project or loading a model."""
    if not active(timeline):
        raise vm.VideoError("В scenes нужны сцены со слоями layers")
    timeline = prepare(timeline)
    spec = vm.PRESETS.get(timeline["preset"])
    if not spec:
        raise vm.VideoError("Неизвестный формат видео")
    return vm.render(timeline, spec, out=out, build=build, roots=roots, voice=voice or windows_voice,
                     music_folders=roots, on_stage=on_stage)


def windows_voice(text, path):
    """Offline fallback. Force plain text so speech markup cannot refer to external files."""
    import pythoncom
    from win32com.client import Dispatch

    pythoncom.CoInitialize()
    try:
        speaker = Dispatch("SAPI.SpVoice")
        voices = speaker.GetVoices("Language=419")
        if not voices.Count:
            raise vm.VideoError("Нет русского голоса Windows. Передай озвучку сцены в audio.")
        speaker.Voice = voices.Item(0)
        stream = Dispatch("SAPI.SpFileStream")
        stream.Open(str(Path(path).resolve()), 3, False)
        try:
            speaker.AudioOutputStream = stream
            speaker.Speak(text, 16)  # SPF_IS_NOT_XML
        finally:
            stream.Close()
    finally:
        pythoncom.CoUninitialize()
    with wave.open(str(path)) as wav:
        return wav.getnframes() / wav.getframerate()


def import_voice(source, roots, path):
    src = vm.resolve(source, roots)
    if src.suffix.lower() not in vm.AUDIO_EXT or src.resolve() == path.resolve():
        raise vm.VideoError("audio должен указывать на отдельный звуковой файл")
    vm._ff(["-i", str(src.resolve()), "-map", "0:a:0", "-ac", "1", "-ar", "44100",
            "-c:a", "pcm_s16le", path.name], path.parent)
    with wave.open(str(path)) as wav:
        seconds = wav.getnframes() / wav.getframerate()
        if not seconds or not any(any(data) for data in iter(lambda: wav.readframes(44100), b"")):
            raise vm.VideoError(f"Пустая озвучка: {src.name}")
        return seconds


def _number(row, key, default):
    n = vm._num(row.get(key, default), float("nan"))
    if not math.isfinite(n) or abs(n) > 10000:
        raise vm.VideoError(f"Нужно число в {key}")
    return n


def _color(value):
    try:
        return ImageColor.getrgb(str(value))[:3]
    except ValueError as exc:
        raise vm.VideoError(f"Нужен цвет #RRGGBB, получено {value!r}") from exc


_FONTS = {"sans": ("segoeui.ttf", "segoeuib.ttf"), "narrow": ("arialn.ttf", "arialnb.ttf"),
          "mono": ("consola.ttf", "consolab.ttf"), "serif": ("georgia.ttf", "georgiab.ttf")}


@lru_cache(maxsize=128)
def _font(px, bold, family):
    preferred = _FONTS.get(family, _FONTS["sans"])[bold]
    for name in (preferred, _FONTS["sans"][bold], "DejaVuSans-Bold.ttf" if bold else "DejaVuSans.ttf"):
        try:
            return ImageFont.truetype(name, px)
        except OSError:
            continue
    raise vm.VideoError("Для титров нужен шрифт Segoe UI или DejaVu Sans")


def _text(row, color, max_w, max_h, size, align):
    """Wrap on words, then fit the entire caption, including explicit line breaks."""
    text = str(row["text"]).strip()
    if not text or len(text) > 600:
        raise vm.VideoError("Текст слоя должен содержать от 1 до 600 знаков")
    pen = ImageDraw.Draw(Image.new("L", (1, 1)))
    bold, family = bool(row.get("bold")), str(row.get("font", "sans"))
    lo, hi = 6, max(6, size)
    # Prefer a small reduction in size to an extra line containing only the last word.
    probe = _font(hi, bold, family)
    natural = max(probe.getlength(line) for line in text.splitlines())
    if max_w < natural <= 1.32 * max_w:
        hi = max(lo, math.floor(hi * max_w / natural))
    best = None
    while lo <= hi:
        px = (lo + hi) // 2
        font = _font(px, bold, family)
        lines = []
        for paragraph in text.splitlines():
            line = ""
            for word in paragraph.split():
                trial = (line + " " + word).strip()
                if line and font.getlength(trial) > max_w:
                    lines.append(line)
                    line = word
                else:
                    line = trial
            lines.append(line)
        ink = "\n".join(lines)
        params = dict(font=font, spacing=round(.18 * px), align=align)
        if row.get("outline"):
            params["stroke_width"] = max(1, round(.055 * px))
        l, t, r, b = pen.multiline_textbbox((0, 0), ink, **params)
        if r - l <= max_w and b - t <= max_h:
            best = ink, params, (l, t, r, b)
            lo = px + 1
        else:
            hi = px - 1
    if best is None:
        raise vm.VideoError("Текст слоя не помещается. Увеличь w или h, сократи текст.")
    ink, params, (l, t, r, b) = best
    tile = Image.new("RGBA", (math.ceil(r-l), math.ceil(b-t)))
    if row.get("outline"):
        params["stroke_fill"] = (*_color(row["outline"]), color[-1])
        # Keep glyphs separate from the border for post-encode contrast measurements.
        mask = Image.new("L", tile.size)
        ImageDraw.Draw(mask).multiline_text((-l, -t), ink, fill=255, **{
            k: params[k] for k in ("font", "spacing", "align")})
        tile.info["letters"] = mask
    ImageDraw.Draw(tile).multiline_text((-l, -t), ink, fill=color, **params)
    return tile


class Canvas:
    """Rasterise each layer once. Only positions and visibility vary with time."""

    def __init__(self, scene, spec):
        self.w, self.h, self.fps = spec["w"], spec["h"], spec["fps"]
        self.overlay = bool(scene.get("src"))
        bg = _color(scene.get("background") or "#000000")
        self.bg = (*bg, 0 if self.overlay else 255)
        self.foreground = "#000000" if sum(a*b for a, b in zip(bg, (.299,.587,.114))) > 145 else "#ffffff"
        rows = scene["layers"]
        if not isinstance(rows, list) or not 1 <= len(rows) <= 48 or not all(isinstance(r, dict) for r in rows):
            raise vm.VideoError("Нужен список layers от 1 до 48 объектов")
        self.columns = self._column_offsets(rows)
        self.parts = []
        for i, row in enumerate(rows, 1):
            try:
                self.parts.append(self._part(row, rows))
            except vm.VideoError as exc:
                raise vm.VideoError(f"Сцена {scene['index']}, слой {i}: {exc}") from exc
        self.settled = max(item[-1] + item[-2] for item in self.parts)
        self.static = None

    def _bounds(self, row):
        align = str(row.get("align", "left")).lower()
        if align not in ("left", "center", "right"):
            raise vm.VideoError("align может быть left, center или right")
        anchor = {"left": 0, "center": .5, "right": 1}[align]
        x = round(self.w * _number(row, "x", 100 * anchor) / 100)
        y = round(self.h * _number(row, "y", 0) / 100)
        width = round(self.w * _number(row, "w", 100) / 100)
        if "text" in row:
            width = min(width, self.w - x if anchor == 0 else x if anchor == 1 else 2 * min(x, self.w-x))
        return x, y, width, align, anchor

    def _column_offsets(self, rows):
        """Keep aligned labels together if a neighbouring block covers just their left edge."""
        offsets = {}
        for label in rows:
            if not label.get("text") or label.get("align") != "center" or not label.get("w"):
                continue
            x, y, width, _, _ = self._bounds(label)
            left = x - width/2
            if width <= 0 or x + width > self.w:
                continue
            for block in rows:
                if block.get("shape") != "rect":
                    continue
                ox, oy, ow, _, _ = self._bounds(block)
                bottom = oy + self.h * _number(block, "h", 100)/100
                overlap = ox+ow-left
                if ox < left and 0 < overlap < .3*width and oy <= y < bottom:
                    offsets[(x,width)] = max(offsets.get((x,width),0), round(overlap+.015*self.w))
        return offsets

    def _clear_caption(self, rows, left, top, tile):
        """Move a lone auto-sized caption off the edge of an opaque decoration."""
        if sum("text" in row for row in rows) != 1:
            return top
        intervals = []
        for block in rows:
            if block.get("shape") != "rect" or _number(block, "opacity", 1) < .75:
                continue
            x, y, width, _, _ = self._bounds(block)
            # Full backplates and deliberate highlights behind the whole title stay intact.
            if width > .5*self.w or x >= left + tile.width or x + width <= left:
                continue
            if x <= left and x + width >= left + tile.width:
                continue
            intervals.append((y, y + round(self.h * _number(block, "h", 100) / 100)))
        if not any(start < top + tile.height and end > top for start, end in intervals):
            return top
        gap = round(.02 * self.h)
        options = (pos for start, end in intervals for pos in (start-gap-tile.height, end+gap))
        free = (pos for pos in options
                if gap <= pos <= self.h-gap-tile.height and abs(pos-top) <= .15*self.h
                and all(pos + tile.height <= a-gap or pos >= b+gap for a, b in intervals))
        return min(free, key=lambda pos: abs(pos-top), default=top)

    def _part(self, row, rows):
        x, y, w, align, anchor = self._bounds(row)
        h = round(self.h * _number(row, "h", 100) / 100)
        color = (*_color(row.get("color") or self.foreground),
                 round(255 * min(1, max(0, _number(row, "opacity", 1)))))
        if "text" in row:
            h = min(h, self.h - y)
            shift = self.columns.get((x,w), 0) if anchor == .5 else 0
            left = x + shift - anchor*w
            # Keep the next caption or underline in the same column clear of wrapped text.
            if "h" not in row:
                for other in rows:
                    rule = other.get("shape") == "line" and not other.get("h")
                    if not rule and "text" not in other:
                        continue
                    ox, oy, ow, _, oa = self._bounds(other)
                    if rule and ow < 0:
                        ox, ow = ox+ow, -ow
                    if oy > y and ox-oa*ow < left+w and ox+(1-oa)*ow > left:
                        h = min(h, oy-y-round(.017*self.h))
            size = round(self.h * min(100, _number(row, "size", 5)) / 100)
            tile = _text(row, color, w, h, size, align)
            offset_x, offset_y = shift-round(anchor * tile.width), 0
            if "h" not in row and align == "center":
                offset_y = self._clear_caption(rows, x + offset_x, y, tile) - y
        else:
            shape = row.get("shape")
            if shape == "circle" and "h" not in row:
                h = w
            if abs(w) > 2*self.w or abs(h) > 2*self.h:
                raise vm.VideoError("Слишком большая фигура")
            offset_x, offset_y = min(0, w), min(0, h)
            if shape == "circle" and row.get("w") == row.get("h"):
                diameter = min(w, h)
                offset_x, offset_y = round((w-diameter)/2), round((h-diameter)/2)
                w = h = diameter
            if shape == "line":
                stroke = max(1, round(self.h * min(10, _number(row, "size", .35)) / 100))
                tile = Image.new("RGBA", (abs(w)+stroke, abs(h)+stroke))
                offset_x -= stroke//2
                offset_y -= stroke//2
                ImageDraw.Draw(tile).line((-offset_x,-offset_y,w-offset_x,h-offset_y), fill=color, width=stroke)
            elif shape in ("rect", "circle") and w > 0 and h > 0:
                tile = Image.new("RGBA", (w, h), color)
                if shape == "circle":
                    scale = 3 if w*h <= self.w*self.h else 1
                    mask = Image.new("L", (w*scale, h*scale))
                    ImageDraw.Draw(mask).ellipse((0,0,mask.width-1,mask.height-1), fill=color[3])
                    tile.putalpha(mask.resize((w,h), Image.Resampling.LANCZOS))
            else:
                raise vm.VideoError("Укажи text или shape (rect, circle, line) с размерами w, h")
        dx = self.w * _number(row, "from_x", x*100/self.w) / 100 - x
        dy = self.h * _number(row, "from_y", y*100/self.h) / 100 - y
        delay = max(0, _number(row, "delay", 0))
        duration = max(0, _number(row, "move", .55 if abs(dx)+abs(dy) > .01 else 0))
        return tile, x+offset_x, y+offset_y, dx, dy, duration, delay

    def frame(self, t):
        if self.static is not None and t >= self.settled:
            return self.static
        frame = Image.new("RGBA", (self.w, self.h), self.bg)
        for tile, x, y, dx, dy, duration, delay in self.parts:
            if t < delay:
                continue
            remaining = max(0, 1-(t-delay)/duration)**3 if duration else 0
            if remaining and abs(dx)+abs(dy) <= .01:
                tile = tile.copy()
                tile.putalpha(tile.getchannel("A").point(lambda value: value * (1-remaining)))
            frame.alpha_composite(tile, (round(x+dx*remaining), round(y+dy*remaining)))
        if t >= self.settled:
            self.static = frame
        return frame
