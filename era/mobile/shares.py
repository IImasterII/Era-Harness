"""Explicit, device-bound handoff from a trusted host turn to its paired phone."""
from __future__ import annotations

import hashlib
import os
from pathlib import Path
import re
import sqlite3
import time

from era import config, desktop_files, runtime
from . import bridge

_DENIED = "Нужна действующая привязка телефона и разрешение команд на ПК."
_CAPTURE = re.compile(r"(?i)\b(?:скрин\w*|сним(?:ок|к\w*)|сфотографируй|засними|покажи (?:мне )?(?:окно|экран))\b")
_SEND = re.compile(r"(?i)\b(?:пришли|скинь|вы[шс]ли|пришлите|присла[тл]\w*|отправ\w*|перекинь|передай|"
                   r"приложи(?:те)?|дай скачать|сбрось|кинь|прикреп\w*|перешли|загрузи|выдай)\b")
_PHONE = re.compile(r"(?i)\b(?:телефон\w*|смартфон\w*|мобильн\w*|андроид\w*|android|галере[юия])\b")
_FILE = re.compile(r"(?i)\b(?:файл\w*|архив\w*|документ\w*|картинк\w*|фото|копию|видео|запись|"
                   r"презентаци\w*|таблиц\w*)\b|\.[a-z0-9]{1,12}\b")
_NO_SEND = re.compile(r"(?i)\bне\s+(?:(?:нужно|надо|стоит)\s+)?(?:при[шс]л\w*|отправ\w*|скиды?\w*|"
                      r"скин\w*|присыла\w*|передава\w*|передай|пересыла\w*|прикреп\w*|прилож\w*|приклады\w*|перекиды\w*)\b")
_NO_CAPTURE = re.compile(
    r"(?i)\b(?:не\s+(?:(?:нужно|надо|стоит)\s+)?(?:снима\w*|показыв\w*|фотографир\w*)|"
    r"не\s+(?:(?:нужно|надо)\s+)?(?:дела\w*|сохраня\w*)\s+[^.!?\n,]{0,26}(?:скрин\w*|сним\w*)|"
    r"(?:скрин\w*|сним\w*)\s+[^.!?\n,]{0,22}не\s+(?:дела\w*|нуж\w*|сохраня\w*|надо)|"
    r"без\s+(?:снимк\w*|скрин\w*))\b")
_CAPTURE_NAME = re.compile(r"(screen|browser)-[a-f0-9]{32}\.png")


def wants_capture(text):
    text = text.partition("\n[прикреплённые файлы:")[0]
    if not _CAPTURE.search(text) or _NO_CAPTURE.search(text) or _NO_SEND.search(text):
        return False
    # An existing file whose name includes "screenshot" is not permission to capture.
    for name in requested_names(text):
        text = re.sub(r"(?<![\w.-])" + re.escape(name) + r"(?![\w-]|\.\w)", "", text, flags=re.I)
    if not _CAPTURE.search(text):
        return False
    if (re.search(r"(?i)\b(?:скрин\w*|сним\w*)[^/\\\n?!]{0,65}\.(?:png|webp|jpg|jpeg|avif)\b", text)
            and not re.search(r"(?i)\b(?:сними|сфотографируй|новый скрин\w*|сделай|засними)\b", text)):
        return False
    return bool(_SEND.search(text) or re.search(
        r"(?i)\b(?:покажи|сделай|сними|засними|сфотографируй|сохрани|сними|хочу видеть|"
        r"зафиксируй|дай|показывай|снимай|сделать)\b", text)
        or re.fullmatch(r"(?i)\s*(?:скрин\w*|снимок)(?:\s+(?:экрана|пк|окна|страницы))*[.!?\s]*", text))


def wants_file(text, mobile=False):
    text = text.partition("\n[прикреплённые файлы:")[0]
    return bool(_SEND.search(text) and (mobile or _PHONE.search(text))
                and _FILE.search(text) and not _NO_SEND.search(text))


