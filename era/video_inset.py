"""Independent, silent picture-in-picture video track for presentations."""
from __future__ import annotations

import math
from pathlib import Path

from . import videomake as vm


def resolve_inset(scene, common, master, roots):
    value = scene.get("pip",common)
    if not value:
        return None
    if isinstance(value,str):
        value={"src":value}
    if value is True:
        value={"src":"host"}
    if not isinstance(value,dict):
        raise vm.VideoError("pip: укажи объект с src, host или false")
    src = str(value.get("src","host"))
    host = src=="host"
    if host and scene.get("host"):
        return None
    if host and not master:
        raise vm.VideoError("pip host требует narration-видео")
    path = Path(master) if host else vm.resolve(src,roots)
    if path.suffix.lower() not in vm.VIDEO_EXT|vm.IMAGE_EXT:
        raise vm.VideoError("Вставка в окне требует видео или изображения")
    return dict(value,src=str(path.resolve()),sync=host or bool(value.get("sync")))


def composite(target,scene,plan,spec):
    pip = scene["inset"]
    src = Path(pip["src"])
    video = src.suffix.lower() in vm.VIDEO_EXT
    w,h,fps = spec["w"],spec["h"],spec["fps"]
    left,right,top,bottom = spec["safe"]
    u = min(w,h)
    margin = max(6,round(u*.023))
    edge = max(2,round(u*.004))
    ratio = {"wide":16/9,"square":1,"portrait":.8,"circle":1}.get(pip.get("shape"),1)
    width = max(48,round((w-left-right)*min(.55,max(.13,float(pip.get("width",.235))))))
    height = min(round(width/ratio),round((h-top-bottom)*.38))
    iw,ih = 2*round(height*ratio/2),2*round(height/2)
    corner = str(pip.get("corner","tr")).lower()
    x = left+margin if corner.endswith("l") else w-right-iw-margin
    reserve = round(spec["sub"]*2.7) if plan["subtitles"] else 0
    y = max(top+margin,h-bottom-ih-margin-reserve) if corner.startswith("b") else top+margin
    start = max(0.,float(pip.get("delay",0)))
    span = min(scene["duration"]-start,float(pip.get("duration",scene["duration"])))
    if span<=0:
        return
    offset = max(0.,float(pip.get("offset",0))+(scene["start"]+start if pip["sync"] else 0))
    source = (["-ss",f"{offset:.6f}"] if video else ["-loop","1","-framerate",str(fps)])
    fx,fy = pip.get("focus",[.5,.5])
    fx,fy = min(1.,max(0.,float(fx))),min(1.,max(0.,float(fy)))
    chain = (f"[1:v]fps={fps},scale={iw}:{ih}:force_original_aspect_ratio=increase:"
             f"force_divisible_by=2,crop={iw}:{ih}:(iw-ow)*{fx:.4f}:(ih-oh)*{fy:.4f},setsar=1,format=rgba,")
    if pip.get("shape")=="circle":
        # Explicit alpha mask in a separate gray branch, composited before the final grade.
        chain += (f"split=2[portrait][matte];[matte]format=gray,"
                  f"geq=lum='clip(({iw/2} - hypot(X-W/2,Y-H/2))*255,0,255)'[alpha];"
                  "[portrait][alpha]alphamerge,format=rgba,")
    else:
        chain += f"drawbox=x=0:y=0:w=iw:h=ih:color=white@0.74:t={edge},"
    fade = min(.16,span/4)
    if pip.get("fade",True):
        chain += (f"fade=t=in:st=0:d={fade:.4f}:alpha=1,"
                  f"fade=t=out:st={span-fade:.4f}:d={fade:.4f}:alpha=1,")
    chain += (f"setpts=PTS-STARTPTS+{start:.5f}/TB[badge];"
              f"[0:v][badge]overlay=x={x}:y={y}:eof_action=pass:repeatlast=0:"
              f"enable='between(t,{start:.6f},{start+span:.6f})',format=yuv420p[out]")
    staged=target.with_suffix(".inset.mp4")
    vm._ff(["-i",target.name,*source,"-t",f"{span:.6f}","-i",str(src),
            "-filter_complex",chain,"-map","[out]","-an",*vm.INTER,staged.name],target.parent)
    staged.replace(target)
