"""Low-resolution offline shot logging. Detects edits and activity, not objects or identities."""
from __future__ import annotations

import hashlib
import json
import math
import subprocess
from pathlib import Path

import numpy as np
from PIL import Image,ImageDraw

from . import videomake as vm

FPS=4
W,H=144,84


def _read(src,start,span):
    cmd=[vm.FFMPEG,"-nostdin","-v","error","-ss",f"{start:.4f}","-i",str(src),
         "-t",f"{span:.4f}","-an","-sn","-vf",f"fps={FPS},scale={W}:{H}:flags=area,format=gray",
         "-f","rawvideo","pipe:1"]
    proc=subprocess.run(cmd,capture_output=True,timeout=240)
    if proc.returncode:
        raise vm.VideoError(f"Файл {src.name} не декодируется")
    count=len(proc.stdout)//(W*H)
    if count<2:
        raise vm.VideoError("Нужен клип длиннее половины секунды")
    return np.frombuffer(proc.stdout,dtype=np.uint8,count=count*W*H).reshape(count,H,W)


def _events(frames):
    count=len(frames)
    brightness=frames.mean(axis=(1,2))
    texture=np.zeros(count)
    contrast=np.zeros(count)
    movement=np.zeros(count)
    discontinuity=np.zeros(count)
    focus=np.ones((count,2))*.5
    noise=np.zeros(count)
    prev=hist=None
    yy,xx=np.mgrid[0:H,0:W]
    center_bias=np.exp(-1.4*((xx/W-.5)**2+(yy/H-.5)**2))
    for j,f in enumerate(frames):
        a=f.astype(np.float32)
        h=np.bincount((f>>4).ravel(),minlength=16)/(H*W)
        contrast[j]=a.std()
        gx,gy=np.gradient(a)
        edges=np.abs(gx)+np.abs(gy)
        texture[j]=edges.mean()
        delta=0.
        if j:
            change=np.abs(a-prev)
            delta=np.maximum(0.,change-float(change.mean())*.8-4.)
            movement[j]=float(change.mean())/255
            histdiff=np.abs(h-hist).sum()*.5
            discontinuity[j]=histdiff*.55+movement[j]*.98
            noise[j]=np.mean(change>48)
        weight=(edges*.36+delta)*center_bias
        # Ignore bars, subtitles and compression noise close to the frame boundary.
        weight[:4]=0
        weight[-11:]=0
        weight[:,:4]=0
        weight[:,-4:]=0
        total=weight.sum()
        if total>1800:
            focus[j]=[(weight*xx).sum()/W/total,(weight*yy).sum()/H/total]
        prev,hist=a,h
    median=np.median(discontinuity)
    threshold=max(.22,float(median)*2.8)
    cuts=[0]
    for i in range(2,count-2):
        peak=discontinuity[i]
        baseline=max(.045,float(np.median(discontinuity[max(0,i-5):i+5])))
        if peak>threshold and peak>baseline*1.6 and peak>=max(discontinuity[i-1:i+2]) and i-cuts[-1]>2:
            cuts.append(i)
    cuts.append(count)
    return brightness,texture,contrast,movement,focus,noise,cuts


def analyze(src,start=0.,span=180.,desired=3.6):
    info=vm.probe(src)
    if info["kind"]!="video":
        raise vm.VideoError("Нужен видеофайл")
    start=max(0.,float(start))
    span=min(360.,float(span),info["dur"]-start)
    if span<.51:
        raise vm.VideoError("Запрошенный интервал вне клипа")
    frames=_read(src,start,span)
    br,texture,contrast,motion,focus,noise,cuts=_events(frames)
    n=len(frames)
    width=min(12.,max(1.25,float(desired)))
    nominal=round(width*FPS)
    windows=[]
    for a,b in zip(cuts,cuts[1:]):
        if b-a<4 and n>5:
            continue
        size=min(nominal,b-a)
        if size<2:
            continue
        for left in range(a,b-size+1):
            right=left+size
            sl=slice(left,right)
            energy=motion[left+1:right]
            median_energy=float(np.median(energy))
            # Mid-shot action matters more than a cut into the first frame.
            index=int(np.argmax(energy))
            peak=left+1+index
            timing=1-abs((peak-left)/size-.49)
            sharp=min(1.,np.mean(texture[sl])/13)
            levels=min(1.,np.mean(contrast[sl])/38)
            clipped=np.mean((br[sl]<16)|(br[sl]>240))
            shake=np.mean(noise[left+1:right]>.51)
            still=np.mean(energy<.004)
            moving=min(1.,math.sqrt(median_energy/.055))
            score=(.19*sharp+.16*levels+.28*moving+.082*timing+.27*size/nominal
                   -.31*clipped-.14*shake-.12*still)
            x,y=np.median(focus[left+1:right],axis=0)
            windows.append(dict(score=float(score),take=[round(start+left/FPS,3),
                 round(min(start+right/FPS,info["dur"]),3)],focus=[round(float(x),3),round(float(y),3)],
                 peak=round(start+peak/FPS,3),activity="почти статично" if median_energy<.006 else
                   "активное движение" if median_energy>.07 else "умеренное движение",
                 light=int(np.mean(br[sl])),sharpness=round(float(sharp),3),
                 bounds=[round(start+a/FPS,3),round(min(info["dur"],start+b/FPS),3)]))
    selected=[]
    for candidate in sorted(windows,key=lambda c:-c["score"]):
        left,right=candidate["take"]
        if any(min(right,s["take"][1])>max(left,s["take"][0]) for s in selected):
            continue
        candidate["score"]=round(candidate["score"],4)
        selected.append(candidate)
        if len(selected)>=12:
            break
    return dict(src=str(src),start=start,span=span,desired=width,duration=info["dur"],
                cuts=[round(start+i/FPS,3) for i in cuts[1:-1]],shots=selected)