# Only a direct object of a transfer verb is a delivery requirement. A URL, a
# version and a filename mentioned as research material are not instructions.
_OBJECT = re.compile(
    r"(?i)(?:(?:мне|нам|сюда|ещ[её]|также|пожалуйста|на (?:мой )?(?:телефон|смартфон|андроид)|"
    r"в (?:чат|галерею)|файл\w*|архив\w*|документ\w*|отч[её]т\w*|картинк\w*)[ \t]+){0,8}"
    r"(?:[«\x60\"'](?P<quoted>[^»\x60\"'\r\n]{1,500}\.[a-z0-9]{1,12})[»\x60\"']|"
    r"(?P<bare>(?:[a-z]:[/\\])?[\w./\\-]{1,480}\.[a-z0-9]{1,12})(?![\w/\\-]|\.\w)|"
    r"(?P<shot>скрин\w*|снимок)\b(?: (?:всего |текущего |активного |текущей |активной )?"
    r"(?:окна|экрана|страницы|вкладки|браузера|рабочего стола|пк)){0,2})")
_NEXT = re.compile(r"(?i)\s*(?:,\s*(?:а также\s+|и\s+)?|и\s+|плюс\s+)")


def _objects(text, start):
    names = {}
    shot = False
    rest = text[start:start+4096].lstrip(" \t:,")
    for _ in range(24):
        obj = _OBJECT.match(rest)
        if not obj:
            break
        if obj["shot"]:
            shot = True
        else:
            name = Path((obj["quoted"] or obj["bare"]).replace("\\", "/")).name
            if not name or name.startswith(".") or name.rsplit(".", 1)[-1].isdigit():
                break
            names.setdefault(name.casefold(), name)
        rest = rest[obj.end():]
        if not (sep := _NEXT.match(rest)):
            break
        rest = rest[sep.end():]
    return names, shot, rest


def requested_names(text):
    """Check exact names only. This parser never authorizes a file read."""
    text = text.partition("\n[прикреплённые файлы:")[0]
    if not wants_file(text, mobile=True):
        return ()
    names = {}
    for verb in _SEND.finditer(text):
        names.update(_objects(text, verb.end())[0])
        if len(names) >= 24:
            break
    return tuple(names.values())[:24]


def direct(turn):
    """A list of attachments alone does not need the desktop operator."""
    if not turn or not turn._links:
        return ""
    text = turn.user.partition("\n[прикреплённые файлы:")[0].strip()
    verb = _SEND.search(text)
    if (not verb or len(text) > 4096 or _NO_SEND.search(text)
            or not (turn._links.mobile or _PHONE.search(text))
            or not re.fullmatch(r"(?i)(?:пожалуйста[, ]*|можешь\s+)?", text[:verb.start()])):
        return ""
    names, shot, rest = _objects(text, verb.end())
    if not re.fullmatch(r"(?i)\s*(?:на (?:мой )?(?:телефон|смартфон|андроид)|в (?:чат|галерею))?[.?!\s]*", rest):
        return ""
    if shot:
        return "screen" if wants_capture(text) else ""
    return "file" if names and wants_file(text, turn._links.mobile) else ""


def _hash(key):
    return hashlib.sha256(("era-device-share:" + key).encode("utf-8")).hexdigest()


def state(key, *, conn=None):
    """Read-only. A missing bridge, an expired grant or an old server fails closed."""
    if not key:
        return {}
    if conn is None:
        try:
            with bridge.db() as database:
                return state(key, conn=database)
        except (sqlite3.Error, OSError, ValueError):
            return {}
    if not bridge.fresh(conn, "server").get("live"):
        return {}
    row = conn.execute("""SELECT d.until, g.automatic, g.grant_id FROM devices d LEFT JOIN capture_grants g
        ON g.device=d.key AND g.until=d.until WHERE d.key=? AND d.until>?""",
        (key, time.time())).fetchone()
    return (dict(until=row[0], allowed=bool(row[2]), automatic=bool(row[1]), grant=row[2]) if row else {})


def recipient(request_id, voice_key, text, mobile):
    """Never accept a device identifier or a receipt from a prompt or model."""
    try:
        with bridge.db() as conn:
            if request_id:
                row = conn.execute("""SELECT device FROM commands WHERE id=? AND kind IN ('chat','follow')
                    AND result IN ('sending','sent','running')""", (request_id,)).fetchone()
                key = row[0] if row else None
            elif mobile:
                key = voice_key
            elif _PHONE.search(text) and (wants_capture(text) or wants_file(text)):
                key = bridge.desktop_recipient(conn)
            else:
                return None
            return key if state(key, conn=conn) else None
    except (sqlite3.Error, OSError, ValueError):
        return None


