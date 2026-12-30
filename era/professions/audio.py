"""Offline voice, note synthesis and FFmpeg mixing."""
import math
import tempfile
import wave
from pathlib import Path
from era import audio_probe, runtime, videomake as vm
from . import tool,choice,S,N,I,B,many,obj,save,number
from era.studio.tools import tools_for as _studio

ROLES = ("speech", "music", "ambience", "effect", "original")


def duration(path):
    with wave.open(str(path)) as stream:
        return round(stream.getnframes()/stream.getframerate(),3)


def _render(args, out, total, target):
    from era.studio import assets

    samples = round(total * 48000)
    with tempfile.TemporaryDirectory(dir=out.parent, prefix=".mix-") as folder:
        root = Path(folder)
        if target is not None:
            # Float preserves transients above 0 dBFS until the measured mastering pass.
            vm._ff([*args, "-ar","48000","-ac","2","-c:a","pcm_f32le","mix.wav"], root)
            pre = vm._loudness_filter(root, target=target, peak=-1.5, spread=11)
            args = ["-i", "mix.wav"]
        else:
            pre = "anull"
        chain = (pre + ",aresample=48000,alimiter=limit=0.89:level=0:latency=1,"
                 f"apad=whole_len={samples},atrim=end_sample={samples}")
        if target is not None:
            args += ["-af", chain]
        else:
            # The original amix output is already part of a complex filter graph.
            graph = args.index("-filter_complex") + 1
            args[graph] = args[graph].removesuffix("[final]") + "," + chain + "[final]"
        ready = root/"ready.wav"
        vm._ff([*args,"-ar","48000","-ac","2","-c:a","pcm_s16le",ready.name], root)
        facts = audio_probe.measure(ready, target=target)
        if facts["peak_dbfs"] <= -90 or facts["true_peak_dbtp"] is None:
            raise ValueError("После сведения осталась тишина. Проверь уровни и выбранные отрывки.")
        if round(facts["duration_s"] * 48000) != samples:
            raise ValueError("Число звуковых отсчётов не совпадает с планом.")
        runtime.checkpoint()
        assets.publish(ready, out)
    return facts


def speech(w,a):
    from era import config
    from era.tts import TTS
    text=a["text"].strip()
    if not 1<=len(text)<=1800:
        raise ValueError("Разбей речь на части до 1800 символов")
    source=w.out("voice.wav")
    TTS.from_config(config.load()["tts"]).say(text,str(source))
    w.out("voice.txt").write_text(text,encoding="utf-8")
    return w.result(source,seconds=duration(source))


def music(w,a):
    import numpy as np
    bpm=number(a.get("bpm",96),35,240)
    repeats=int(number(a.get("repeat",1),1,64))
    beats=number(a["beats"],1,256)
    seconds=60/bpm
    rate=48000
    if beats*repeats*seconds>240 or not 1<=len(a["events"])<=600:
        raise ValueError("Максимум 240 секунд и 600 событий на цикл")
    length=round(rate*beats*seconds)
    mix=np.zeros((length,2),dtype=np.float32)
    rng=np.random.default_rng(42)
    load=0
    for event in a["events"]:
        kind=event.get("sound","keys")
        start=round(number(event["at"],0,beats)*seconds*rate)
        count=min(length-start,round(number(event.get("length",1),.01,32)*seconds*rate))
        if count<=0:
            raise ValueError("Событие за границей цикла")
        load+=count
        if load>rate*900:
            raise ValueError("Сократи число перекрывающихся партий")
        t=np.arange(count,dtype=np.float32)/rate
        hz=440*2**((number(event.get("note",60),21,108)-69)/12)
        phase=2*math.pi*hz*t
        if kind=="kick":
            y=np.sin(2*math.pi*(49*t+2.6*(1-np.exp(-43*t))))*np.exp(-13*t)
        elif kind=="hat":
            noise=rng.standard_normal(count).astype("float32")
            y=np.diff(noise,prepend=0)*np.exp(-43*t)*.2
        elif kind=="pad":
            y=(np.sin(phase)+np.sin(phase*1.003)+.25*np.sin(phase*2))/2.25
        elif kind=="bass":
            y=(np.sin(phase)+.17*np.sin(2*phase))*np.exp(-2*t)
        else:
            y=(np.sin(phase)+.36*np.sin(phase*2)*np.exp(-4*t)+.13*np.sin(3*phase))*np.exp(-2.2*t)
        release=.25 if kind=="pad" else .032
        fade=np.minimum(1,t/(.16 if kind=="pad" else .004))*np.minimum(1,(count/rate-t)/release)
        pan=(number(event.get("pan",0),-1,1)+1)*math.pi/4
        signal=y*fade*number(event.get("level",.55),0,1)
        mix[start:start+count]+=signal[:,None]*np.array([math.cos(pan),math.sin(pan)])
    peak=float(np.abs(mix).max())
    if not peak:
        raise ValueError("Все ноты беззвучны")
    block=(mix*(26000/peak)).astype("<i2").tobytes()
    out=w.out("music.wav")
    with wave.open(str(out),"wb") as stream:
        stream.setparams((2,2,rate,0,"NONE","uncompressed"))
        for _ in range(repeats):
            stream.writeframesraw(block)
    save(w.out("score.json"),a)
    return w.result(out,seconds=duration(out),bpm=bpm)


