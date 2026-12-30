"""Сборка ролика по таймлайну: ffmpeg + титры ASS + озвучка Эры.

Модель не пишет команды ffmpeg — она описывает ролик простым таймлайном (сцены,
заголовок, подписи, озвучка, музыка), а движок делает работу: кадрирует
материалы под формат, добавляет медленный зум, склеивает переходами, рисует
титры в безопасной зоне площадки, озвучивает фразы, подмешивает музыку с
приглушением под голос и нормализует громкость.

Длительности модель считать не обязана: укажи общую длину — сцены разделят её
между собой, а под озвучку каждая получит столько, сколько нужно фразе.

Промежуточные файлы лежат в папке сборки, и ffmpeg запускается из неё с
простыми именами (s01.mp4, titles.ass): «C:» в пути ломает разбор фильтра.
"""
from __future__ import annotations

import json
import math
import os
import re
import subprocess
import time
from functools import lru_cache
from pathlib import Path

import numpy as np

from . import runtime

FFMPEG, FFPROBE = "ffmpeg", "ffprobe"
VIDEO_EXT = {".mp4", ".mov", ".mkv", ".webm", ".avi", ".m4v", ".ts"}
IMAGE_EXT = {".jpg", ".jpeg", ".png", ".webp", ".bmp"}
AUDIO_EXT = {".mp3", ".wav", ".m4a", ".flac", ".ogg", ".aac", ".opus", ".oga"}
MEDIA_EXT = VIDEO_EXT | IMAGE_EXT | AUDIO_EXT
MAX_SCENES, MIN_SCENE, MAX_SCENE, STEP = 96, 1.2, 12.0, 900.0
VOICE_DELAY, VOICE_PAD = 0.22, 0.45  # голос вступает чуть позже начала сцены
INTER = ["-c:v", "libx264", "-preset", "veryfast", "-crf", "14", "-pix_fmt", "yuv420p"]

# w, h, fps — формат; scene — секунды на сцену по умолчанию; scene_max — предел
# для сцены без речи; length — целевая
# длина; title/caption/sub — кегли в пикселях; safe — (слева, справа, сверху,
# снизу) зоны, которые площадка закрывает своим интерфейсом (по замерам
# Shorts/Reels/TikTok; общий бокс — пересечение всех трёх)
PRESETS = {
    "shorts": dict(scene_max=5.5, w=1080, h=1920, fps=30, scene=3.4, transition="fade", length=25,
                   title=112, caption=78, sub=68, safe=(48, 192, 288, 672), note="YouTube Shorts"),
    "reels": dict(scene_max=5.5, w=1080, h=1920, fps=30, scene=3.4, transition="fade", length=24,
                  title=112, caption=78, sub=68, safe=(65, 65, 269, 672), note="Instagram Reels"),
    "tiktok": dict(scene_max=5.0, w=1080, h=1920, fps=30, scene=3.2, transition="fade", length=22,
                   title=108, caption=76, sub=64, safe=(120, 300, 240, 660), note="TikTok"),
    "wide": dict(scene_max=7.0, w=1920, h=1080, fps=30, scene=3.6, transition="fade", length=30,
                 title=96, caption=66, sub=50, safe=(120, 120, 36, 60), note="YouTube, 16:9"),
    "square": dict(scene_max=5.5, w=1080, h=1080, fps=30, scene=3.2, transition="fade", length=25,
                   title=92, caption=68, sub=54, safe=(60, 60, 120, 220), note="пост в ленте, 1:1"),
    "draft": dict(scene_max=5.5, w=540, h=960, fps=30, scene=3.4, transition="fade", length=25, title=56,
                  caption=39, sub=30, safe=(24, 96, 144, 336), note="черновик Shorts: быстро, для правок"),
}

TRANSITIONS = {  # имя в таймлайне → (переход xfade, секунды)
    "fade": ("fade", 0.35), "smooth": ("smoothup", 0.5), "slide": ("slideleft", 0.45),
    "zoom": ("radial", 0.5), "circle": ("circlecrop", 0.55), "black": ("fadeblack", 0.6),
    "cut": ("cut", 0.0),
}
THEMES = {  # палитры титральных сцен (четыре цвета градиента: от тёмного к светлому)
    "night": ("0x0f2027", "0x203a43", "0x2c5364", "0x5ee7df"),
    "sunset": ("0x351b41", "0x932e5c", "0xe84545", "0xf8b195"),
    "forest": ("0x0f3d2e", "0x1e6f50", "0x52b788", "0xd8f3dc"),
    "ocean": ("0x003554", "0x006494", "0x00a6fb", "0xbde0fe"),
    "warm": ("0x3d2314", "0x8b4a2f", "0xe28413", "0xffe8a3"),
    "mono": ("0x0a0a0a", "0x2e2e2e", "0x555555", "0x8a8a8a"),
}
THEMES["auto"] = THEMES["night"]
MUSIC_KINDS = ("calm", "warm", "upbeat", "epic")


class VideoError(Exception):
    """Ошибка сборки — текст поймёт модель (что исправить в таймлайне)."""


# ---------- ffmpeg ----------

def _tail(stderr: str) -> str:
    lines = [ln for ln in (stderr or "").splitlines()
             if ln.strip() and not ln.startswith(("frame=", "size=", "  ", "Outof", "Last"))]
    return " | ".join(ln.strip()[:200] for ln in lines[-5:])[:900]


def _ff(args: list[str], cwd: Path, timeout: float = STEP) -> str:
    if not Path(cwd).is_dir():
        raise VideoError(f"папка сборки не создана: {cwd}")
    try:
        runtime.checkpoint()
        with subprocess.Popen([FFMPEG, "-hide_banner", "-nostdin", "-y", *args], cwd=cwd,
                              stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                              stderr=subprocess.PIPE, text=True, encoding="utf-8", errors="replace",
                              creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0)) as proc:
            _, stderr = runtime.communicate(proc, timeout)
    except subprocess.TimeoutExpired as e:
        raise VideoError(f"ffmpeg не успел за {int(timeout)} с") from e
    if proc.returncode != 0:
        raise VideoError(_tail(stderr))
    return stderr


def _fps(rate) -> float:
    parts = str(rate or "0/1").split("/")
    try:
        return float(parts[0]) / float(parts[1] or 1)
    except (ValueError, ZeroDivisionError, IndexError):
        return 0.0


def _probe_json(path: Path) -> dict:
    try:
        proc = subprocess.run(
            [FFPROBE, "-v", "error", "-protocol_whitelist", "file",
             "-format_whitelist", "mov,mp4,m4a,3gp,3g2,mj2,matroska,webm,avi,mpegts,mp3,wav,flac,ogg,aac",
             "-show_entries",
             "format=duration,size:format_tags=comment:stream=codec_type,codec_name,width,height,r_frame_rate,"
             "avg_frame_rate,sample_rate,channels,duration,nb_frames,sample_aspect_ratio,pix_fmt,start_time:"
             "stream_tags=rotate:stream_side_data=rotation", "-of", "json", str(path)],
            capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=60)
        return json.loads(proc.stdout or "{}")
    except (OSError, subprocess.SubprocessError, ValueError) as e:
        raise VideoError(f"не удалось прочитать {path.name}: {e}") from e


_ENCODER = {"at": 0.0, "video": None}


def _video_encoder() -> list[str]:
    """H.264: кодировщик видеокарты, если он сейчас работает (видеопамять бывает
    занята), иначе процессорный."""
    if time.monotonic() - _ENCODER["at"] < 600 and _ENCODER["video"]:
        return list(_ENCODER["video"])
    args = ["-c:v", "libx264", "-preset", "medium", "-crf", "20"]
    try:
        probe = subprocess.run([FFMPEG, "-hide_banner", "-nostdin", "-f", "lavfi", "-i",
                                "color=black:s=256x256:d=0.2:r=30", "-c:v", "h264_nvenc",
                                "-f", "null", "-"], capture_output=True, text=True, timeout=60)
        if probe.returncode == 0:
            args = ["-c:v", "h264_nvenc", "-preset", "p5", "-tune", "hq", "-rc", "vbr",
                    "-cq", "21", "-b:v", "0"]
    except (OSError, subprocess.TimeoutExpired):
        pass
    _ENCODER.update(at=time.monotonic(), video=args)
    return list(args)


def probe(path: str | Path) -> dict:
    """Что за файл: тип, длительность, размер кадра, частота, есть ли звук."""
    path = Path(path)
    suffix = path.suffix.lower()
    if suffix in IMAGE_EXT:
        from PIL import Image

        try:
            with Image.open(path) as im:
                w, h = im.size
                if im.getexif().get(274) in (5, 6, 7, 8):
                    w, h = h, w
        except OSError as e:
            raise VideoError(f"не читается изображение {path.name}: {e}") from e
        return {"kind": "photo", "w": w, "h": h, "dur": 0.0, "fps": 0.0, "audio": False}
    if suffix in AUDIO_EXT:
        data = _probe_json(path)
        return {"kind": "music", "w": 0, "h": 0, "fps": 0.0,
                "audio": any(s.get("codec_type")=="audio" for s in data.get("streams", [])),
                "dur": float(data.get("format", {}).get("duration") or 0)}
    if suffix not in VIDEO_EXT:
        raise VideoError(f"{path.name}: неподдерживаемый тип файла")
    data = _probe_json(path)
    streams = data.get("streams", [])
    video = next((s for s in streams if s.get("codec_type") == "video"), {})
    from .video_framing import display
    w, h, sar = display(video)
    return {"kind": "video", "w": w, "h": h, "sar": sar,
            "fps": _fps(video.get("avg_frame_rate") or video.get("r_frame_rate")),
            "dur": _num(video.get("duration"), _num(data.get("format", {}).get("duration"))),
            "audio": any(s.get("codec_type") == "audio" for s in streams)}