def _tag(key, kind):
    rights = state(key)
    if not rights:
        raise ValueError(_DENIED)
    if kind == "screen" and not rights["allowed"]:
        raise ValueError("На ПК открой «Эра · Телефон» → «Получатель» и отметь «Снимки ПК» у нужной метки.")
    until = int(min(rights["until"], time.time() + 86400))
    owner = _hash(key + ":" + rights["grant"]) if kind == "screen" else _hash(key)
    return f"share:{kind}:{until}:{owner}"


def authorize(source, key):
    if not key:
        raise ValueError(_DENIED)
    parts = source.split(":")
    if (len(parts) != 5 or parts[1] not in ("screen", "browser", "file") or
            not parts[2].isdigit() or int(parts[2]) <= time.time()):
        raise ValueError(_DENIED)
    rights = state(key)
    if not rights or parts[1] == "screen" and not rights["allowed"]:
        raise ValueError(_DENIED)
    expected = _hash(key + ":" + rights["grant"]) if parts[1] == "screen" else _hash(key)
    if expected != parts[3]:
        raise ValueError(_DENIED)
    return parts[1]


def candidate(brain, raw, kind):
    from . import deliveries as files, download_policy
    if brain.get("backend") == "api" or not isinstance(raw, (str, Path)):
        raise ValueError(_DENIED)
    path = Path(raw)
    if kind in {"screen", "browser"}:
        match = _CAPTURE_NAME.fullmatch(path.name)
        if (not match or match[1] != kind or path.parent != Path(config.CACHE_DIR)
                or not path.is_absolute()):
            raise ValueError(_DENIED)
    elif kind == "file":
        if not path.is_absolute() or path.anchor.startswith(("\\", "//")):
            raise ValueError(_DENIED)
        work = Path(config.workdir())
        parts = path.relative_to(work).parts if path.is_relative_to(work) else path.parts[1:]
        if not parts or any(not files._safe_part(p) or not download_policy.available(p) for p in parts):
            raise ValueError("Служебные файлы, ключи, установщики и ярлыки не передаются.")
        if (path.is_relative_to(Path(config.DATA_DIR))
                or path.is_relative_to(Path(config.BASE)) and not path.is_relative_to(Path(config.workdir()))):
            raise ValueError("Внутренние файлы Эры не передаются.")
        if not path.is_relative_to(Path(config.workdir())):
            # Files that the owner names are read-only, never registered as owned.
            if desktop_files.check_read(path) != path:
                raise ValueError(_DENIED)
    else:
        raise ValueError(_DENIED)
    info = files._ordinary(path)
    if not info.st_size or path.resolve(strict=True) != path:
        raise ValueError("Файл пуст или недоступен.")
    return path, info, None


def _expire(db, *, now=None):
    """Forget old direct grants and remove only unchanged private capture copies."""
    from . import deliveries as files

    cutoff = int(time.time() if now is None else now)
    rows = db.execute("""SELECT id, path, stamp, digest, source FROM receipts
        WHERE source LIKE 'share:%' AND incoming=0
        AND CAST(substr(source, instr(substr(source,7),':')+7) AS INTEGER)<=?
        LIMIT 32""", (cutoff,)).fetchall()
    for row in rows:
        match = re.fullmatch(r"share:(screen|browser|file):(\d{1,12}):[a-f0-9]{64}:[a-f0-9]{16}",
                             row["source"])
        if not match or int(match[2]) > cutoff:
            continue
        path = Path(row["path"])
        if (match[1] in {"browser", "screen"} and path.parent == Path(config.CACHE_DIR)
                and _CAPTURE_NAME.fullmatch(path.name) and path.name.startswith(match[1]+"-")
                and not db.execute("SELECT 1 FROM receipts WHERE path=? AND id<>? LIMIT 1",
                                   (str(path), row["id"])).fetchone()):
            try:
                info = files._ordinary(path)
                if row["stamp"] == files._stamp(info):
                    stream, _ = files._checked(path, info, None, row["digest"])
                    stream.close()
                    if row["stamp"] == files._stamp(files._ordinary(path)):
                        path.unlink()
            except (FileNotFoundError, ValueError):
                pass
            except OSError:
                continue
        db.execute("DELETE FROM gallery WHERE id=?", (row["id"],))
        db.execute("DELETE FROM receipts WHERE id=?", (row["id"],))


def issue(brain, key, path, kind):
    from . import deliveries as files
    import secrets
    runtime.checkpoint()
    tag = _tag(key, kind) + ":" + secrets.token_hex(8)
    with files._index(True) as db:
        _expire(db)
        item = files._issue(db, files._scope(brain), brain, path, False, source=tag, shared=kind)
    runtime.checkpoint()
    authorize(tag, key)
    return item


