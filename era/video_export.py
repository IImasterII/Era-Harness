"""Frozen project exports, processed by era.worker without a chat session turn."""
from __future__ import annotations

import json
from copy import deepcopy
import shutil
import uuid
from pathlib import Path

from . import config, jobqueue, jobs, runtime, video_release, videomake, videomode, workmode


def enqueue(args,brain=None):
    mode, project = workmode.current_project(create=True)
    if project is None or getattr(mode,"id","") != "video":
        raise ValueError("Сначала включи режим монтажа")
    return schedule(project, args, brain=brain)


def schedule(project, args, brain=None):
    root = Path(jobs.normalize_cwd(str(project)))
    tl = videomode.expand_timeline(args.get("timeline"), root)
    from . import video_writer
    tl = video_writer.edit(brain,tl,videomode._folders(root),root)
    formats = list(dict.fromkeys(args.get("formats") or [tl.get("preset","wide")]))
    if not 1<=len(formats)<=6 or any(p not in videomode._presets() for p in formats):
        raise ValueError("Укажи форматы из video_preset")
    if tl.get("film"):
        aspect=tl["film"]["W"]/tl["film"]["H"]
        for p in formats:
            sizes=videomode._spec(p)
            if abs(sizes["w"]/sizes["h"]-aspect)>.01:
                raise ValueError("Для другого соотношения сторон создай отдельную авторскую постановку")
    base = videomode._name(args.get("name") or "release")
    store = jobs.store()
    q = jobqueue.options(store,args)
    prefix = f"{base[:35]}_{uuid.uuid4().hex[:12]}"
    tl, inputs = video_release.freeze(tl, videomode._folders(root))
    payload = dict(timeline=tl,formats=formats,prefix=prefix,inputs=inputs)
    if len(json.dumps(payload))>4_000_000:
        raise ValueError("Слишком большой монтажный лист. Вынеси субтитры в файл.")
    return store.create(f"Монтаж · {base} · {', '.join(formats)}",kind="render",cwd=str(root),
                        meta={"dispatch":q,"backend":"render","export":payload})


def tool(args,brain=None):
    try:
        job = enqueue(args,brain=brain)
        return (f"Рендер в очереди · {job['id']}. Статус и папка доступны в «Задачах». "
                "До завершения не объявляй ролик готовым. Не удаляй исходники.")
    except Exception as exc:
        return f"ошибка очереди экспорта: {str(exc)[:280]}"


def execute(store, job, session):
    jid = job["id"]
    root = Path(jobs.normalize_cwd(job["cwd"]))
    payload = job["meta"]["export"]
    formats = payload["formats"]
    name = videomode._name(payload["prefix"])
    out = video_release.directory(root, "out")
    build = video_release.directory(root, "build", name)
    done = dict(job["meta"].get("rendered") or {})
    roots = videomode._folders(root)
    key = video_release.fingerprint(dict(job=jid, plan=payload))
    video_release.verify(payload.get("inputs", ()), roots)
    plan = [{"text":f"Экспорт {p}", "status":"pending"} for p in formats]
    voice_bank = {}
    speaker = None
    def speak(text,path):
        nonlocal speaker
        if text in voice_bank:
            wav, duration = voice_bank[text]
            if wav != path:
                shutil.copyfile(wav,path)
            return duration
        if speaker is None:
            speaker = videomode._speaker()
        if speaker is not None:
            duration = speaker(text,path)
            if duration and Path(path).exists():
                voice_bank[text] = (path,duration)
            return duration
        return None

    for idx, fmt in enumerate(formats):
        if fmt not in videomode._presets():
            raise ValueError("Неизвестный формат")
        if store.cancelled(jid):
            return ""
        if video_release.intact(build,fmt,done.get(fmt),key):
            plan[idx]["status"]="done"
            store.set_plan(jid,plan)
            continue
        plan[idx]["status"]="in_progress"
        store.set_plan(jid,plan)
        directory = video_release.directory(build, fmt + "-" + uuid.uuid4().hex[:8])
        def stage(text):
            runtime.checkpoint()
            if store.cancelled(jid):
                raise runtime.Cancelled("Монтаж остановлен")
            status = f"{idx+1}/{len(formats)} · {fmt} · {text}"
            store.set_progress(jid,status)
            session.append("render/stage",text=status)
        stage("подготовка")
        tl = dict(deepcopy(payload["timeline"]),preset=fmt)
        wants_voice = tl.get("voice") or any(s.get("voice") for s in tl.get("scenes",[]))
        video = directory/"render.mp4"
        from . import video_studio
        voice = speak if wants_voice and not tl.get("narration") else None
        if tl.get("production"):
            voice = video_studio.produce(tl,root,roots,directory,stage,lambda: store.cancelled(jid))
        report = videomake.render(tl,videomode._spec(fmt),out=video,build=directory,
                roots=roots,voice=voice,
                music_folders=roots,cache=Path(config.CACHE_DIR),on_stage=stage)
        if store.cancelled(jid):
            return ""
        if tl.get("production") or tl.get("film"):
            stage("проверка файла до публикации")
            video_studio.review(tl, report, directory, vision_enabled=False,
                                destination=out/name/f"{fmt}.mp4")
        else:
            stage("проверка изображения и звука")
            check = videomake.check(video, directory)
            if abs(check["duration"] - report["duration"]) > max(.15, 2/report["fps"]):
                raise ValueError("После сборки длительность не соответствует монтажному листу")
            report["warnings"] = list(dict.fromkeys([*report["warnings"], *check["warnings"]]))
            check["path"] = f"{fmt}.mp4"
            (directory / "quality.json").write_text(json.dumps(check,ensure_ascii=False,indent=2),encoding="utf-8")
        done[fmt] = video_release.record(directory, fmt, report, key)
        store.set_meta(jid,"rendered",done)
        plan[idx]["status"]="done"
        store.set_plan(jid,plan)
    return video_release.deliver(store, job, build, out, formats, done, key, roots)



