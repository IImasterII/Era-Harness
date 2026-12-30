"""Read-only storyboard projection for the panel and local frame sketches on demand."""
from __future__ import annotations

import base64
import io
import json
from pathlib import Path

from PIL import Image

from . import videomake as vm
from .video_cinema import CAMERAS,WORLDS,Stage
from .video_tableau import PLAYS,Tableau
from .video_director import ALL_ACTIONS

ROLES={"question":"Завязка","setup":"Контекст","cause":"Причина","turn":"Поворот",
       "proof":"Наблюдение","payoff":"Развязка"}
ANGLES={"macro":"Деталь","push":"Приближение","pull":"Отъезд","overhead":"Сверху",
        "profile":"В профиль","reverse":"Обратный","wide":"Общий","follow":"Сопровождение"}


def read(path):
    data=json.loads(Path(path).read_text(encoding="utf-8-sig"))
    if "timeline" in data:
        return data
    rows=data.get("scenes",[])
    estimate=[]
    cursor=0.
    cues=data.get("cues") if isinstance(data.get("cues"),list) else []
    for i,s in enumerate(rows):
        if "at" in s:
            from .video_score import seconds
            cursor=seconds(s["at"])
        elif s.get("cue") and cues:
            c=cues[int(s["cue"])-1]
            cursor=float(c.get("start")) if isinstance(c,dict) else float(c[0])
        if i:
            estimate[-1]["duration"]=max(.05,cursor-estimate[-1]["start"])
        voice=str(s.get("voice",""))
        duration=float(s.get("duration") or (max(1.55,len(voice.split())/2.1+.36) if voice else 3.6))
        estimate.append({"start":cursor,"duration":duration,"voice_text":voice})
        cursor+=duration
    if cues and estimate:
        last=cues[-1]
        end=float(last["end"] if isinstance(last,dict) else last[1])
        if end>estimate[-1]["start"]:
            cursor=end
            estimate[-1]["duration"]=cursor-estimate[-1]["start"]
    return dict(timeline=data,scenes=estimate,total=cursor,estimated=True)


def details(record,idx):
    tl=record["timeline"]
    row=tl["scenes"][idx]
    if tl.get("film"):
        number,art=next((n,c) for n,c in reversed(list(enumerate(tl["film"]["chapters"],1)))
                        if c["first"]<=idx+1)
        return dict(role=f"Глава {number} · {art['name']}",description=art["design"],world=None,
                    action=row.get("action",""),movable=False,art=False,anchor="",angle="",hit=None)
    g=row.get("graphic") or {}
    g=g if isinstance(g,dict) else {"kind":g}
    edit=tl.get("edit_sheet") or []
    shot=edit[idx] if idx<len(edit) else {}
    runtime=record["scenes"][idx].get("graphic") or {}
    world=g.get("play") or g.get("world")
    can_stage=bool(g.get("kind") in ("cinema","tableau") and not row.get("lock"))
    info=dict(role=ROLES.get(shot.get("role"),""),description=shot.get("action") or
              ALL_ACTIONS.get(world) or row.get("action",""),world=world,
              action=ALL_ACTIONS.get(world,""),movable=can_stage,
              art=g.get("kind") in ("cinema","tableau"), layers=bool(row.get("layers")), anchor=g.get("anchor",""),
              angle=g.get("camera","push"),hit=runtime.get("hit"))
    return info


def change(row,fields):
    if row.get("layers"):
        from .video_layers import _color
        for field,value in fields.items():
            if field == "background":
                _color(value)
                row["background"] = value
            elif field.startswith("layer_"):
                idx = int(field[6:])
                if not 0 <= idx < len(row["layers"]) or "text" not in row["layers"][idx]:
                    raise ValueError("Нет текстового слоя")
                text = str(value).strip()
                if not text or len(text) > 600:
                    raise ValueError("Нужен текст слоя до 600 знаков")
                row["layers"][idx]["text"] = text
        return
    old=row.get("graphic") or {}
    if isinstance(old,str):
        old={"kind":old}
    if row.get("lock") or row.get("host") or row.get("src"):
        return
    world=fields.get("world")
    if world and world in ALL_ACTIONS and world!="race":
        old={"kind":"tableau" if world in PLAYS else "cinema","world":world,
             "title":str(old.get("title") or row.get("text") or row.get("caption") or "")[:45],
             "detail":str(old.get("detail") or "")[:64],
             "anchor":old.get("anchor",""),"camera":old.get("camera","push")}
        if world in PLAYS:
            old["play"]=world
        row["world"]=world
        row["staging"]=ALL_ACTIONS[world]
        row.pop("text",None)
        row.pop("caption",None)
        row["graphic"]=old
    if old.get("kind") not in ("cinema","tableau"):
        return
    for k in ("title","detail","anchor"):
        if k in fields:
            old[k]=str(fields[k])[:75]
    if "text" in fields:
        old["title"]=str(fields["text"])[:45]
    if fields.get("angle") in CAMERAS:
        old["camera"]=fields["angle"]
        old["auto_angle"]=False
    if any(k in fields for k in ("voice","anchor","world")):
        old.pop("hit",None)
        old.pop("cut",None)
        row["anchor"]=old.get("anchor","")


def sketch(record,data,root):
    import copy
    from . import videomode
    i=int(data["index"])
    tl=record["timeline"]
    row=copy.deepcopy(tl["scenes"][i])
    fields=data.get("fields") or {}
    change(row,fields)
    g=row.get("graphic") or {}
    if not row.get("layers") and (not isinstance(g,dict) or g.get("kind") not in ("cinema","tableau")):
        raise ValueError("Для эскиза выбери рисуемую сцену")
    spec=videomode._spec(tl.get("preset") or "wide").copy()
    factor=432/max(spec["w"],spec["h"])
    for k in ("w","h","sub","title","caption"):
        spec[k]=2*round(spec[k]*factor/2)
    spec["safe"]=[round(x*factor) for x in spec["safe"]]
    runtime=record["scenes"][i]
    duration=runtime["duration"]
    voice=str(fields.get("voice") or row.get("voice") or row.get("action") or "")
    anchor=g.get("anchor") or ""
    if not any(k in fields for k in ("world","anchor","voice")):
        g.update({k:v for k,v in (runtime.get("graphic") or {}).items() if k in ("hit","cut","epoch","sequence_offset","sequence_length","sequence_hit","rail","seed")})
    if anchor and "hit" not in g and anchor.lower() in voice.lower():
        g["hit"]=duration*max(.12,min(.84,voice.lower().find(anchor.lower())/max(1,len(voice))))
    scene=dict(graphic=g,duration=duration,index=i+1,start=runtime["start"])
    context={"subtitles":bool(data.get("subtitles",True)),"style":data.get("style") or "quasar",
             "accent":tl.get("accent")}
    if row.get("layers"):
        from .video_layers import Canvas
        stage = Canvas(dict(row,index=i+1),spec)
    else:
        stage=(Tableau(scene,spec,context,videomode._folders(root)) if g["kind"]=="tableau"
               else Stage(scene,spec,context))
    hit=float(g.get("hit",duration*.5))
    result=[]
    for t in (duration*.055,hit,duration*.948):
        buf=io.BytesIO()
        stage.frame(t).convert("RGB").save(buf,format="JPEG",quality=86)
        result.append(dict(image="data:image/jpeg;base64,"+base64.b64encode(buf.getvalue()).decode("ascii"),
                           time=round(runtime["start"]+t,2)))
    return {"frames":result}