def _locations():
    from era.file_listing import known_folder
    yield Path(config.workdir())
    if desktop_files.enabled():
        for place in ("desktop", "downloads", "documents"):
            try:
                yield known_folder(place)
            except (OSError, ValueError, RuntimeError):
                pass


def named_path(text, raw, produced=()):
    """A model may choose an actual output or a single file named by the owner."""
    if not isinstance(raw, str) or not 0 < len(raw) < 4096:
        raise ValueError("Укажи имя файла.")
    proposed = Path(raw.strip().strip('"').replace("\\", "/"))
    if (not proposed.name or ".." in proposed.parts or proposed.anchor.startswith(("\\", "//"))
            or proposed.anchor and not proposed.is_absolute()):
        raise ValueError("Нужен путь к одному локальному файлу.")
    request = text.partition("\n[прикреплённые файлы:")[0].replace("\\", "/").casefold()
    name = proposed.name.casefold()
    made = [p for p in produced if p == proposed or (
        len(proposed.parts) == 1 and p.name.casefold() == name)]
    explicit = re.search(r"(?<![\w.-])" + re.escape(name) + r"(?![\w-]|\.\w)", request)
    if not explicit and len(made) == 1:
        return made[0]
    if not explicit or not wants_file(text, mobile=True):
        raise ValueError("Попроси владельца назвать файл с расширением или укажи созданный в этом ходе результат.")
    # An absolute name or a quoted/relative path is a constraint. Never
    # silently substitute a same-named file from a different location.
    raw_request = text.partition("\n[прикреплённые файлы:")[0].replace("\\", "/")
    paths = [Path(p) for p in re.findall(
        r'(?<![\w/])([a-z]:/(?:[^:/<>"|?*\n«»]+/)*?[^:/<>"|?*\n«»]*?' +
        re.escape(name) + r')(?![\w/-]|\.\w)', raw_request, flags=re.I)]
    if paths:
        if len(set(paths)) != 1 or paths[0].name.casefold() != name or (
                proposed.is_absolute() and proposed != paths[0]):
            raise ValueError("Путь расходится с запросом. Уточни, какой файл нужен.")
        return paths[0]
    if (proposed.is_absolute() or len(proposed.parts) == 1) and "/" + name in request:
        raise ValueError("В запросе указан путь с папкой. Передай его полностью.")
    for quoted in re.findall(r'[«"\x60]([^»"\x60\n]{1,500})[»"\x60]', request):
        if quoted.endswith(name) and Path(quoted) != proposed and (
                not proposed.is_absolute() or Path(quoted).name.casefold() != name):
            raise ValueError("Имя не совпадает с файлом в кавычках.")
    if len(made) == 1 and (len(proposed.parts) == 1 or proposed == made[0]):
        return made[0]
    if proposed.is_absolute() and sum(p.name.casefold() == name for p in produced) == 1:
        raise ValueError("Указанная папка отличается от фактической. Этот результат создан в текущем ходе. "
                         "Передай в phone_send только имя с расширением без пути.")
    # A bare filename never grants a search of the whole machine or a
    # model-chosen directory. Require uniqueness in the allowed locations.
    places = list(dict.fromkeys(_locations()))
    exact = any(Path(v).as_posix().casefold() == name for v in re.findall(
        r'[«"\x60]([^»"\x60\n]{1,500})[»"\x60]', request))
    if (len(proposed.parts) == 1 or proposed.is_absolute()) and not exact:
        # A suffix of a longer name with spaces is not an alternative filename.
        prior = request[:request.index(name)].rstrip(" «\"'\x60")
        if prior and re.search(r"[\w]$", prior) and not re.search(
                r"\b(?:мне|нам|сюда|файл\w*|архив\w*|копи[юия]|документ\w*|именем|назван\w*|"
                r"галере\w*|телефон\w*|смартфон\w*|мобильн\w*|андроид\w*|android|папк\w*|"
                r"компьютер\w*|рабоч\w* стол\w*|пк|чат|из загрузок|из документов|пожалуйста|и)$", prior
        ) and not any(m.end() == len(prior) for m in _SEND.finditer(prior)):
            raise ValueError("Укажи полное имя файла, лучше в кавычках.")
    matches = []
    for root in places:
        if len(proposed.parts) == 1 or proposed.is_absolute():
            selected = root / proposed.name
        else:
            exact_path = re.escape(proposed.as_posix().casefold())
            if not re.search(r"(?<![\w./-])" + exact_path + r"(?![\w/-]|\.\w)", request):
                raise ValueError("Для вложенной папки укажи точный путь в сообщении.")
            selected = root / proposed
        try:
            from .deliveries import _ordinary
            _ordinary(selected)
            matches.append(selected)
        except (ValueError, OSError):
            pass
    if len(matches) != 1:
        raise ValueError("Нашлось несколько копий. Уточни полный путь." if matches else
                         "В рабочей папке, на рабочем столе, в загрузках и документах такого файла нет. Уточни полный путь.")
    if proposed.is_absolute() and matches[0] != proposed:
        raise ValueError("Путь расходится с именем из запроса. Уточни полный путь.")
    return matches[0]