def scan(folder: str | Path, limit: int = 60) -> list[dict]:
    """Материалы в папке — по алфавиту, с фактами о каждом."""
    folder = Path(folder)
    found = []
    if not folder.is_dir():
        return []
    for path in sorted(folder.iterdir()):
        if not path.is_file() or path.name.startswith("."):
            continue
        if path.suffix.lower() not in MEDIA_EXT:
            continue
        try:
            found.append({"path": path, "name": path.name, **probe(path)})
        except VideoError:
            continue
        if len(found) >= limit:
            break
    return found


# ---------- материалы и разметка таймлайна ----------

def _inside(path: Path, roots: list[Path]) -> bool:
    try:
        real = os.path.normcase(os.path.realpath(path))
        for root in roots:
            base = os.path.normcase(os.path.realpath(root))
            if os.path.commonpath([base, real]) == base:
                return True
    except ValueError:
        return False
    return False


def resolve(src: str, roots: list[Path]) -> Path:
    """Найти материал — только внутри рабочей папки и ресурсов режима (те же
    границы, что у файловых инструментов Эры)."""
    text = str(src or "").strip().strip('"')
    if not text:
        raise VideoError("у сцены нет src (файл материала) и нет text (титр)")
    from . import run_media
    if shared := run_media.source(text):
        return shared
    roots = [Path(r) for r in roots if r]
    wanted = Path(text)
    # Never resolve a missing explicit path as a same-named file in another folder.
    options = [wanted] if wanted.is_absolute() else [root / wanted for root in roots]
    if not wanted.is_absolute() and wanted.parts and wanted.parts[0].casefold() == "sources":
        options[:0] = [root.joinpath(*wanted.parts[1:]) for root in roots
                       if root.name.casefold() == "sources"]
    for option in options:
        if option.is_file() and _inside(option, roots):
            return option.resolve()
    listing = [p.name for root in roots if root.is_dir() for p in sorted(root.iterdir())[:12]
               if p.is_file() and p.suffix.lower() in MEDIA_EXT][:12]
    known = " или ".join(str(root) for root in roots)
    raise VideoError(f"материал не найден или лежит вне рабочей папки: {text}. Ищи в: {known}"
                     + (f". Там есть: {', '.join(listing)}" if listing else ""))


def _num(value, default: float = 0.0) -> float:
    try:
        return float(value)
    except (TypeError, ValueError):
        return default


def _range(value) -> float:
    """«20–25» → 22.5; число — как есть; мусор → 0."""
    if isinstance(value, (int, float)):
        return float(value)
    nums = [float(x) for x in re.findall(r"\d+(?:\.\d+)?", str(value or ""))]
    return (nums[0] + nums[1]) / 2 if len(nums) > 1 else (nums[0] if nums else 0.0)


def _clamp(seconds: float) -> float:
    return max(MIN_SCENE, min(MAX_SCENE, seconds))


def _take(scene: dict, *, exact=False) -> tuple[float, float | None]:
    take = scene.get("take")
    if exact and take is not None:
        if (not isinstance(take, (list, tuple)) or len(take) not in (1, 2)
                or any(type(v) not in (int, float) or not math.isfinite(v) or v < 0 for v in take)
                or (len(take) == 2 and take[1] <= take[0])):
            raise VideoError("В take укажи начало и более поздний конец в секундах внутри исходника.")
        return take[0], take[1] if len(take) == 2 else None
    if isinstance(take, (list, tuple)) and take:
        start = max(0.0, _num(take[0]))
        end = max(start + 0.2, _num(take[1])) if len(take) > 1 and take[1] is not None else None
        return start, end
    return 0.0, None


def _pick(scene: dict, key: str, allowed: set[str], default: str) -> str:
    value = str(scene.get(key) or "").strip().lower()
    return value if value in allowed else default


def _focus(scene: dict) -> tuple[float, float]:
    raw = scene.get("focus")
    if isinstance(raw, (list, tuple)) and len(raw) >= 2:
        return (min(1.0, max(0.0, _num(raw[0], 0.5))), min(1.0, max(0.0, _num(raw[1], 0.5))))
    return 0.5, 0.5


