"""Inspect an anchored H3 shot. Optionally lock an explicitly static background."""
from __future__ import annotations

from contextlib import contextmanager
import json
from pathlib import Path
import subprocess
import tempfile
import time

import numpy as np
from PIL import Image, ImageFilter, ImageOps

from . import runtime, videomake as vm
from .studio import assets, h3


def color_drift(path: Path, *, fps=24, duration=5):
    """Measure a *coherent* shift, ignoring local motion. Never veto a shot."""
    if not 0 < duration <= 16 or fps != 24:
        return None
    cmd = [vm.FFMPEG, "-nostdin", "-v", "error", "-i", str(path), "-an", "-vf",
           "select=not(mod(n\\,6)),scale=224:128:flags=area", "-frames:v", "65",
           "-fps_mode", "passthrough", "-pix_fmt", "rgb24", "-f", "rawvideo", "-"]
    raw = subprocess.run(cmd, capture_output=True, timeout=35, check=True).stdout
    frames = np.frombuffer(raw, np.uint8).reshape(-1, 128, 224, 3)
    if len(frames) < 2:
        return None
    ref = frames[0].astype(np.int16)
    peak = None
    for i, current in enumerate(frames[1:], 1):
        diff = current - ref
        delta = np.median(diff, axis=(0, 1)).round().astype(int)
        # Reject dissimilar scenes. A shift alone cannot prove an unwanted change.
        share = (np.max(np.abs(diff - delta), axis=2) <= 16).mean()
        if share >= .45 and (not peak or max(abs(delta)) > peak["max_shift"]):
            peak = dict(at_s=i / 4, delta_rgb=delta.tolist(), max_shift=int(max(abs(delta))),
                        area_percent=round(share * 100, 1))
    return peak


def receipt_info(path, *, check_hash=True):
    """A replaced clip must not silently inherit a different shot's timing or audio."""
    from . import run_media
    take = run_media.technical(path)
    if take is not None:
        return take if take.get("kind") == "video" else None
    try:
        side = path.with_suffix(".gen.json")
        if side.is_symlink() or not side.is_file() or side.stat().st_size > 1024 * 1024:
            return None
        meta = json.loads(side.read_text("utf-8"))
        if not isinstance(meta, dict) or meta.get("kind") != "video":
            return None
        if check_hash and meta.get("sha256") and assets.digest(path) != meta["sha256"]:
            return None
        return meta
    except (OSError, ValueError, RecursionError):
        return None


def shot_info(path, *, check_hash=True):
    meta = receipt_info(path, check_hash=check_hash)
    if meta and meta.get("model") in (h3.MODEL, "Эра · статичный фон"):
        return meta
    return None


def _alpha(bounds, width, height, blend):
    if (not isinstance(bounds, list) or len(bounds) != 4
            or not all(type(v) in (float, int) and 0 <= v <= 1 for v in bounds)):
        raise ValueError("motion_box — четыре координаты в долях ширины и высоты от 0 до 1")
    if type(blend) not in (float, int) or not 0 <= blend <= .15:
        raise ValueError("feather — мягкость границы от 0 до 0.15")
    x0, y0, x1, y1 = (round(v * n) for v, n in zip(bounds, [width, height] * 2))
    if min(x1 - x0, y1 - y0) < 8 or (x1 - x0) * (y1 - y0) > .95 * width * height:
        raise ValueError("Зона движения должна быть внутри кадра и оставлять неподвижную область")
    y, x = np.ogrid[:height, :width]
    distance = np.minimum(np.minimum(x - x0, x1 - 1 - x), np.minimum(y - y0, y1 - 1 - y))
    soft = min(blend * min(width, height), (x1 - x0) / 3, (y1 - y0) / 3)
    t = np.clip((distance + 1.) / max(soft, 1.), 0, 1)
    return Image.fromarray(np.rint(t * t * (3 - 2 * t) * 255).astype(np.uint8))


def _reference(ref, meta, size):
    """Use a verified original only. No path from a sidecar is opened."""
    from .studio.framing import framing

    dims = h3._dimensions(ref)
    key = next((k for k in meta.get("keyframes", []) if k.get("frame") == 0), {})
    if key.get("sha256") and h3._digest(ref) != key["sha256"]:
        raise ValueError("Исходное изображение отличается от первого кадра этого клипа")
    if not key and ref.name != meta.get("first_frame"):
        raise ValueError("Для старого клипа нужен файл исходного первого кадра")
    plan = framing(dims, *size, meta.get("fit", "cover"))
    with Image.open(ref) as im:
        image = ImageOps.exif_transpose(im).convert("RGB")
    if plan["fit"] == "contain":
        left, top, right, bottom = plan["padding"]
        padded = Image.new("RGB", size)
        padded.paste(image.resize((size[0] - left - right, size[1] - top - bottom),
                                  Image.Resampling.LANCZOS), (left, top))
        return padded
    return image.crop(plan["visible_box"]).resize(size, Image.Resampling.LANCZOS)


_RGB_GRID = np.stack(np.meshgrid(*([np.linspace(0, 255, 17)] * 3), indexing="ij"), -1)[..., ::-1]