def atlas(report,dest):
    """Three frames from each candidate. Same scale within each row."""
    import io
    from .video_motion import font
    entries=report["shots"][:8]
    if not entries:
        return
    page=Image.new("RGB",(1072,52+len(entries)*220),"#111317")
    d=ImageDraw.Draw(page)
    d.text((22,12),Path(report["src"]).name[:68],font=font(19,"sub"),fill="#eef0f3")
    for j,shot in enumerate(entries):
        a,b=shot["take"]
        y=49+j*220
        d.text((22,y),f"{j+1:02d}     {a:.2f} – {b:.2f} с      {shot['activity']}      пик {shot['peak']:.2f} с",
               font=font(16,"sub"),fill="#d2d7de")
        for i,t in enumerate((a+.04,shot["peak"],max(a,b-.16))):
            proc=subprocess.run([vm.FFMPEG,"-v","error","-nostdin","-ss",f"{t:.3f}","-i",report["src"],
                "-frames:v","1","-vf","scale=340:184:force_original_aspect_ratio=decrease",
                "-f","image2pipe","-c:v","mjpeg","pipe:1"],capture_output=True,timeout=35)
            if proc.returncode or not proc.stdout:
                continue
            with Image.open(io.BytesIO(proc.stdout)) as im:
                page.paste(im,(19+i*347+(340-im.width)//2,y+26+(184-im.height)//2))
    page.save(dest,quality=90,subsampling=0)


def tool(args):
    from . import workmode
    from .videomode import _folders
    try:
        mode,root=workmode.current_project(create=True)
        if not root or not mode or mode.id!="video":
            return "ошибка: нужен проект монтажа"
        src=vm.resolve(args["src"],_folders(root))
        report=analyze(src,args.get("start",0),args.get("span",180),args.get("duration",3.6))
        key=hashlib.sha256(json.dumps([str(src),src.stat().st_mtime_ns,args],sort_keys=True).encode()).hexdigest()[:14]
        folder=root/"build"/"rushes"
        folder.mkdir(parents=True,exist_ok=True)
        meta=folder/(key+".json")
        meta.write_text(json.dumps(report,indent=2,ensure_ascii=False),encoding="utf-8")
        lines=[f"Монтажная карта {meta}. Склеек по изменению изображения: {len(report['cuts'])}."]
        if args.get("atlas",True) and report["shots"]:
            sheet=meta.with_suffix(".jpg")
            atlas(report,sheet)
            lines.append(f"Лист для image_inspect: {sheet} (вход, пик движения, выход).")
        for i,s in enumerate(report["shots"][:8],1):
            lines.append(f"{i}. take={s['take']} focus={s['focus']} {s['activity']} пик={s['peak']} с")
        if not report["shots"]:
            lines.append("Нет цельного отрезка нужной длины. Укажи take самостоятельно.")
        lines.append("Положение и пик оценены по движению. Содержание и лица автоматически не распознаются.")
        return "\n".join(lines)
    except Exception as exc:
        return f"ошибка отбора кадров: {str(exc)[:320]}"


def assign(tl,plan,roots):
    """Align the best unused footage to a spoken passage, preserving explicit takes."""
    if not tl.get("directed") or tl.get("direction")=="exact":
        return
    rows=tl.get("scenes",[])
    used={}
    logs={}
    for i,scene in enumerate(plan["scenes"]):
        if i>=len(rows) or scene["type"]!="video":
            continue
        row=rows[i]
        if (row.get("take") or row.get("host") or row.get("lock") or tl.get("original_volume")
                or not (row.get("select")=="action" or row.get("auto_asset"))):
            continue
        src=scene["src"]
        if scene["duration"]>12 or scene["dur"]<scene["duration"]+.3:
            continue
        try:
            if src not in logs:
                logs[src]=analyze(src,0,180,min(11,max(3.2,scene["duration"]+.2)))
            occupied=used.setdefault(src,[])
            options=[]
            for shot in logs[src]["shots"]:
                a,b=shot["bounds"]
                length=scene["duration"]
                if b-a<length:
                    continue
                ideal=shot["peak"]-.46*length
                left=min(max(a,ideal),b-length)
                right=left+length
                if any(min(right,e)-max(left,s)>.2 for s,e in occupied):
                    continue
                options.append((shot["score"],left,right,shot["focus"]))
            if not options:
                continue
            _,a,b,focus=max(options)
            occupied.append((a,b))
            row["take"]=[round(a,4),round(b,4)]
            scene["take"]=tuple(row["take"])
            if "focus" not in row:
                row["focus"]=focus
                scene["focus"]=tuple(focus)
        except (vm.VideoError,ValueError,OSError,subprocess.TimeoutExpired) as exc:
            plan["warnings"].append(f"Сцена {i+1}: без поиска движения ({str(exc)[:120]})")