def current():
    return getattr(runtime.turn_jobs.get(), "delivery", None)


def simple_request(turn):
    """Don't switch projects or start an operator for a named file handoff."""
    if not turn or not turn._links:
        return False
    text = turn.user.partition("\n[прикреплённые файлы:")[0]
    return bool(wants_file(text, turn._links.mobile) and re.search(r"\.[a-z0-9]{1,12}\b", text, re.I)
                and not wants_capture(text)
                and not re.search(r"\b(?:откро|созда|подготов|запиш|сохран|проверь|скача|передела|"
                                  r"поменя|сдела|обработа|измен|прочи|исправ|обнов|найди|распаку|"
                                  r"упаку|добав|расскажи|покажи|сравни|выбери|переимен|извлек)\w*"
                                  r"|https?://|(?:,\s*|\s+)и\s+(?!ещ[её])", text, re.I))


def expected(turn):
    """Which explicit phone handoff must exist before claiming delivery?"""
    if not turn or not turn._links or not (turn._links.mobile or _PHONE.search(turn.user)):
        return ""
    if wants_capture(turn.user):
        from era.router import public_browsing
        return "browser" if public_browsing(turn.user) else "screen"
    return "file" if simple_request(turn) or requested_names(turn.user) else ""


def requested_count(text):
    """An explicit quantity is a completeness check only, never permission to capture."""
    request = text.partition("\n[прикреплённые файлы:")[0].casefold()
    match = re.search(r"\b(два|две|три|четыре|пять|[1-9]\d?)\s+(?:разн\w+\s+)?"
                      r"(?:снимк[аиов]+|скрин(?:шот)?[аиов]+)\b", request)
    if not match or re.search(r"\b(?:до|максимум|не более|не больше|не)\s+$", request[:match.start()]):
        return 1
    return int(match[1]) if match[1].isdecimal() else {
        "два": 2, "две": 2, "три": 3, "четыре": 4, "пять": 5}[match[1]]


def missing(turn, kind):
    """Check a combined request against receipts visible to this device."""
    if not turn or not kind:
        return ""
    from . import deliveries
    names = requested_names(turn.user)
    rights = state(turn.device)
    if not rights:
        return ("Передача не подтверждена. Проверь разрешение команд и выбери «Получатель» "
                "в окне «Эра · Телефон» на ПК или повтори просьбу с нужного телефона.")
    if names:
        turn.bind_outputs(names)
    items = deliveries.visible(turn.brain, list(turn.shared.values()), device=turn.device)
    present = {item["name"].casefold() for item in items if item.get("kind") == "file"}
    errors = []
    if kind == "screen" and not rights["allowed"]:
        errors.append("Снимок не отправлен. На ПК открой «Эра · Телефон» → «Получатель» и отметь «Снимки ПК» у нужной метки.")
    elif kind != "file":
        manual = [item for item in items if item.get("kind") == kind
                  and item.get("id") not in getattr(turn, "automatic_ids", ())]
        count = requested_count(turn.user)
        if not manual:
            errors.append("В чате телефона нет запрошенного снимка.")
        elif count > 1:
            available = deliveries.distinct_captures(turn.brain, manual, turn.device, kind)
            if available < count:
                errors.append(f"В чате есть {available} из {count} разных снимков. Проверь недостающий кадр.")
    absent = [name for name in names if name.casefold() not in present]
    if absent:
        errors.append("Не подтверждено вложение " + ", ".join("«" + n + "»" for n in absent) + ".")
    elif kind == "file" and not present:
        errors.append("Передача файла не подтверждена. Проверь точное имя и доступность файла.")
    return " ".join(errors)