def prepare(tl: dict, spec: dict, roots: list[Path], voice, build: Path, on_stage=print) -> dict:
    """План ролика: найти материалы, озвучить фразы, раздать сценам
    длительности. `voice(текст, путь) -> секунды` синтезирует фразу."""
    if not isinstance(tl, dict):
        raise VideoError("timeline должен быть объектом JSON")
    from . import video_score, video_motion
    master, cues = None, []
    if tl.get("narration"):
        tl, master, cues = video_score.speech_plan(tl, roots, spec)
    elif tl.get("cues"):
        cues = video_score.read_cues(tl["cues"], roots)
    raw = tl.get("scenes")
    if not isinstance(raw, list) or not raw:
        raise VideoError("в timeline нужен непустой список scenes")
    if len(raw) + bool(tl.get("end_title")) > MAX_SCENES:
        raise VideoError(f"слишком много сцен ({len(raw)}), максимум {MAX_SCENES}")
    items = []
    for index, item in enumerate(raw, 1):
        if not isinstance(item, dict):
            raise VideoError(f"сцена {index}: ожидался объект с src или text")
        items.append(dict(item))
    warnings: list[str] = []
    end_title = str(tl.get("end_title") or "").strip()
    if end_title:
        items.append({"text": end_title[:160], "duration": 2.6, "_end": True})
    said = tl.get("voice")
    if isinstance(said, str):
        said = [said]
    said = [str(s).strip() for s in (said if isinstance(said, list) else []) if str(s).strip()]
    name = str(tl.get("transition") or "").strip().lower()
    if not name and any(item.get("graphic") for item in items):
        name = "cut"
    if name not in TRANSITIONS:
        if name:
            warnings.append(f"переход «{name}» неизвестен — взят {spec['transition']}")
        name = spec["transition"]
    transition, overlap = TRANSITIONS[name]
    exact = bool(tl.get("_frame_exact") and not master)
    if exact:
        overlap = round(overlap * spec["fps"]) / spec["fps"]

    if overlap and len(items) > 16:
        warnings.append("Для длинной последовательности используется прямая склейка")
        transition, overlap = "cut", 0.
    scenes = []
    for index, item in enumerate(items, 1):
        text = str(item.get("text") or "").strip()
        if exact and "duration" in item and (type(item["duration"]) not in (int, float)
                or not 0 < item["duration"] <= 3600):
            raise VideoError(f"Сцена {index} — duration указывается в секундах, больше нуля и до часа.")
        scene = {
            "index": index, "caption": str(item.get("caption") or "").strip()[:200],
            "motion": _pick(item, "motion", {"in", "out", "pan", "none"}, "none" if exact else "in"),
            "fit": _pick(item, "fit", {"crop", "blur"}, "crop"),
            "focus": _focus(item), "take": _take(item, exact=exact), "want": _num(item.get("duration")),
            "voice_text": str(item.get("voice") or "").strip()[:300],
            "voice_wav": None, "voice_dur": 0.0, "end": bool(item.get("_end")),
        }
        g = item.get("graphic")
        if "layers" in item:
            if g:
                raise VideoError(f"Сцена {index}: укажи layers или graphic")
            scene.update(layers=item["layers"], background=item.get("background"))
        if item.get("audio") and master:
            raise VideoError(f"Сцена {index}: укажи audio или общую narration")
        if isinstance(g, str):
            g = {"kind": g}
        if g:
            if not isinstance(g, dict) or g.get("kind") not in video_motion.KINDS:
                raise VideoError("graphic.kind: " + ", ".join(video_motion.KINDS))
            if g["kind"] in video_motion.OVERLAYS and not item.get("src"):
                raise VideoError(f"Сцена {index}: для выноски добавь src или host")
            scene["graphic"] = dict(g, title=g.get("title") or text or scene["caption"])
            scene["caption"] = ""
            if g["kind"] in ("pointer", "focus") and "motion" not in item:
                scene["motion"] = "none"
        from .video_inset import resolve_inset
        scene["inset"] = resolve_inset(item,tl.get("pip"),master,roots)
        scene["chapter"] = str(item.get("chapter") or "")
        scene["sfx"] = item.get("sfx")
        scene["camera"] = item.get("camera")
        if "layers" in item and not item.get("src"):
            scene.update(type="layers", text="", src=None, dur=0., fps=0., audio=False)
        elif g and not item.get("src"):
            scene.update(type="graphic", text="", src=None, dur=0., fps=0., audio=False)
        elif text and not item.get("src"):
            scene.update(type="text", text=text[:160], src=None, dur=0.0, fps=0.0, audio=False)
        else:
            src = resolve(str(item.get("src") or ""), roots)
            info = probe(src)
            if info["kind"] == "music":
                raise VideoError(f"сцена {index}: {src.name} — звук без картинки: он годится "
                                 "в music, но не в сцену")
            scene.update(type=info["kind"], src=src, text="", **info)
            if "protect" in item:
                from .video_framing import window
                if scene.get("camera") or item.get("motion") not in (None, "none"):
                    raise VideoError(f"Сцена {index} — фиксированное окно protect несовместимо с движением камеры")
                scene["motion"] = "none"
                scene["window"] = window(info, spec, item["protect"],
                                         scene["focus"] if "focus" in item else None)
            if info["kind"] == "video":
                from .video_still import shot_info
                anchor = shot_info(src)
                if anchor:
                    scene["generated"] = True
                    if "motion" not in item:
                        scene["motion"] = "none"
                    scene["sync_audio"] = bool(info["audio"] and anchor.get("audio") is True)
                    if "fit" not in item and "protect" not in item and info["w"] and info["h"]:
                        ratio = info["w"] * spec["h"] / (info["h"] * spec["w"])
                        if min(ratio, 1 / ratio) < .98:
                            scene["fit"] = "blur"
                start_at, end_at = scene["take"]
                if exact and (start_at >= info["dur"] or (end_at is not None and
                        end_at > info["dur"] + .5 / spec["fps"])):
                    raise VideoError(f"Сцена {index} — take выходит за пределы клипа {info['dur']:.3f} с.")
                if start_at >= info["dur"] - (0 if master or exact else 0.05):
                    raise VideoError(
                        f"сцена {index}: отрезок клипа начинается за его концом ({start_at:.1f} с "
                        f"из {info['dur']:.1f} с) — возьми отрезок внутри клипа, например [0, "
                        f"{min(3.0, info['dur']):.1f}]")
                if end_at is not None and end_at > info["dur"]:
                    scene["take"] = (start_at, info["dur"])
                    warnings.append(f"сцена {index}: конец отрезка за концом клипа — обрезан "
                                    f"до {info['dur']:.1f} с")
        if not scene["voice_text"] and said and not scene["end"]:
            scene["voice_text"] = said.pop(0)
        scenes.append(scene)

    layered = any("layers" in s for s in scenes)
    speak = voice if callable(voice) else None
    if layered and tl.get("silent"):
        for scene in scenes:
            scene["voice_text"] = ""
    if any(item.get("audio") for item in items) or (speak and any(s["voice_text"] for s in scenes)):
        on_stage("озвучка фраз")
        (build / "voice").mkdir(parents=True, exist_ok=True)
        for item, scene in zip(items, scenes):
            wav = build / "voice" / f"v{scene['index']:02d}.wav"
            if item.get("audio") and not tl.get("silent"):
                from .video_layers import import_voice
                scene.update(voice_wav=wav, voice_dur=import_voice(item["audio"], roots, wav))
                continue
            if not scene["voice_text"] or not speak:
                continue
            try:
                seconds = speak(scene["voice_text"], wav)
            except Exception as e:  # noqa: BLE001 — без озвучки ролик всё равно соберётся
                print(f"[video] озвучка не удалась: {e}", flush=True)
                seconds = None
            if seconds and wav.is_file():
                scene.update(voice_wav=wav, voice_dur=float(seconds))
    if any(s["voice_text"] and not s["voice_wav"] for s in scenes):
        if layered and not master:
            raise VideoError("Не удалось озвучить сцену. Проверь синтез речи или передай файл в audio.")
        warnings.append("озвучки нет (синтез речи недоступен) — субтитры показаны по тексту")

    fixed: dict[int, float] = {}
    for i, scene in enumerate(scenes):
        if exact and (scene["type"] == "video" or scene["want"]):
            start_at, end_at = scene["take"]
            fixed[i] = scene["want"] or (end_at or scene["dur"]) - start_at
            if not 0 < fixed[i] <= 3600:
                raise VideoError(f"Сцена {i + 1} — укажи непустой отрывок длительностью до часа.")
        elif scene.get("generated") and not master and (scene["want"] or not tl.get("length")):
            start_at, end_at = scene["take"]
            actual = (end_at or scene["dur"]) - start_at
            fixed[i] = max(1 / spec["fps"], min(15.09, scene["want"] or actual))
        elif scene["want"]:
            fixed[i] = _clamp(scene["want"])
        elif scene["type"] == "video" and scene["take"][1] is not None:
            fixed[i] = _clamp(scene["take"][1] - scene["take"][0])
    free = [i for i in range(len(scenes)) if i not in fixed]
    # Если длительность задана для каждого фрагмента, у пресета остаётся только формат.
    target = _range(tl.get("length")) or (_num(spec.get("length")) if free else 0.)
    need = [scene["voice_dur"] + VOICE_PAD for scene in scenes]
    if free:  # свободные сцены делят то, что осталось от цели после фиксированных
        share = ((target - sum(fixed.values()) + overlap * (len(scenes) - 1)) / len(free)
                 if target > 0 else _num(spec["scene"]))  # переходы съедают длину
        for i in free:  # сцена без речи не растягивается дальше предела пресета
            fixed[i] = min(max(MIN_SCENE, share, need[i]),
                          max(need[i], _num(spec.get("scene_max"), 5.5)))
    for i, scene in enumerate(scenes):
        if tl.get("pace")=="speech" and scene["voice_wav"] and not scene["want"]:
            rest = .23 if scene["voice_text"].rstrip().endswith(("?","!")) else .08
            if scene is scenes[-1]:
                rest = .42
            fixed[i]=max(MIN_SCENE,need[i]+overlap+rest)
        if scene["voice_wav"] and need[i] > fixed[i]:
            fixed[i] = need[i]
        if need[i] > MAX_SCENE and not (tl.get("film") or layered or items[i].get("audio")):
            warnings.append(f"сцена {i + 1}: фраза длиннее {MAX_SCENE:.0f} с — сократи текст")
        if not exact:
            fixed[i] = scene["want"] if master else min(fixed[i], 15.09 if scene.get("generated") else MAX_SCENE)
        if scene["voice_wav"] and (tl.get("direction")=="story" or layered or items[i].get("audio")):
            fixed[i] = max(fixed[i],need[i]+overlap)
        if exact:
            fixed[i] = max(1, round(fixed[i] * spec["fps"])) / spec["fps"]
            if len(scenes) > 1 and fixed[i] <= overlap:
                raise VideoError(f"Сцена {i+1} слишком коротка для перехода. Измени длительность или выбери cut.")
        if scene["type"] == "video":
            avail = max(0.0, scene["dur"] - scene["take"][0])
            if scene["take"][1] is not None:
                avail = min(avail, scene["take"][1] - scene["take"][0])
            scene["pad"] = max(0.0, fixed[i] - avail)
            if scene["pad"] > 0.05:
                warnings.append(f"сцена {i + 1}: клип короче ({avail:.1f} с) — последний кадр "
                                f"застыл на {scene['pad']:.1f} с")
        else:
            scene["pad"] = 0.0
    start = 0.0
    for i, scene in enumerate(scenes):
        scene["duration"] = fixed[i] if master else round(fixed[i], 2)
        if exact or (not master and not overlap and (layered or scene.get("generated") or any(s.get("graphic") for s in scenes))):
            scene["duration"] = round(fixed[i]*spec["fps"])/spec["fps"]
        scene["start"] = round(start, 3)
        start += scene["duration"] - overlap
    total = round(start + overlap, 3)
    if exact and total > 3600:
        raise VideoError("Общая длительность больше часа. Раздели материал на части.")
    if master and tl.get("subtitles") and not cues:
        warnings.append("Нет меток речи cues — субтитры к записи не созданы")
    if target and total < target - 1.0 and tl.get("pace")!="speech":
        warnings.append(f"ролик вышел {total:.1f} с вместо {target:.0f} с: добавь 1–2 сцены "
                        "(материалы или титры text) — сцены без речи длиннее предела не тянутся")
    subtitles = False if master and not cues else tl.get("subtitles")
    return {"scenes": scenes, "transition": transition, "overlap": overlap,
            "master": master, "cues": cues, "style": tl.get("style") or "quasar",
            "accent": tl.get("accent"), "subtitle_style": tl.get("subtitle_style", "plain"),
            "sound_design": tl.get("sound_design", False),
            "total": total, "title": str(tl.get("title") or "").strip()[:160],
            # субтитры — по тексту фраз: без синтеза речи они всё равно показываются
            "subtitles": bool(subtitles) if subtitles is not None else bool(cues) or any(s["voice_text"] for s in scenes),
            "theme": str(tl.get("theme") or "auto").strip().lower(), "target": target,
            "warnings": warnings}


# ---------- сцены ----------

def _cover(w: int, h: int, factor: float = 1.0) -> str:
    """Масштаб «закрыть кадр»: широкое — по высоте, узкое — по ширине."""
    ratio, cw, ch = w / h, math.ceil(w * factor / 2) * 2, math.ceil(h * factor / 2) * 2
    return f"scale=w='if(gt(a,{ratio:.5f}),-2,{cw})':h='if(gt(a,{ratio:.5f}),{ch},-2)'"


def _ken_burns(w: int, h: int, fps: int, frames: int, zoom: float, motion: str,
               focus: tuple[float, float]) -> str:
    fx, fy = focus
    steps = max(int(frames), 1)
    if motion == "none":
        return f"scale={w}:{h},fps={fps}"
    if motion == "pan":
        z, x, y = f"{zoom:.4f}", f"(iw-iw/zoom)*on/{steps}", "(ih-ih/zoom)/2"
    else:
        lo, hi = (zoom, 1.0) if motion == "out" else (1.0, zoom)
        z = f"{lo:.4f}+{hi - lo:.4f}*on/{steps}"
        x = f"min(max({fx:.3f}*iw-iw/zoom/2,0),iw-iw/zoom)"
        y = f"min(max({fy:.3f}*ih-ih/zoom/2,0),ih-ih/zoom)"
    return f"zoompan=z='{z}':x='{x}':y='{y}':d=1:s={w}x{h}:fps={fps}"