def _active():
    mode, root = workmode.current_project(create=False)
    if getattr(mode,"id",None)!="video" or not root:
        raise ValueError("Открой проект монтажа")
    return Path(jobs.normalize_cwd(str(root)))


def _plans(root):
    import hashlib
    build = root/"build"
    paths = [p for glob in ("*/timeline.json","*/*/timeline.json","storyboards/edit-*.json") for p in build.glob(glob)
             if p.is_file() and p.resolve().is_relative_to(root.resolve())]
    for p in sorted(paths,key=lambda p:p.stat().st_mtime,reverse=True)[:50]:
        key = hashlib.sha256(f"{p}:{p.stat().st_mtime_ns}".encode()).hexdigest()[:20]
        yield key,p


def editor(action, data):
    from datetime import datetime
    from . import video_board as board
    root = _active()
    plans = dict(_plans(root))
    if action=="list":
        return {"items":[{"id":key,"name":("Раскадровка · "+p.stem[-6:] if p.name!="timeline.json" else str(p.parent.relative_to(root/"build"))),
                   "date":datetime.fromtimestamp(p.stat().st_mtime).strftime("%d.%m %H:%M")}
                  for key,p in plans.items()]}
    if data["id"] not in plans:
        raise ValueError("Проект или версия изменились. Открой монтаж заново.")
    path = plans[data["id"]]
    record = board.read(path)
    if action=="sketch":
        return board.sketch(record,data,root)
    tl = record["timeline"]
    raw = tl.get("scenes",[])
    if action=="open":
        scenes = []
        for i,s in enumerate(raw):
            g = s.get("graphic") or {}
            g = g if isinstance(g,dict) else {"kind":g}
            fields = {}
            if s.get("layers"):
                if not (s.get("src") or s.get("host")):
                    fields["background"] = s.get("background") or "#000000"
                fields.update({f"layer_{n}":layer["text"] for n,layer in enumerate(s["layers"]) if "text" in layer})
                g = {"kind":"Слои"}
            elif g:
                fields.update(title=g.get("title") or s.get("text") or s.get("caption",""),
                              detail=g.get("detail",""))
            elif s.get("text"):
                fields["text"]=s["text"]
            else:
                fields["caption"]=s.get("caption","")
            if not tl.get("narration") and not s.get("audio"):
                fields["voice"]=s.get("voice") or record["scenes"][i].get("voice_text","")
            scene = record["scenes"][i]
            if tl.get("film"):
                fields.pop("text",None)
                g={"kind":"Авторская графика"}
            scenes.append(dict(director=board.details(record,i),start=scene["start"],duration=scene["duration"],fields=fields,
                               kind=g.get("kind") or ("Ведущий" if s.get("host") else
                                    Path(s.get("src") or "Титр").name)))
        return {"items":scenes,"estimated":record.get("estimated",False),
                "angles":board.ANGLES,"length":record["total"],"style":tl.get("style","quasar"),
                "preset":tl.get("preset","wide"),"subtitles":bool(tl.get("subtitles",tl.get("narration")
                    or any(s.get("voice_text") for s in record["scenes"]))),
                "speech":bool(tl.get("narration") or any(s.get("audio") for s in raw))}
    if action not in ("queue","save"):
        raise ValueError("Неизвестная команда экспорта")
    # Freeze implicit top-level voice lines before editing an individual line.
    if tl.get("voice"):
        for i,s in enumerate(raw):
            s["voice"] = record["scenes"][i].get("voice_text","")
        tl.pop("voice")
    for item in data.get("changes",[]):
        i = int(item["index"])
        if not 0<=i<len(raw):
            raise ValueError("Нет сцены")
        s = raw[i]
        board.change(s,item["fields"])
        for field,value in item["fields"].items():
            if field=="text" and item["fields"].get("world"):
                continue
            value = str(value).strip()[:300]
            if field in ("title","detail") and s.get("graphic"):
                if isinstance(s["graphic"],str):
                    s["graphic"] = {"kind":s["graphic"]}
                s["graphic"][field] = value
                if field=="title":
                    s.pop("text",None)
                    s.pop("caption",None)
            elif field in ("caption","text") or field=="voice" and not (tl.get("narration") or s.get("audio")):
                s[field]=value
    tl["subtitles"] = bool(data["subtitles"])
    if action=="save":
        from .video_director import plan_path
        saved=plan_path(root,tl)
        return {"saved":saved.name}
    if not data.get("formats"):
        raise ValueError("Выбери формат")
    job = schedule(root,{"timeline":tl,"formats":data["formats"],"name":path.parent.relative_to(
        root/"build").parts[0]})
    return {"job":job["id"]}
