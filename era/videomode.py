"""Инструменты режима «Монтаж роликов»: материалы, пресет, сборка, проверка.

Модель описывает ролик таймлайном и собирает его одним вызовом video_make —
команды ffmpeg за неё пишет era.videomake. Каждый инструмент возвращает факты
и следующий шаг, поэтому маленькой модели не нужно держать план в голове.

Форматы и их безопасные зоны — данные манифеста режима (modes/video/mode.yaml,
пресеты) поверх технических параметров videomake.PRESETS: новый пресет
добавляется записью в манифесте, без кода.
"""
from __future__ import annotations

import json
import os
import re
import shutil
import tempfile
import uuid
import wave
from pathlib import Path

from era import config, videomake, workmode

EDITORIAL_ENGINE = True
import threading
_BUILD_LOCK = threading.Lock()

_PROTECT = {"type": "array", "items": {"type": "number"}, "minItems": 4, "maxItems": 4,
            "description": "Область, которая целиком остаётся в кадре. Левая, верхняя, правая, нижняя "
                           "границы в долях исходника от 0 до 1. Учти всё движение. Без camera и зума."}
_SCENE = {
    "type": "object",
    "properties": {
        "src": {"type": "string", "description": "файл материала — имя из video_sources"},
        "protect": _PROTECT,
        "text": {"type": "string", "description": "текст отдельной титульной сцены"},
        "take": {"type": "array", "items": {"type": "number"},
                 "description": "границы отрезка клипа в секундах"},
        "duration": {"type": "number", "description": "длительность сцены в секундах (можно не задавать)"},
        "caption": {"type": "string", "description": "подпись на сцене"},
        "voice": {"type": "string", "description": "текст озвучки этой сцены до 300 знаков"},
        "motion": {"type": "string", "enum": ["in", "out", "pan", "none"],
                   "description": "движение кадра: приближение, отдаление, панорама, без движения"},
        "fit": {"type": "string", "enum": ["crop", "blur"],
                "description": "кадрировать по центру (crop) или на размытом фоне (blur)"},
    },
}
_TIMELINE = {
    "type": "object",
    "properties": {
        "preset": {"type": "string",
                   "description": "shorts (9:16), reels, tiktok, wide (16:9), "
                                  "square (1:1)"},
        "length": {"type": "number", "description": "длительность ролика в секундах"},
        "title": {"type": "string", "description": "заголовок в начале"},
        "end_title": {"type": "string", "description": "титр в конце"},
        "theme": {"type": "string", "enum": ["auto", "night", "sunset", "forest", "ocean", "warm", "mono"],
                  "description": "палитра титров-заставок"},
        "transition": {"type": "string", "enum": ["fade", "smooth", "slide", "zoom", "circle", "black", "cut"]},
        "voice": {"type": "array", "items": {"type": "string"},
                  "description": "озвучка по фразам на сцену по порядку (можно задать voice прямо в сцене)"},
        "subtitles": {"type": "boolean", "description": "субтитры из озвучки"},
        "music": {"type": "string", "description": "точный путь к выбранному треку или none"},
        "soundtrack": {"type":"string","description":"готовый микс на полную длину монтажа без других "
                       "дорожек и повторной нормализации. Длительность должна совпасть с точностью до кадра."},
        "music_volume": {"type": "number", "description": "0–1, по умолчанию 0.5"},
        "original_volume": {"type": "number",
                            "description": "0–1, по умолчанию включены только синхронные звуки H3"},
        "scenes": {"type": "array", "items": _SCENE, "description": "до 96 сцен по порядку"},
    },
}
_SCENE["properties"].update({
    "camera":{"type":"array","items":{"type":"array","items":{"type":"number"}},
              "description":"траектория камеры, массив [доля времени,x,y,зум]"},
    "at": {"type":"number","description":"начало в секундах от начала narration"},
    "cue": {"type":"integer","description":"вместо at — номер фразы из video_score с 1"},
    "host": {"type":"boolean","description":"кадр ведущего синхронно с narration-видео"},
    "focus": {"type":"array","items":{"type":"number"},"description":"центр кадрирования [x,y] от 0 до 1"},
    "chapter": {"type":"string","description":"заголовок главы для chapters.txt"},
    "graphic": {"type":"object","description":"диаграммы и выноски, вместо src или поверх",
                "properties":{**{k:{"type":"string"} for k in ("kind","tag","title","detail","unit","code","side","label","style","accent")},
                              **{k:{"type":"array","items":{"type":"string"}} for k in ("labels","notes","images")},
                              **{k:{"type":"array","items":{"type":"number"}} for k in ("values","beats","point","to")},
                              **{k:{"type":"number"} for k in ("max","decimals","radius","highlight")},
                              "value":{"description":"число для number/ring/grid или текст главы"}},
                "required":["kind"]},
    "sfx": {"description":"tick/tap/air/rise/none, файл или список {sound,offset,volume,pan}"},
})
_PIP = {"description":"Окно поверх видео. host либо объект {src,corner,shape,width,offset,delay,duration,sync,focus,fade}, false выключает"}
_SCENE["properties"]["pip"] = _PIP
_TIMELINE["properties"]["pip"] = _PIP
_INSERT = {"type":"object","properties":{**_SCENE["properties"],
           "until":{"type":"number","description":"конец вставки в секундах"},
           "through":{"type":"integer","description":"номер последней фразы включительно"}}}
