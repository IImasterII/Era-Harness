"""Project-specific motion design. The unit of visual authorship is a chapter, not a sentence."""
from __future__ import annotations

import json
import re
import uuid
from pathlib import Path

from . import videomake as vm

FILM_BRIEF = """Придумай визуальный замысел исходя из текста и требований автора.
Самостоятельно выбери композицию, ритм, цвет и движение. Сохрани факты и смысл оговорок.
Верни JSON с полями concept (замысел), ground (цвет фона #RRGGBB) и chapters (массив глав).
У каждой главы есть name, color (#RRGGBB), design (описание изображения и движения) и first,
номер первой фразы с 1. Главы идут в порядке фраз и покрывают весь текст без пропусков."""
ART_BRIEF = """Ты пишешь с нуля авторскую анимацию для конкретной главы ролика. Верни только тело функции
JavaScript для Canvas 2D, без оболочки, HTML, пояснений, JSON, импортов. Строгий режим JS.
Доступны ctx (CanvasRenderingContext2D), W,H (виртуальные размеры), t (секунды главы), d (длина главы),
p=t/d, time (время фильма), accent (строка #rrggbb), lines (фразы этой главы). Фон уже залит.
at(i) — реальное начало i-й фразы в секундах с нуля внутри главы; show(i,delay=0,duration=.52) — плавный
прогресс 0..1 от её начала. ease(t,start,duration), smooth(x), limit(x), mix(a,b,p) возвращают числа.
Можно рисовать через ctx и любые свои функции. Готовые примитивы:
text(str,x,y,size,color,maxWidth,weight=700,align='left',font='Segoe UI') с вертикальным центром в y;
box(x,y,w,h,fill,r=0,stroke=null,lw=1); line(x1,y1,x2,y2,color,width=2); dot(x,y,r,color);
group(alpha,x,y,scale,()=>{...}) переносит начало координат и сохраняет контекст.
Не объявляй переменные с именами аргументов. Нет DOM, сети, файлов, внешних шрифтов, таймеров, Math.random,
вызовов ОС. Для каждого t рисуй весь кадр заново, без состояния между кадрами. Циклы ограниченные.
Учитывай безопасные поля и размер холста. Сохрани читаемость подписей. Не добавляй фактов.
Ограничь объём кода 110 строками."""


def defaults_for(asked):
    from . import videomode
    spec=videomode._spec(asked)
    w,h=spec["w"],spec["h"]
    if spec.get("draft") or asked=="draft":
        w,h=w*2,h*2
    return w,h


def _color(value,fallback):
    return value if re.fullmatch(r"#[a-fA-F0-9]{6}",str(value)) else fallback


def _split(source):
    """Keep author wording. Only cut on punctuation and whitespace outside numbers."""
    rows=[]
    for part in re.split(r"(?<=[.!?…])\s+(?=[А-ЯЁA-Z0-9«])|\n+",source.strip()):
        part=part.strip()
        while len(part)>160:
            marks=[m.end() for m in re.finditer(r"[,;:—]\s+",part[:155]) if m.end()>50]
            n=marks[-1] if marks else part.rfind(" ",0,155)
            if n<1:
                n=155
            rows.append(part[:n].strip())
            part=part[n:].strip()
        if part:
            rows.append(part)
    return rows


def request_defaults(source,request):
    """Apply a spoken duration before planning. Preserve explicit footage and edit lists."""
    tl=dict(source)
    if tl.get("base") or tl.get("film") or tl.get("directed"):
        return tl
    request=(request or "").casefold()
    rows=tl.get("scenes") or []
    if tl.get("narration") or tl.get("inserts") or tl.get("pip") or any(
            not isinstance(r,dict) or r.get("host") or r.get("src") or r.get("pip") for r in rows):
        return tl
    if not tl.get("length"):
        match=re.search(r"\b(\d{1,3}(?:[.,]\d+)?|одну|одна)\s*(мин(?:ут\w*)?|сек(?:унд\w*)?)\b",request)
        if match:
            amount=match[1]
            seconds=(1 if amount.startswith("од") else float(amount.replace(",",".")))*(60 if match[2].startswith("мин") else 1)
            if 1<=seconds<=3600:
                tl["length"]=round(seconds)
        elif re.search(r"\b(?:на минуту|минутн\w* ролик)\b",request):
            tl["length"]=60
    if re.search(r"\b(?:дословно|без сокращений|слово в слово|не сокращай|не меняй текст)\b", request):
        tl["adapt"] = False
    if re.search(r"\b(?:без музыки|не добавляй музыку|без звука)\b", request):
        tl["music"] = "none"
    if re.search(r"\b(?:без озвучки|без диктора|без голоса|без звука)\b", request):
        tl["silent"] = True
    if re.search(r"ютуб|youtube",request) and not re.search(r"вертикал|shorts|шортс|9:16|квадрат",request):
        tl.setdefault("preset","wide")
    return tl


