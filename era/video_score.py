"""Speech-first editing. All cue times refer to the uncut source, in seconds."""
from __future__ import annotations

import json
import math
import re
import subprocess
from pathlib import Path

import numpy as np

from . import runtime, videomake as vm


def seconds(stamp):
    result = 0.
    for field in str(stamp).replace(",", ".").split(":"):
        result = result * 60 + float(field)
    return result


def read_cues(value, roots):
    if isinstance(value, str) and value:
        path = vm.resolve(value, roots)
        if path.suffix.lower() not in (".srt", ".vtt", ".json"):
            raise vm.VideoError("cues: нужен SRT, WebVTT или JSON")
        raw = path.read_text(encoding="utf-8-sig")
        if path.suffix.lower() == ".json":
            value = json.loads(raw)
        else:
            value = []
            for block in re.split(r"\n\s*\n", raw.strip()):
                m = re.search(r"([\d:.,]+)\s*-->\s*([\d:.,]+)[^\n]*\n(.+)", block, re.S)
                if m:
                    value.append([seconds(m[1]), seconds(m[2]), re.sub("<[^>]*>", "", m[3])])
            if not value:
                raise vm.VideoError("В файле нет фраз с отметками времени")
    if isinstance(value, dict):
        value = value.get("cues", value.get("segments", []))
    result = []
    for row in value or []:
        if isinstance(row, dict):
            row = [row["start"], row["end"], row["text"]]
        a, b, text = max(0., seconds(row[0])), seconds(row[1]), " ".join(str(row[2]).split())
        if b > a and text:
            result.append([a, b, text])
    return sorted(result)


def _samples(path, *, seconds, rate, fmt, timeout):
    with subprocess.Popen([vm.FFMPEG, "-v", "error", "-nostdin", "-protocol_whitelist", "file",
                           "-i", str(path), "-map", "0:a:0", "-ac", "1", "-ar", str(rate),
                           "-t", str(seconds), "-f", fmt, "pipe:1"], stdin=subprocess.DEVNULL,
                          stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                          creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0)) as proc:
        stdout, _ = runtime.communicate(proc, timeout)
    if proc.returncode or not stdout:
        raise vm.VideoError("Не удалось декодировать звук " + path.name)
    return stdout


def decode(path):
    info = vm.probe(path)
    if not info["audio"] or not 0 < info["dur"] <= 3600:
        raise vm.VideoError("Для карты нужен файл с аудио длиной до часа. Раздели запись на главы.")
    raw = _samples(path, seconds=3600, rate=16000, fmt="s16le", timeout=360)
    if len(raw) < 640:
        raise vm.VideoError("Не удалось извлечь голос " + path.name)
    return np.frombuffer(raw, "<i2").astype(np.float32) / 32768