_TIMELINE["properties"].update({
    "inserts":{"type":"array","items":_INSERT,"description":"перебивки поверх narration-видео вместо scenes, возвраты к ведущему автоматические"},
    "base":{"type":"string","description":"путь к прошлому timeline.json для точечной правки"},
    "patches":{"type":"array","items":{"type":"object","properties":{
        "scene":{"type":"integer"},"set":_SCENE,"replace":_SCENE}},
        "description":"scene с 1, set изменяет поля, replace полностью заменяет сцену"},
    "style":{"type":"string","description":"палитра диаграмм"},
    "accent":{"type":"string","description":"#RRGGBB"},
    "narration":{"type":"string","description":"непрерывный голос из аудио или видео. У сцен укажи at или cue, без voice"},
    "cues":{"description":"путь к карте video_score, SRT, VTT или массив [начало,конец,текст]"},
    "sound_design":{"type":"boolean","description":"редкие звуковые акценты по типу сцены"},
    "subtitle_style":{"type":"string","enum":["plain","pulse"]},
})
_TIMELINE["properties"].update({
    "continuity":{"type":"boolean","description":"Единое движение через соседние ракурсы одного процесса"},
    "silent":{"type":"boolean","description":"Не сочинять озвучку для немого монтажа"},
    "topic":{"type":"string","description":"Тема для автоматического написания сюжета по facts"},
    "facts":{"type":"array","items":{"type":"string"},"description":"Подтверждённые факты, выводы и условия из источника"},
    "audience":{"type":"string","description":"Для кого рассказываем"},
    "script":{"anyOf":[{"type":"string"},{"type":"array","items":{"type":"string"}}],
              "description":"Готовый текст. Для direction=layers можно передать список реплик, по одной на сцену"},
    "transcript":{"type":"string","description":"Расшифровка narration, когда нет файла cues"},
    "direction":{"type":"string","enum":["auto","layers","studio","graphics","exact"],
        "description":"layers — авторская анимация по тексту или фактам. exact — готовый монтаж. graphics — Canvas. studio — иллюстрации Ideogram, голос и музыка"},
    "adapt":{"type":"boolean","description":"false — читать дословно. По умолчанию длинный материал сокращается под length"},
    "narrator":{"type":"string","description":"ID студийного голоса"},
    "assets":{"type":"array","items":{"type":"object","properties":{
        "src":{"type":"string"},"about":{"type":"string"},"take":{"type":"array","items":{"type":"number"}},
        "focus":{"type":"array","items":{"type":"number"}}},"required":["src","about"]},
        "description":"Доступные кадры с описаниями видимого действия для автоматической режиссуры"},
    "pace":{"type":"string","enum":["speech","target"]},
    "editor":{"type":"boolean","description":"Отдельная постановка кадра моделью. false — только программная"}
})
_SCENE["properties"].update({
    "angle":{"type":"string","description":"wide/push/macro/follow/reverse/pull/overhead/profile"},
    "anchor":{"type":"string","description":"Точное слово реплики, на котором кадр изменится"},
    "select":{"type":"string","enum":["action","start"],"description":"выбрать участок с действием при отсутствии take"},
    "lock":{"type":"boolean","description":"Сохранить заданный план без авторежиссуры"},
    "action":{"type":"string","description":"Что изменяется перед зрителем"}
})
_SCENE["properties"].update({
    "background": {"type":"string", "description":"Цвет фона #RRGGBB. При наличии src фон берётся из файла."},
    "audio": {"type":"string", "description":"Путь к готовой озвучке этой сцены. Длина берётся из записи."},
    "layers": {"type":"array", "description":"Свободная композиция, от заднего плана к переднему. "
               "Текст или фигура. x,w в % ширины, y,h,size в % высоты. y — верх. x — левый край "
               "фигуры или точка выравнивания текста. У line w,h — смещения до конца. "
               "from_x,from_y — начало движения, delay и move в секундах.",
               "items":{"type":"object","properties":{
                   "text":{"type":"string"}, "shape":{"type":"string","enum":["rect","circle","line"]},
                   "align":{"type":"string","enum":["left","center","right"]}, "bold":{"type":"boolean"},
                   "font":{"type":"string","enum":["sans","narrow","mono","serif"]},
                   "color":{"type":"string","description":"#RRGGBB"},
                   "outline":{"type":"string","description":"Контрастный контур букв в #RRGGBB. Необязателен."},
                   **{k:{"type":"number"} for k in ("x","y","w","h","size","from_x","from_y","delay","move","opacity")}}}}
})


# The dialogue sees one detailed edit schema. Planning and background export
# have a smaller input vocabulary so a compact model can focus on the story.
_TIMELINE["properties"].update({
    "brief":{"type":"string","description":"Задание автору графики и требования к стилю"},
    "source_text":{"type":"string","description":"Путь к .txt или .md с готовым дикторским текстом в рабочей папке"},
    "redesign":{"type":"boolean","description":"С base поставить новую авторскую графику по прежнему дикторскому тексту"},
    "art_changes":{"type":"array","description":"Для base авторского выпуска — правки отдельных глав",
        "items":{"type":"object","properties":{"chapter":{"type":"integer"},"brief":{"type":"string"}},
                 "required":["chapter","brief"]}}
})
_STORY_INPUT = {"type":"object","properties":{
    k:_TIMELINE["properties"][k] for k in (
        "brief","source_text","topic","facts","audience","script","voice","narration","transcript","cues","assets",
        "preset","length","style","accent","music","music_volume","subtitles",
        "direction","editor","silent","pace","sound_design","adapt","narrator")}}
_QUEUE_INPUT = {"type":"object","description":"base — путь к плану video_story или timeline.json. "
    "Можно также передать готовый монтажный лист с scenes.",
    "properties":{"base":_TIMELINE["properties"]["base"],
                  "scenes":{"type":"array","items":{"type":"object"}},
                  "patches":{"type":"array","items":{"type":"object"}},
                  **_STORY_INPUT["properties"]}}
# Keep full scene details in one place. Patches and inserts use the same schema.
_TIMELINE["properties"]["patches"]["items"]["properties"].update({
    "set":{"type":"object","description":"изменяемые поля одной сцены"},
    "replace":{"type":"object","description":"новое содержимое сцены целиком"}})
_TIMELINE["properties"]["inserts"]["items"]={
    "type":"object","description":"поля сцены плюс until в секундах или through по номеру фразы"}

def _score_tool(args):
    from .video_score import score
    mode, project = workmode.current_project(create=True)
    if not project:
        return "ошибка: нужен проект монтажа"
    try:
        return score(args, _folders(project), project, config.load())
    except Exception as exc:
        return f"ошибка карты речи: {str(exc)[:350]}"


_TECH = ("w", "h", "fps", "scene", "transition", "length", "title", "caption", "sub", "safe")


def _presets() -> dict[str, dict]:
    """Пресеты режима: параметры движка, дополненные записью в манифесте."""
    mode = workmode.REGISTRY.get("video")
    out = {}
    for key, base in videomake.PRESETS.items():
        spec = dict(base)
        note = mode.presets.get(key) if mode is not None else None
        if note is not None:
            spec.update({k: v for k, v in note.spec.items() if k in _TECH})
            if note.spec.get("note"):
                spec["note"] = note.spec["note"]
        out[key] = spec
    if mode is not None:  # пресет, описанный в манифесте поверх базового формата
        for key, note in mode.presets.items():
            if key not in out and note.spec.get("base") in out:
                out[key] = {**out[note.spec["base"]],
                            **{k: v for k, v in note.spec.items() if k in _TECH},
                            "note": str(note.spec.get("note") or note.title)}
    return out


