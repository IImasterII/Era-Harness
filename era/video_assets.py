"""Compatibility reader for previously saved scene references."""
from __future__ import annotations

import json
import re
from pathlib import Path

from .videomake import VideoError

ROOT=Path(__file__).resolve().parent.parent/"assets"/"video"


def read(key):
    key=str(key).strip().lower()
    if not re.fullmatch(r"[a-z0-9_-]+/[a-z0-9_-]+",key):
        raise VideoError("Неверный путь к сохранённому материалу")
    path=(ROOT/(key+".json")).resolve()
    if not path.is_file() or not path.is_relative_to(ROOT.resolve()):
        raise VideoError(f"В проекте отсутствует материал {key}.")
    return json.loads(path.read_text(encoding="utf-8-sig"))


def merge(template,overrides):
    result=dict(template)
    for k,v in overrides.items():
        if isinstance(v,dict) and isinstance(result.get(k),dict):
            result[k]=merge(result[k],v)
        else:
            result[k]=v
    return result


def scene(item):
    if isinstance(item,str):
        item={"asset_id":item}
    if not isinstance(item,dict) or not item.get("asset_id"):
        return item
    args=dict(item)
    key=args.pop("asset_id")
    asset=read(key)
    if "scene" not in asset:
        raise VideoError("Материал не содержит сцены")
    out=merge(asset["scene"],args)
    if asset.get("requires")=="src" and not (out.get("src") or out.get("host")):
        raise VideoError(f"{key} требует src или host:true")
    if args.get("anchor") and out.get("graphic"):
        out["graphic"]["anchor"]=args["anchor"]
    if args.get("angle") and out.get("graphic"):
        out["graphic"]["camera"]=args["angle"]
    return out


def expand(tl):
    tl=dict(tl)
    if tl.get("template"):
        data=read(tl.pop("template"))
        if "timeline" not in data:
            raise VideoError("Материал не содержит монтажного плана")
        tl=merge(data["timeline"],tl)
    for k in ("scenes","inserts"):
        if isinstance(tl.get(k),list):
            tl[k]=[scene(s) for s in tl[k]]
    return tl
