"""Project-local authored drawing programs, encoded on a deterministic clock.

No project code is run by Python, Node, the app's WebView or a Playwright evaluate call.
Only the child dedicated worker sees the chapter code, with an opaque blank host,
network routes disabled, CSP, a fresh browser context, and per-frame deadlines.
"""
from __future__ import annotations

import base64
import contextlib
import json
import re
import subprocess
from pathlib import Path

from . import videomake as vm

_HELPERS=Path(__file__).parent/"ui"/"film-worker.js"
_SIGNATURE="function drawChapter({ctx,W,H,t,d,p,time,accent,at,show,lines,text,box,line,dot,group})"
_DENY=re.compile(r"\b(?:self|globalThis|window|document|navigator|location|fetch|importScripts|"
                 r"XMLHttpRequest|Worker|WebSocket|WebTransport|EventSource|BroadcastChannel|"
                 r"indexedDB|caches|postMessage|onmessage|setTimeout|setInterval|"
                 r"requestAnimationFrame|eval|Function|constructor|prototype|__proto__|"
                 r"import|export|require|process|Deno|WebAssembly|Date)\b|Math\s*\.\s*random\b")
# Only trusted host functions. A worker is disposed on failure; nothing survives the render.
_START=r"""async ({lib,source,init})=>{
    if(window.filmWorker) window.filmWorker.terminate();
    const url=URL.createObjectURL(new Blob([lib,"\n",source],{type:"text/javascript"}));
    const worker=new Worker(url); window.filmWorker=worker;
    URL.revokeObjectURL(url);
    window.sendFrame=(data)=>new Promise((resolve,reject)=>{
        const fail=m=>{clearTimeout(timer);worker.terminate();reject(new Error(m))};
        const timer=setTimeout(()=>fail("Превышено время кадра"),8000);
        worker.onerror=e=>fail((e.message||"Сбой JS")+" · строка "+e.lineno);
        worker.onmessage=({data:v})=>{
            clearTimeout(timer);
            if(v.failure){fail(v.failure);return}
            if(v.frame instanceof ArrayBuffer){
                if(v.frame.byteLength>12000000){fail("Слишком большой кадр");return}
                const view=new Uint8Array(v.frame);
                let binary="";
                for(let i=0;i<view.length;i+=24576)
                    binary+=String.fromCharCode(...view.subarray(i,i+24576));
                resolve(btoa(binary));
            }else if(v.ready || typeof v.lit==="number")resolve(v);
            else fail("Неизвестный ответ отрисовки");
        };
        worker.postMessage(data)
    });
    return await window.sendFrame(init)
}"""


def clean(raw):
    code=str(raw).strip()
    code=re.sub(r"<think>.*?</think>","",code,flags=re.S).strip()
    match=re.search(r"{}(?:javascript|js)?\s*\n(.*?){}".format(chr(96)*3,chr(96)*3),code,re.S|re.I)
    if match:
        code=match.group(1).strip()
    if re.match(r"^function\s+(?:drawChapter|draw|render)\s*\(",code) and code.endswith("}"):
        # A wrapper with destructuring has two opening braces.
        m=re.search(r"\)\s*\{",code)
        if m:
            code=code[m.end():-1].strip()
    if not 60<=len(code)<=32000:
        raise vm.VideoError("Нужно тело функции рисования длиной 60–32000 символов")
    denied=_DENY.search(code)
    if denied:
        raise vm.VideoError(f"В коде рисования недоступно {denied.group()}")
    return code


