"""Speech timing, storyboards and playback of saved graphic scenes."""
from __future__ import annotations

import copy
import json
import re
import uuid
from pathlib import Path

import numpy as np

from . import videomake as vm
from .video_cinema import WORLDS
from .video_tableau import PLAYS
ALL_ACTIONS = {**WORLDS, **PLAYS}


def sections(script,limit=110):
    if isinstance(script,list):
        return [s if isinstance(s,dict) else {"voice":str(s)} for s in script if s]
    result=[]
    for phrase in re.split(r"(?<=[.!?…])\s+|\n+",str(script).strip()):
        rest=phrase.strip()
        while len(rest)>limit:
            points=[m.end() for m in re.finditer(r"[,;:—]\s+",rest[:limit]) if m.end()>limit*.42]
            n=points[-1] if points else rest.rfind(" ",0,limit)
            n=n if n>0 else limit
            result.append({"voice":rest[:n].strip()})
            rest=rest[n:].strip()
        if rest:
            if result and len(result[-1]["voice"])<20 and len(result[-1]["voice"])+len(rest)<limit-1:
                result[-1]["voice"]+=" "+rest
            else:
                result.append({"voice":rest})
    return result


def spoken_cues(tl, roots):
    from .video_score import read_cues,decode,envelope,speech_regions,align
    rows=read_cues(tl.get("cues"),roots)
    if not rows and tl.get("transcript"):
        audio=decode(vm.resolve(tl["narration"],roots))
        rows=align(tl["transcript"],speech_regions(envelope(audio)) or [(0,len(audio)/16000)])
    return rows


def direct(original,roots):
    """Resolve explicit worlds in older project files. Never select art from speech keywords."""
    rows = original.get("scenes") or []
    if original.get("directed") or not any(isinstance(s, dict) and s.get("world") for s in rows):
        return original
    tl = copy.deepcopy(original)
    for row in tl["scenes"]:
        world = row.get("world")
        if not world or row.get("src") or row.get("host") or row.get("layers") or row.get("graphic"):
            continue
        if world not in ALL_ACTIONS:
            raise vm.VideoError(f"Не найдено действие из сохранённого проекта: {world}")
        graphic = dict(kind="cinema", world=world, camera=row.get("angle") or "wide",
                       title=row.pop("text", "") or row.pop("caption", ""), anchor=row.get("anchor", ""),
                       seed=11+list(ALL_ACTIONS).index(world))
        if world in PLAYS:
            graphic.update(kind="tableau", play=world)
        if world == "race":
            graphic["values"] = row.get("values", [])
        row["graphic"] = graphic
    tl.setdefault("transition", "cut")
    tl["directed"] = True
    return tl


def _map_stress(text,anchor,total,power):
    """Estimate word onset using cumulative voiced time. No claim of phoneme alignment."""
    normalized=text.casefold().replace("ё","е")
    key=str(anchor).casefold().replace("ё","е")
    pos=normalized.find(key) if key else -1
    if pos<0:
        stops=list(re.finditer(r"\b(?:но|зато|именно|тогда|вместо|поэтому|оказалось|теперь)\b|[,;:—]",normalized))
        pos=stops[-1].end() if stops else int(len(text)*.48)
    fraction=pos/max(1,len(text))
    if power is None or len(power)<10:
        return total*fraction
    threshold=max(.0004,float(np.percentile(power,82))*.12)
    time_map=np.cumsum(.045+np.minimum(1,power/threshold)**2)
    return min(total,float(np.searchsorted(time_map,fraction*time_map[-1]))/50)