def send(args):
    turn = current()
    if not turn or not turn.device or not wants_file(turn.user, bool(turn._links.mobile)):
        return "ошибка: нужна просьба владельца прислать файл на конкретный привязанный телефон."
    try:
        path = named_path(turn.user, args.get("path"), turn.paths)
        item = turn.attach(path, "file")
        return f"Вложение добавлено в чат телефона. Имя {item['name']}, размер {item['size']} байт."
    except (sqlite3.Error, OSError, ValueError, RuntimeError) as exc:
        runtime.checkpoint()
        return "ошибка: " + (str(exc) if type(exc) is ValueError else "Не удалось проверить файл или доступ телефона.")


def tool():
    from era.brain import Tool
    return Tool("phone_send", "Прикрепить к ответу на телефон один существующий файл по явной просьбе. "
                "Укажи названный пользователем путь или имя с расширением. Не отправляет через другие сервисы. "
                "Для созданного в этом ходе файла передавай только его имя. На телефоне новые результаты "
                "прикрепляются сами. Для снимка используй shot соответствующего инструмента.",
                {"type":"object", "properties":{"path":{"type":"string"}}, "required":["path"],
                 "additionalProperties":False}, send, exclusive=True)


def current_shot():
    """Bind a direct screenshot request to the window seen before inference."""
    from era.brain import Tool
    from . import display
    import win32gui
    import win32process

    def focus():
        hwnd = display.desktop()
        return hwnd, win32process.GetWindowThreadProcessId(hwnd), win32gui.GetWindowText(hwnd)

    try:
        owner = focus()
    except Exception:
        owner = None

    def shot(args):
        turn = current()
        if not turn or not turn.device or direct(turn) != "screen":
            return "ошибка: " + _DENIED
        if args.get("action", "shot") != "shot" or set(args) - {"action"}:
            return "ошибка: запрошен полный кадр текущего окна или экрана без переключения и обрезки."
        if any(v.get("kind") == "screen" for v in turn.shared.values()):
            return "Снимок уже прикреплён. Повтор не нужен."
        if owner is None:
            return "ошибка: рабочий стол был недоступен при получении просьбы."
        try:
            if owner != focus():
                return "ошибка: активное окно изменилось. Снимок не передан."
            return requested_screen(None, None, same_window=lambda: owner == focus())
        except (ValueError, OSError) as exc:
            runtime.checkpoint()
            return "ошибка: " + (str(exc) if isinstance(exc, ValueError) else "Снимок недоступен.")

    return Tool("screen", "Прикрепить один снимок текущего окна или экрана согласно запросу. "
                "Не меняет активное окно и не закрывает панели.",
                {"type": "object", "properties": {"action": {"type": "string", "enum": ["shot"]}},
                 "required": ["action"], "additionalProperties": False}, shot, exclusive=True)


def screen_bounds(turn, region):
    """A phone shot requires independent PC consent, even if the model chose shot."""
    if not turn or not turn._links or not (turn.device or turn._links.mobile):
        return region
    from . import display
    if (not wants_capture(turn.user) or re.search(r"в(?:нутренн|строенн)\w*\s+браузер", turn.user, re.I)
            and not re.search(r"экран\w*\s+(?:пк|компьютер\w*)", turn.user, re.I)):
        raise ValueError("Снимок ПК не запрошен. Для страницы используй browser с действием shot.")
    _tag(turn.device, "screen")
    hwnd = display.desktop()
    import mss
    with mss.mss() as capture:
        primary = next(m for m in capture.monitors[1:] if m["left"] == 0 and m["top"] == 0)
        width, height = primary["width"], primary["height"]
    x, y, w, h = region or (0, 0, width, height)
    x1, y1 = max(x, 0), max(y, 0)
    x2, y2 = min(width, x+w), min(height, y+h)
    if _window_only(turn.user):
        a, b, c, d = _client_rect(hwnd)
        x1, y1, x2, y2 = max(x1, a), max(y1, b), min(x2, c), min(y2, d)
    if x2 <= x1 or y2 <= y1:
        raise ValueError("Для телефона доступен только основной монитор.")
    return x1, y1, x2-x1, y2-y1


def _window_only(text):
    text = text.partition("\n[прикреплённые файлы:")[0].casefold()
    return (not re.search(r"\b(?:весь экран|всего экрана|рабочего стола|экран[а]? (?:пк|компьютера))\b", text)
            and bool(re.search(r"\b(?:окн[аоеу]|вкладк\w+|страниц\w+|карточк\w+|браузер\w*|"
                               r"chrome|хром\w*|firefox|edge|формы|приложения)\b", text)))