def _balance(frame, static, original):
    """Soft colour match using only pixels outside the moving region."""
    pixels = np.asarray(frame.resize((112, 64), Image.Resampling.BOX))[static].astype(np.int16)
    shift = np.median(original - pixels, axis=0)
    if np.max(abs(shift)) < 2 or np.max(abs(shift)) > 55:
        return frame
    close = np.max(abs(original - pixels - shift), axis=1) <= 18
    if close.mean() < .4:
        return frame
    anchor = np.median(pixels[close], axis=0)
    # A per-channel curve would also tint unrelated colours that happen to have
    # the same green value. Limit correction to the measured colour neighbourhood.
    distance2 = np.square(_RGB_GRID - anchor).sum(axis=-1, keepdims=True)
    table = _RGB_GRID + np.exp(-distance2 / 44 ** 2) * shift
    return frame.filter(ImageFilter.Color3DLUT(17, (table.clip(0, 255) / 255).ravel().tolist()))


@contextmanager
def _pipe(args, **kwargs):
    with tempfile.TemporaryFile() as err:
        proc = subprocess.Popen([vm.FFMPEG, "-nostdin", "-v", "error", *args],
                                stderr=err, creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
                                **kwargs)
        try:
            yield proc
            if proc.stdin:
                proc.stdin.close()
            if proc.wait(timeout=45):
                err.seek(0)
                raise vm.VideoError(err.read(500).decode("utf-8", "replace"))
        finally:
            if proc.poll() is None:
                proc.kill()
                proc.wait(timeout=10)
            if proc.stdout:
                proc.stdout.close()
            if proc.stdin and not proc.stdin.closed:
                proc.stdin.close()


def lock_background(src, out, bounds, *, reference=None, feather=.032):
    """Keep real motion in the selected box. Save a new clip, copying AAC unchanged."""
    start = time.monotonic()
    src, out = Path(src), Path(out)
    meta = shot_info(src, check_hash=False)
    if not meta or meta.get("model") != h3.MODEL or src.suffix.lower() != ".mp4":
        raise ValueError("Нужен исходный MP4 H3 с сопроводительным файлом .gen.json")
    width, height, count = (meta.get(k) for k in ("width", "height", "frames"))
    if (not all(type(n) is int for n in (width, height, count))
            or not 32 <= min(width, height) <= max(width, height) <= 2048 or not 5 <= count <= 362):
        raise ValueError("Размеры или длительность клипа вне диапазона H3")
    runtime.checkpoint()
    digest = h3._digest(src)
    if meta.get("sha256") and digest != meta["sha256"]:
        raise ValueError("Клип изменился после генерации. Используй исходный вариант")
    audio = meta.get("audio") is True
    h3.verify(src, width, height, count, audio=audio)
    size = width, height
    mask = _alpha(bounds, width, height, feather)
    static = np.asarray(mask.resize((112, 64), Image.Resampling.BOX)) == 0
    base = _reference(Path(reference), meta, size) if reference else None
    info = out.with_suffix(".gen.json")
    if out.suffix.lower() != ".mp4" or out.exists() or info.exists():
        raise ValueError("Результату нужен новый путь MP4")
    out.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix="lock-", dir=out.parent) as folder:
        target = Path(folder) / "take.mp4"
        raw = ["-f", "rawvideo", "-pix_fmt", "rgb24"]
        decode = ["-noautorotate", "-i", str(src), "-map", "0:v:0", "-an", *raw, "-"]
        encode = [*raw, "-s", f"{width}x{height}", "-r", "24", "-i", "-",
                  "-i", str(src), "-map", "0:v:0", "-map", "1:a:0?", "-c:a", "copy",
                  "-c:v", "libx264", "-preset", "fast", "-crf", "15", "-pix_fmt", "yuv420p",
                  "-movflags", "+faststart", "-map_metadata", "-1", str(target)]
        with _pipe(decode, stdout=subprocess.PIPE) as dec, _pipe(encode, stdin=subprocess.PIPE) as enc:
            for i in range(count):
                runtime.checkpoint()
                frame = Image.frombytes("RGB", size, dec.stdout.read(width * height * 3))
                if i == 0:
                    base = base or frame
                    outside = np.asarray(base.resize((112, 64), Image.Resampling.BOX))[static]
                moving = _balance(frame, static, outside)
                enc.stdin.write(Image.composite(moving, base, mask).tobytes())
        h3.verify(target, width, height, count, audio=audio)
        runtime.checkpoint()
        from . import media_terms
        facts = dict(kind="video", model="Эра · статичный фон", source=src.name,
                     origins=media_terms.combine(["h3"], media_terms.markers(meta),
                         media_terms.read(reference, h3._digest(Path(reference))) if reference else []),
                     source_sha256=digest, sha256=h3._digest(target), motion_box=bounds,
                     feather=feather, reference=Path(reference).name if reference else None,
                     width=width, height=height, duration_s=round(count / 24, 3), frames=count,
                     fps=24, audio=audio, notice=meta.get("notice"), license=meta.get("license"),
                     seconds=round(time.monotonic() - start, 2))
        if out.exists() or info.exists():
            raise ValueError("Путь результата уже занят")
        target.rename(out)
        info.write_text(json.dumps(facts, ensure_ascii=False, indent=2), encoding="utf-8")
    return {**facts, "path": str(out)}
