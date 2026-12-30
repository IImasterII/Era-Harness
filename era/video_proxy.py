"""A small, seekable viewing copy. The full master always stays a separate file."""
from __future__ import annotations

import math
import os
from pathlib import Path
import tempfile

from . import runtime
from . import videomake as vm

MAX_SECONDS = 30 * 60
MAX_BYTES = 384 * 1024 * 1024


def make(src: Path, dst: Path) -> dict:
    """Accept a verified local video and an unused destination in a private folder."""
    src, dst = Path(src).absolute(), Path(dst).absolute()
    if src.suffix.lower() not in vm.VIDEO_EXT or dst.suffix.lower() != ".mp4" or dst.exists():
        raise vm.VideoError("Для копии нужен ролик и свободное имя MP4.")
    facts = vm.probe(src)
    w, h, seconds = facts["w"] * facts["sar"], facts["h"], facts["dur"]
    if not (0 < seconds <= MAX_SECONDS and 2 <= min(w, h) and max(w, h) <= 16384
            and math.isfinite(facts["fps"]) and 0 <= facts["fps"] <= 240):
        raise vm.VideoError("Для этого размера или длительности доступен оригинал.")
    scale = min(1., 960 / max(w, h), 540 / min(w, h))
    width, height = (max(2, 2 * round(value * scale / 2)) for value in (w, h))
    runtime.checkpoint()
    with tempfile.TemporaryDirectory(prefix="proxy-", dir=dst.parent) as temp:
        tmp = Path(temp) / "view.mp4"
        vm._ff([
            "-loglevel", "error", "-xerror", "-protocol_whitelist", "file",
            "-format_whitelist", "mov,mp4,m4a,3gp,3g2,mj2,matroska,webm,avi,mpegts",
            "-threads", "2", "-i", str(src), "-map", "0:v:0", "-map", "0:a:0?",
            "-map_metadata", "-1", "-map_chapters", "-1", "-sn", "-dn",
            "-vf", f"scale={width}:{height}:flags=lanczos,setsar=1",
            "-c:v", "libx264", "-threads", "3", "-filter_threads", "2",
            "-preset", "veryfast", "-pix_fmt", "yuv420p", "-g", "36", "-fpsmax", "30",
            "-crf", "23", "-maxrate", "1450k", "-bufsize", "2900k",
            "-c:a", "aac", "-ar", "48000", "-ac", "2", "-b:a", "112k", "-movflags", "+faststart",
            "-fs", str(MAX_BYTES), "-t", f"{seconds:.6f}", str(tmp)
        ], tmp.parent, timeout=min(900, max(45, seconds * 2)))
        runtime.checkpoint()
        out = vm.probe(tmp)
        if (out["w"] != width or out["h"] != height or out["audio"] != facts["audio"]
                or not abs(out["dur"] - seconds) <= .08 or not 0 < tmp.stat().st_size <= MAX_BYTES):
            raise vm.VideoError("В копии изменились время, звук или размер кадра.")
        # Windows rename fails on collision. POSIX rename would replace an existing file.
        if os.name == "nt":
            tmp.rename(dst)
        else:
            dst.hardlink_to(tmp)
            tmp.unlink()
        return out