def _frame_crop(w: int, h: int, frames: int, motion: str, focus: tuple[float, float]) -> str:
    """Вырезать из материала окно пропорции кадра. Без этого окно медленного
    зума втискивает весь материал в кадр целиком и сплющивает его: круглое
    солнце на горизонтальном фото в вертикальном ролике вытягивалось в овал,
    на реальных съёмках так же сжимались бы люди. Окно встаёт на точку фокуса,
    а для панорамы едет вдоль длинной стороны исходника."""
    wide, steps = f"gt(a,{w / h:.5f})", max(int(frames), 1)
    fx, fy = focus
    centre_x = f"min(max({fx:.3f}*iw-ow/2,0),iw-ow)"
    centre_y = f"min(max({fy:.3f}*ih-oh/2,0),ih-oh)"
    if motion == "pan":
        x = f"if({wide},(iw-ow)*n/{steps},{centre_x})"
        y = f"if({wide},{centre_y},(ih-oh)*n/{steps})"
    else:
        x, y = centre_x, centre_y
    return (f"crop='2*trunc(min(iw,ih*{w / h:.5f})/2)':'2*trunc(min(ih,iw*{h / w:.5f})/2)':"
            f"'{x}':'{y}'")


def _scene(scene: dict, spec: dict, colors: tuple[str, ...], target: Path) -> None:
    w, h, fps = spec["w"], spec["h"], spec["fps"]
    duration = scene["duration"]
    frames = max(1, round(duration * fps))
    # финал цепочки — один для всех сцен: после зума «уплывает» соотношение
    # пикселя, а склейка и переходы требуют одинаковых параметров у входов.
    # Диапазон цвета тоже выравнивается здесь: фото несут полный (чёрный — 0),
    # клипы — телевизионный (чёрный — 16); без выравнивания склейка уходила с
    # полным диапазоном, который игроки соцсетей часто читают как телевизионный —
    # и тогда чёрное и белое в клипах растягиваются
    tail = "scale=in_range=auto:out_range=tv,format=yuv420p,setsar=1"
    if scene["type"] == "text":
        source = (f"gradients=s={w}x{h}:c0={colors[0]}:c1={colors[1]}:c2={colors[2]}:c3={colors[3]}:n=4:"
                  f"speed=0.03:duration={duration:.3f}:rate={fps},gblur=sigma={max(12, w // 48)},"
                  f"vignette=PI/4.2,{tail}")
        args = ["-f", "lavfi", "-i", source, "-t", f"{duration:.3f}", *INTER, target.name]
    else:
        # окно зума всегда в пропорции кадра (кроп перед zoompan), поэтому
        # зум = 1 — просто весь кадр; панорама едет самим кропом
        zoom = {"video": {"in": 1.08, "out": 1.08, "pan": 1.0, "none": 1.03},
                "photo": {"in": 1.16, "out": 1.16, "pan": 1.0, "none": 1.05}}[scene["type"]]
        move = _ken_burns(w, h, fps, frames, zoom[scene["motion"]], scene["motion"], scene["focus"])
        if scene.get("window"):
            from .video_framing import filters
            chain = filters(scene["window"])
        elif scene["fit"] == "blur":
            chain = (f"split=2[bg][fg];[bg]{_cover(w, h)},crop={w}:{h},gblur=sigma={max(20, w // 28)},"
                     f"eq=brightness=-0.12:saturation=1.15[b];[fg]scale={w}:{h}:"
                     f"force_original_aspect_ratio=decrease:force_divisible_by=2[f];"
                     f"[b][f]overlay=({w}-w)/2:({h}-h)/2,"
                     f"{_ken_burns(w, h, fps, frames, 1.04, scene['motion'], (0.5, 0.5))}")
        else:
            cover = _cover(w, h, 1.6) if scene["type"] == "photo" else _cover(w, h)
            chain = (f"{cover},{_frame_crop(w, h, frames, scene['motion'], scene['focus'])},{move}")
        if scene.get("camera"):
            # A normalized camera path over the already aspect-correct frame.
            from .video_motion import camera
            chain = (f"{_cover(w,h,1.5)},crop={w*3//2}:{h*3//2},"
                     + camera(scene["camera"],w,h,fps,frames))
        if scene["type"] == "video":
            # A seek between source frames can leave a positive timestamp on the first
            # decoded frame. Start each cut on frame zero before padding its tail.
            chain = f"fps=fps={fps}:start_time=0,tpad=stop_mode=clone:stop_duration={duration:.3f},{chain}"
            begin, end = scene["take"]
            read = min(duration+.25, end-begin) if end is not None else duration+.25
            args = ["-ss", f"{begin:.6f}", "-t", f"{read:.6f}", "-i", str(scene["src"]),
                    "-an", "-vf", f"{chain},{tail}", "-t", f"{duration:.3f}", *INTER, target.name]
        else:
            args = ["-loop", "1", "-framerate", str(fps), "-t", f"{duration:.3f}", "-i", str(scene["src"]),
                    "-vf", f"{chain},{tail}", "-t", f"{duration:.3f}", *INTER, target.name]
    _ff(args, target.parent)


# ---------- титры (ASS) ----------

_FONT_DIR = Path(os.environ.get("WINDIR", r"C:\Windows")) / "Fonts"
FONT_NAMES = {"title": "Segoe UI Black", "caption": "Segoe UI", "sub": "Segoe UI Semibold"}
FONT_FILES = {"title": "seguibl.ttf", "caption": "segoeuib.ttf", "sub": "seguisb.ttf"}


@lru_cache(maxsize=96)
def _font(role: str, px: int):
    from PIL import ImageFont

    for name in (FONT_FILES[role], "segoeuib.ttf", "arialbd.ttf"):
        if (_FONT_DIR / name).is_file():
            try:
                return ImageFont.truetype(str(_FONT_DIR / name), px)
            except OSError:
                continue
    return None


def _text_width(text: str, role: str, px: int) -> float:
    font = _font(role, px)
    return float(font.getlength(text)) if font else len(text) * px * 0.56


def _wrap(text: str, role: str, px: int, max_width: float) -> list[str]:
    lines, line = [], ""
    for word in text.split():
        trial = f"{line} {word}".strip()
        if line and _text_width(trial, role, px) > max_width:
            lines.append(line)
            line = word
        else:
            line = trial
    return lines + [line] if line else lines


