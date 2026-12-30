"""Инструменты студии для модели: генерация в режимах работы.

Инструменты — видео, картинки, правка картинок, музыка, песня, эффекты, озвучка
другим голосом и расшифровка записи. Модели, очередь на видеокарту и файлы-
сопроводители — забота нижних слоёв (era.studio.generate, voice,
era.transcribe); здесь только договор с маленькой локальной моделью: какие
аргументы принимать, куда положить файл и что делать дальше.

Одно имя — один объект инструмента (кэш в professions.tool): дизайнер и монтаж
оба дают image_gen, а brain.tools хранит инструменты всех режимов в одном
словаре — два разных объекта перезаписали бы друг друга.
"""
from __future__ import annotations

from contextlib import nullcontext
from pathlib import Path

from era.professions import B, I, N, S, choice, desc, filename, many, obj, tool
from . import assets, ideogram

NEXT_VIDEO = ("path — материал ролика в папке sources: передай его в video_make (картинка — src "
              "сцены, музыка — имя файла в music, эффект — путь в sfx сцены).")
VOICE_NOTE = ("Занимает видеокарту и медленнее реального времени (~3–5 секунд работы на секунду "
              "звука): длинный текст дели на части.")


def _text(args: dict, key: str, what: str, limit: int = 2000) -> str:
    value = str(args.get(key) or "").strip()
    if not value:
        raise ValueError(f"Заполни {key}: {what}")
    if len(value) > limit:
        raise ValueError(f"{key} длиннее {limit} знаков ({len(value)}) — сократи")
    return value


def _int(args: dict, key: str, lo: int, hi: int, default: int) -> int:
    raw = args.get(key)
    try:
        value = int(default if raw is None or raw == "" else raw)
    except (TypeError, ValueError):
        raise ValueError(f"{key} — целое число от {lo} до {hi}") from None
    if not lo <= value <= hi:
        raise ValueError(f"{key}={value}: допустимо от {lo} до {hi}")
    return value


def _seed(args: dict):
    value = args.get("seed")
    if value is None:
        return None
    if isinstance(value, bool) or not isinstance(value, int):
        raise ValueError("seed — целое число (или не задавай, тогда случайный)")
    return value


def _name(args: dict, default: str) -> str:
    raw = str(args.get("name") or "").strip()
    return filename(raw) if raw else default


def _arg(args: dict, *keys: str):
    """Первый заполненный из аргументов-синонимов.

    Маленькая модель называет файл то path (как work_deliver и fs_read), то src,
    то file. Прямой ответ «какого аргумента не хватает» экономит ей четыре
    неудачных повтора и попытку написать собственный сценарий."""
    for key in keys:
        value = args.get(key)
        if value not in (None, "") and not isinstance(value, (list, dict)):
            return value
    raise ValueError(f"Заполни {keys[0]} — не найден ни один из аргументов: {', '.join(keys)}")


def _reference(w, args: dict):
    """Вторая картинка или образец голоса — необязательный аргумент с синонимами."""
    if not any(args.get(k) for k in ("reference", "ref", "reference_image")):
        return None
    return w.source(_arg(args, "reference", "ref", "reference_image"))


def _studio():
    from era import studio

    if not studio.available():
        raise studio.StudioError(
            "Генерация недоступна: студия не установлена (не найдена папка C:\\hyperai "
            "со скриптом запуска ComfyUI). Скажи владельцу честно и предложи сделать "
            "работу без генерации.")
    return studio


def _mode() -> str | None:
    from era import workmode

    active = workmode.active()
    return active.id if active else None


def _video_project(w) -> bool:
    """A switch on the phone must not redirect an ongoing tool into another mode."""
    return not getattr(w, "job", None) and (getattr(w, "mode_id", None) or _mode()) == "video"