def _client_rect(hwnd):
    import win32gui
    _, _, width, height = win32gui.GetClientRect(hwnd)
    return (*win32gui.ClientToScreen(hwnd, (0, 0)), *win32gui.ClientToScreen(hwnd, (width, height)))


def _uncovered(hwnd, bounds, translation=None):
    """Decline automatic shots when a different window overlaps the client."""
    import win32con
    import win32gui
    left, top, w, h = bounds
    if w <= 0 or h <= 0 or win32gui.GetForegroundWindow() != hwnd:
        return False
    seen = {hwnd}
    current = hwnd
    while current := win32gui.GetWindow(current, win32con.GW_HWNDPREV):
        if current in seen or len(seen) > 500:
            return False
        seen.add(current)
        if not win32gui.IsWindowVisible(current) or win32gui.IsIconic(current):
            continue
        if current == translation:
            import win32process
            if (win32gui.GetWindow(current, win32con.GW_OWNER) == hwnd
                    and win32gui.GetClassName(current).startswith("Chrome_WidgetWin_")
                    and win32process.GetWindowThreadProcessId(current)[1] ==
                    win32process.GetWindowThreadProcessId(hwnd)[1]):
                continue
            return False
        a, b, c, d = win32gui.GetWindowRect(current)
        if max(left, a) < min(left+w, c) and max(top, b) < min(top+h, d):
            return False
    return True


def _clear_frame(hwnd, bounds, direct_shot, *, initial=False):
    if _uncovered(hwnd, bounds):
        return True
    from era.accessibility import reader
    panel = reader.read("translation_offer", hwnd, timeout=1.5)
    if len(panel or []) == 2 and panel[0] == "translation" and type(panel[1]) is int:
        if direct_shot:
            # A current-window picture includes its own verified Chrome bubble as seen.
            # Keep the obstruction check for every other window, even in that process.
            return _uncovered(hwnd, bounds, panel[1])
        if initial:
            raise ValueError("Над страницей открыто предложение перевода браузера. "
                             "Если перевод не нужен, закрой подсказку через ui_key с Esc в этом окне, "
                             "затем повтори снимок той же области.")
    return False


def requested_screen(region, ui_getter, *, same_window=None):
    from era import screen
    from . import display
    turn = current()
    paired = turn and turn._links and (turn.device or turn._links.mobile)
    if turn and turn._links and not turn.device and _PHONE.search(turn.user):
        raise ValueError(_DENIED)
    hwnd = display.desktop() if paired else None
    bounds = screen_bounds(turn, region)
    isolated = hwnd and _window_only(turn.user)
    if isolated and not _clear_frame(hwnd, bounds, same_window is not None, initial=True):
        raise ValueError("Окно перекрыто. Проверь всплывающие панели. Не подтверждай диалоги "
                         "и не заменяй снимок окна снимком всего экрана.")
    if not hwnd:
        path, w, h = screen.grab(bounds)
    else:
        # Check the actual frame before persisting any pixels to the private cache.
        import uuid
        from PIL import Image
        rgb, w, h, _ = screen._snapshot_full(bounds, max_age=0)
        if (display.desktop() != hwnd or bounds != screen_bounds(turn, region)
                or (isolated and not _clear_frame(hwnd, bounds, same_window is not None))
                or (same_window is not None and not same_window())):
            raise ValueError("Во время снимка окно изменилось или его перекрыли. Снимок не передан.")
        path = config.path_in_data("cache", f"screen-{uuid.uuid4().hex}.png")
        Image.fromarray(rgb).save(path, compress_level=2)
    return send_capture(path, "screen", f"экран {w}×{h}", ui_getter)


def send_capture(path, kind, caption, ui_getter):
    from era import pic
    turn = current()
    if not turn or not turn._links or not (turn.device or turn._links.mobile):
        return pic.send(str(path), caption, ui_getter)
    try:
        turn.attach(path, kind)
    except (ValueError, OSError, RuntimeError, sqlite3.Error) as exc:
        runtime.checkpoint()
        return "ошибка: " + (str(exc) if type(exc) is ValueError else "Не удалось передать снимок.")
    if ui_getter and kind == "browser":
        pic.send(str(path), caption, ui_getter)
    return ("Снимок прикреплён к ответу для телефона. Повторять тот же кадр и искать файл не нужно. "
            "Получение устройством не проверялось.")