def _fit_lines(text: str, role: str, start_px: float, min_px: float, max_width: float,
               max_lines: int) -> tuple[list[str], int]:
    """Перенос слов и кегль, при котором текст укладывается в max_lines строк."""
    px = int(start_px)
    while True:
        lines = _wrap(text, role, px, max_width)
        if len(lines) <= max_lines or px <= int(min_px):
            break
        px -= max(2, px // 14)
    if len(lines) > max_lines:
        lines = lines[:max_lines]
        lines[-1] = lines[-1].rstrip(".,;:!?") + "…"
    elif role == "sub" and len(lines) == 2:
        words = text.split()
        def score(pair):
            a,b = pair
            return abs(len(a)-len(b)) + (10 if len(a.split()[-1]) <= 2 else 0)
        # Balance two-line subtitles, leaving short prepositions with their nouns.
        options = [(" ".join(words[:i]), " ".join(words[i:])) for i in range(1,len(words))]
        for pair in sorted(options,key=score):
            if all(_text_width(row,role,px) <= max_width for row in pair):
                lines = list(pair)
                break
    return lines, px


def _chunks(text: str, px: int, max_width: float, max_lines: int = 2) -> list[str]:
    """Фразу — на части, каждая укладывается в max_lines строк; разрез
    предпочитает конец предложения."""
    def fits(part: str) -> bool:
        return len(_wrap(part, "sub", px, max_width)) <= max_lines

    chunks, current = [], ""
    for word in text.split():
        trial = f"{current} {word}".strip()
        if not current or fits(trial):
            current = trial
            continue
        cut = max(current.rfind(mark) for mark in (". ", "! ", "? ", "… "))
        if cut > 0 and fits(current[:cut + 1]) and fits(f"{current[cut + 2:]} {word}"):
            chunks.append(current[:cut + 1])
            current = f"{current[cut + 2:]} {word}"
        else:
            chunks.append(current)
            current = word
    return chunks + [current] if current else chunks


def _t(seconds: float) -> str:
    minutes, cs = divmod(max(0, round(seconds*100)), 6000)
    return f"{minutes//60}:{minutes%60:02d}:{cs//100:02d}.{cs%100:02d}"


def _ass(text: str) -> str:
    return str(text).replace("\\", "/").replace("{", "(").replace("}", ")").replace("\n", " ")


def _starts_at(scene: dict, overlap: float) -> float:
    """Момент, когда сцена видна целиком (переход в неё закончен)."""
    return scene["start"] + (overlap if scene["index"] > 1 else 0.0)


def build_ass(plan: dict, spec: dict) -> str:
    """Титры ролика: заголовок в начале, подписи сцен, финальный титр,
    субтитры по фразам озвучки — всё внутри безопасной зоны площадки."""
    w, h = spec["w"], spec["h"]
    left, right, top, bottom = spec["safe"]
    x0, x1, y0, y1 = left, w - right, top, h - bottom
    box_w, ccx, ccy = x1 - x0, (x0 + x1) // 2, (y0 + y1) // 2
    t_px, c_px, s_px = spec["title"], spec["caption"], spec["sub"]
    styles = [
        f"Style: Title,{FONT_NAMES['title']},{t_px},&H00FFFFFF,&H00FFFFFF,&H00141414,&HA0000000,-1,0,0,0,100,100,0,0,1,{t_px * 0.062:.1f},0,5,0,0,0,1",
        f"Style: Caption,{FONT_NAMES['caption']},{c_px},&H00FFFFFF,&H00FFFFFF,&H00141414,&HA0000000,-1,0,0,0,100,100,0,0,1,{c_px * 0.062:.1f},0,8,0,0,0,1",
        f"Style: Sub,{FONT_NAMES['sub']},{s_px},&H00FFFFFF,&H00FFFFFF,&H00141414,&HA0000000,-1,0,0,0,100,100,0,0,1,{s_px * 0.07:.1f},0,2,0,0,0,1",
    ]
    events: list[str] = []

    def add(layer: int, start: float, end: float, style: str, effect: str, text: str) -> None:
        events.append(f"Dialogue: {layer},{_t(start)},{_t(end)},{style},,0,0,0,,{{{effect}}}{text}")

    scenes, overlap = plan["scenes"], plan["overlap"]
    title = "" if plan.get("authored") else plan["title"]
    if title and scenes[0]["type"] != "text" and not scenes[0].get("graphic"):
        first = scenes[0]
        shown = min(3.0, first["duration"] + (scenes[1]["duration"] if len(scenes) > 1 else 0) - 0.35)
        lines, px = _fit_lines(title, "title", t_px, t_px * 0.58, box_w - 0.04 * w, 3)
        effect = (f"\\an5\\pos({w // 2},{ccy})\\fs{px}\\blur{px * 0.045:.1f}\\fad(280,350)\\fscx72\\fscy72"
                  f"\\t(0,320,\\fscx100\\fscy100)\\t(320,{int(shown * 1000) - 350},\\fscx104\\fscy104)")
        add(2, 0.25, 0.25 + shown, "Title", effect, "\\N".join(_ass(line) for line in lines))
    for i, scene in enumerate(scenes):
        if plan.get("authored"):
            break
        start = _starts_at(scene, overlap)
        if scene["type"] == "text":
            end = start + scene["duration"] - 0.05
            lines, px = _fit_lines(scene["text"], "title", t_px * (0.8 if scene["end"] else 0.9),
                                   t_px * 0.5, box_w - 0.08 * w, 3)
            effect = (f"\\an5\\pos({ccx},{ccy})\\fs{px}\\blur{px * 0.045:.1f}\\fad(350,400)"
                      f"\\fscx94\\fscy94\\t(0,400,\\fscx100\\fscy100)")
            add(1, start + 0.1, end, "Title", effect, "\\N".join(_ass(line) for line in lines))
            continue
        text = scene["caption"]
        if not text or (i == 0 and title):
            continue
        begin = start + 0.2
        end = min(start + scene["duration"] - 0.15, begin + max(1.4, len(text) * 0.09 + 0.9))
        lines, px = _fit_lines(text, "caption", c_px, c_px * 0.55, box_w - 0.02 * w, 2)
        y = y0 + round(0.11 * (y1 - y0))
        effect = (f"\\an8\\pos({ccx},{y})\\fs{px}\\blur{px * 0.045:.1f}\\fad(220,260)"
                  f"\\move({ccx},{y + 26},{ccx},{y},0,320)")
        add(2, begin, end, "Caption", effect, "\\N".join(_ass(line) for line in lines))
    if plan["subtitles"] and (plan.get("master") or plan.get("cues") or plan.get("subtitle_style") == "pulse"):
        from .video_score import subtitle_rows
        y = y1 - round(.025*(y1-y0))
        pulse = plan.get("subtitle_style") == "pulse"
        for a,b,chunk in subtitle_rows(plan, spec):
            lines,px = _fit_lines(chunk, "sub", s_px, s_px*.55, box_w*.95, 2)
            effect = f"\\an2\\pos({ccx},{y})\\fs{px}\\bord{round(px*.078)}\\shad1\\fad(55,60)"
            body = "\\N".join(_ass(line) for line in lines)
            if pulse:
                # Sweep timing is estimated within each phrase. Exact marks win at cue boundaries.
                tokens = re.split(r"( |\\N)",body)
                size = sum(len(w) for w in tokens if w not in (" ", "\\N"))
                body = "".join(w if w in (" ", "\\N") else
                    "{\\kf" + str(round((b-a)*100*len(w)/max(1,size))) + "}" + w for w in tokens)
                effect += "\\1c&H9AEAFF&\\2c&HFFFFFF&"
            add(3,a,b,"Sub",effect,body)
    elif plan["subtitles"]:
        y_sub = y1 - round(0.05 * (y1 - y0))
        sub_w = min(box_w - 0.02 * w, 0.9 * w)
        for scene in scenes:
            if not scene["voice_text"]:
                continue
            begin = _starts_at(scene, overlap) + VOICE_DELAY
            span = scene["voice_dur"] or max(1.2, len(scene["voice_text"]) * 0.075)
            chunks = _chunks(scene["voice_text"], s_px, sub_w)
            weights = [max(1, len(chunk)) for chunk in chunks]
            cursor = begin
            for chunk, weight in zip(chunks, weights):
                piece = span * weight / sum(weights)
                lines = _wrap(chunk, "sub", s_px, sub_w)
                # конец раньше начала следующего куска на 0,06 с: иначе короткие
                # куски накладывались и в одной точке стояли два субтитра
                add(2, cursor - 0.08, cursor + max(0.15, piece - 0.14), "Sub",
                    f"\\an2\\pos({ccx},{y_sub})\\fad(120,120)", "\\N".join(_ass(line) for line in lines))
                cursor += piece
    head = ("[Script Info]\nScriptType: v4.00+\n"
            f"PlayResX: {w}\nPlayResY: {h}\nWrapStyle: 2\nScaledBorderAndShadow: yes\n\n"
            "[V4+ Styles]\nFormat: Name, Fontname, Fontsize, PrimaryColour, SecondaryColour, "
            "OutlineColour, BackColour, Bold, Italic, Underline, StrikeOut, ScaleX, ScaleY, Spacing, "
            "Angle, BorderStyle, Outline, Shadow, Alignment, MarginL, MarginR, MarginV, Encoding\n"
            + "\n".join(styles) + "\n\n[Events]\nFormat: Layer, Start, End, Style, Name, MarginL, "
            "MarginR, MarginV, Effect, Text\n")
    return head + "\n".join(events) + "\n"


# ---------- музыка ----------

_CHORDS = {  # MIDI-ноты аккордов: прогрессия четырёх тактов
    "calm": [[57, 60, 64], [53, 57, 60], [48, 52, 55], [55, 59, 62]],
    "warm": [[48, 52, 55, 59], [55, 59, 62, 67], [57, 60, 64, 67], [53, 57, 60, 65]],
    "upbeat": [[60, 64, 67], [65, 69, 72], [57, 60, 64], [62, 65, 69]],
    "epic": [[45, 52, 57, 60], [41, 48, 53, 57], [43, 50, 55, 59], [40, 47, 52, 55]],
}


def synth_music(kind: str, seconds: int, sr: int = 44100) -> np.ndarray:
    """Процедурная музыка-заготовка: пэды по аккордам, бас, у ритмичных —
    ударные и арпеджио. Не замена настоящему треку — рамка, чтобы ролик не был
    немым, пока владелец не положил свою музыку в материалы."""
    rng = np.random.default_rng(11)
    bpm = {"calm": 70, "warm": 84, "upbeat": 112, "epic": 82}.get(kind, 84)
    beat, bar = 60.0 / bpm, 240.0 / bpm
    chords = _CHORDS.get(kind, _CHORDS["warm"])
    n = int(seconds * sr)
    mix = np.zeros((n, 2), dtype=np.float64)

    def hz(note: int) -> float:
        return 440.0 * 2.0 ** ((note - 69) / 12)

    def env(count: int, attack: float, release: float) -> np.ndarray:
        e = np.ones(count)
        a, r = min(int(attack * sr), count), min(int(release * sr), count)
        if a:
            e[:a] = 0.5 - 0.5 * np.cos(np.linspace(0, math.pi, a))
        if r:
            e[-r:] = 0.5 + 0.5 * np.cos(np.linspace(0, math.pi, r))
        return e

    def put(signal: np.ndarray, at: float, pan: float, gain: float) -> None:
        start = int(at * sr)
        if start >= n:
            return
        part = signal[: n - start]
        mix[start:start + len(part), 0] += part * gain * math.cos(pan * math.pi / 2)
        mix[start:start + len(part), 1] += part * gain * math.sin(pan * math.pi / 2)

    def pad(note: int, length: float) -> np.ndarray:
        f, t = hz(note), np.arange(int(length * sr)) / sr
        vib = 1 + 0.0025 * np.sin(2 * math.pi * 0.23 * t + note)
        wave = (np.sin(2 * math.pi * f * vib * t) + 0.45 * np.sin(2 * math.pi * 2 * f * t * 1.001)
                + 0.18 * np.sin(2 * math.pi * 3 * f * t))
        return wave * env(len(t), min(1.1, length / 3), min(1.6, length / 2))

    def bell(note: int, length: float = 1.6) -> np.ndarray:
        f, t = hz(note), np.arange(int(length * sr)) / sr
        return (np.sin(2 * math.pi * f * t) * np.exp(-3.2 * t)
                + 0.35 * np.sin(2 * math.pi * 2.76 * f * t) * np.exp(-7 * t)) * env(len(t), 0.004, 0.05)

    def pluck(note: int, length: float = 0.5) -> np.ndarray:
        f, t = hz(note), np.arange(int(length * sr)) / sr
        return ((np.sin(2 * math.pi * f * t) + 0.3 * np.sin(2 * math.pi * 2 * f * t))
                * np.exp(-6 * t) * env(len(t), 0.003, 0.02))

    def kick() -> np.ndarray:
        t = np.arange(int(0.28 * sr)) / sr
        sweep = np.cumsum(150 * np.exp(-t * 22) + 48) / sr
        return np.sin(2 * math.pi * sweep) * np.exp(-11 * t) * env(len(t), 0.001, 0.03)

    def noise(length: float, decay: float, bright: float) -> np.ndarray:
        count = int(length * sr)
        raw = rng.standard_normal(count)
        high = raw - np.convolve(raw, np.ones(6) / 6, mode="same")
        return (((1 - bright) * raw + bright * high) * np.exp(-decay * np.arange(count) / sr)
                * env(count, 0.001, 0.02))

    for index in range(int(math.ceil(seconds / bar)) + 1):
        chord, at = chords[index % len(chords)], index * bar
        for j, note in enumerate(chord):
            put(pad(note, bar + 1.6), at, 0.3 + 0.4 * j / max(1, len(chord) - 1),
                0.2 if kind == "epic" else 0.16)
        root = chord[0] - 12
        if kind in ("upbeat", "epic"):
            for b in range(4 if kind == "upbeat" else 2):
                put(kick(), at + b * beat, 0.5, 0.5)
                if kind == "upbeat":
                    put(pluck(root - 12, 0.4), at + b * beat, 0.5, 0.5)
            if kind == "upbeat":
                for e in range(8):
                    put(noise(0.08, 70, 0.9), at + e * beat / 2, 0.55, 0.07)
                for b in (1, 3):
                    put(noise(0.18, 22, 0.5), at + b * beat, 0.5, 0.16)
        else:
            put(pluck(root, beat * 1.8), at, 0.5, 0.32)
            put(pluck(root, beat * 1.8), at + 2 * beat, 0.5, 0.26)
        steps = 8 if kind != "epic" else 4
        for e in range(steps):
            if kind != "upbeat" and (e + index) % 3 == 2:
                continue
            note = chord[(e + index) % len(chord)] + 12
            put(bell(note) if kind != "upbeat" else pluck(note), at + e * beat / 2,
                0.25 + 0.5 * ((e % 3) / 2), 0.11 if kind == "upbeat" else 0.09)
    fade = min(int(1.5 * sr), n // 2)
    mix[:fade] *= np.linspace(0, 1, fade)[:, None]
    mix[-fade:] *= np.linspace(1, 0, fade)[:, None]
    peak = float(np.abs(mix).max()) or 1.0
    mix = np.tanh(mix * 1.2 / peak) * 0.7  # мягкий лимитер
    rms = float(np.sqrt((mix ** 2).mean())) or 1.0
    return (mix * (0.11 / rms)).astype(np.float32)


def music_track(name, seconds: float, build: Path, folders: list[Path],
                cache: Path | None) -> tuple[Path | None, str]:
    """Use a named track. Auto never takes a voice, a sound effect or an unrelated file."""
    wanted = str(name or "none").strip()
    low = wanted.lower()
    if low in {"none", "нет", "no", "off", "без", "без музыки"}:
        return None, "без музыки"
    from . import run_media
    if shared := run_media.source(wanted):
        if shared.suffix.casefold() not in AUDIO_EXT:
            raise VideoError("Для музыки нужен аудиофайл")
        return shared, "трек из медиатеки"
    if low not in MUSIC_KINDS:
        options = {}
        folder_list = folders[:1] if low == "auto" else folders
        for folder in folder_list:
            if not folder or not Path(folder).is_dir():
                continue
            folder = Path(folder)
            exact = folder / wanted
            paths = ([exact] if low != "auto" and Path(wanted).suffix else folder.iterdir())
            for path in paths:
                if path.suffix.lower() not in AUDIO_EXT or not _inside(path, [folder]) or not path.is_file():
                    continue
                if low != "auto" and not Path(wanted).suffix and path.stem.casefold() != low.casefold():
                    continue
                kind = ""
                try:
                    side = path.with_suffix(".gen.json")
                    if side.stat().st_size <= 1024 * 1024:
                        record = json.loads(side.read_text("utf-8"))
                        if isinstance(record, dict):
                            kind = record.get("kind")
                except (OSError, ValueError):
                    pass
                if low == "auto" and kind not in ("music", "song"):
                    continue
                source = "созданный трек" if kind in ("music", "song") else "трек владельца"
                options[path.resolve()] = (path, f"{source} «{path.name}»")
        if len(options) == 1:
            return next(iter(options.values()))
        if options:
            return None, "несколько подходящих записей, укажи точный путь — без музыки"
        if low == "auto":
            return None, "нет однозначно помеченного трека проекта — без музыки"
        return None, f"музыка «{wanted}» не найдена в материалах — без музыки"
    # Retain explicit legacy projects only. New timelines never imply a stock cue.
    kind = low
    folder = Path(cache) / "video-music" if cache else build / "music"
    folder.mkdir(parents=True, exist_ok=True)
    wav = folder / f"{kind}-{int(math.ceil(seconds))}.wav"
    if not wav.is_file():
        import soundfile as sf

        sf.write(str(wav), synth_music(kind, int(math.ceil(seconds)) + 1), 44100, subtype="PCM_16")
    return wav, f"процедурная заготовка «{kind}»"


# ---------- звук и сборка ----------

def _mix(plan: dict, target: Path, music: Path | None, original: float, music_volume: float) -> None:
    """Звуковая дорожка: озвучка по своим моментам, музыка с приглушением под
    голос, по просьбе — звук исходных клипов."""
    total, overlap = plan["total"], plan["overlap"]
    fmt = "aformat=sample_fmts=fltp:sample_rates=44100:channel_layouts=stereo"
    inputs: list[str] = []
    filters, bus, voices = [], [], []

    def feed(*args: str) -> int:
        """Добавить вход ffmpeg и вернуть его номер. У входов разное число
        аргументов («-i файл» против «-ss … -t … -i файл»), поэтому номер —
        по счётчику «-i», а не по парам аргументов: иначе звук исходных клипов
        попадал на несуществующий вход, и сборка падала."""
        inputs.extend(args)
        return inputs.count("-i") - 1

    if plan.get("master"):
        index = feed("-i", plan["master"])
        filters.append(f"[{index}:a:0]{fmt},asetpts=PTS-STARTPTS,apad=whole_dur={total:.3f}[vmain]")
        voices.append("[vmain]")
    if plan.get("effects"):
        index = feed("-i", "effects.wav")
        bus.append(f"[{index}:a]")
    for scene in plan["scenes"]:
        if not scene["voice_wav"]:
            continue
        index = feed("-i", f"voice/v{scene['index']:02d}.wav")
        delay = int(round((_starts_at(scene, overlap) + VOICE_DELAY) * 1000))
        filters.append(f"[{index}:a]{fmt},adelay={delay}|{delay},apad=whole_dur={total:.3f}[v{index}]")
        voices.append(f"[v{index}]")
    if voices:
        join = "" if len(voices) == 1 else f"amix=inputs={len(voices)}:normalize=0:duration=longest,"
        # вторая ветка нужна только музыке (ducking); без музыки выход asplit
        # нельзя оставлять неподключённым — ffmpeg такую цепочку не собирает
        split = ",asplit=2[vmix][vsc]" if music is not None else "[vmix]"
        filters.append("".join(voices) + f"{join}atrim=0:{total:.3f},asetpts=PTS-STARTPTS,"
                      f"apad=whole_dur={total:.3f}{split}")
        bus.append("[vmix]")
    if original > 0 or any(s.get("sync_gain") for s in plan["scenes"]):
        for scene in plan["scenes"]:
            if scene["type"] != "video" or not scene["audio"]:
                continue
            level = scene.get("sync_gain", original)
            if not level:
                continue
            length = max(.001, scene["duration"] - scene.get("pad", 0.))
            index = feed("-ss", f"{scene['take'][0]:.3f}", "-t", f"{length:.4f}",
                         "-i", str(scene["src"]))
            delay = int(round(scene["start"] * 1000))
            filters.append(f"[{index}:a]{fmt},asetpts=PTS-STARTPTS,volume={level:.3f},adelay={delay}|{delay},"
                           f"apad=whole_dur={total:.3f}[o{index}]")
            bus.append(f"[o{index}]")
    if music is not None:
        index = feed("-i", str(music))
        trimmed = f"atrim=0:{total:.3f},asetpts=PTS-STARTPTS,apad=whole_dur={total:.3f}"
        fades = f"afade=t=in:st=0:d=1.2,afade=t=out:st={max(0.0, total - 2.2):.2f}:d=2.2"
        if plan.get("studio"):
            # Generated tracks can start very quietly. Limit the gain and preserve transients.
            gain = .47 if voices else 1.
            filters.append(f"[{index}:a]{fmt},dynaudnorm=f=400:g=9:m=5:r=0.13:b=1,"
                           f"volume={gain * music_volume:.3f},{fades},{trimmed}[mus]")
        else:
            filters.append(f"[{index}:a]{fmt},volume={0.26 * music_volume:.3f},{fades},{trimmed}[mus]")
        if voices:  # ducking: музыка уступает, когда говорит голос
            duck = "threshold=0.065:ratio=2.4" if plan.get("studio") else "threshold=0.015:ratio=7"
            filters.append(f"[mus][vsc]sidechaincompress={duck}:attack=25:release=420,"
                           f"atrim=0:{total:.3f},asetpts=PTS-STARTPTS[duck]")
            bus.append("[duck]")
        else:
            bus.append("[mus]")
    if not bus:
        filters.append(f"anullsrc=r=44100:cl=stereo,atrim=0:{total:.3f}[aout]")
    elif len(bus) == 1:
        filters.append(f"{bus[0]}atrim=0:{total:.3f},asetpts=PTS-STARTPTS[aout]")
    else:
        filters.append("".join(bus) + f"amix=inputs={len(bus)}:normalize=0:duration=longest,"
                      f"atrim=0:{total:.3f},asetpts=PTS-STARTPTS,alimiter=limit=0.95:level=0:latency=1[aout]")
    _ff([*inputs, "-filter_complex", ";".join(filters), "-map", "[aout]",
         "-c:a", "pcm_s16le", target.name], target.parent)


def _loudness_filter(build: Path, *, target=-14, peak=-1, spread=11) -> str:
    """Measure the actual mixed file for the second loudnorm pass."""
    spec = f"loudnorm=I={target:g}:TP={peak:g}:LRA={spread:g}"
    stderr = _ff(["-i", "mix.wav", "-af", spec + ":print_format=json",
                  "-f", "null", "-"], build)
    block = re.search(r"\{[^{}]*\}", stderr, flags=re.S)
    try:
        data = json.loads(block.group(0)) if block else {}
        if float(data["input_i"]) < -60 or not all(
                math.isfinite(float(data[k])) for k in ("input_i", "input_tp", "input_lra",
                                                        "input_thresh", "target_offset")):
            return "anull"  # тишина — нечего нормализовать
    except (ValueError, KeyError, TypeError):
        return "anull"
    return (spec + ":measured_I={input_i}:measured_TP={input_tp}:"
            "measured_LRA={input_lra}:measured_thresh={input_thresh}:offset={target_offset}:"
            "linear=true").format(**data)


def _final(plan: dict, build: Path, out: Path, encoder: list[str]) -> None:
    """Склеить сцены переходами, наложить титры и звук, закодировать."""
    scenes, overlap, count = plan["scenes"], plan["overlap"], len(plan["scenes"])
    count=plan.get("visual_count",count)
    args: list[str] = []
    sequence = count > 1 and plan["transition"] == "cut"
    if sequence:
        # Only one active decoder even for long talking-head edits.
        (build / "sequence.txt").write_text("".join(
            f"file 's{i+1:02d}.mp4'\n" for i in range(count)), encoding="ascii")
        args += ["-f", "concat", "-safe", "1", "-i", "sequence.txt"]
        count = 1
    else:
        for i in range(count):
            args += ["-i", f"s{i + 1:02d}.mp4"]
    with_sound = not plan.get("video_only")
    if plan.get("soundtrack"):
        from .audio_probe import INPUT
        args += [*INPUT, "-i", str(plan["soundtrack"])]
    elif with_sound:
        args += ["-i", "mix.wav"]
    chapter_args = []
    chapters = [(round(s["start"]*1000),s["chapter"]) for s in scenes if s.get("chapter")]
    if chapters:
        meta = [";FFMETADATA1"]
        for i,(start,label) in enumerate(chapters):
            end = chapters[i+1][0] if i+1<len(chapters) else round(plan["total"]*1000)
            clean = " ".join(label.split())
            for special in ("\\","=",";","#"):
                clean = clean.replace(special, "\\"+special)
            meta.extend(["[CHAPTER]", "TIMEBASE=1/1000", f"START={start}", f"END={end}", "title="+clean])
        (build/"chapters.ffmeta").write_text("\n".join(meta)+"\n", encoding="utf-8")
        args += ["-f","ffmetadata","-i","chapters.ffmeta"]
        chapter_args = ["-map_chapters", str(count + int(with_sound))]
    if count == 1:
        graph = "[0:v]"
    else:
        parts, cursor, prev = [], 0.0, "[0:v]"
        for i in range(1, count):
            cursor += scenes[i - 1]["duration"] - (overlap if i > 1 else 0.0)
            parts.append(f"{prev}[{i}:v]xfade=transition={plan['transition']}:"
                         f"duration={overlap:.3f}:offset={cursor - overlap:.3f}[x{i}]")
            prev = f"[x{i}]"
        graph = ";".join(parts) + ";" + prev
    args += ["-filter_complex", f"{graph}ass=titles.ass,format=yuv420p[vout]", "-map", "[vout]"]
    if plan.get("soundtrack"):
        args += ["-map", f"{count}:a:0", "-af", "aresample=48000,apad",
                 "-c:a","aac","-b:a","256k","-ar","48000","-ac","2"]
    elif with_sound:
        args += ["-map", f"{count}:a", "-af", _loudness_filter(build),
                 "-c:a", "aac", "-b:a", "192k", "-ar", "44100", "-ac", "2"]
    else:
        args += ["-an", "-metadata", "comment=Era silent video"]
    args += [*chapter_args, *encoder, "-movflags", "+faststart", "-t", f"{plan['total']:.3f}",
             str(Path(out).resolve())]
    _ff(args, build)


def _soundtrack(tl, roots):
    from . import audio_probe
    if (tl.get("silent") or tl.get("narration") or tl.get("sound_design") or tl.get("voice")
            or tl.get("music") not in (None, "", "none") or tl.get("original_volume")
            or tl.get("production") or "music_volume" in tl
            or any(s.get("sfx") or s.get("audio") or s.get("voice") for s in tl.get("scenes", []))):
        raise VideoError("soundtrack задаёт весь звук. Убери другие дорожки, эффекты и настройки громкости.")
    path = resolve(tl["soundtrack"], roots)
    if path.suffix.lower() not in AUDIO_EXT:
        raise VideoError("Для soundtrack нужен готовый звуковой файл.")
    return path, audio_probe.stream(path)["duration_s"]


def render(tl: dict, spec: dict, *, out: Path, build: Path, roots: list[Path], voice=None,
           music_folders: list[Path] | None = None, cache: Path | None = None,
           on_stage=print) -> dict:
    """Собрать ролик по таймлайну. Возвращает факты о результате (для модели и
    карточки предпросмотра)."""
    started = time.monotonic()
    out, build = Path(out), Path(build)
    build.mkdir(parents=True, exist_ok=True)
    out.parent.mkdir(parents=True, exist_ok=True)
    from . import video_director, video_layers
    layered = video_layers.active(tl)
    if layered:
        tl = video_layers.prepare(tl)
        voice = voice or video_layers.windows_voice
    tl = video_director.direct(tl, roots)
    if tl.get("narration") and (tl.get("inserts") or not tl.get("scenes")):
        from .video_score import speech_plan
        tl, _, _ = speech_plan(tl, roots, spec)
        tl.pop("inserts",None)
        for scene in tl["scenes"]:
            if scene.get("host"):
                scene.pop("src", None)
                scene.pop("take", None)
    if tl.get("recipe"):
        from .video_recipes import defaults
        tl = defaults(tl)
    for stale in build.glob("s[0-9][0-9].mp4"):
        stale.unlink(missing_ok=True)
    if tl.get("production"):
        spec = dict(spec, sub=round(spec["sub"] * 1.16))
    mix = _soundtrack(tl, roots) if tl.get("soundtrack") else None
    if mix:
        tl = dict(tl, _frame_exact=True)
    plan = prepare(tl, spec, roots, voice, build, on_stage)
    plan["studio"] = bool(tl.get("production"))
    if tl.get("film") or (tl.get("production") and not tl.get("silent")):
        from . import video_film
        video_film.fit_duration(plan,tl,spec,build)
    if mix:
        path, duration = mix
        if abs(duration-plan["total"]) > 1/spec["fps"] + .0005:
            raise VideoError(f"Готовый микс длится {duration:.3f} с, монтаж {plan['total']:.3f} с. "
                             "Согласуй длину через audio_mix или поправь сцены с учётом переходов.")
        plan["soundtrack"] = path
    scenes, colors = plan["scenes"], THEMES.get(plan["theme"], THEMES["night"])
    from . import video_motion, video_score
    from . import video_rushes
    video_rushes.assign(tl,plan,roots)
    video_director.time_shots(tl,plan,spec,build)
    video_score.sidecars(plan, spec, build)
    plan["effects"] = video_score.sound_design(plan, build, roots)
    if tl.get("film"):
        from . import video_canvas
        video_canvas.render(tl,plan,spec,build,on_stage)
    else:
        levels = None
        if plan["master"] and any(s.get("graphic", {}).get("kind") == "signal" for s in scenes):
            levels = video_score.envelope(video_score.decode(Path(plan["master"])))
        for scene in scenes:
            on_stage(f"сцена {scene['index']}/{len(scenes)}: "
                     f"{scene['src'].name if scene['src'] else 'титр'}")
            target = build / f"s{scene['index']:02d}.mp4"
            if "layers" in scene:
                video_motion.render(scene, spec, plan, roots, target, colors)
            elif scene.get("graphic"):
                if scene["graphic"]["kind"] == "signal":
                    power = None
                    if levels is not None:
                        off = round(scene["start"]*50)
                        power = levels[off:off+round(scene["duration"]*50)]
                    elif scene["voice_wav"]:
                        power = np.pad(video_score.envelope(video_score.decode(scene["voice_wav"])),
                                       (round(VOICE_DELAY*50), 0))
                    if power is not None and len(power):
                        scene["_samples"] = power / max(1e-5, np.percentile(power, 97))
                video_motion.render(scene, spec, plan, roots, target, colors)
                scene.pop("_samples", None)
            else:
                _scene(scene, spec, colors, target)
            if scene.get("inset"):
                from .video_inset import composite
                composite(target,scene,plan,spec)
    (build / "titles.ass").write_text(build_ass(plan, spec), encoding="utf-8")
    on_stage("музыка и звук")
    if tl.get("production"):
        expected = tl["production"].get("track")
        track = resolve(expected, roots) if expected else None
        music_note = track.name if track else "без музыки"
    else:
        music = tl.get("music") or "none"
        track, music_note = music_track(music, plan["total"], build, music_folders or roots, cache)
        if not track and music_note != "без музыки":
            if str(music).strip().lower() != "auto":
                raise VideoError(music_note)
            plan["warnings"].append(music_note)
    original = 0 if plan["master"] else min(1.0, max(0.0, _num(tl.get("original_volume"))))
    if not mix and not plan["master"] and "original_volume" not in tl and not tl.get("silent"):
        for scene in scenes:
            if scene.get("sync_audio"):
                scene["sync_gain"] = .35 if track or scene["voice_wav"] else 1.
    plan["video_only"] = bool(tl.get("silent") and not track and not plan["master"]
                              and not plan.get("effects") and not original
                              and not any(s["voice_wav"] for s in scenes))
    if mix:
        music_note = "готовый микс · " + mix[0].name
    elif not plan["video_only"]:
        _mix(plan, build / "mix.wav", track, original, min(1.0, max(0.0, _num(tl.get("music_volume"), 0.5))))
    on_stage("сборка ролика")
    encoder = ["-c:v", "libx264", "-preset", "veryfast", "-crf", "18"] if layered else _video_encoder()
    try:
        _final(plan, build, out, encoder)
    except VideoError:
        if "libx264" in encoder:
            raise
        _ENCODER.update(at=time.monotonic(),
                        video=["-c:v", "libx264", "-preset", "medium", "-crf", "20"])
        _final(plan, build, out, _video_encoder())
        encoder = _ENCODER["video"]
    for stale in build.glob("s[0-9][0-9].mp4"):
        stale.unlink(missing_ok=True)
    poster = out.with_suffix(".jpg")
    poster_frame(out, poster, min(1.4, plan["total"] / 2))
    (build / "timeline.json").write_text(json.dumps(
        {"timeline": tl, "scenes": [{k: (str(v) if isinstance(v, Path) else v) for k, v in s.items()}
                                    for s in scenes], "total": plan["total"]},
        ensure_ascii=False, indent=1), encoding="utf-8")
    result = {"path": str(out), "poster": str(poster), "duration": plan["total"],
            "w": spec["w"], "h": spec["h"], "fps": spec["fps"],
            "scenes": [{"n": s["index"], "type": s["type"], "graphic": s.get("graphic",{}).get("kind"), "src": str(s["src"]) if s["src"] else "",
                        **({"framing": s["window"]} if s.get("window") else {}),
                        "start": s["start"], "duration": s["duration"], "caption": s["caption"]}
                       for s in scenes],
            "title": plan["title"], "transition": plan["transition"], "overlap": plan["overlap"],
            "master": plan["master"], "voices": sum(1 for s in scenes if s["voice_wav"]), "subtitles": plan["subtitles"],
            "music": music_note, "warnings": plan["warnings"], "encoder": encoder[1],
            "original_audio": [s["index"] for s in scenes if s.get("audio") and s.get("sync_gain", original)],
            "seconds": round(time.monotonic() - started, 1),
            "size_mb": round(out.stat().st_size / 1048576, 1)}
    if layered:
        from . import video_titles
        try:
            proof = video_titles.inspect(out, tl, spec, result)
            if proof:
                result["lettering"] = proof
                result["warnings"].extend(proof["warnings"])
        except runtime.Cancelled:
            raise
        except (OSError, ValueError, VideoError, subprocess.SubprocessError):
            result["warnings"].append("Не удалось проверить текстовые слои готового видео")
    return result


def poster_frame(video: Path, target: Path, moment: float = 1.4) -> Path:
    """Кадр-постер (для карточки предпросмотра)."""
    _ff(["-ss", f"{moment:.3f}", "-i", str(Path(video).resolve()), "-frames:v", "1",
         "-q:v", "3", "-update", "1", target.name], target.parent)
    return target


def preview_seek(at, facts):
    """Seek into a visible frame, including the fractional tail of a CFR video."""
    fps = facts["fps"] or 24.
    index = min(math.floor(at * fps + 1e-7), max(0, math.ceil(facts["dur"] * fps - .05) - 1))
    return max(0., index / fps - .00001)


def contact_sheet(video: Path, target: Path, total: float, count: int = 9, *,
                  moments=None, width=240) -> list[float]:
    """Контактный лист: девять кадров через равные шаги, с меткой времени."""
    from PIL import Image, ImageDraw

    moments = moments or [(k + 0.5) * total / count for k in range(count)]
    info = probe(video)
    from tempfile import TemporaryDirectory
    tiles = []
    with TemporaryDirectory(dir=target.parent, prefix=".frames-") as scratch:
        for k, moment in enumerate(moments, 1):
            frame = Path(scratch) / f"frame{k}.jpg"
            _ff(["-ss", f"{preview_seek(moment, info):.6f}", "-i", str(Path(video).resolve()), "-frames:v", "1",
                 "-q:v", "3", "-update", "1", frame.name], frame.parent)
            if not frame.is_file():
                raise VideoError(f"Нет кадра для просмотра на {moment:.2f} с")
            with Image.open(frame) as im:
                im = im.convert("RGB").resize((width, max(1, round(width * im.height / im.width))),
                                              Image.Resampling.LANCZOS)
                label = f"{int(moment // 60):02d}:{moment % 60:04.1f}"
                tile = Image.new("RGB", (im.width, im.height + 28), "#1e232b")
                tile.paste(im)
                pen = ImageDraw.Draw(tile)
                pen.text((8, im.height + 2), label, fill="#f3e7d4", font=_font("sub", 16))
                pen.text((im.width-28, im.height + 3), f"{k:02d}", fill="#a1acba", font=_font("sub", 14))
                tiles.append(tile)
            frame.unlink(missing_ok=True)
    columns, rows = min(3, len(tiles)), math.ceil(len(tiles) / 3)
    tw, th = tiles[0].size
    sheet = Image.new("RGB", (columns * tw + 6 * (columns+1), rows * th + 6 * (rows + 1)), "#0c1017")
    for k, tile in enumerate(tiles):
        sheet.paste(tile, (6 + (k % columns) * (tw + 6), 6 + (k // columns) * (th + 6)))
    sheet.save(target, quality=93, subsampling=0)
    return [round(m, 2) for m in moments]


def _last(text: str, pattern: str) -> str:
    found = re.findall(pattern, text)
    return found[-1] if found else ""


def _intentionally_silent(path: Path, data: dict) -> bool:
    if data.get("format", {}).get("tags", {}).get("comment") == "Era silent video":
        return True
    from .video_still import receipt_info
    info = receipt_info(path)
    return bool(info and info.get("audio") is False)


def check(path: str | Path, work: Path | None = None, *, timing=()) -> dict:
    """Программная проверка ролика: формат, длительность, громкость, тишина,
    застывшие кадры. Возвращает факты и предупреждения."""
    path = Path(path)
    if not path.is_file():
        raise VideoError(f"файл не найден: {path}")
    data = _probe_json(path)
    streams = data.get("streams", [])
    video = next((s for s in streams if s.get("codec_type") == "video"), {})
    audio = next((s for s in streams if s.get("codec_type") == "audio"), {})
    total = float(data.get("format", {}).get("duration") or 0)
    work = Path(work) if work else path.parent
    warnings: list[str] = []
    from . import video_still
    anchor = video_still.shot_info(path)
    if not video or not video.get("width") or total <= 0:
        raise VideoError("Нет видеокадров или некорректная длительность")
    result = {"path": str(path), "duration": round(total, 2),
              "w": int(video.get("width") or 0), "h": int(video.get("height") or 0),
              "fps": round(_fps(video.get("avg_frame_rate") or video.get("r_frame_rate")), 2),
              "video": video.get("codec_name", ""), "audio": audio.get("codec_name", ""),
              "size_mb": round(path.stat().st_size / 1048576, 1)}
    if not audio:
        if not _intentionally_silent(path, data):
            warnings.append("нет звуковой дорожки")
        result.update(loudness="", peak="", loudest="")
    else:
        stderr = _ff(["-xerror", "-i", str(path.resolve()), "-vn", "-af",
                      "volumedetect,ebur128=framelog=quiet:peak=true,silencedetect=n=-45dB:d=3",
                      "-f", "null", "-"], work)
        result.update(loudness=_last(stderr, r"I:\s*(-?[\d.]+) LUFS"),
                      peak=_last(stderr, r"Peak:\s*(-?[\d.]+) dBFS"),
                      loudest=_last(stderr, r"max_volume:\s*(-?[\d.]+) dB"))
        if result["loudest"] and float(result["loudest"]) < -35:
            warnings.append("звук почти неслышен")
        elif not anchor and result["loudness"] and not -17.5 <= float(result["loudness"]) <= -12.5:
            warnings.append(f"громкость {result['loudness']} LUFS, проверь уровень итогового микса")
        if result["peak"] and float(result["peak"]) > -0.3:
            warnings.append("пики звука подрезаются")
        starts = re.findall(r"silence_start:\s*(-?[\d.]+)", stderr)
        ends = re.findall(r"silence_end:\s*(-?[\d.]+)", stderr)
        for k, began in enumerate(starts[:3]):
            ended = float(ends[k]) if k < len(ends) else total
            if ended - float(began) >= 3:
                warnings.append(f"тишина {ended - float(began):.1f} с с {float(began):.1f} с")
    from . import video_watch
    result["warnings"] = warnings
    video_watch.report(video_watch.scan(path, work, total, timing), result)
    if anchor and anchor.get("first_frame"):
        try:
            drift = video_still.color_drift(path, fps=result["fps"], duration=total)
            if drift and drift["max_shift"] >= 20:
                result["drift"] = drift
                warnings.append(f"Изменение цвета к {drift['at_s']} с. Проверь фон и свет по кадрам")
        except (OSError, ValueError, subprocess.SubprocessError):
            warnings.append("Не удалось измерить сдвиг цвета от первого кадра")
    result["warnings"] = warnings
    return result