def _out(w, name: str) -> Path:
    """Профессии кладут результат в out/ проекта; монтажу — в sources/: таймлайн
    ищет музыку по имени файла именно там."""
    # Sanitize only the stem so a long name cannot truncate its extension.
    suffix = Path(name).suffix
    stem = name[:-len(suffix)] if suffix else name
    if suffix and stem.lower().endswith(suffix.lower()):
        stem = stem[:-len(suffix)]
    name = filename(stem)[:80-len(suffix)] + suffix
    if _video_project(w):
        folder = w.state("sources")
        folder.mkdir(parents=True, exist_ok=True)
        return assets.take_path(folder / name)
    return assets.take_path(w.out(name))


def _done(w, res: dict, **extra) -> dict:
    """Возврат по правилам режима: профессии — через Work.result (файлы в out/),
    монтаж — путь-материал с подсказкой, куда его в таймлайне."""
    main = Path(res["path"])
    if res.get("audio_check"):
        extra["audio_check"] = res["audio_check"]
    if _video_project(w):
        return {"path": str(main), "files": res.get("files") or [str(main)], **res, **extra,
                "next": NEXT_VIDEO}
    return w.result(main, seconds=res.get("seconds"), seed=res.get("seed"),
                    model=res.get("model"), notice=res.get("notice"), **extra)


# ------------------------------------------------------------------ исполнители

def _video_gen(w, a: dict) -> dict:
    from era.studio import generate, h3, h3_refs

    _studio()
    prompt = _text(a, "prompt", "опиши сцену, действие и движение камеры", limit=6000)
    first = a.get("first_frame") or a.get("image") or a.get("source")
    last = a.get("last_frame")
    clip = a.get("continue_from")
    if clip is not None and (not isinstance(clip, str) or not clip.strip()):
        raise ValueError("Для continue_from укажи путь к готовому клипу.")
    guides = a.get("guides", [])
    if not isinstance(guides, list) or len(guides) > 6 or any(
            not isinstance(p, dict) or not isinstance(p.get("path"), str) for p in guides):
        raise ValueError("guides — список до шести пар path и at в секундах")
    params = dict(quality=a.get("quality") or "standard", orientation=a.get("orientation") or None,
                  seconds=a.get("seconds", 5), first_frame=w.source(first) if first else None,
                  last_frame=w.source(last) if last else None, fit=a.get("fit", "auto"),
                  guides=[dict(path=w.source(g["path"]), at=g.get("at")) for g in guides],
                  soundscape=a.get("soundscape", ""), continue_from=w.source(clip) if clip else None,
                  continue_at=a.get("continue_at"), context_frames=a.get("context_frames"),
                  context_audio=a.get("context_audio", False))
    if "sync_audio" in a:
        guide = a["sync_audio"]
        if not isinstance(guide,dict) or not isinstance(guide.get("path"),str):
            raise ValueError("В sync_audio нужен путь path к готовой дорожке.")
        params["sync_audio"] = dict(guide,path=w.source(guide["path"]))
    if "references" in a or "ref_image_size" in a:
        samples = h3_refs.pictures(a.get("references"), a.get("ref_image_size"))
        if not samples:
            raise ValueError("В references нужны пути к изображениям.")
        params.update(references=[w.source(p) for p in a["references"]], ref_image_size=a.get("ref_image_size"))
    if type(a.get("preview_only", False)) is not bool:
        raise ValueError("preview_only — логическое значение")
    if a.get("preview_only"):
        return {**h3.preflight(**params, prompt=prompt), "preview_only": True,
                "next": "Это расчёт без генерации. Для создания файла убери preview_only."}
    name = _name(a, "h3")
    stem = name[:-4] if name.lower().endswith(".mp4") else name
    out = _out(w, stem[:76] + ".mp4")
    made = generate.video(prompt, out, seed=_seed(a), **params)
    if getattr(w, "job", None):
        return _done(w, made, **{key: made[key] for key in
                     ("width", "height", "frames", "fps", "duration_s", "audio", "continuation",
                      "sampling_width", "sampling_height", "upscaler", "sync_audio",
                      "references", "ref_image_size", "reference_mode") if key in made})
    return {**made, "next": "Готовый клип покажи через work_deliver с этим path. "
            "Для монтажа передай path в video_make как scenes[].src и учитывай duration_s."}