def _spec(preset: str) -> dict:
    found = _presets()
    return dict(found.get(preset, found["shorts"]))


def _draft(spec: dict) -> dict:
    """Черновик: вдвое меньше пикселей, кеглей и отступов — быстрые правки."""
    out = dict(spec, draft=True)
    for key in ("w", "h", "title", "caption", "sub"):
        out[key] = max(2, int(spec[key] // 2))
    out["safe"] = tuple(int(v // 2) for v in spec["safe"])
    return out


def _folders(project: Path | None) -> list[Path]:
    """Где искать материалы: та же папка, что показывает video_sources (sources
    проекта или рабочей папки, иначе сама рабочая папка), затем рабочая папка."""
    workdir = Path(config.workdir())
    found = _folder("", project)
    return ([found] if found is not None and found != workdir else []) + [workdir]


def _shape(w: int, h: int) -> str:
    if not w or not h:
        return ""
    kind = "горизонтальный" if w > h else "вертикальный" if h > w else "квадратный"
    return f" {w}×{h} ({kind})"


def _timeline(value) -> dict:
    """Таймлайн от модели: объект или строка JSON (маленькие модели часто
    присылают текстом)."""
    if isinstance(value, str):
        text = value.strip()
        try:
            value = json.loads(text)
        except ValueError:
            found = re.search(r"\{.*\}", text, flags=re.S)
            try:
                value = json.loads(found.group(0)) if found else None
            except ValueError:
                value = None
            if value is None:
                raise videomake.VideoError(
                    "timeline не разобрался: это не JSON — проверь запятые и кавычки, "
                    "скобки [{ }], и пришли timeline объектом, а не строкой") from None
    if not isinstance(value, dict):
        raise videomake.VideoError("timeline должен быть объектом JSON со списком scenes")
    return value


def _name(value) -> str:
    clean = re.sub(r"[^\w-]+", "-", str(value or "roller").strip()).strip("-.")[:48]
    return clean or "roller"


def _speaker():
    """Озвучка — синтез речи Эры (тот же голос, что и в диалоге)."""
    if _TTS["failed"]:
        return None
    if _TTS["engine"] is None:
        try:
            from era.tts import TTS

            _TTS["engine"] = TTS.from_config(config.load()["tts"])
        except Exception as e:  # noqa: BLE001 — без озвучки ролик всё равно соберётся
            _TTS["failed"] = True
            print(f"[video] синтез речи недоступен: {e}", flush=True)
            return None
    # Сохраняем тембр на весь ролик. Следующая сборка подхватит смену голоса в панели.
    from era import voice_profiles
    engine = _TTS["engine"]
    profile = voice_profiles.current(config.load().get("tts", {}))
    if profile:
        engine = engine.with_profile(profile)

    def speak(text: str, wav) -> float:
        engine.say(text, str(wav))
        with wave.open(str(wav)) as f:
            return f.getnframes() / f.getframerate()

    return speak


_TTS = {"engine": None, "failed": False}


def _place(src: Path, dst: Path) -> str:
    """Сохранить независимую копию в рабочей папке, не затрагивая прежние файлы."""
    try:
        with src.open("rb") as stream:
            candidate, number = dst, 1
            while True:
                if not os.path.lexists(candidate):
                    try:
                        # Имя может занять другой процесс между проверкой и записью.
                        out = candidate.open("xb")
                    except FileExistsError:
                        pass
                    else:
                        with out:
                            shutil.copyfileobj(stream, out, length=1024 * 1024)
                        return str(candidate)
                number += 1
                candidate = dst.with_name(f"{dst.stem}-{number}{dst.suffix}")
    except OSError:
        return ""


def _delivered_version(out: Path, project: Path | None) -> int:
    """Номер сданной владельцу версии, лежащей сейчас в out (0 — этот файл ему не
    показывали: промежуточная пересборка). Сданная версия опознается по отпечатку
    файла — размеру и времени; имя одно у всех сборок."""
    if project is None:
        return 0
    try:
        stat, data = out.stat(), workmode.project_load(project)
    except (OSError, ValueError):
        return 0
    for item in reversed(data.get("results") or []):
        if not isinstance(item, dict) or Path(str(item.get("path") or "")).name != out.name:
            continue
        if "size" not in item:  # старая запись без отпечатка — верим имени
            return int(item.get("version") or 0)
        if int(item.get("size") or -1) == stat.st_size and int(item.get("mtime") or -1) == stat.st_mtime_ns:
            return int(item.get("version") or 0)
    return 0


def _keep_previous(out: Path, project: Path | None) -> Path | None:
    """Сданную версию с тем же именем не затирать: она остаётся рядом под своим
    номером (roller.v1.mp4), и запись проекта ведёт к ней. Возвращает, куда
    перенесена. Промежуточная сборка, которую владельцу не показывали, номера не
    получает: иначе вторая пересборка до сдачи затирала бы настоящую первую
    версию — так и вышло в живом прогоне."""
    if not out.is_file():
        return None
    number = _delivered_version(out, project)
    if not number:
        return None
    version = number
    moved = out.with_name(f"{out.stem}.v{number}{out.suffix}")
    while moved.is_file():  # номер занят более ранней сборкой — следующий свободный
        number += 1
        moved = out.with_name(f"{out.stem}.v{number}{out.suffix}")
    out.rename(moved)
    workmode.point_result(project, version, moved)
    return moved


def _restore_previous(moved: Path | None, out: Path, project: Path | None = None) -> None:
    """Сборка не удалась — прежняя версия возвращается на место: проект не
    должен остаться без результата из-за неудачной пересборки."""
    if moved is None or not moved.is_file() or out.exists():
        return
    moved.rename(out)
    poster = moved.with_suffix(".jpg")
    if poster.is_file() and not out.with_suffix(".jpg").exists():
        poster.rename(out.with_suffix(".jpg"))
    digits = re.search(r"\.v(\d+)$", moved.stem)
    if digits:
        workmode.point_result(project, int(digits.group(1)), out)


def poster(path) -> str:
    """Кадр-постер для карточки результата — когда рядом с роликом его нет."""
    import hashlib

    target = Path(path)
    folder = Path(config.CACHE_DIR) / "video-posters"
    folder.mkdir(parents=True, exist_ok=True)
    key = hashlib.sha256(str(target.resolve()).encode()).hexdigest()[:16]
    out = folder / f"{key}-{target.stat().st_mtime_ns}.jpg"
    if not out.is_file():
        videomake.poster_frame(target, out, 1.4)
    return str(out)


def _latest(project: Path | None) -> Path | None:
    if project is None:
        return None
    try:
        results = workmode.project_load(project).get("results") or []
        last = Path(str(results[-1].get("path") or ""))
        if last.is_file():
            return last
    except (OSError, ValueError, KeyError, IndexError, TypeError):
        pass
    files = sorted((project / "out").glob("*.mp4"), key=lambda p: p.stat().st_mtime, reverse=True) \
        if (project / "out").is_dir() else []
    return files[0] if files else None


def tools(ui_getter=None, *, brain=None) -> list:
    from . import stage_look, video_rushes
    from . import video_writer
    from .video_select import tool as select_tool
    from .video_export import tool as export_tool
    from .studio.tools import tools_for as studio_tools
    from .professions.audio import mix_tools
    return [
        workmode._tool(
            "video_rushes","Подобрать моменты внутри клипа для перебивок. Возвращает take, focus, "
            "пик движения и путь к листу кадров. Для содержания открой лист через image_inspect.",
            {"src":{"type":"string"},"duration":{"type":"number","description":"длина нужной вставки"},
             "start":{"type":"number","description":"начало поиска в секундах"},
             "span":{"type":"number","description":"длина окна поиска, до 360 секунд"},
             "atlas":{"type":"boolean","description":"лист из начала, пика, конца каждого интервала"}},
            ["src"],video_rushes.tool,timeout_s=900),
        workmode._tool(
            "video_story","Сохранить монтажный план до рендера. Передай timeline с topic и facts, готовым "
            "script или narration и cues. Для авторской анимации укажи direction=layers и brief. "
            "Путь к плану передай в video_make через base.",
            {"timeline":_STORY_INPUT},["timeline"],lambda a: video_writer.board(a,brain),timeout_s=1800),
        workmode._tool(
            "video_select", "Собрать новую запись из выбранных фраз или отрезков, укоротить паузы. "
            "Возвращает новые narration и cues, сохраняет оригинал. Применяй по просьбе сократить запись.",
            {"src":{"type":"string"},"cues":{"type":"string","description":"SRT, VTT или карта video_score"},
             "phrases":{"type":"array","items":{"type":"array","items":{"type":"integer"}},
                        "description":"границы отрезков по номерам фраз с единицы включительно"},
             "keep":{"type":"array","items":{"type":"array","items":{"type":"number"}},
                     "description":"отрезки в секундах вместо phrases"},
             "handles":{"type":"number","description":"запас на стыках в секундах, 0.12"},
             "pause":{"type":"number","description":"до скольких секунд сократить долгие паузы"},
             "threshold":{"type":"number","description":"порог длинной паузы, по умолчанию 1.25 с"}},
            ["src"],select_tool,timeout_s=1800),
        workmode._tool(
            "video_queue", "Поставить длительный или пакетный рендер в очередь. Без повторного диалога. "
            "Возвращает ID задачи, не готовый файл. Для мгновенного результата video_make.",
            {"timeline":_QUEUE_INPUT, "name":{"type":"string"},
             "formats":{"type":"array","items":{"type":"string"},"description":"список форматов экспорта"},
             "priority":{"type":"integer","description":"0 низкий, 1 обычный, 2 высокий"},
             "after":{"type":"string","description":"ID задачи, успех которой нужен для старта"}},
            ["timeline"],lambda a: export_tool(a,brain=brain),timeout_s=1800),
        workmode._tool(
            "video_score", "Разобрать запись на смысловые отрезки для монтажа. Передай cues (SRT/VTT), "
            "transcript (текст без времени) или recognize=true для распознавания речи штатным STT. "
            "Без них найдёт интервалы звука. Пишет карту JSON в проект, отдаёт по 45 фраз.",
            {"src":{"type":"string"},"transcript":{"type":"string"},"cues":{"type":"string"},
             "recognize":{"type":"boolean"},"offset":{"type":"integer"}}, ["src"], _score_tool, timeout_s=1800),
        workmode._tool(
            "video_sources",
            "Материалы для ролика: клипы, фото, музыка в папке. Показывает имя, тип, "
            "длительность и ориентацию каждого файла, сколько нужно сцен и как кадрировать. "
            "path — папка (по умолчанию sources в рабочей папке). preview — имя файла: "
            "вырезает кадры этого клипа или фото и показывает их владельцу (путь к листу "
            "вернётся — посмотри его image_inspect, чтобы понять, что в кадре).",
            {"path": {"type": "string", "description": "папка с материалами (можно не указывать)"},
             "preview": {"type": "string", "description": "файл, кадры которого нужно посмотреть"},
             "protect": _PROTECT,
             "focus": _SCENE["properties"]["focus"],
             "formats": {"type": "array", "items": {"type": "string"},
                         "description": "Сравнить кадрирование preview с protect в выбранных форматах"}},
            [], lambda a: _sources_tool(a, ui_getter)),
        workmode._tool(
            "video_preset",
            "Формат ролика: размер, длина, безопасная зона площадки и советы под неё. "
            "preset — идентификатор (shorts, reels, tiktok, wide, square, draft); без него — "
            "список всех форматов.",
            {"preset": {"type": "string", "description": "идентификатор формата (можно не указывать)"}},
            [], _preset_tool),
        workmode._tool(
            "video_make",
            "Смонтировать MP4 из сцен. Для генерации отдельного клипа по описанию или фото есть video_gen. "
            "Для авторской анимации в timeline достаточно direction=layers, "
            "brief и готового script или topic с facts. Для точного монтажа в scenes передай "
            "оформление (background, layers), исходники (src) и озвучку (voice или audio). "
            "Для правок есть base. Готовый ролик проверяется и показывается автоматически.",
            {"timeline": _TIMELINE,
             "name": {"type": "string", "description": "имя файла без расширения (по умолчанию roller)"},
             "draft": {"type": "boolean",
                       "description": "true — черновик вдвое меньшего размера (быстро проверить идею)"}},
            ["timeline"], lambda a: _make_tool(a, ui_getter, brain=brain), timeout_s=7200),
        workmode._tool(
            "video_lock",
            "Зафиксировать фон исходного клипа H3 при неподвижной камере без новой генерации. "
            "Укажи область всех движений с запасом. Вне неё остаётся рисунок reference или первый кадр. "
            "Сохраняет звук и отдельную версию. Проверь стыки области в video_check.",
            {"path": {"type": "string", "description": "исходный MP4 H3 в проекте с .gen.json"},
             "motion_box": {"type": "array", "items": {"type": "number", "minimum": 0, "maximum": 1},
                            "minItems": 4, "maxItems": 4, "description": "лево, верх, право, низ в долях кадра"},
             "reference": {"type": "string", "description": "исходная иллюстрация первого кадра"},
             "feather": {"type": "number", "minimum": 0, "maximum": .15,
                         "description": "ширина мягкой границы в долях короткой стороны"}},
            ["path", "motion_box"], _lock_tool, timeout_s=300),
        workmode._tool(
            "video_check",
            "Проверить длительность, формат, громкость, тишину и застывшие кадры. "
            "Показать кадры владельцу. question для осмотра локальной Qwen. motion для измерения "
            "движения деталей на отдельном плане до 16 с. По умолчанию последний ролик проекта.",
            {"path": {"type": "string", "description": "файл ролика (можно не указывать)"},
             **stage_look.SELECTION},
            [], lambda a: _check_tool(a, ui_getter), timeout_s=300),
        *mix_tools(), *studio_tools("video"),
    ]


def stage_frames(text: str, attachments: list[str]) -> list[str]:
    """Только вложения из панели. Пути из текста и команд модели сюда не попадают."""
    frames = {i: Path(raw) for i, raw in enumerate(attachments)
              if Path(raw).suffix.lower() in {".png", ".jpg", ".jpeg", ".webp"}}
    if not frames:
        return attachments
    state = workmode.state()
    if state["active"] != "video":
        # Для короткого «оживи» достаточно расширения, имя файла режим не выбирает.
        match = workmode.REGISTRY.match(text + " " + next(iter(frames.values())).suffix)
        if not state["auto"] or not match or match.id != "video":
            return attachments

    from PIL import Image

    root = Path(config.workdir()).resolve()
    sources = root / "sources"
    staged = list(attachments)
    created = []
    try:
        for i, src in frames.items():
            if not src.is_absolute() or workmode._inside(src, root):
                continue
            if not workmode._inside(sources, root):
                raise ValueError("Папка sources находится за пределами рабочей папки Эры")
            # Проверяем и копируем из одного дескриптора. Оригинал остаётся у владельца.
            with src.open("rb") as stream:
                with Image.open(stream, formats=["PNG", "JPEG", "WEBP"]) as im:
                    im.verify()
                stream.seek(0)
                sources.mkdir(parents=True, exist_ok=True)
                stem = re.sub(r"[^\w-]+", "_", src.stem)[:40]
                with tempfile.NamedTemporaryFile(dir=sources, prefix=stem + "_",
                                                 suffix=src.suffix.lower(), delete=False) as out:
                    created.append(Path(out.name))
                    shutil.copyfileobj(stream, out)
                    staged[i] = Path(out.name).as_posix()
    except Exception:
        for path in created:
            path.unlink(missing_ok=True)
        raise
    return staged


def _folder(asked: str, project: Path | None) -> Path | None:
    """Папка материалов: явная (внутри рабочей папки), иначе sources — в проекте,
    затем в рабочей папке."""
    workdir = Path(config.workdir())
    if asked:  # явно названная папка: нет её — честная ошибка, а не откат на sources
        wanted = Path(asked)
        options = [wanted if wanted.is_absolute() else workdir / wanted]
        if project is not None:
            options.append(project / asked)
    else:
        options = ([project / "sources"] if project is not None else []) + [workdir / "sources", workdir]
        # пустая sources нового проекта не перебивает папку с материалами
        filled = [o for o in options if o.is_dir() and any(
            p.is_file() and p.suffix.lower() in videomake.MEDIA_EXT for p in o.iterdir())]
        options = filled or options
    return next((o for o in options if o.is_dir() and videomake._inside(o, [workdir])), None)


def _material(name: str, folder: Path, project: Path | None) -> Path | None:
    """Файл материала по имени — только внутри рабочей папки."""
    workdir = Path(config.workdir())
    wanted = Path(name.strip())
    options = [wanted] if wanted.is_absolute() else [folder / wanted, workdir / wanted]
    if project is not None and not wanted.is_absolute():
        options += [project / "sources" / wanted, project / wanted]
    return next((o for o in options if o.is_file() and videomake._inside(o, [workdir])), None)


def _preview(src: Path, mode_id: str, ui_getter, *, project=None, args=None) -> str:
    """Кадры одного материала — чтобы модель и владелец увидели, что в нём:
    контактный лист показывается в чате, путь возвращается для image_inspect."""
    from PIL import Image, ImageOps

    try:
        info = videomake.probe(src)
        args = args or {}
        base = Path(project) if project else Path(config.workdir()) / "work" / mode_id
        out = base / "build" / "preview"
        if not videomake._inside(out, [Path(config.workdir())]) or out.resolve() != out:
            raise videomake.VideoError("Папка предпросмотра за пределами проекта")
        out.mkdir(parents=True, exist_ok=True)
        sheet = out / f"{src.stem[:36]}-{uuid.uuid4().hex[:10]}.jpg"
        if "protect" in args:
            from . import video_framing
            names = args.get("formats", ["wide", "square", "shorts"])
            if (not isinstance(names, list) or not 1 <= len(names) <= 6
                    or any(not isinstance(n, str) or n not in _presets() for n in names)):
                raise videomake.VideoError("Выбери от одного до шести форматов из video_preset")
            note = video_framing.preview(src, info, sheet, {n: _spec(n) for n in names},
                                         args["protect"], videomake._focus(args) if "focus" in args else None)
        elif "formats" in args:
            raise videomake.VideoError("Для сравнения форматов задай границы protect")
        elif info["kind"] == "video":
            moments = videomake.contact_sheet(src, sheet, info["dur"], count=6)
            note = f"кадры клипа на {', '.join(f'{m:.1f}' for m in moments)} с"
        elif info["kind"] == "photo":
            with Image.open(src) as im:
                preview = ImageOps.exif_transpose(im).convert("RGB")
                preview.thumbnail((960, 960), Image.Resampling.LANCZOS)
                preview.save(sheet, quality=90)
            note = "фото целиком"
        else:
            return f"«{src.name}» — звук без картинки: годится только в music."
    except (videomake.VideoError, OSError) as e:
        return f"ошибка: {e}"
    try:
        ui = ui_getter() if ui_getter else None
        if ui is not None:
            ui.log_image(sheet, f"{src.name}: {note}")
    except Exception:  # noqa: BLE001 — без панели путь к листу и так вернётся
        pass
    return (f"Кадры «{src.name}» ({note}). Лист: {sheet} — открой его image_inspect (path), "
            "чтобы понять, что в кадре, и выбрать лучший момент.")


def _sources_tool(args: dict, ui_getter) -> str:
    mode, project = workmode.current_project(create=False)
    if mode is None:
        return "ошибка: режим не включён."
    workdir = Path(config.workdir())
    asked = str(args.get("path") or "").strip()
    folder = _folder(asked, project)
    preview = str(args.get("preview") or "").strip()
    if preview:
        src = _material(preview, folder or workdir, project)
        if src is None:
            return f"ошибка: нет файла «{preview}» в материалах (рабочая папка {workdir})."
        return _preview(src, mode.id, ui_getter, project=project, args=args)
    if folder is None:
        return (f"ошибка: папка материалов не найдена ({asked or 'sources'}). Положи клипы, фото и "
                f"музыку в рабочую папку {workdir} или sources.")
    items = videomake.scan(folder)
    if not items:
        return (f"В папке {folder} нет клипов, фото и музыки. Для генерации по описанию есть video_gen. "
                "Для монтажа по тексту можно передать в video_make script или source_text.")
    lines = []
    for n, item in enumerate(items, 1):
        kind = {"video": "видео", "photo": "фото", "music": "музыка"}[item["kind"]]
        extra = ""
        if item["kind"] == "video":
            extra = f", {item['dur']:.1f} с" + (", со звуком" if item["audio"] else ", без звука")
        elif item["kind"] == "music":
            extra = f", {item['dur']:.0f} с"
        lines.append(f"{n}. {item['name']} — {kind}{_shape(item['w'], item['h'])}{extra}")
    clips = [i for i in items if i["kind"] == "video"]
    photos = [i for i in items if i["kind"] == "photo"]
    wide = [i for i in clips + photos if i["w"] > i["h"]]
    enough = round(sum(i["dur"] for i in clips) / 3) if clips else 0
    advice = []
    if wide:
        advice.append("проверь preview и задай protect вокруг главного объекта на всём отрезке. "
                      "Сравни formats до сборки. Без protect можно выбрать focus либо fit=blur")
    advice.append("свои треки из этой папки укажи в music (по имени файла)")
    return (f"Материалы ({len(items)}): {folder}\n" + "\n".join(lines)
            + f"\nКлипов: {len(clips)}, фото: {len(photos)}."
            + (f" Суммарно клипов хватит на {enough} сцен по 3 с." if clips else "")
            + "\nСоветы: " + "; ".join(advice) + "."
            + "\nЧто в кадре — посмотри заранее: video_sources (preview: имя файла) покажет кадры. "
            "Достаточно первого материала и тех, где важно, что в кадре; первой сценой ставь самый "
            "выразительный момент."
            + "\nДля video_story укажи assets с src и описанием действия about. Для точного монтажа передай scenes.")


def _preset_tool(args: dict) -> str:
    asked = str(args.get("preset") or "").strip().lower()
    found = _presets()
    if asked and asked not in found:
        return "ошибка: нет формата «" + asked + "». Есть: " + ", ".join(found) + "."
    lines = []
    for key, spec in found.items():
        if asked and key != asked:
            continue
        left, right, top, bottom = spec["safe"]
        lines.append(
            f"{key} — {spec.get('note', '')}: {spec['w']}×{spec['h']}, {spec['fps']} fps, длина по "
            f"умолчанию {spec['length']} с, сцена по умолчанию {spec['scene']} с; заголовок "
            f"{spec['title']} px, подпись {spec['caption']} px, субтитры {spec['sub']} px; переход "
            f"{spec['transition']}; безопасная зона (не закрывается интерфейсом площадки): сверху "
            f"{top}, снизу {bottom}, слева {left}, справа {right} px.")
    tail = ("Для двух площадок сразу бери shorts: его безопасная зона самая узкая."
            if asked else "Свои треки — в music, свои размеры — только через пресет манифеста режима.")
    return "Форматы ролика:\n" + "\n".join(f"- {line}" for line in lines) + "\n" + tail


def expand_timeline(value, project):
    from .video_recipes import defaults
    from . import video_film
    tl = video_film.request_defaults(_timeline(value),workmode._REQUEST.get("text"))
    if not tl.get("base") and (tl.get("template") or tl.get("recipe") or
            any(isinstance(r, str) or isinstance(r,dict) and r.get("asset_id")
                for r in (tl.get("scenes") or []) + (tl.get("inserts") or []))):
        raise videomake.VideoError("Для нового видео опиши собственные сцены. Для старого проекта передай base.")
    if tl.get("redesign") and not tl.get("base"):
        raise videomake.VideoError("redesign требует путь к прежнему плану в base")
    if tl.get("base"):
        base = videomake.resolve(tl["base"],[project,*_folders(project)])
        if base.suffix.lower() != ".json":
            raise videomake.VideoError("base: нужен timeline.json")
        stored = json.loads(base.read_text(encoding="utf-8-sig"))
        old = stored.get("timeline",stored)
        if tl.get("redesign"):
            return video_film.redesign(old,tl)
        if tl.get("recipe") and tl.get("recipe") != old.get("recipe"):
            for key in ("style","music","music_volume","subtitle_style","sound_design","transition"):
                old.pop(key,None)
        tl = {**old, **tl}
        tl.pop("base",None)
    from . import video_assets
    if tl.get("film") and tl.get("patches"):
        for patch in tl["patches"]:
            if "replace" in patch or set(patch.get("set",{}))-{"voice"}:
                raise videomake.VideoError("Графику меняй через art_changes с chapter и brief. Для текста диктора доступен set.voice.")
    if tl.get("direction")=="authored" and not tl.get("film"):
        if tl.get("template") or tl.get("assets") or any(
                r.get("src") or r.get("host") or r.get("pip") for r in tl.get("scenes",[])):
            raise videomake.VideoError("Для монтажа исходных клипов сохрани scenes и убери direction=authored.")
        return defaults(tl)
    tl=video_assets.expand(tl)
    for patch in tl.pop("patches",[]):
        i = int(patch["scene"])-1
        if not 0 <= i < len(tl.get("scenes",[])):
            raise videomake.VideoError(f"Нет сцены {i+1} в исходном плане")
        if "replace" in patch:
            tl["scenes"][i] = patch["replace"]
        else:
            scene = tl["scenes"][i]
            if tl.get("production") and patch.get("set",{}).get("src"):
                scene.pop("prompt", None)
            if scene.get("graphic") and not scene.get("src") and (
                    set(patch["set"]) & {"camera","motion"}) and not patch["set"].get("src"):
                raise videomake.VideoError("Камера клипа не меняет рисованную сцену. Меняй graphic или выбирай redesign для всего выпуска.")
            for field,value in patch["set"].items():
                if field == "graphic" and isinstance(value,dict) and isinstance(scene.get(field),dict):
                    scene[field].update(value)
                elif value is None:
                    scene.pop(field,None)
                else:
                    scene[field] = value
    return defaults(video_assets.expand(tl))


def _make_tool(args: dict, ui_getter, *, brain=None) -> str:
    if not _BUILD_LOCK.acquire(blocking=False):
        return "ошибка: уже идёт монтаж. Не начинай повторную сборку."
    try:
        return _build_once(args,ui_getter,brain=brain)
    finally:
        _BUILD_LOCK.release()


def _build_once(args: dict, ui_getter, *, brain=None) -> str:
    mode, project = workmode.current_project(create=True)
    if mode is None:
        return "ошибка: режим не включён — ролик собирается внутри режима."
    build = None
    moved, out = None, None  # out не задан, если timeline не разобрался
    try:
        from . import video_writer, video_studio
        original = expand_timeline(args.get("timeline"), project)
        tl = video_writer.edit(brain,original,_folders(project),project)
        preset = str(tl.get("preset") or "shorts").strip().lower()
        if preset not in _presets():
            return "ошибка: нет формата «" + preset + "». Есть: " + ", ".join(_presets()) + "."
        spec = _draft(_spec(preset)) if args.get("draft") else _spec(preset)
        tl["preset"] = preset
        name = _name(args.get("name"))
        out = project / "out" / f"{name}.mp4"
        import uuid
        build = project / "build" / name / uuid.uuid4().hex[:8]
        build.mkdir(parents=True,exist_ok=True)
        staged=build/"finished.mp4"
        (build/"input.json").write_text(json.dumps(tl,ensure_ascii=False,indent=2),encoding="utf-8")
        print(f"[video] сборка {out.name} ({preset}{', черновик' if spec.get('draft') else ''})",
              flush=True)
        needs_speech = not tl.get("narration") and (
            tl.get("voice") or any(s.get("voice") and not s.get("audio") for s in tl.get("scenes",[])))
        def stage(text):
            print(f"[video] {text}", flush=True)
        def cancelled():
            return bool(getattr(brain,"interrupt",None) and brain.interrupt.is_set())
        if tl.get("production"):
            speaker = video_studio.produce(tl, project, _folders(project), build, stage, cancelled,
                                          brain=brain, original=original)
        else:
            speaker = _speaker() if needs_speech and not tl.get("silent") else None
        result = videomake.render(
            tl, spec, out=staged, build=build, roots=_folders(project),
            voice=speaker, music_folders=_folders(project), cache=Path(config.CACHE_DIR), on_stage=stage)
        if tl.get("production") or tl.get("film"):
            if cancelled():
                raise videomake.VideoError("Монтаж остановлен")
            stage("проверка готового MP4 и контрольных кадров")
            video_studio.review(tl, result, build, destination=out)
            if cancelled():
                raise videomake.VideoError("Монтаж остановлен")
        out.parent.mkdir(parents=True,exist_ok=True)
        moved=_keep_previous(out,project)
        staged.replace(out)
        result["path"]=str(out)
        try:
            staged.with_suffix(".jpg").replace(out.with_suffix(".jpg"))
        except OSError:
            result["warnings"].append("Не удалось обновить постер")
    except videomake.VideoError as e:
        if out is not None:
            _restore_previous(moved, out, project)
        hint = f" Готовый план для base={build / 'input.json'}" if build and (build / "input.json").is_file() else ""
        return f"ошибка: {e}{hint}"
    except Exception as e:  # noqa: BLE001 — причина уходит модели, а не в падение хода
        if out is not None:
            _restore_previous(moved, out, project)
        hint = f" Готовый план для base={build / 'input.json'}" if build and (build / "input.json").is_file() else ""
        return f"ошибка: сборка не удалась ({type(e).__name__}: {str(e)[:200]}){hint}"
    link = _place(out, Path(config.workdir()) / out.name)
    if not args.get("draft") and preset!="draft":
        return _finish_video(ui_getter,project,result,build,tl)
    scenes = result["scenes"]
    shown = "; ".join(
        f"{s['n']}) {s['start']:.1f}–{s['start'] + s['duration']:.1f} с "
        + (Path(s["src"]).name if s["src"] else s.get("graphic") or "титр")
        + (f" «{s['caption']}»" if s["caption"] else "") for s in scenes)
    lines = [f"Собрала ролик: {result['path']}",
             f"Длительность {result['duration']:.1f} с; {result['w']}×{result['h']}, {result['fps']} fps; "
             f"сцен: {len(scenes)}; переход {result['transition']} {result['overlap']} с; "
             f"{result['size_mb']} МБ; собрано за {result['seconds']} с ({result['encoder']}).",
             f"Сцены: {shown}."]
    if (build/"direction.json").exists():
        lines.append(f"Режиссура по времени: {build / 'direction.json'}")
    if result["title"]:
        lines.append(f"Заголовок: «{result['title']}».")
    audio = ("Запись: " + Path(result["master"]).name if result.get("master") else
             f"Озвучка: {result['voices']} фраз")
    lines.append(f"Монтажные материалы (timeline.json, speech.srt, chapters.txt): {build}")
    lines.append(f"{audio}; субтитры: "
                 f"{'включены' if result['subtitles'] else 'выключены'}. Музыка: {result['music']}.")
    lines.append("Предупреждения: " + ("; ".join(result["warnings"]) + "." if result["warnings"]
                                       else "нет."))
    if link:
        lines.append(f"Копия в рабочей папке: {link}")
    if spec.get("draft"):
        lines.append("Это черновик вдвое меньшего размера: после правок собери финал без draft.")
    lines.append("Черновик готов. Для финала используй base с сохранённым планом, без draft.")
    return "\n".join(lines)


def _finish_video(ui_getter,project,result,build,tl):
    path=Path(result["path"])
    duration=result["duration"]
    summary=f"{duration:.1f} с · {result['w']}×{result['h']} · {result['fps']} fps"
    warnings=list(result["warnings"])
    if tl.get("film"):
        summary+=f" · {len(tl['film']['chapters'])} авторских глав"
    if tl.get("production"):
        count = sum(bool(s.get("prompt")) for s in tl["scenes"])
        summary += f" · Создано с помощью ИИ · Ideogram 4.6 dev × {count}"
        if result["voices"]:
            summary += f" · Qwen3-TTS 1.7B ({result['voices']} фраз)"
        if result["music"].startswith("ace-"):
            summary += " · ACE-Step 1.5"
        if tl["production"].get("adapted"):
            summary += " · Текст адаптирован под хронометраж"
    _,current=workmode.current_project(create=False)
    if project!=current:
        return f"Видео сохранено. {summary}. Проект переключён во время работы.\n{path}"
    try:
        if result.get("review"):
            review = result["review"]
            if review.get("visual"):
                summary += "\nКонтроль кадров · " + review["visual"]
            workmode.observe_tool("video_check")
            ui = ui_getter() if ui_getter else None
            if ui and (build / "review.jpg").exists():
                ui.log_image(build / "review.jpg", "Контрольные кадры выпуска")
            checked = ""
        else:
            checked=_check_tool({"path":str(path)},ui_getter)
        if checked.startswith("ошибка:"):
            warnings.append(checked)
        elif checked:
            workmode.observe_tool("video_check")
            for row in checked.splitlines():
                if row.startswith("- замечания:") and "программно всё в порядке" not in row:
                    warnings.append(row.removeprefix("- замечания:").strip())
    except Exception as exc:
        warnings.append("Нет отчёта о качестве: "+str(exc)[:130])
    try:
        _,current=workmode.current_project(create=False)
        if current!=project:
            return f"Видео сохранено. {summary}. Проект переключён.\n{path}"
        receipt=workmode._deliver_tool(dict(path=str(path),title=tl.get("title") or path.stem,
                                      summary=summary,facts=warnings),ui_getter)
        if receipt.startswith("ошибка:"):
            warnings.append(receipt)
        else:
            workmode.observe_tool("work_deliver")
    except Exception as exc:
        warnings.append("Не удалось показать карточку: "+str(exc)[:160])
    details="\n"+"\n".join(warnings[:4]) if warnings else ""
    return f"Видео сохранено. {summary}.\n{path}{details}\nПлан: {build / 'timeline.json'}"


def _lock_tool(args):
    from . import video_still
    from .professions import Work
    from .studio.tools import _out
    mode, project = workmode.current_project(create=False)
    if not project or not mode or mode.id != "video" or not workmode._inside(project, Path(config.workdir())):
        return "ошибка: выбери проект монтажа"
    w = Work(project.resolve())
    try:
        with _BUILD_LOCK:
            src = w.source(args.get("path"))
            if not src.is_relative_to(w.project):
                raise ValueError("Выбери исходник внутри текущего проекта")
            ref = w.source(args["reference"]) if args.get("reference") else None
            out = _out(w, src.stem[:64] + "-lock.mp4")
            result = video_still.lock_background(src, out, args.get("motion_box"),
                                                 reference=ref, feather=args.get("feather", .032))
            return json.dumps(result, ensure_ascii=False)
    except (ValueError, OSError, RuntimeError) as exc:
        return f"ошибка фиксации фона: {exc}"


def _check_tool(args: dict, ui_getter) -> str:
    from . import stage_look, video_flow
    mode, project = workmode.current_project(create=False)
    if mode is None:
        return "ошибка: режим не включён."
    asked = str(args.get("path") or "").strip()
    target = Path(asked) if asked else _latest(project)
    if asked and not target.is_absolute():
        base = [project, project / "sources" if project else None,
                Path(config.workdir()), Path(config.workdir()) / "work" / mode.id]
        target = next((o / asked for o in base if o is not None and (o / asked).is_file()), None)
    if target is not None and not workmode._inside(target, Path(config.workdir())):
        return "ошибка: ролик должен находиться в рабочей папке Эры."
    if target is None or not target.is_file():
        return "ошибка: файл ролика не найден. Передай path существующего клипа или результата сборки."
    folder = (project or Path(config.workdir()) / "work" / mode.id) / "build" / "check"
    if not workmode._inside(folder, Path(config.workdir())):
        return "ошибка: папка осмотра должна оставаться в рабочей папке Эры."
    details = ""
    try:
        folder.mkdir(parents=True, exist_ok=True)
        facts = videomake.check(target, work=folder)
        # One unique file per review. Existing images can belong to a different project or chat.
        sheet = folder / f"review-{uuid.uuid4().hex}.jpg"
        moments, motion = stage_look.select(target, args, {"inspection": facts}, preview=True)
        if args.get("question"):
            variation = {}
            details = stage_look.observe([(target, t) for t in moments], args["question"],
                                         preview=sheet, variation_out=variation, motion=motion)
            if caution := variation.get("caution"):
                facts["warnings"].append(caution)
            if not stage_look.local(config.load()["brain"]) and motion:
                details = video_flow.summary(motion) + "\n" + details
        else:
            moments = videomake.contact_sheet(target, sheet, facts["duration"], moments=moments)
            details = video_flow.summary(motion)
    except (videomake.VideoError, OSError, ValueError) as e:
        return f"ошибка: {e}"
    shown = False
    try:
        ui = ui_getter() if ui_getter else None
        if ui is not None:
            ui.log_image(sheet, "Контрольные кадры · " + " · ".join(f"{m:.2f} с" for m in moments))
            shown = True
    except Exception:  # noqa: BLE001 — без панели факты и так передаются модели
        shown = False
    lines = [f"Проверка {target}:",
             f"- длительность {facts['duration']:.1f} с; {facts['w']}×{facts['h']}, {facts['fps']} fps; "
             f"{facts['video'] or '?'} + {facts['audio'] or 'без звука'}; {facts['size_mb']} МБ."]
    if facts.get("drift"):
        m = facts["drift"]
        lines.append(f"- изменение цвета к {m['at_s']} с относительно начала, RGB {m['delta_rgb']}, "
                     f"сходное изменение на {m['area_percent']}% кадра. Оцени замысел освещения.")
    if facts["loudness"]:
        lines.append(f"- громкость {facts['loudness']} LUFS, пик {facts['peak'] or facts['loudest']} dBFS "
                     f"(норма −14 LUFS, пик не выше −1 dBFS).")
    lines.append("- замечания: " + ("; ".join(facts["warnings"]) + "." if facts["warnings"]
                                   else "программно всё в порядке."))
    marks = ", ".join(f"{m:.3f}" for m in moments)
    lines.append(f"- кадры на отметках {marks} с " +
                 ("показаны владельцу в чате. " if shown else "") + f"Лист {sheet}.")
    if details:
        lines.append(details)
    lines.append("Отчёт завершён. Пауза для чтения графика допустима. Не пересобирай автоматически.")
    return "\n".join(lines)