def redesign(old,options):
    """Rebuild the visual track from saved speech, without inheriting asset picks."""
    if options.get("patches") or options.get("art_changes"):
        raise vm.VideoError("Для полной смены графики оставь только redesign, base и новое задание.")
    keep=("length","preset","music","music_volume","brief","subtitles","subtitle_style","narration","cues","transcript")
    tl={k:old[k] for k in keep if k in old}
    tl.update({k:v for k,v in options.items() if k in (*keep,"script","source_text","topic","facts")})
    if not (tl.get("script") or tl.get("source_text") or tl.get("narration")):
        lines=[s["voice"] for s in old.get("scenes",[]) if s.get("voice")]
        tl["script"]=lines or old.get("script") or old.get("voice")
        if not tl["script"]:
            raise vm.VideoError("В старом плане нет речи. Передай script или source_text для новой постановки.")
    tl["direction"]="authored"
    return tl


def _lines(tl,brain,roots):
    from . import video_writer,video_director
    if tl.get("narration"):
        cues=video_director.spoken_cues(tl,roots)
        if not cues:
            raise vm.VideoError("Для авторского видеоряда под запись передай cues или transcript")
        tl["cues"]=cues
        return [r[2] for r in cues]
    if tl.get("source_text"):
        path=vm.resolve(tl["source_text"],roots)
        if path.suffix.casefold() not in (".txt",".md") or path.stat().st_size>500_000:
            raise vm.VideoError("Для source_text нужен текстовый файл .txt или .md до 500 КБ")
        source=path.read_text(encoding="utf-8-sig")
    else:
        source=tl.get("script") or tl.get("voice")
    if not source and tl.get("scenes"):
        source=[s.get("voice","") for s in tl["scenes"]]
    if not source and tl.get("topic"):
        source=video_writer._story(brain,tl,[])
    if not source:
        raise vm.VideoError("Передай авторский текст в script или тему и факты в topic и facts")
    if isinstance(source,list):
        return [line for entry in source for line in _split(
            str(entry.get("voice","") if isinstance(entry,dict) else entry))]
    return _split(str(source))


def _chapters(data,lines):
    rows=[]
    for item in data.get("chapters",[]):
        if not isinstance(item,dict) or not item.get("design"):
            continue
        try:
            first=int(item["first"])
        except (KeyError,TypeError,ValueError):
            continue
        if first<=0 or first>len(lines) or (rows and first<=rows[-1]["first"]):
            continue
        rows.append(dict(first=first,name=str(item.get("name") or f"Глава {first}")[:80],
                 design=str(item["design"])[:2000],color=_color(item.get("color"),"#71d6df")))
    return rows


def _plan(brain,lines,tl,w,h):
    from .video_writer import _ask
    rough=vm._num(tl.get("length")) or len(" ".join(lines).split())/2.1
    count=min(len(lines),max(1,min(18,round(rough/10))))
    content={"текст":[f"{i+1}. {line}" for i,line in enumerate(lines)],
             "примерное число глав":count,"режиссёрское задание":str(tl.get("brief") or "")[:2000],
             "размер":[w,h],"тема":tl.get("topic","")}
    data=_ask(brain,FILM_BRIEF,content,min(6800,1100+330*count))
    chapters=_chapters(data,lines)
    if not chapters or len(chapters)>24:
        content={**content,"напоминание":"Нужен непустой массив chapters. first — номер фразы от 1 до "+
                 str(len(lines))+". Каждая глава содержит design."}
        data=_ask(brain,FILM_BRIEF,content,min(6800,1100+330*count))
        chapters=_chapters(data,lines)
    if not chapters or len(chapters)>24:
        raise vm.VideoError("Режиссёр не вернул разметку глав")
    chapters[0]["first"]=1
    return dict(concept=str(data.get("concept",""))[:1600],
                ground=_color(data.get("ground"),"#090d17"),chapters=chapters,W=w,H=h)


def _draft(brain,prompt):
    if brain is None:
        raise vm.VideoError("Для нового авторского кода нужен подключённый движок Эры")
    if getattr(brain,"interrupt",None) is not None and brain.interrupt.is_set():
        raise vm.VideoError("Создание ролика остановлено")
    # Structured code generation: thinking would eat the token budget and cut the JS body.
    response=brain._post_chat({"model":brain._active_model(),"max_tokens":4800,
        "reasoning_effort":"none",
        "messages":[{"role":"system","content":ART_BRIEF},
                    {"role":"user","content":json.dumps(prompt,ensure_ascii=False)}]})
    response.raise_for_status()
    return response.json()["choices"][0]["message"].get("content","")


