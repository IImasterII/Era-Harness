"""Coordinate neighbouring camera takes on one action rather than replaying its opening."""
from __future__ import annotations

from collections import defaultdict


def _identity(scene):
    g=scene.get("graphic") or {}
    if g.get("restart") or g.get("actors") or g.get("kind") not in ("cinema","tableau"):
        return None
    world=g.get("play") or g.get("world")
    if not world:
        return None
    return (world,str(g.get("values","")),g.get("style"),g.get("accent"))


def _link(group,plan):
    first=group[0]
    last=group[-1]
    total=last["start"]+last["duration"]-first["start"]
    if len(group)<2 or total<=0:
        return
    # Keep one action clock on both sides of any edit, including overlapped frames.
    # A local anchor moves the middle of the action to the closest central cue.
    points=[]
    for scene in group:
        g=scene["graphic"]
        rel=scene["start"]-first["start"]
        if g.get("anchor"):
            points.append(rel+g.get("hit",scene["duration"]*.5))
    center=min(points,key=lambda x:abs(x-total*.5)) if points else total*.5
    center=max(.29*total,min(.71*total,center))
    world=_identity(first)[0]
    start_seed=first["graphic"].get("seed",11)
    reserved=set()
    previous=None
    for ix,s in enumerate(group):
        g=s["graphic"]
        offset=s["start"]-first["start"]
        g.update(sequence_offset=round(offset,4),sequence_length=round(total,4),
                 sequence_hit=round(center,4),seed=start_seed)
        if g.get("auto_angle"):
            # Start on a detail if the viewer can still identify it, reveal the whole on resolution.
            if g.get("kind")=="tableau":
                g["camera"]="wide"
            elif ix==len(group)-1:
                g["camera"]="pull" if previous!="pull" else "wide"
            elif ix==0 and world in {"rotor","drive","silicon","print","layers"}:
                g["camera"]="macro"
            elif ix==0:
                g["camera"]="wide"
            else:
                g["camera"]="follow" if previous!="follow" else "profile"
            if g.get("auto_cut"):
                g["cut"]=0
        previous=g.get("camera")
        for field in ("title","detail"):
            label=str(g.get(field) or "").lower().strip()
            if label and label in reserved:
                g[field]=""
            if label:
                reserved.add(label)
        if g.get("kind")=="tableau":
            g["rail"]="pull" if first["graphic"].get("auto_angle") else first["graphic"].get("camera")
        if g.get("timed_fx"):
            if not (offset<=center<offset+s["duration"]):
                s["sfx"]=None
            elif isinstance(s.get("sfx"),dict):
                s["sfx"]["offset"]=round(center-offset,3)
    return dict(first=first["index"],last=last["index"],world=world,
                start=first["start"],duration=round(total,3),accent=round(first["start"]+center,3))


def link(tl,plan):
    if tl.get("direction")=="exact" and not tl.get("continuity"):
        return []
    if tl.get("continuity") is False:
        return []
    runs=[]
    group=[]
    raw=tl.get("scenes",[])
    for i,scene in enumerate(plan["scenes"]):
        identity=_identity(scene)
        locked=i<len(raw) and raw[i].get("lock")
        if group and (identity!=_identity(group[0]) or locked or scene.get("chapter")):
            runs.append(group)
            group=[]
        if identity and not locked:
            group.append(scene)
    if group:
        runs.append(group)
    return [result for rows in runs if (result:=_link(rows,plan))]


def action_time(g,t,duration):
    elapsed=t+float(g.get("sequence_offset",0))
    total=float(g.get("sequence_length",duration))
    center=float(g.get("sequence_hit",g.get("hit",total*.5)))
    center=min(total-.001,max(.001,center))
    q=.5*elapsed/center if elapsed<=center else .5+.5*(elapsed-center)/(total-center)
    return max(0.,min(1.,q))