_SENSITIVE = re.compile(
    r"(?i)парол|код подтверждения|код из смс|одноразов\w* код|код безопасност|войти в аккаунт|"
    r"password|verification code|authenticator|one.time code|passcode|pin.code|"
    r"менеджер уч[её]тных|личн\w* кабинет|банк|banking|номер карт|card number|"
    r"ключ доступа|секретн\w* ключ|api.?key|privat[e ]+key|secret|access token|инкогнито|incognito")


def _sensitive_controls(items):
    # Scan the entire verified frame, including controls below the model's
    # ranking cutoff. No extra OCR or fresh capture at delivery time.
    return any(row.get("защищено") or _SENSITIVE.search(
        " ".join(str(row.get(key) or "") for key in ("text", "заголовок", "значение")))
               for row in items)


def moment(turn, name, raw, progress):
    """Optional post-action proof. Never start a fresh desktop recording."""
    if (not turn or not turn.device or not turn._links.mobile or len(turn.moments) >= 3
            or name not in {"ui_click", "ui_batch", "ui_type", "ui_key", "ui_files",
                            "ui_wait", "ui_read", "ui_drag"}
            or wants_capture(turn.user) or _NO_CAPTURE.search(turn.user) or _NO_SEND.search(turn.user)):
        return
    from era import step_progress
    detail = step_progress.structured(raw)
    state_now = detail.get("состояние") or (detail if name in {"ui_read", "ui_wait"} else {})
    if not isinstance(state_now, dict) or not state_now.get("ок") or not state_now.get("observation_id"):
        return
    if state_now.get("после_ввода"):
        return  # The compact view omits private controls elsewhere on the page.
    visible = step_progress._labels(state_now)
    reason = next((reason for reason in (progress.denial, progress.receipt)
                   if reason and reason in visible), "")
    if not reason and (detail.get("подтверждено") is False or detail.get("повтор_заблокирован")
                       or detail.get("условие_выполнено") is False):
        reason = "needs_review"
    if (not reason or reason in turn.moments or _SENSITIVE.search(turn.user + str(state_now))
            or not state(turn.device).get("automatic")):
        return
    from era import desktop
    from . import display
    import win32gui
    import win32process
    from PIL import Image
    import uuid

    hwnd = display.desktop()
    if win32process.GetWindowThreadProcessId(hwnd)[1] == os.getpid():
        return
    title = win32gui.GetWindowText(hwnd)
    if not title or _SENSITIVE.search(title) or state_now.get("окно") != title:
        return
    if _sensitive_controls(desktop.elements(state_now["observation_id"], hwnd=hwnd)):
        return
    left, top, right, bottom = _client_rect(hwnd)
    import win32api
    width, height = win32api.GetSystemMetrics(0), win32api.GetSystemMetrics(1)
    bounds = (max(left, 0), max(top, 0), min(right, width)-max(left, 0), min(bottom, height)-max(top, 0))
    if not _uncovered(hwnd, bounds):
        return
    img = desktop.observed_window(state_now["observation_id"], hwnd, bounds)
    if (img is None or display.desktop() != hwnd or not _uncovered(hwnd, bounds)
            or not state(turn.device).get("automatic")):
        return
    path = config.path_in_data("cache", f"screen-{uuid.uuid4().hex}.png")
    Image.fromarray(img).save(path, compress_level=2)
    capture = turn.attach(path, "screen")
    turn.automatic_ids.add(capture["id"])
    turn.moments.add(reason)



def desktop_snapshot(key):
    """Explicit one-shot primary-monitor capture, separate from streaming/mouse rights."""
    from . import display
    import mss
    from mss.tools import to_png
    import uuid
    _tag(key, "screen")
    hwnd = display.desktop()
    with mss.mss() as capture:
        primary = next(m for m in capture.monitors[1:] if m["left"] == 0 and m["top"] == 0)
        frame = capture.grab(primary)
    if display.desktop() != hwnd:
        raise ValueError("Активное окно изменилось. Повтори снимок.")
    path = Path(config.path_in_data("cache", f"screen-{uuid.uuid4().hex}.png"))
    _tag(key, "screen")
    with path.open("xb") as out:
        out.write(to_png(frame.rgb, frame.size, level=3))
    return issue(config.load()["brain"], key, path, "screen")