def envelope(samples):
    frames = samples[:len(samples)//320*320].reshape(-1, 320)
    return np.sqrt(np.mean(frames**2, axis=1))


def speech_regions(rms):
    """20 ms windows. Bound STT calls even where the speaker never stops."""
    db = 20 * np.log10(rms + 1e-7)
    high = np.percentile(db, 92)
    threshold = max(-60, min(high - 13, np.percentile(db, 15) + 10))
    speech = np.flatnonzero(db > threshold)
    if not len(speech):
        return []
    groups = np.split(speech, np.where(np.diff(speech) > 16)[0] + 1)
    result = []
    for g in groups:
        if len(g) < 5:
            continue
        a, b = max(0, int(g[0]) - 5), min(len(db), int(g[-1]) + 8)
        while b - a > 425:
            lo, hi = a + 225, a + 400
            cut = lo + int(np.argmin(np.convolve(rms[lo:hi], np.ones(5), "valid"))) + 2
            result.append((a/50, cut/50))
            a = cut
        result.append((a/50, b/50))
    return result


def align(text, regions):
    """Estimate phrase boundaries in voiced time, preferring actual pauses."""
    phrases = []
    for sentence in re.split(r"(?<=[.!?…;])\s+|\n+", text.strip()):
        words = sentence.split()
        while words:
            n = min(len(words), 12)
            if len(words) > n:
                n = next((i for i in range(n, 5, -1) if words[i-1].endswith(",")), n)
            phrases.append(" ".join(words[:n]))
            words = words[n:]
    spans = np.cumsum([b-a for a, b in regions])
    if not phrases or not len(spans):
        return []
    weights = np.cumsum([len(x) for x in phrases])
    cursor, rows = regions[0][0], []
    for phrase, w in zip(phrases, weights):
        t = w / weights[-1] * spans[-1]
        k = min(len(spans)-1, int(np.searchsorted(spans, t)))
        end = regions[k][1] - (spans[k] - t)
        near = int(np.argmin(abs(spans-t)))
        if abs(spans[near]-t) < .32 and regions[near][1] > cursor + .25:
            end = regions[near][1]
        rows.append([round(cursor, 3), round(max(end, cursor+.04), 3), phrase])
        cursor = regions[near+1][0] if end == regions[near][1] and near+1<len(regions) else end
    return rows


def score(args, roots, project, cfg, *, stage=False):
    path = vm.resolve(args["src"], roots)
    samples = decode(path)
    length = len(samples)/16000
    regions = speech_regions(envelope(samples))
    cues = read_cues(args.get("cues"), roots)
    source = "метки из файла"
    if not cues and args.get("transcript"):
        source = "приблизительная разбивка текста по звучанию и паузам"
        cues = align(args["transcript"], regions or [(0., length)])
    elif not cues and args.get("recognize"):
        from .stt import make_stt
        engine = make_stt(cfg["stt"])
        source = "распознавание по речевым отрезкам, названия и числа требуют сверки"
        for a, b in regions:
            runtime.checkpoint()
            text = engine.transcribe(samples[round(a*16000):round(b*16000)].copy(), 16000)
            if text:
                cues.append([a, b, text])
    elif not cues:
        source = "только интервалы звука, без текста"
    rows = cues or [[a, b, ""] for a, b in regions]
    out = project / ("out" if stage else "build") / "scores"
    if stage and (not out.resolve().is_relative_to(project) or out.is_symlink()):
        raise ValueError("Недоступна папка карты речи")
    out.mkdir(parents=True, exist_ok=True)
    import hashlib
    key = hashlib.sha256(json.dumps([str(path), path.stat().st_mtime_ns, rows],
                                     ensure_ascii=False).encode()).hexdigest()[:12]
    dest = out / f"speech-{key}.json"
    name = args["src"] if stage else str(path)
    data = dict(src=name, duration=length, method=source, regions=regions, cues=cues)
    from .professions import save
    runtime.checkpoint()
    save(dest, data)
    page = max(0, int(args.get("offset", 0)))
    if stage:
        return dict(path=dest.relative_to(project).as_posix(), seconds=length, method=source,
                    total=len(rows), intervals=rows[page:page+45],
                    next=page+45 if page+45 < len(rows) else None)
    lines = [f"{path.name}, {length:.2f} с. {source}. Всего отрезков {len(rows)}.",
             f"Для video_make: narration={path.name}, cues={dest}"]
    for i, (a, b, phrase) in enumerate(rows[page:page+45], page+1):
        lines.append(f"{i}  {a:.2f}–{b:.2f}  {phrase[:260]}")
    if len(rows) > page+45:
        lines.append(f"Продолжение: offset={page+45}, cues={dest}, без recognize.")
    return "\n".join(lines)


def with_inserts(items, cues, duration, fps):
    """Cover selected intervals in a talking-head track; synthesize all returns to camera."""
    pieces = []
    for item in items:
        scene = dict(item)
        if "cue" in scene:
            n = int(scene.pop("cue"))
            if not 1<=n<=len(cues):
                raise vm.VideoError(f"Нет фразы {n} для перебивки")
            start = cues[n-1][0]
        else:
            start = seconds(scene.get("at",0))
        if "through" in scene:
            n = int(scene.pop("through"))
            if not 1<=n<=len(cues):
                raise vm.VideoError(f"Нет конечной фразы {n}")
            end = cues[n-1][1]
        elif "until" in scene:
            end = seconds(scene.pop("until"))
        elif scene.get("duration"):
            end = start+float(scene["duration"])
        else:
            raise vm.VideoError("inserts: задай until, duration или through")
        if not 0<=start<end<=duration+.1 or round(end*fps)<=round(start*fps):
            raise vm.VideoError(f"Проверь время вставки {start:g}–{end:g}")
        scene["at"] = start
        if not any(scene.get(k) for k in ("src","text","graphic","host")):
            raise vm.VideoError("inserts: нужен материал src или graphic")
        if not scene.get("src") and (scene.get("graphic") or {}):
            g = scene["graphic"]
            if (g if isinstance(g,str) else g.get("kind")) in ("lower","focus","pointer"):
                scene["host"]=True
        pieces.append((start,end,scene))
    cursor = 0.
    scenes = []
    for start,end,scene in sorted(pieces,key=lambda p:p[0]):
        if round(start*fps)<round(cursor*fps):
            raise vm.VideoError("Вставки перекрывают друг друга")
        if round(start*fps)>round(cursor*fps):
            scenes.append({"at":cursor,"host":True})
        scenes.append(scene)
        cursor = end
    if round(cursor*fps)<round(duration*fps):
        scenes.append({"at":cursor,"host":True})
    return scenes


def speech_plan(tl, roots, spec):
    path = vm.resolve(tl["narration"], roots)
    info = vm.probe(path)
    if not info["audio"] or not 0 < info["dur"] <= 3600:
        raise vm.VideoError("narration: укажи запись речи до часа с аудиодорожкой")
    if tl.get("voice") or any(s.get("voice") for s in tl.get("scenes", [])):
        raise vm.VideoError("Уже есть narration. Удали voice, фразы для субтитров передай в cues.")
    fps = spec["fps"]
    stop = math.ceil(info["dur"]*fps)
    cues = read_cues(tl.get("cues"), roots)
    if not cues and tl.get("transcript"):
        audio = decode(path)
        cues = align(tl["transcript"],speech_regions(envelope(audio)) or [(0.,info["dur"])])
    raw = tl.get("scenes") or []
    if tl.get("inserts"):
        if raw or info["kind"]!="video":
            raise vm.VideoError("inserts применимы к видеозаписи вместо scenes")
        raw = with_inserts(tl["inserts"],cues,info["dur"],fps)
    if not raw and info["kind"] == "video":
        raw = [{"at": 0, "host": True}]
    if not raw:
        raise vm.VideoError("Добавь сцены с at в секундах или cue по номеру фразы")
    scenes, marks = [], []
    for i, item in enumerate(raw):
        scene = dict(item)
        if "cue" in scene:
            n = int(scene["cue"])
            if not 1 <= n <= len(cues):
                raise vm.VideoError(f"Фразы {n} нет в cues")
            at = cues[n-1][0]
        elif "at" in scene or not i:
            at = seconds(scene.get("at", 0))
        elif "duration" in raw[i-1]:
            at = marks[-1]/fps + float(raw[i-1]["duration"])
        else:
            raise vm.VideoError(f"Сцена {i+1}: нужен at или cue")
        tick = round(at * fps) if i else 0
        if tick >= stop or (marks and tick <= marks[-1]):
            raise vm.VideoError(f"Сцена {i+1}: отметка вне записи или нарушен порядок")
        if scene.get("host") or not any(scene.get(k) for k in ("src", "graphic", "text", "layers")):
            if info["kind"] != "video":
                raise vm.VideoError("host требует видеозаписи в narration")
            scene.update(src=str(path), take=[tick/fps, info["dur"]])
            scene.setdefault("motion", "none")
        marks.append(tick)
        scenes.append(scene)
    for s, a, b in zip(scenes, marks, marks[1:]+[stop]):
        s["duration"] = (b-a)/fps
    return dict(tl, scenes=scenes, transition="cut", end_title="", length=stop/fps,
                original_volume=0, subtitles=tl.get("subtitles", bool(cues))), str(path), cues


def subtitle_rows(plan, spec):
    rows = plan.get("cues", [])
    if not rows:
        rows = []
        for scene in plan["scenes"]:
            if scene["voice_text"]:
                a = vm._starts_at(scene, plan["overlap"]) + vm.VOICE_DELAY
                rows.append([a, a + (scene["voice_dur"] or max(.2, scene["duration"]-.4)),
                             scene["voice_text"]])
    width = (spec["w"] - sum(spec["safe"][:2]))*.93
    for i, (a, b, text) in enumerate(rows):
        b = min(b, plan["total"], rows[i+1][0] if i+1 < len(rows) else plan["total"])
        if b <= a:
            continue
        chunks = vm._chunks(text, spec["sub"], width)
        if plan.get("studio") and len(text) > 46 and b-a >= 3.2 and len(chunks) == 1:
            # Two short reading beats instead of a whole sentence held across the shot.
            words = text.split()
            def cost(i):
                before = " ".join(words[:i])
                return (abs(len(before)-len(text)/2)
                        + (14 if len(words[i-1]) <= 2 else 0)
                        - (8 if before.endswith((",", ".", "!", "?", ":")) else 0))
            if len(words) >= 6:
                i = min(range(2,len(words)-1),key=cost)
                chunks = [" ".join(words[:i])," ".join(words[i:])]
        total = sum(len(c) for c in chunks)
        cursor = a
        for c in chunks:
            end = cursor + (b-a)*len(c)/max(1, total)
            yield cursor, end, c
            cursor = end


def sidecars(plan, spec, build):
    def stamp(t):
        m, ms = divmod(round(t*1000), 60000)
        return f"{m//60:02}:{m%60:02}:{ms//1000:02},{ms%1000:03}"
    rows = list(subtitle_rows(plan, spec))
    (build / "speech.srt").write_text("".join(
        f"{i}\n{stamp(a)} --> {stamp(b)}\n{c}\n\n" for i, (a, b, c) in enumerate(rows, 1)
    ), encoding="utf-8")
    chapters = []
    for s in plan["scenes"]:
        if s.get("chapter"):
            t = int(s["start"])
            chapters.append(f"{t//60:02}:{t%60:02} {s['chapter']}")
    (build / "chapters.txt").write_text("\n".join(chapters), encoding="utf-8")



def sound_design(plan, build, roots):
    """Sparse accent track. File samples may be used in place of synthesis."""
    import soundfile as sf
    sr = 44100
    events = []
    last = -10.
    for scene in plan["scenes"]:
        fx = scene.get("sfx")
        kind = scene.get("graphic", {}).get("kind")
        if fx is None and plan.get("sound_design") and scene["start"]-last >= 4:
            fx = {"number":"tick", "chapter":"rise", "wipe":"air", "focus":"tick",
                  "stack":"tap", "split":"tap", "bars":"tick"}.get(kind)
        if not fx or fx == "none":
            continue
        for item in (fx if isinstance(fx,list) else [fx])[:8]:
            item = item if isinstance(item,dict) else {"sound":item}
            t = scene["start"] + float(item.get("offset",.06))
            events.append((max(0,t),item))
            last = t
    if not events:
        return False
    rng = np.random.default_rng(77)
    def sample(name):
        t = np.arange(round(sr*.62))/sr
        if name == "tick":
            return np.sin(2*np.pi*1510*t)*np.exp(-96*t)+.25*rng.normal(size=len(t))*np.exp(-187*t)
        if name == "tap":
            return np.sin(2*np.pi*(135*t+1.6*(1-np.exp(-58*t))))*np.exp(-23*t)
        if name == "rise":
            return np.sin(2*np.pi*(280*t+180*t**2))*np.sin(np.pi*t/.62)**3*.33
        if name == "air":
            s = np.convolve(rng.normal(size=len(t)),np.ones(25)/6,mode="same")
            return s*np.exp(-((t-.23)/.116)**2)*.65
        path = vm.resolve(str(name),roots)
        if path.suffix.lower() not in vm.AUDIO_EXT:
            raise vm.VideoError("sfx: tick, tap, rise, air, none или звуковой файл")
        raw = _samples(path, seconds=8, rate=sr, fmt="f32le", timeout=40)
        return np.frombuffer(raw,"<f4").copy()
    # Sparse stereo mix, bounded memory even on a long speech track.
    end = round(plan["total"]*sr)
    with sf.SoundFile(build/"effects.wav","w+",samplerate=sr,channels=2,subtype="PCM_16") as out:
        written = 0
        for t, item in sorted(events,key=lambda e:e[0]):
            pos = round(t*sr)
            if pos>=end:
                continue
            data = sample(item.get("sound","tick"))[:end-pos]
            if not len(data):
                continue
            fade = min(len(data),round(sr*.02))
            data[-fade:] *= np.linspace(1.,0.,fade)
            pan = min(1.,max(-1.,float(item.get("pan",0))))
            vol = min(.4,max(0.,float(item.get("volume",.075))))
            stereo = data[:,None]*vol*np.sqrt([(1-pan)*.5,(1+pan)*.5])
            if pos < written:
                out.seek(pos)
                overlap = min(written-pos,len(stereo))
                stereo[:overlap] += out.read(overlap,always_2d=True)
            out.seek(pos)
            out.write(np.clip(stereo,-1,1))
            written = max(written, pos+len(stereo))
        if written<end:
            out.seek(end-1)
            out.write(np.zeros((1,2)))
    return True