def audio_source(w,raw):
    path=w.source(raw)
    if path.suffix.casefold() not in {".wav",".mp3",".ogg",".aac",".m4a",".flac",".opus",".mp4",".webm",".mov",".mkv"}:
        raise ValueError("Нужен локальный звуковой или видеофайл")
    return path


def check(w,a):
    source = audio_source(w,a["path"])
    details = dict(path=a["path"], **audio_probe.measure(source))
    if "speech" in a:
        from era import audio_readback
        details["speech"] = audio_readback.check(source, details["duration_s"], a["speech"],
                                                  lambda ref:audio_source(w,ref))
    return details


def _gain_curve(points, duration):
    """Piecewise linear amplitude, per sample. Gains are dB relative to track volume."""
    if not isinstance(points, list) or len(points) > 32:
        raise ValueError("Укажи до 32 точек громкости на дорожке.")
    previous = None
    output = []
    for point in points:
        if not isinstance(point, dict) or set(point) != {"at","db"}:
            raise ValueError("Для точки громкости нужны at и db.")
        pos = round(number(point["at"],0,duration) * 48000)
        level = number(point["db"],-75,18)
        if previous is None and pos == 0:
            output.append(f"volume={level:g}dB")
        else:
            start, before = previous or (0,0)
            if pos <= start:
                raise ValueError("Точки громкости должны идти по времени без совпадений.")
            if level != before:
                ratio = 10 ** (-abs(level-before)/20)
                direction = "in" if level > before else "out"
                output.append(f"afade=t={direction}:ss={start}:ns={pos-start}:silence={ratio:.12f}")
                if level > before:
                    output.append(f"volume={1/ratio:.10f}")
        previous = pos,level
    return output


def _routing(tracks, duck):
    """Bind the sidechain to the selected roles and preserve unlabelled two-track recipes."""
    if type(duck) is not bool:
        raise ValueError("Укажи логическое значение duck_music.")
    for n,track in enumerate(tracks,1):
        if not isinstance(track,dict) or not isinstance(track.get("path"),str):
            raise ValueError(f"Для дорожки {n} нужен путь path.")
        if "role" in track and track["role"] not in ROLES:
            raise ValueError(f"Неизвестная роль дорожки {n}. Допустимы " + ", ".join(ROLES))
    if not duck:
        return None
    explicit = any("role" in t for t in tracks)
    speech = [n for n,t in enumerate(tracks,1)
              if t.get("role") == "speech" or ("role" not in t and t.get("voice") is True)]
    music = [n for n,t in enumerate(tracks,1) if t.get("role") == "music"]
    if not explicit and len(tracks) >= 2:
        speech = speech or [1]
        available = [n for n in range(1,len(tracks)+1) if n not in speech]
        if len(available) == 1:
            music = available
        elif 2 in available and 1 in speech:
            music = [2]
    if not (speech and music):
        raise ValueError("Для приглушения обозначь речь через role=speech, музыку через role=music.")
    return dict(speech=speech, music=music, by_role=explicit)


def _duck(graph, labels, routing):
    def combine(numbers, out):
        selected = "".join(labels[n-1] for n in numbers)
        if len(numbers) == 1:
            return selected
        graph.append(selected + f"amix=inputs={len(numbers)}:duration=longest:normalize=0[{out}]")
        return f"[{out}]"

    speech, music = routing["speech"], routing["music"]
    key = combine(speech, "speakers")
    bed = combine(music, "bed")
    graph.append(key + "asplit=2[voice][side]")
    graph.append(bed + "[side]sidechaincompress=threshold=0.035:ratio=7:attack=20:release=360[music]")
    direct = [label for n,label in enumerate(labels,1) if n not in speech and n not in music]
    return ["[voice]","[music]",*direct]


