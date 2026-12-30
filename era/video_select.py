"""Non-destructive, transcript-based selections. Source time is never overwritten."""
from __future__ import annotations

import json
import math
import uuid
from pathlib import Path

from . import jobs, videomake as vm, video_score as score, workmode


def ranges(args, cues, duration, regions):
    """Select explicit time spans, inclusive cue ranges or remove long quiet gaps."""
    by_cue, by_time = args.get("phrases"),args.get("keep")
    if by_cue and by_time:
        raise vm.VideoError("Используй либо phrases, либо keep")
    spans = []
    if by_cue:
        pad = min(.7,max(0.,float(args.get("handles",.12))))
        for pair in by_cue:
            first,last = map(int,pair)
            if not 1<=first<=last<=len(cues):
                raise vm.VideoError(f"Фразы {first}–{last} вне карты")
            a,b = cues[first-1][0],cues[last-1][1]
            left = max(0,a-pad,cues[first-2][1] if first>1 else 0)
            right = min(duration,b+pad,cues[last][0] if last<len(cues) else duration)
            spans.append((min(left,a),max(right,b)))
    elif by_time:
        spans = [(score.seconds(a),score.seconds(b)) for a,b in by_time]
    elif args.get("pause") is not None:
        spans = [(0.,duration)]
    else:
        raise vm.VideoError("Укажи диапазоны phrases или keep либо целевую паузу pause")
    merged = []
    for a,b in spans:
        if not (0<=a<b<=duration+.1):
            raise vm.VideoError(f"Диапазон {a:.2f}–{b:.2f} вне записи {duration:.2f} с")
        if merged and a<merged[-1][0]:
            raise vm.VideoError("Отрезки должны идти в порядке исходной записи")
        if merged and a<=merged[-1][1]+.025:
            a,b = merged[-1][0],max(merged[-1][1],b)
            merged.pop()
        merged.append((a,min(duration,b)))
    if args.get("pause") is None:
        return merged
    if not regions:
        raise vm.VideoError("Нет уверенных интервалов звука. Используй keep.")
    pause = min(3.,max(.24,float(args["pause"])))
    threshold = max(pause+.35,float(args.get("threshold",1.25)))
    gaps = [(b+pause/2,c-pause/2) for (_,b),(c,_) in zip(regions,regions[1:])
            if c-b>threshold and not any(x<b+.5*(c-b)<y for x,y,_ in cues)]
    result = []
    for a,b in merged:
        cursor = a
        for left,right in gaps:
            if left-cursor>.25 and b-right>.25:
                result.append((cursor,left))
                cursor=right
        result.append((cursor,b))
    return result


def remap(spans,cues):
    elapsed, output, cuts, warnings = 0.,[],[],[]
    for start,end in spans:
        cuts.append({"source":[start,end],"at":round(elapsed,4)})
        for a,b,text in cues:
            overlap = min(b,end)-max(start,a)
            if overlap<=.015:
                continue
            if overlap < b-a-.09:
                warnings.append(f"Стык захватывает часть фразы на {a:.2f} с")
            if overlap >= (b-a)*.49:
                output.append([round(elapsed+max(0.,a-start),3),
                               round(elapsed+min(end,b)-start,3),text])
        elapsed += end-start
    return dict(duration=round(elapsed,4),cuts=cuts,cues=output,warnings=warnings)


def compile_segment(path, dest, has_video, a, b, fps):
    seconds = b-a
    # Seek once per piece. A uniform frame grid and PCM avoid AAC padding at each join.
    args = ["-ss",f"{a:.7f}","-i",str(path)]
    if has_video:
        args += ["-map","0:v:0","-vf",
            f"fps={fps},scale=trunc(iw/2)*2:trunc(ih/2)*2,tpad=stop_mode=clone:stop_duration=0.1",
            *vm.INTER]
    else:
        args += ["-vn"]
    audio = ("aresample=48000:async=1:first_pts=0,"
             f"apad=whole_dur={seconds:.6f},atrim=duration={seconds:.6f},"
             f"afade=t=in:d=0.006,afade=t=out:st={max(0,seconds-.008):.6f}:d=0.008")
    vm._ff([*args,"-map","0:a:0","-af",audio,"-ar","48000","-ac","2",
            "-c:a","pcm_s16le","-t",f"{seconds:.7f}",dest.name],dest.parent)


def select(args):
    from .videomode import _folders
    mode,root = workmode.current_project(create=True)
    if not root or not mode or mode.id!="video":
        raise vm.VideoError("Включи режим видео")
    roots = _folders(root)
    src = vm.resolve(args["src"],roots).resolve()
    info = vm.probe(src)
    if not info["audio"] or not 0<info["dur"]<=3600:
        raise vm.VideoError("Нужна запись с речью до часа")
    video = info["kind"]=="video"
    cues = score.read_cues(args.get("cues"),roots)
    regions = score.speech_regions(score.envelope(score.decode(src))) if args.get("pause") is not None else []
    spans = ranges(args,cues,info["dur"],regions)
    fps = max(12,min(60,round(info.get("fps") or 30)))
    if video:
        spans = [(round(a*fps)/fps,round(b*fps)/fps) for a,b in spans]
    if not spans or len(spans)>120 or any(b-a<.08 for a,b in spans):
        raise vm.VideoError("Нужно от 1 до 120 отрезков длительностью от 0,08 с")
    doc = remap(spans,cues)
    doc.update(source=str(src),source_duration=info["dur"])
    name = "select_"+uuid.uuid4().hex[:12]
    folder = Path(jobs.normalize_cwd(str(root/"build"/"selections"/name)))
    folder.mkdir(parents=True)
    target = folder/(name+(".mp4" if video else ".wav"))
    pieces = []
    try:
        for i,(a,b) in enumerate(spans):
            dest = folder/f"part{i:03d}.mkv"
            pieces.append(dest)
            compile_segment(src,dest,video,a,b,fps)
        (folder/"pieces.txt").write_text("".join(
            f"file '{p.name}'\nduration {b-a:.7f}\n" for p,(a,b) in zip(pieces,spans)),encoding="ascii")
        output = ["-c:v","copy","-c:a","aac","-b:a","224k","-movflags","+faststart"] if video else [
                  "-vn","-c:a","pcm_s16le"]
        vm._ff(["-f","concat","-safe","1","-i","pieces.txt",*output,target.name],folder)
    finally:
        for f in pieces:
            f.unlink(missing_ok=True)
    doc["src"]=str(target)
    manifest = target.with_suffix(".json")
    manifest.write_text(json.dumps(doc,ensure_ascii=False,indent=2),encoding="utf-8")
    return (f"Собрано {len(spans)} отрезков, {doc['duration']:.2f} с из {info['dur']:.2f} с. "
            f"Для video_make укажи narration={target}, cues={manifest}. "
            "Отсчёт времени и номера фраз теперь по новой карте.\n"+
            "\n".join(f"{i}. {a:.2f}–{b:.2f} {text}" for i,(a,b,text) in enumerate(doc["cues"][:30],1))
            +"\n"+"\n".join(doc["warnings"][:5]))


def tool(args):
    try:
        return select(args)
    except Exception as exc:
        return f"ошибка отбора записи: {str(exc)[:360]}"