def _studio_batch(w, args):
    from . import batch
    if not (_video_project(w) or (getattr(w, "job", None) and w.mode_id == "video")):
        raise ValueError("Серия доступна в проекте монтажа")
    return batch.run(w, args)

def _image_references(w, args):
    if args.get("references") is None:
        return _reference(w, args)
    if any(args.get(k) for k in ("reference", "ref", "reference_image")):
        raise ValueError("Укажи либо reference, либо references")
    refs = args["references"]
    if (not isinstance(refs, list) or not 1 <= len(refs) <= 3
            or any(not isinstance(p, str) or not p.strip() for p in refs)):
        raise ValueError("references — список из 1–3 путей к изображениям")
    return [w.source(p) for p in refs]


def image_size(a: dict):
    """At the tool boundary, explicit pixels take precedence over a named resolution."""
    size = str(a.get("size") or "wide")
    if size not in _SIZES["enum"]:
        raise ValueError(f"size={size!r}: выбери из {', '.join(_SIZES['enum'])}")
    width, height = a.get("width"), a.get("height")
    quality = a.get("quality")
    if quality is not None and quality not in ideogram.QUALITIES:
        raise ValueError("quality — draft, standard или uhd")
    if width is not None and height is not None:
        quality = None
    elif quality is None:
        quality = "standard"
    ideogram.canvas(size, quality, width, height)
    return size, quality, width, height


def _image_gen(w, a: dict) -> dict:
    from era.studio import generate

    _studio()
    prompt = _text(a, "prompt", "подробное описание сцены на английском")
    size, quality, width, height = image_size(a)
    engine = a.get("engine") or "ideogram"
    if engine not in ("ideogram", "flux"):
        raise ValueError("Для генерации выбери ideogram или flux")
    count = _int(a, "count", 1, 4, 1)
    seed = _seed(a)
    if count > 1 and seed is None:
        seed = generate._seed(None) % (2**64 - count + 1)
    if seed is not None and not 0 <= seed <= 2**64 - count:
        raise ValueError("seed выходит за диапазон 64 бит для заданного числа вариантов")
    magic_seed = a.get("magic_seed")
    if magic_seed is None and count > 1 and engine == "ideogram":
        magic_seed = seed
    name = _name(a, "kartinka")[:72]
    reference = _image_references(w, a)
    made = []
    with generate.image_batch(engine) if count > 1 else nullcontext():
        for i in range(count):
            out = _out(w, name + (".png" if count == 1 else f"-{i + 1}.png"))
            made.append(generate.image(
                prompt, out, negative=str(a.get("negative") or ""), size=size, reference=reference,
                engine=engine, seed=None if seed is None else seed + i, quality=quality,
                width=width, height=height, magic=a.get("magic"), magic_seed=magic_seed,
                layout=a.get("layout")))
    result = _done(w, made[0], files=[m["path"] for m in made], variants=count,
                   seeds=[m.get("seed") for m in made], settings=made[0].get("settings"))
    if width is not None and a.get("quality") is not None:
        result["size_note"] = f"Выбран точный размер {width}×{height}. Параметр quality задаёт только размер."
    return result