def time_shots(tl,plan,spec,build):
    from . import video_score as vs
    if not any(s.get("graphic",{}).get("kind") in ("cinema","tableau") for s in plan["scenes"]):
        return
    prev=""
    origin=0.
    accent_at=-5.
    ledger=[]
    for i,scene in enumerate(plan["scenes"]):
        g=scene.get("graphic",{})
        start=scene["start"]
        dur=scene["duration"]
        row=tl["scenes"][i] if i<len(tl.get("scenes",[])) else {}
        item={"n":i+1, "start":start,"end":round(start+dur,3),"view":g.get("world") or g.get("kind") or scene["type"]}
        ledger.append(item)
        if g.get("kind") not in ("cinema","tableau"):
            prev=""
            continue
        w=g.get("play") or g.get("world") or ("actors" if g.get("actors") else "paths")
        if w!=prev:
            origin=start
        g["epoch"]=round(start-origin,4)
        prev=w
        if w not in ALL_ACTIONS and not g.get("actors"):
            raise vm.VideoError(f"Нет сцены {w}. Варианты: {', '.join(WORLDS)}")
        anchor=str(g.get("anchor") or row.get("anchor") or "")
        text=scene.get("voice_text") or row.get("action") or ""
        trigger=dur*.5
        align="по длительности"
        if scene.get("voice_wav"):
            wav=scene["voice_wav"]
            power=vs.envelope(vs.decode(wav))
            trigger=vm.VOICE_DELAY+_map_stress(text,anchor,scene["voice_dur"],power)
            align="по огибающей речи"
        elif plan.get("cues") and anchor:
            for a,b,phrase in plan["cues"]:
                if b<=start or a>=start+dur or anchor.casefold() not in phrase.casefold():
                    continue
                trigger=a-start+_map_stress(phrase,anchor,b-a,None)
                align="по метке фразы"
                break
        elif text and anchor:
            trigger=_map_stress(text,anchor,dur,None)
        g["hit"]=round(max(.12*dur,min(.84*dur,float(g.get("hit",trigger)))),3)
        if g["kind"]=="cinema" and dur>4.35 and "cut" not in g:
            g["auto_cut"]=True
            g["cut"]=round(max(.32*dur,min(.69*dur,trigger-.075)),3)
        if (plan.get("sound_design") and scene.get("sfx") is None
            and start+g["hit"]-accent_at>5.5 and w in ("experts","layers","memory","lens","queue","silicon")):
            g["timed_fx"]=True
            scene["sfx"]={"sound":"tap" if w!="lens" else "tick","offset":g["hit"],"volume":.047}
            accent_at=start+g["hit"]
        item["view"]=w
        item.update(anchor=anchor,method=align,moment=round(start+g["hit"],3),camera=g.get("camera"),
                    angle_change=g.get("cut"),action=ALL_ACTIONS.get(w,"Постановка по ключам"))
    from .video_continuity import link
    sequences=link(tl,plan)
    if sequences:
        for tick,s in zip(ledger,plan["scenes"]):
            g=s.get("graphic") or {}
            if g.get("sequence_length"):
                tick.update(camera=g.get("camera"),angle_change=g.get("cut"),
                            action_progress=round(g["sequence_offset"]/g["sequence_length"],4),
                            shared_accent=round(s["start"]-g["sequence_offset"]+g["sequence_hit"],3))
        (build/"continuity.json").write_text(json.dumps(sequences,indent=2,ensure_ascii=False),encoding="utf-8")
    (build/"direction.json").write_text(json.dumps(ledger,indent=2,ensure_ascii=False),encoding="utf-8")


def plan_path(project,tl):
    folder=Path(project)/"build"/"storyboards"
    folder.mkdir(parents=True,exist_ok=True)
    file=folder/f"edit-{uuid.uuid4().hex[:12]}.json"
    file.write_text(json.dumps(tl,ensure_ascii=False,indent=2),encoding="utf-8")
    return file


def outline(tl):
    lines=[]
    for i,row in enumerate(tl.get("scenes",[])):
        g=row.get("graphic") or {}
        if isinstance(g,str):
            g={"kind":g}
        picture=row.get("src") or ("ведущий" if row.get("host") else g.get("world") or g.get("kind") or "титр")
        if row.get("layers"):
            picture = f"{len(row['layers'])} слоёв"
        label=row.get("voice") or row.get("action") or row.get("text") or g.get("title","")
        lines.append(f"{i+1}. {str(label)[:130]} → {picture} {g.get('camera','')} {g.get('anchor','')}")
    return "\n".join(lines[:30])