def mix(w,a):
    from era import stage_mix
    tracks=a["tracks"]
    if not isinstance(tracks, list) or not 1<=len(tracks)<=12:
        raise ValueError("Допустимо от 1 до 12 дорожек")
    routing = _routing(tracks, a.get("duck_music", False))
    total=number(a["seconds"],.1,1800)
    target=number(a["lufs"],-32,-10) if a.get("lufs") is not None else None
    sources={}
    used=[]
    args=[]
    graph=[]
    for i,track in enumerate(tracks):
        runtime.checkpoint()
        if excess := track.keys()-stage_mix.TRACK_FIELDS:
            raise ValueError("Проверь поля дорожки " + str(i+1) + " · " + ", ".join(sorted(excess)))
        if any(type(track.get(k,False)) is not bool for k in ("loop","denoise","voice")):
            raise ValueError("Для loop, denoise и voice нужны логические значения.")
        path=audio_source(w,track["path"])
        if path not in sources:
            sources[path]=audio_probe.stream(path)
        available=sources[path]["duration_s"]
        start=number(track.get("start",0),0,total-.01)
        offset=number(track.get("offset",0),0,86400)
        clip=number(track.get("length",total-start),.01,total-start)
        if offset >= available:
            raise ValueError(f"Дорожка {i+1} начинается за концом исходника длительностью {available:.3f} с.")
        if not track.get("loop"):
            clip=min(clip,available-offset)
        used.append(dict(start=start,offset=offset,length=round(clip,6)))
        if "role" in track:
            used[-1]["role"] = track["role"]
        db=number(track.get("db",0),-75,18)
        if track.get("loop"):
            args+=["-stream_loop","-1"]
        args+=[*audio_probe.INPUT,"-ss",str(offset),"-t",str(clip),"-i",str(path.resolve())]
        filters=["aresample=48000","aformat=sample_fmts=fltp:channel_layouts=stereo","asetpts=PTS-STARTPTS"]
        if track.get("voice"):
            filters+=["highpass=f=75","acompressor=threshold=0.1:ratio=2.3:attack=12:release=145:makeup=1.35"]
        if track.get("denoise"):
            filters+=["afftdn=nr=9:nf=-36"]
        filters.append(f"volume={db}dB")
        balance=number(track.get("pan",0),-1,1)
        if balance:
            left = math.cos(max(0,balance)*math.pi/2)
            right = math.cos(min(0,balance)*math.pi/2)
            filters.append(f"pan=stereo|c0={left:.8f}*c0|c1={right:.8f}*c1")
        filters.extend(_gain_curve(track.get("gain_points",[]),clip))
        for code,field in (("in","fade_in"),("out","fade_out")):
            fade=number(track.get(field,0),0,clip)
            if fade:
                filters.append(f"afade=t={code}:st={0 if code=='in' else clip-fade}:d={fade}")
        filters.extend([f"adelay={round(start*48000)}S:all=1",f"apad=whole_dur={total}",f"atrim=duration={total}"])
        graph.append(f"[{i}:a:0]"+",".join(filters)+f"[a{i}]")
    labels=[f"[a{i}]" for i in range(len(tracks))]
    if routing:
        labels = _duck(graph, labels, routing)
    master="".join(labels)+f"amix=inputs={len(labels)}:duration=longest:normalize=0"
    graph.append(master+"[final]")
    out=w.out("mix.wav")
    recipe=stage_mix.capture(w,a)
    facts=_render(args+["-filter_complex",";".join(graph),"-map","[final]"],out,total,target)
    stage_mix.register(w,out,recipe)
    save(w.out("mix.json"),a)
    return w.result(out,seconds=facts["duration_s"],tracks=len(tracks),segments=used,
                    target_lufs=target,audio_check=facts,ducking=routing)


def mix_tools():
    line = dict(obj(text=S,start=N,end=N,dry=dict(S,description="отдельная запись чистой реплики")),
                required=["text","start","end"],additionalProperties=False)
    track=obj(path=S,start=N,offset=N,length=N,db=N,role=choice(*ROLES),voice=B,denoise=B,loop=B,fade_in=N,fade_out=N,
              pan=dict(N, minimum=-1,maximum=1,description="баланс стерео слева направо"),
              gain_points=dict(many(dict(obj(at=N,db=N),required=["at","db"])),maxItems=32,
                               description="точки громкости в порядке времени от начала фрагмента. "
                                           "at в секундах, db относительно уровня дорожки. Между точками плавное изменение."))
    return [
        tool(("audio","video"),"audio_check","Проверить звук в видео или звуковом файле. Возвращает "
             "громкость LUFS, истинный пик, отрезки тишины и предупреждения. speech сверяет "
             "ожидаемый русский text с речью в интервалах start–end по 0,25–25 секунд и при наличии "
             "с чистыми репликами dry. Локальное распознавание на CPU.",
             dict(path=S,speech=dict(many(line),minItems=1,maxItems=12)),"path",check,1800),
        tool(("audio","video"),"audio_mix","Свести до 12 дорожек в стерео WAV 48 кГц. Все времена в секундах. "
             "start задаёт позицию в миксе, offset обрезает начало файла, db задаёт усиление. "
             "Выбирай role для каждой дорожки. duck_music приглушает все music по всем speech, "
             "остальные роли сохраняют уровень. voice включает фильтры речи. lufs для двух проходов. "
             "Возвращает фактические длины и замеры результата.",
             dict(tracks=many(dict(track, required=["path"])),seconds=N,duck_music=B,lufs=N),
             "tracks seconds",mix,1800)]


def tools():
    note=obj(sound=choice("keys","bass","pad","kick","hat"),at=N,note=I,length=N,level=N,pan=N)
    return [tool("audio","audio_speech","Озвучить текст до 1800 символов текущим голосом Эры в WAV.",dict(text=S),"text",speech),
            tool("audio","audio_music","Сыграть свою партитуру в WAV. beats — длина цикла в долях, at от 0, length в долях, note — номер MIDI от 21 до 108, level 0..1, pan от -1 до 1. Аккорд — одновременные ноты.",
                 dict(beats=N,bpm=N,repeat=I,events=many(note)),"beats events",music),
            *mix_tools()] + _studio("audio")