def _image_edit(w, a: dict) -> dict:
    from era.studio import generate

    _studio()
    source = w.source(_arg(a, "source", "src", "path", "image", "file"))
    instruction = _text(a, "instruction", "что поменять в картинке")
    reference = _image_references(w, a)
    engine = a.get("engine") or ("qwen" if a.get("precise") is True else "ideogram")
    if engine not in ("ideogram", "flux", "qwen") or (a.get("precise") is True and engine != "qwen"):
        raise ValueError("Выбери один движок правки. precise=true означает qwen")
    res = generate.edit(source, instruction, _out(w, _name(a, "pravka")[:76] + ".png"),
                        reference=reference, precise=engine == "qwen", seed=_seed(a), engine=engine,
                        mode=a.get("mode") or "local", strength=a.get("strength"),
                        magic=a.get("magic"), magic_seed=a.get("magic_seed"),
                        mask=w.source(a["mask"]) if a.get("mask") else None)
    return _done(w, res, settings=res.get("settings"))


def _music_gen(w, a: dict) -> dict:
    from era.studio import generate

    _studio()
    res = generate.music(_text(a, "prompt", "стиль музыки на английском, через запятую"),
                         _out(w, _name(a, "muzyka") + ".flac"),
                         seconds=_int(a, "seconds", 10, 240, 30),
                         lyrics=str(a.get("lyrics") or ""), seed=_seed(a),
                         **{k: a[k] for k in ("bpm", "keyscale", "timesignature", "language", "full_span")
                            if k in a})
    return _done(w, res, settings=res.get("settings"))


def _song_gen(w, a: dict) -> dict:
    from era.studio import generate

    _studio()
    res = generate.song(_text(a, "description", "жанр, голос, инструменты, структуру песни"),
                        _out(w, _name(a, "pesnya") + ".flac"),
                        lyrics=str(a.get("lyrics") or ""),
                        seconds=_int(a, "seconds", 30, 600, 120), seed=_seed(a))
    return _done(w, res)


def _sfx_gen(w, a: dict) -> dict:
    from era.studio import generate

    _studio()
    res = generate.sfx(_text(a, "prompt", "описание звука на английском"),
                       _out(w, _name(a, "effekt") + ".flac"),
                       seconds=_int(a, "seconds", 2, 120, 4), seed=_seed(a))
    return _done(w, res)


def _voice_over(w, a: dict) -> dict:
    from era.studio import settings, voice

    if not settings().get("enabled",True):
        raise ValueError("Включи студию для синтеза голоса.")
    if ("text" in a) == ("lines" in a):
        raise ValueError("Укажи либо одну реплику text, либо несколько через lines.")
    raw = a.get("lines", [a.get("text")])
    if (not isinstance(raw,list) or not 1 <= len(raw) <= 12
            or any(not isinstance(t,str) or not t.strip() for t in raw)
            or sum(map(len,raw)) > 3000):
        raise ValueError("Нужно от 1 до 12 непустых реплик общей длиной до 3000 знаков.")
    lang = voice.language(a.get("lang") or "russian")
    lines = [voice.utterance(t,lang,verbatim=a.get("verbatim",False)) for t in raw]
    if sum(map(len,lines))>3000:
        raise ValueError("После разворачивания чисел больше 3000 знаков. Раздели запись на части.")
    reference = _reference(w, a)
    if reference and a.get("voice"):
        raise ValueError("Выбери один источник речи через voice или reference.")
    params = dict(voice=str(a.get("voice") or voice.default_narrator()),
                  model="0.6b" if a.get("fast") is True else "1.7b", lang=lang,
                  reference=reference, reference_text=str(a.get("reference_text") or ""))
    stem = _name(a, "ozvuchka")
    if "text" in a:
        res = voice.voice(lines[0], _out(w, stem + ".wav"), **params)
        return _done(w, res, voice=res["voice"], spoken=lines[0])
    pairs = [(line,_out(w,f"{stem[:68]}-{i:02d}.wav")) for i,line in enumerate(lines,1)]
    items = voice.voice_batch(pairs, **params)
    parts = []
    for i, ((line,path),out) in enumerate(zip(pairs,items),1):
        ident = path.relative_to(w.project).as_posix() if w.job else str(path)
        parts.append(dict(n=i,path=ident,seconds=out["seconds"],spoken=line,
                          warnings=out.get("audio_check",{}).get("warnings",[])))
    return dict(files=[p["path"] for p in parts], parts=parts, voice=items[0]["voice"],
                model=items[0]["model"], notice=items[0]["notice"],
                next="Сверь длительности перед монтажом. Для сведения укажи пути из parts.")