@contextlib.contextmanager
def browser():
    from playwright.sync_api import sync_playwright
    with sync_playwright() as pw:
        errors=[]
        for channel in ("chrome","msedge",None):
            try:
                instance=pw.chromium.launch(channel=channel,headless=True,chromium_sandbox=True,
                                            timeout=18000)
                break
            except Exception as exc:
                errors.append(str(exc).splitlines()[0][:140])
        else:
            raise vm.VideoError("Не удалось открыть изолированный Chromium: "+" / ".join(errors))
        try:
            ctx=instance.new_context(accept_downloads=False,service_workers="block",offline=True)
            ctx.route("**/*",lambda route:route.abort())
            page=ctx.new_page()
            page.set_content("""<!doctype html><meta http-equiv="Content-Security-Policy"
                content="default-src 'none'; script-src 'none'; worker-src blob:; connect-src 'none'; base-uri 'none'">""")
            yield page
        finally:
            instance.close()


def load(page,chapter,code,w,h):
    source=_SIGNATURE+"{\n"+clean(code)+"\n}"
    page.evaluate(_START,dict(lib=_HELPERS.read_text(encoding="utf-8-sig"),source=source,
                  init=dict(init=True,w=w,h=h,chapters=[chapter])))


def frame(page,time,probe=False):
    return page.evaluate("d=>window.sendFrame(d)",dict(index=0,time=time,probe=probe))


def preflight(page,chapter,code):
    # Runs inside Era when an owner orders a film. Never retries a whole production.
    scale=420/max(chapter["W"],chapter["H"])
    load(page,chapter,code,round(chapter["W"]*scale),round(chapter["H"]*scale))
    samples={chapter["duration"]*k for k in (.19,.48,.78,.935)}
    samples.update(min(chapter["duration"]*.96,t+.52) for t in chapter["starts"])
    lit=[frame(page,chapter["start"]+t,True)["lit"] for t in sorted(samples)]
    if not lit or max(lit)<.0008:
        raise vm.VideoError("На эскизах не видно объектов или надписей")


def render(tl,plan,spec,build,on_stage):
    from . import video_film
    chapters=video_film.clock(tl,plan,spec)
    library=build/"art"
    library.mkdir(exist_ok=True)
    (library/"clock.json").write_text(json.dumps(chapters,ensure_ascii=False,indent=2),encoding="utf-8")
    (library/"film-worker.js").write_text(_HELPERS.read_text(encoding="utf-8-sig"),encoding="utf-8")
    w,h,fps=spec["w"],spec["h"],spec["fps"]
    stop=round(plan["total"]*fps)
    sources=tl["film"]["chapters"]
    with browser() as page:
        for i,(chapter,art) in enumerate(zip(chapters,sources)):
            on_stage(f"глава {i+1}/{len(sources)} · {chapter['name']}")
            (library/f"chapter-{i+1:02}.js").write_text(art["draw"],encoding="utf-8")
            load(page,chapter,art["draw"],w,h)
            first=round(chapter["start"]*fps)
            last=round(chapters[i+1]["start"]*fps) if i+1<len(chapters) else stop
            target=build/f"s{i+1:02d}.mp4"
            log=library/f"encode-{i+1:02}.log"
            cmd=[vm.FFMPEG,"-v","error","-y","-f","image2pipe","-framerate",str(fps),
                 "-c:v","mjpeg","-i","pipe:0","-vf","scale=in_range=full:out_range=tv,format=yuv420p,setsar=1",
                 "-an",*vm.INTER,target.name]
            with log.open("wb") as fd,subprocess.Popen(cmd,cwd=build,stdin=subprocess.PIPE,stderr=fd) as proc:
                try:
                    for tick in range(first,last):
                        encoded=frame(page,tick/fps)
                        proc.stdin.write(base64.b64decode(encoded,validate=True))
                    proc.stdin.close()
                    proc.wait(timeout=90)
                except BaseException as exc:
                    proc.kill()
                    proc.wait()
                    if not isinstance(exc,Exception):
                        raise
                    fd.flush()
                    detail=log.read_text(encoding="utf-8",errors="replace")[-360:]
                    raise vm.VideoError(f"Глава {i+1}, кадр {tick}: {str(exc)[:240]} {detail}") from exc
            if proc.returncode:
                raise vm.VideoError(log.read_text(encoding="utf-8",errors="replace")[-400:])
    plan["visual_count"]=len(chapters)
