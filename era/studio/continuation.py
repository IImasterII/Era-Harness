"""Short motion context for H3. Only the selected overlap enters ComfyUI."""
from __future__ import annotations

import math
from pathlib import Path
import shutil

from era import runtime, videomake as vm
from . import assets, framing

LENGTHS = (5, 22, 39)
FPS = 24


def validate(clip, at, frames, audio, soundscape):
    if not clip:
        if clip is not None or at is not None or frames is not None or audio is not False:
            raise ValueError("Для параметров продолжения нужен continue_from.")
        return 0
    if not isinstance(clip, (Path, str)):
        raise ValueError("continue_from должен указывать на готовый видеоклип.")
    if at is not None and (type(at) not in (int, float) or not math.isfinite(at) or at <= 0):
        raise ValueError("Для continue_at задай секунду стыка внутри клипа.")
    if frames is None:
        frames = 22
    if type(frames) is not int or frames not in LENGTHS:
        raise ValueError("Выбери 5, 22 или 39 кадров для context_frames.")
    if type(audio) is not bool or (audio and not soundscape.strip()):
        raise ValueError("Для продолжения звука задай soundscape и context_audio=true.")
    return frames


def inspect(clip, at, frames, audio):
    path = Path(clip)
    if path.suffix.casefold() not in vm.VIDEO_EXT or not path.is_file():
        raise ValueError("Для продолжения нужен доступный видеоклип.")
    f = vm.probe(path)
    if not (f["fps"] > 0 and math.isfinite(f["dur"]) and f["dur"] > 0 and
            0 < f["w"] * f["h"] <= 48_000_000):
        raise ValueError("Нужен видеопоток с известной длительностью, частотой и геометрией до 48 Мп.")
    end = f["dur"] if at is None else at
    if end > f["dur"]+.0005 or end < frames/FPS-.0005:
        raise ValueError("До стыка не хватает кадров или continue_at выходит за конец видео.")
    if audio and not f["audio"]:
        raise ValueError("У выбранного клипа нет аудиодорожки для продолжения.")
    if not shutil.which("ffmpeg"):
        raise ValueError("Для продолжения видео нужен FFmpeg.")
    return f, min(end, f["dur"])


def plan(path, info, end, count, audio, total, width, height, fit):
    overlap = count / FPS
    return dict(name=path.name, sha256=assets.digest(path), frames=count, audio=audio,
                start_s=round(max(0.,end-overlap),6), cut_s=round(end,6),
                overlap_s=round(overlap,6), new_s=round((total-count)/FPS,6),
                take=[round(overlap,6),round(total/FPS,6)],
                **framing.framing((info["w"],info["h"]),width,height,fit))


def extract(path, meta, folder):
    """Materialize a bounded, normalized guide and verify its exact decoded length."""
    from . import h3
    runtime.checkpoint()
    guide = meta["continuation"]
    width = meta.get("sampling_width", meta["width"])
    height = meta.get("sampling_height", meta["height"])
    if assets.digest(path) != guide["sha256"]:
        raise ValueError("Исходник продолжения изменился.")
    video = [f"fps=fps={FPS}:start_time=0"]
    if guide["fit"] == "contain":
        x,y,r,b = guide["padding"]
        video.extend([f"scale={width-x-r}:{height-y-b}:flags=lanczos",
                      f"pad={width}:{height}:{x}:{y}:color=black"])
    elif guide["fit"] == "cover":
        # Account for rotation and non-square pixels before cropping in display coordinates.
        w, h = guide["source_size"]
        x,y,x2,y2 = guide["visible_box"]
        video.extend([f"scale={w}:{h}", f"crop={x2-x}:{y2-y}:{x}:{y}:exact=1",
                      f"scale={width}:{height}:flags=lanczos"])
    else:
        video.append(f"scale={width}:{height}:flags=lanczos")
    count = guide["frames"]
    # Up to one sampling interval at the clip edge. Never fill a missing passage with stills.
    video.extend(["setsar=1", f"tpad=stop_mode=clone:stop_duration={1/FPS:.6f}",
                  f"trim=end_frame={count}", "setpts=PTS-STARTPTS"])
    target = folder / "motion.mp4"
    args = ["-xerror", "-protocol_whitelist", "file", "-format_whitelist",
            "mov,mp4,m4a,3gp,3g2,mj2,matroska,webm,avi,mpegts", "-ss", str(guide["start_s"]),
            "-t", f"{count/FPS:.9f}", "-i", str(path.resolve()), "-map","0:v:0", "-map_metadata","-1",
            "-map_chapters","-1", "-vf", ",".join(video), "-c:v", "libx264", "-preset","veryfast",
            "-threads","4", "-crf","12", "-pix_fmt","yuv420p"]
    if guide["audio"]:
        args += ["-map","0:a:0", "-af","aresample=48000:first_pts=0", "-c:a","aac","-b:a","256k","-ac","2"]
    else:
        args += ["-an"]
    vm._ff([*args,target.name], folder, timeout=120)
    runtime.checkpoint()
    h3.verify(target, width, height, count, audio=guide["audio"])
    if assets.digest(path) != guide["sha256"]:
        raise ValueError("Исходник продолжения изменился при подготовке.")
    return target