def _audio_transcribe(w, a: dict) -> dict:
    from era.transcribe import transcribe

    src = w.source(_arg(a, "path", "src", "file", "audio"))
    res = transcribe(src, _out(w, _name(a, "rasshifrovka") + ".srt").parent,
                     language=str(a.get("language") or "ru"))
    if _video_project(w):
        return {**res, "next": "Субтитры готовы: путь к .srt передай в video_make (cues) "
                               "или в video_score."}
    return w.result(Path(res["path"]), seconds=res.get("seconds"), engine=res.get("engine"))


# ------------------------------------------------------------------- описания

def _voice_ids() -> str:
    try:
        from era.studio.voice import voices

        gallery = [f"{v.get('id')} ({v.get('title', '')})" for v in voices() if v.get("id")]
        return ", ".join(gallery) or "галерея студии пуста — нужен свой образец"
    except Exception:  # noqa: BLE001 — описания не должны падать от чтения галереи
        return "zhenskij-1, zhenskij-2, muzhskoj-1, muzhskoj-2"


_COMMON = {"name": desc("имя файла без расширения")}
_SIZES = choice(*ideogram.FORMATS, "wide2k")
_IMAGE_OPTIONS = {
    "reference": desc("один образец из рабочей папки"),
    "references": dict(many(S), minItems=1, maxItems=3, description="вместо reference, в порядке упоминания"),
    "magic": dict(B, description="развить описание через Magic Prompt. Пропусти для автовыбора"),
    "magic_seed": dict(I, description="сид расширения описания"), "seed": I, **_COMMON,
}
_BOX = dict(many(I), minItems=4, maxItems=4, description="верх, лево, низ, право в шкале 0…1000")
_ELEMENT = dict(obj(type=choice("obj", "text"), desc=S, text=S, bbox=_BOX, color_palette=many(S)),
                required=["type", "desc"])
_STYLE = dict(obj(aesthetics=S, lighting=S, medium=S, art_style=S, photo=S, color_palette=many(S)),
              required=["aesthetics", "lighting", "medium"])
_LAYOUT = dict(obj(background=S, elements=many(_ELEMENT), style=_STYLE),
               required=["background", "elements"],
               description="Точное размещение объектов и надписей Ideogram. Без образцов и Magic Prompt")

_VIDEO_FIELDS = {"prompt": desc("описание видео без служебных полей"),
    "references": dict(many(S), minItems=1, maxItems=9, description="Образцы внешности, места или стиля "
        "для свободного ракурса. В prompt назначь каждому роль тегом <Picture N>, нумерация с единицы."),
    "ref_image_size": dict(choice("match","max"), description="match по площади кадра, max дороже, "
        "сохраняет больше деталей исходного образца. По умолчанию match."),
    "first_frame": desc("первый кадр PNG, JPEG или WebP в рабочей папке"),
    "last_frame": desc("последний кадр, с first_frame или continue_from"),
    "continue_from": desc("видеоклип для продолжения движения"),
    "continue_at": dict(N, description="секунда стыка в исходнике, по умолчанию его конец"),
    "context_frames": dict(I, enum=[5,22,39], description="кадров перекрытия при 24 к/с, по умолчанию 22"),
    "context_audio": dict(B, description="передать звук перекрытия в H3, требует soundscape, по умолчанию выключено"),
    "sync_audio": dict(obj(path=S,at=N,offset=N,length=N),required=["path"],additionalProperties=False,
                       description="Готовая запись для движения и звука клипа. at в клипе, offset в записи, "
                                   "length длина фрагмента, всё в секундах. Остальное заполняется тишиной."),
    "quality": choice("draft", "standard", "detail", "motion", "hd_fast", "hd"), "orientation": choice("landscape", "portrait", "square"),
    "fit": choice("auto", "contain", "cover"),
    "guides": dict(many(dict(obj(path=S, at=dict(N, description="момент в секундах")),
                             required=["path", "at"])), maxItems=6),
    "soundscape": desc("синхронное окружение и звуки действий, без музыки"),
    "preview_only": dict(B, description="Только расчёт размеров, границ и длительности без запуска GPU"),
    "seconds": dict(N, minimum=5, maximum=15), "seed": dict(I, minimum=0, maximum=4294967295),
    **_COMMON}