def clock(tl,plan,spec):
    film=tl["film"]
    cuts=film["chapters"]
    scenes=plan["scenes"]
    result=[]
    for i,art in enumerate(cuts):
        a=art["first"]-1
        b=cuts[i+1]["first"]-1 if i+1<len(cuts) else len(scenes)
        if not 0<=a<b<=len(scenes):
            raise vm.VideoError("После изменения количества фраз нужна новая привязка глав")
        start=scenes[a]["start"]
        end=scenes[b]["start"] if b<len(scenes) else plan["total"]
        starts=[]
        for j in range(a,b):
            value=(tl["cues"][j][0] if tl.get("narration") else scenes[j]["start"]+vm.VOICE_DELAY)
            starts.append(round(max(0,value-start),4))
        result.append(dict(name=art["name"],W=film["W"],H=film["H"],start=start,
               duration=round(end-start,5),ground=film["ground"],color=art["color"],starts=starts,
               lines=[tl["scenes"][j].get("voice") or tl["scenes"][j].get("action","") for j in range(a,b)]))
    return result


def create(brain,source,roots,project):
    """Build and persist the source once. Only the broken chapter can get a second attempt."""
    tl=dict(source)
    tl.setdefault("preset","wide")
    lines=_lines(tl,brain,roots)
    if not 1<=len(lines)<=vm.MAX_SCENES:
        raise vm.VideoError(f"Авторский выпуск поддерживает 1–{vm.MAX_SCENES} фраз. Раздели материал на части.")
    w,h=defaults_for(tl["preset"])
    if brain is None:
        raise vm.VideoError("Создание нового кода доступно из основного диалога Эры")
    folder=Path(project)/"build"/"authors"/uuid.uuid4().hex[:12]
    folder.mkdir(parents=True,exist_ok=True)
    print("[video] авторская постановка по тексту",flush=True)
    film=_plan(brain,lines,tl,w,h)
    tl.update(film=film,direction="authored",directed=True,pace="speech",transition="cut",
              end_title="",original_volume=0,scenes=[],art_folder=str(folder))
    tl.pop("voice",None)
    tl.setdefault("subtitles",False)
    for i,line in enumerate(lines):
        scene={"text":"·","lock":True}
        if tl.get("narration"):
            scene.update(at=0 if not i else tl["cues"][i][0],action=line)
        else:
            scene["voice"]=line
        tl["scenes"].append(scene)
    for art in film["chapters"]:
        tl["scenes"][art["first"]-1]["chapter"]=art["name"]
    return finish_chapters(brain,tl,project,folder)


def finish_chapters(brain,tl,project,folder=None):
    """Resume only unfinished chapters. Always write to a new project-owned folder on resume."""
    if folder is None:
        folder=Path(project)/"build"/"authors"/uuid.uuid4().hex[:12]
        folder.mkdir(parents=True,exist_ok=True)
        tl["art_folder"]=str(folder)
    film=tl["film"]
    w,h=film["W"],film["H"]
    lines=[row.get("voice") or row.get("action","") for row in tl["scenes"]]
    try:
        return _write_chapters(brain,tl,folder,film,w,h,lines)
    except Exception as exc:
        raise vm.VideoError(f"{str(exc)[:320]} Продолжить с сохранённой главы через base={folder / 'plan.json'}") from exc


def _write_chapters(brain,tl,folder,film,w,h,lines):
    from . import video_canvas
    # Timing estimates are used only for writing. The video itself uses measured voice lengths.
    rough={"total":0.,"scenes":[]}
    for i,line in enumerate(lines):
        start=tl["scenes"][i].get("at",rough["total"])
        rough["scenes"].append({"start":start})
        rough["total"]=tl["cues"][i][1] if tl.get("narration") else start+max(1.3,len(line.split())/2.12+.4)
    beats=clock(tl,rough,{})
    target=folder/"plan.json"
    target.write_text(json.dumps(tl,ensure_ascii=False,indent=2),encoding="utf-8")
    from . import videomode
    spec=videomode._spec(tl["preset"])
    with video_canvas.browser() as page:
        for i,(art,beat) in enumerate(zip(film["chapters"],beats)):
            if art.get("draw"):
                (folder/f"chapter-{i+1:02}.js").write_text(art["draw"],encoding="utf-8")
                continue
            prompt={"замысел":film["concept"],"глава":art["name"],"постановка":art["design"],
                    "фразы со временем":list(zip(beat["starts"],beat["lines"])),
                    "длина примерно":round(beat["duration"],2),"холст":[w,h],"фон":film["ground"],
                    "акцент":art["color"],"поля слева справа сверху снизу":spec["safe"],
                    "нижняя полоса под субтитры":bool(tl.get("subtitles")),
                    "предыдущая":film["chapters"][i-1]["design"] if i else "начало",
                    "следующая":film["chapters"][i+1]["name"] if i+1<len(beats) else "финал"}
            for attempt in range(2):
                print(f"[video] авторская графика {i+1}/{len(beats)} · {art['name']}",flush=True)
                raw=_draft(brain,prompt)
                try:
                    code=video_canvas.clean(raw)
                    video_canvas.preflight(page,beat,code)
                except Exception as exc:
                    if attempt:
                        raise vm.VideoError(f"Глава {i+1}: {str(exc)[:280]}. Исходники: {folder}") from exc
                    prompt.update({"исправить":str(exc)[:360],"предыдущий код":raw[-6400:]})
                    continue
                art["draw"]=code
                (folder/f"chapter-{i+1:02}.js").write_text(code,encoding="utf-8")
                target.write_text(json.dumps(tl,ensure_ascii=False,indent=2),encoding="utf-8")
                break
    return tl