SPECS = [
    # имя, режимы, описание, параметры, обязательные, исполнитель, таймаут (с)
    ("image_gen", ("designer", "video"),
     "Создать изображение локально через Ideogram 4.6 dev. Сформулируй самостоятельную "
     "художественную идею и подробный prompt на английском. Для открыток и рисунков опиши "
     "технику иллюстрации, фактуру материалов, линию, палитру, настроение, свет, иерархию планов "
     "и свободное пространство под надпись. Если автор не просит другого, рисунок должен заполнять "
     "лист до самых краёв без внешнего фона, макета или сетки прозрачности. Точную надпись заключи "
     "в кавычки на исходном языке, не переводи. Не добавляй лишний текст. "
     "По умолчанию wide 16:9, standard 2048×1152. Для вертикального видео выбери vertical. "
     "draft для эскиза, uhd для финала. "
     "Для точного размера задай width и height. Они имеют приоритет над quality. Для текста и размещения выбери layout, для новой "
     "сцены с тем же героем — reference. Варианты сдавай через work_deliver.",
     {"prompt": desc("описание кадра на английском"), "size": _SIZES,
      "quality": dict(choice(*ideogram.QUALITIES), description="Размер изображения, если не заданы ширина и высота."),
      "width": I, "height": I, "layout": _LAYOUT,
      "engine": choice("ideogram", "flux"), "count": dict(I, minimum=1, maximum=4), **_IMAGE_OPTIONS},
     "prompt", _image_gen, 900),
     ("image_edit", ("designer", "video"),
     "Изменить готовое изображение локально в Ideogram 4.6 dev. source — файл, "
     "instruction — точное описание правок и того, что нужно сохранить. "
     "Для отдельных деталей выбери local, для смены стиля restyle, для близкого варианта variation. "
     "Их параметры доступны в Ideogram. precise=true включает Qwen-Edit. Сдай через work_deliver.",
     {"source": desc("файл картинки"), "instruction": desc("что поменять"),
      "mode": choice("local", "restyle", "variation"), "engine": choice("ideogram", "flux", "qwen"),
      "strength": dict(N, description="сила перерисовки, больше 0 и до 1 включительно"),
      "mask": desc("чёрно-белая маска размера исходника. Белое заменить, чёрное сохранить"),
      "path": desc("то же, что source"),
      "image": desc("то же, что source"), "ref": desc("то же, что reference"),
      "precise": B, **_IMAGE_OPTIONS},
     "source instruction", _image_edit, 900),
    ("video_gen", ("video",),
     "Сгенерировать видеоклип MiniMax H3 по тексту или оживить кадр. Опиши по-русски или "
     "по-английски сцену, движение объектов и камеры, свет и развитие действия. "
     "Первый кадр задаёт начало, последний — финал. guides закрепляет промежуточные кадры. "
     "Для нового ракурса с образцами внешности экспериментальные references требуют отдельной Ref2VA. "
     "Сначала проверь preview_only и weights_found. Без Ref2VA используй first_frame. "
     "Для продолжения движения используй continue_from "
     "вместо first_frame. Перекрытие входит в длину нового файла. Чтобы исключить повтор при монтаже, "
     "возьми старый клип по cut_s, для нового укажи take из continuation. "
     "Для звука выбери генерацию по soundscape или готовую дорожку sync_audio. Совпадение жестов "
     "с записью проверяй по кадрам. MP4 24 кадра/с. Длина 5–15 с, монтируй по duration_s. "
     "fit auto обрезает до 2% площади или добавляет поля, contain сохраняет всё, cover заполняет кадр. "
     "draft — 4 шага 480p, standard — 8 шагов 480p, hd_fast — 4 шага 768p, hd — 8 шагов 768p. "
     "detail — 4 шага с увеличением вдвое до декодирования, motion — такой же размер и базовые 20 шагов "
     "для сложного движения, примерно втрое дольше. Проверь мелкие детали в результате. "
     "У Ref2VA standard и hd занимают 20 шагов. "
     "По умолчанию standard, 5 секунд, ориентация первого кадра или горизонтальная. "
     "Занимает видеокарту. Передай готовый клип в work_deliver или используй в video_make.",
     _VIDEO_FIELDS, "prompt", _video_gen, 3600),
    ("studio_batch", ("video",),
     "Серия материалов в одной сессии видеокарты. Для видео укажи clips, массив плоских "
     "параметров video_gen. Каждому клипу можно дать свой id. Для смешанных заказов собери items "
     "из id, tool и args обычного инструмента. Планируй видео, музыку и эффекты вместе, "
     "когда они не требуют предварительного осмотра. Одна позиция создаёт один файл. "
     "Ссылка @id на предыдущую позицию заменяет путь к изображению, клипу continue_from или звуку sync_audio. "
     "Одинаковая серия в проекте использует проверенные материалы. Для нового варианта меняй seed или id. "
     "Для продолжения передай только resume из результата, для списка прошлых серий list_only=true. "
     "Используй возвращённые пути после завершения.",
     {"clips": dict(many(dict(obj(id=desc("необязательное короткое имя клипа"),
                    **{k:v for k,v in _VIDEO_FIELDS.items() if k not in ("name","preview_only")}),
                    required=["prompt"])), minItems=1, maxItems=12),
      "items": dict(many(dict(obj(id=desc("короткое уникальное имя материала"),
                                tool=choice("image_gen", "image_edit", "video_gen", "music_gen", "sfx_gen"),
                                args=dict(type="object", description="поля выбранного инструмента")),
                              required=["id", "tool", "args"])), minItems=1, maxItems=12),
      "resume": desc("код сохранённой серии в этом проекте"),
      "list_only": B, "preview_only": dict(B, description="проверить входы без генерации и записи")},
     "", _studio_batch, 21600),
    ("music_gen", ("audio", "video"),
     "Создать инструментальную музыку или трек локальной моделью (ACE-Step 1.5). prompt — "
     "стиль НА АНГЛИЙСКОМ через запятую, укажи жанр, инструменты, настроение и темп. "
     "seconds — длина 10–240. Музыка "
     "может закончиться раньше с тишиной в конце. Задай замысел темпа, метра и тональности "
     "полями bpm, timesignature и keyscale. lyrics — текст песни с разметкой частей, "
     "без него инструментал. Самая тяжёлая модель: занимает всю видеокарту, около 20 секунд "
     "на короткий трек и 3 минуты на двухминутный, плюс около 45 секунд на возврат языковой "
     "модели. Возвращает path (FLAC) и seed.",
     {"prompt": desc("стиль на английском"), "seconds": I,
      "bpm": dict(I, minimum=10, maximum=300), "timesignature": choice("2/4", "3/4", "4/4", "6/8"),
      "keyscale": desc("латинская тоника со знаком альтерации при необходимости, затем major или minor"),
      "language": desc("код языка вокала"),
      "full_span": dict(B, description="Попросить музыку на всю длину. Сверь с audio_check.signal_end_s"),
      "lyrics": desc("текст песни; пусто — инструментал"), "seed": I, **_COMMON},
     "prompt", _music_gen, 900),
    ("song_gen", ("audio",),
     "Создать песню с вокалом (ACE Music V1 Flash). description — жанр, голос, инструменты и "
     "структура НА АНГЛИЙСКОМ; lyrics — текст песни (можно по-русски) с метками "
     "[Verse]/[Chorus]/[Bridge]; seconds — до 600. Около 25 секунд генерации, занимает "
     "видеокарту. Возвращает path (FLAC); в notice — подпись ACE Music, нужная лицензии.",
     {"description": desc("жанр, голос, инструменты, структура"),
      "lyrics": desc("текст песни с метками [Verse]/[Chorus]"), "seconds": I, "seed": I,
      **_COMMON},
     "description", _song_gen, 900),
    ("sfx_gen", ("audio", "video"),
     "Создать звуковой эффект или атмосферу (Stable Audio 3). prompt — НА АНГЛИЙСКОМ: "
     "источник, материал, движение, характер. seconds — 2–120. "
     "Лёгкая задача, около 6 секунд. Возвращает path (FLAC) и seed.",
     {"prompt": desc("описание звука на английском"), "seconds": I, "seed": I, **_COMMON},
     "prompt", _sfx_gen, 240),
    ("voice_over", ("audio", "video"),
     "Озвучить text в один WAV или lines в отдельные WAV за одну загрузку Qwen3-TTS. "
     "Русские числа и сокращения разворачиваются для речи. По умолчанию диктор проекта. "
     f"voice выбирает другой голос из галереи · {_voice_ids()}. Свой голос — reference (wav 3–12 секунд чистой речи) + "
     "reference_text (точная расшифровка образца). fast=true — модель 0.6B: быстрее и легче. "
     "text — до 3000 знаков. lang — язык речи: russian (по умолчанию), english, chinese, "
     "german, french, spanish, italian, portuguese, japanese, korean. " + VOICE_NOTE
     + " Возвращает path (WAV 24 кГц) и seconds — длину звука.",
     {"text": desc("текст озвучки"), "voice": desc("id голоса из галереи"),
      "lines": dict(many(S), minItems=1, maxItems=12, description="реплики общей длиной до 3000 знаков"),
      "verbatim": dict(B,description="сохранить написание текста для синтезатора без подготовки"),
      "reference": desc("свой образец голоса, wav 3–12 секунд"),
      "reference_text": desc("точная расшифровка образца"), "ref": desc("то же, что reference"),
      "fast": B,
      "lang": desc("язык речи: russian, english, chinese, german, french, spanish, "
                   "italian, portuguese, japanese, korean"), **_COMMON},
     "", _voice_over, 1500),
    ("audio_transcribe", ("audio", "documents", "analyst"),
     "Расшифровать аудио или видеофайл в текст с таймкодами (faster-whisper, любая длина). "
     "path — путь к записи в рабочей папке Эры или в sources проекта. "
     "language — код языка речи. Работает на процессоре, видеокарту "
     "не занимает; длинная запись считается минуты. Возвращает path к субтитрам (.srt), json "
     "с отрезками и первые 1200 знаков текста — остальное читай из файлов.",
     {"path": desc("аудио или видео файл — путь в рабочей папке Эры"),
      "src": desc("то же, что path"), "file": desc("то же, что path"),
      "language": desc("код языка, по умолчанию ru")},
     "path", _audio_transcribe, 1800),
]


def names() -> tuple[str, ...]:
    return tuple(spec[0] for spec in SPECS)


def tools_for(mode: str) -> list:
    """Инструменты студии, доступные режиму; ничего — если студия выключена."""
    from era import studio

    if not studio.settings().get("enabled", True):
        return []
    return [tool(spec[1], spec[0], spec[2], spec[3], spec[4], spec[5], timeout=spec[6])
            for spec in SPECS if mode in spec[1]]