def fit_duration(plan,tl,spec,build):
    """Fit spoken phrases using modest tempo changes, preserve all words and measured pauses."""
    plan["authored"]=bool(tl.get("film"))
    if plan.get("master"):
        return
    import soundfile as sf
    rows=plan["scenes"]
    if any(not s["voice_wav"] for s in rows):
        raise vm.VideoError("Не удалось озвучить все фразы. План сохранён, повторять весь монтаж не требуется.")
    target=vm._range(tl.get("length"))
    fps=spec["fps"]
    def seconds():
        return sum(s["voice_dur"] for s in rows)
    # Lead-in and minimum tail avoid cutting consonants near chapter boundaries.
    minimum=len(rows)*.34+.16
    if target and target>minimum:
        rate=seconds()/max(.5,target-minimum-.055*len(rows))
        rate=min(1.19,max(.95,rate))
        if abs(rate-1)>.014:
            for s in rows:
                path=Path(s["voice_wav"])
                adjusted=path.with_suffix(".tempo.wav")
                vm._ff(["-i",path.name,"-af",f"atempo={rate:.7f}","-c:a","pcm_s16le",adjusted.name],path.parent)
                adjusted.replace(path)
                s["voice_dur"]=float(sf.info(str(path)).duration)
            plan["warnings"].append(f"Темп речи ×{rate:.3f} с сохранением высоты голоса")
    required=seconds()+minimum
    total=required+len(rows)*.16 if not target else min(required+len(rows)*.85,max(target,required))
    if tl.get("production") and target:
        if required > target + .1:
            raise vm.VideoError(f"Диктор не укладывается в {target:g} с без обрезки слов")
        total=max(required,target)
    weights=[1.6 if i+1==len(rows) or rows[i+1].get("chapter") else 1 for i in range(len(rows))]
    cursor=0
    elapsed=0.
    for i,(s,weight) in enumerate(zip(rows,weights)):
        elapsed+=s["voice_dur"]+.34+(.16 if i==len(rows)-1 else 0)+(total-required)*weight/sum(weights)
        next_frame=round(fps*elapsed)
        s.update(start=cursor/fps,duration=(next_frame-cursor)/fps)
        cursor=next_frame
    plan["total"]=cursor/fps
    if target and abs(target-plan["total"])>.2:
        plan["warnings"].append(f"Задано {target:g} с, вышло {plan['total']:.1f} с. Текст сохранён целиком.")


def edit_chapter(brain,tl,changes):
    """A specific motion-design revision. Other chapters remain byte-for-byte unchanged."""
    from . import video_canvas
    chapters=tl["film"]["chapters"]
    if not isinstance(changes,list):
        raise vm.VideoError("art_changes — список правок с chapter и brief")
    with video_canvas.browser() as page:
        for fix in changes:
            index=int(fix.get("chapter",0))-1
            if index<0 or index>=len(chapters) or not fix.get("brief"):
                raise vm.VideoError("Нужны номер главы с единицы и brief")
            art=chapters[index]
            times={"total":0,"scenes":[]}
            for row in tl["scenes"]:
                times["scenes"].append({"start":row.get("at",times["total"])})
                times["total"]=times["scenes"][-1]["start"]+max(2,len((row.get("voice") or row.get("action") or "").split())/2.1)
            beat=clock(tl,times,{})[index]
            request={"задание":fix["brief"],"прежняя постановка":art["design"],"код":art["draw"],
                     "параметры":beat,"режим":"Возвращай полную новую реализацию только этой главы."}
            code=video_canvas.clean(_draft(brain,request))
            video_canvas.preflight(page,beat,code)
            art.update(draw=code,design=str(fix["brief"])[:2000])
    return tl
