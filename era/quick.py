"""Быстрые действия Эры: запуск приложений, звук, окна, время, URL."""
from __future__ import annotations

import difflib
import json
import os
from era.runtime import checkpoint
import re
import time
from datetime import datetime
from pathlib import Path

from era import config
from era.brain import Tool

START_MENU_DIRS = [
    r"C:\ProgramData\Microsoft\Windows\Start Menu\Programs",
    os.path.expandvars(r"%APPDATA%\Microsoft\Windows\Start Menu\Programs"),
]

_usage_cache: dict | None = None


def _usage() -> dict:
    global _usage_cache
    if _usage_cache is None:
        p = os.path.join(config.STATE_DIR, "usage.json")
        _usage_cache = {"apps": {}}
        if os.path.exists(p):
            try:
                with open(p, encoding="utf-8") as f:
                    loaded = json.load(f)
                if isinstance(loaded, dict):
                    _usage_cache = loaded
            except (OSError, ValueError):
                pass  # битый файл не должен навсегда ломать run_app
        _usage_cache.setdefault("apps", {})
    return _usage_cache


def _save_usage() -> None:
    p = os.path.join(config.STATE_DIR, "usage.json")
    tmp = p + ".tmp"
    try:
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(_usage_cache, f, ensure_ascii=False)
        os.replace(tmp, p)  # атомарно: параллельный вызов не увидит полуфайл
    except OSError:
        pass  # статистика запусков не стоит хода


def bump_app(name: str) -> None:
    u = _usage()
    u["apps"][name] = u["apps"].get(name, 0) + 1
    _save_usage()


def _norm(s: str) -> str:
    return "".join(ch for ch in s.lower() if ch.isalnum())


# ярлыки меню Пуск меняются редко: os.walk по двум деревьям на каждый вызов
# стоил секунды — кэшируем список на 10 минут
_SHORTCUTS: dict = {"t": 0.0, "links": None}
_SHORTCUTS_TTL = 600.0


def _shortcuts() -> list[str]:
    now = time.monotonic()
    if _SHORTCUTS["links"] is not None and now - _SHORTCUTS["t"] <= _SHORTCUTS_TTL:
        return _SHORTCUTS["links"]
    links: list[str] = []
    for root_dir in START_MENU_DIRS:
        for root, _dirs, files in os.walk(root_dir):
            for f in files:
                if f.endswith(".lnk"):
                    links.append(os.path.join(root, f))
    _SHORTCUTS.update(t=now, links=links)
    return links


def _find_shortcut(query: str) -> str | None:
    links = _shortcuts()
    if not links:
        return None
    names = {link: _norm(os.path.splitext(os.path.basename(link))[0]) for link in links}
    q = _norm(query)
    usage = _usage()["apps"]

    def score(link: str) -> float:
        name = names[link]
        base = 0.0
        if q and q in name:
            base = 2.0
        else:
            base = difflib.SequenceMatcher(None, q, name).ratio()
        return base + min(usage.get(os.path.splitext(os.path.basename(link))[0], 0), 20) / 100

    best = max(links, key=score)
    return best if score(best) > 0.45 else None


def run_app(args: dict) -> str:
    query = str(args.get("name", "")).strip()
    if not query:
        return "ошибка: не указано приложение"
    link = _find_shortcut(query)
    if link is None:
        return f"не нашла приложение «{query}» в меню Пуск"
    checkpoint()
    os.startfile(link)  # noqa: S606 — намеренный запуск ярлыка
    bump_app(os.path.splitext(os.path.basename(link))[0])
    return f"запускаю {os.path.splitext(os.path.basename(link))[0]}"


def list_apps(_args: dict) -> str:
    names: set[str] = set()
    for root_dir in START_MENU_DIRS:
        for root, _dirs, files in os.walk(root_dir):
            for f in files:
                if f.endswith(".lnk"):
                    names.add(os.path.splitext(f)[0])
    top = sorted(_usage()["apps"].items(), key=lambda kv: -kv[1])
    lines = [f"часто: {name} ({n})" for name, n in top[:5]]
    lines.append("всего ярлыков: " + str(len(names)))
    available = ", ".join(sorted(names)[:25])
    return "\n".join(lines) + ("\nнайденные ярлыки (до 25): " + available if available else "")


# ---------- звук ----------
def _endpoint_volume():
    from pycaw.pycaw import AudioUtilities

    return AudioUtilities.GetSpeakers().EndpointVolume


def set_volume(args: dict) -> str:
    level = max(0, min(100, int(args.get("level", 0))))
    _endpoint_volume().SetMasterVolumeLevelScalar(level / 100, None)
    return f"громкость {level}%"


def set_mute(args: dict) -> str:
    mute = bool(args.get("on", True))
    _endpoint_volume().SetMute(1 if mute else 0, None)
    return "звук выключен" if mute else "звук включен"


def media_key(args: dict) -> str:
    from pynput.keyboard import Controller, Key

    keys = {
        "play": Key.media_play_pause,
        "pause": Key.media_play_pause,
        "next": Key.media_next,
        "prev": Key.media_previous,
        "stop": Key.media_stop,
    }
    key = keys.get(str(args.get("key", "play")))
    if key is None:
        return "ошибка: ключ должен быть play/pause/next/prev/stop"
    Controller().tap(key)
    return f"нажала {args.get('key')}"


# ---------- окна ----------
def _visible_windows() -> list[tuple[int, str]]:
    import win32con
    import win32gui

    found: list[tuple[int, str]] = []

    def cb(hwnd, _):
        if win32gui.IsWindowVisible(hwnd) and win32gui.GetWindowText(hwnd).strip():
            if not win32gui.GetWindowLong(hwnd, win32con.GWL_EXSTYLE) & win32con.WS_EX_TOOLWINDOW:
                found.append((hwnd, win32gui.GetWindowText(hwnd)))

    win32gui.EnumWindows(cb, None)
    return found


def focus_handle(hwnd: int) -> bool:
    """Focus the exact window, without choosing another window in its process."""
    import ctypes
    import win32api
    import win32con
    import win32gui
    import win32process

    if win32gui.GetForegroundWindow() == hwnd:
        return True
    if not win32gui.IsWindow(hwnd):
        return False
    if win32gui.IsIconic(hwnd):
        win32gui.ShowWindow(hwnd, win32con.SW_RESTORE)
    try:
        win32gui.SetForegroundWindow(hwnd)
    except Exception:
        pass
    if win32gui.GetForegroundWindow() == hwnd:
        return True
    from era.keyboard import _modifiers_down
    if _modifiers_down():
        return False
    current = win32api.GetCurrentThreadId()
    foreground = win32gui.GetForegroundWindow()
    threads = {win32process.GetWindowThreadProcessId(hwnd)[0]}
    if foreground:
        threads.add(win32process.GetWindowThreadProcessId(foreground)[0])
    attached = []
    try:
        for target in threads - {current}:
            if ctypes.windll.user32.AttachThreadInput(current, target, True):
                attached.append(target)
        win32gui.BringWindowToTop(hwnd)
        win32gui.SetForegroundWindow(hwnd)
        return win32gui.GetForegroundWindow() == hwnd
    except Exception:
        return False
    finally:
        for target in reversed(attached):
            ctypes.windll.user32.AttachThreadInput(current, target, False)


def _unique_window(title: str) -> tuple[int, str] | None:
    def key(value):
        # Chrome localises its separators and uses non-breaking spaces.
        # Never change punctuation inside a filename or guess a similar title.
        return re.sub(r" [–—] ", " - ", " ".join((value or "").casefold().split()))

    title = key(title)
    matches = [(h, t) for h, t in _visible_windows() if title and title in key(t)]
    exact = [(h, t) for h, t in matches if key(t) == title]
    matches = exact or matches
    if len(matches) > 1:
        raise ValueError("ошибка: несколько окон соответствуют запросу, уточни заголовок")
    return matches[0] if matches else None


def _focus_unique_window(title: str) -> tuple[int, str] | None:
    selected = _unique_window(title)
    if not selected or not focus_handle(selected[0]):
        return None
    # A browser tab or the set of matching windows can change during activation.
    if _unique_window(title) != selected:
        raise ValueError("ошибка: окно изменилось при активации, уточни заголовок")
    return selected


def _focus_window(title: str) -> str | None:
    try:
        selected = _focus_unique_window(title)
    except ValueError as exc:
        return str(exc)
    return f"открыла {selected[1][:60]}" if selected else None


def windows_action(args: dict) -> str:
    import win32con
    import win32gui

    action = str(args.get("action", "list"))
    wins = _visible_windows()
    if action == "list":
        return "окна:\n" + "\n".join(t for _h, t in wins[:15])
    if action == "focus":
        title = str(args.get("title", "")).lower()
        res = _focus_window(title)
        if res:
            return res
        return "такого окна нет"
    if action == "minimize_all":
        # собственную панель Эры не сворачиваем: иначе она теряет оверлей
        # состояния и «случайно исчезает» из поля зрения пользователя
        own = ("эра", "era")
        attempted = []
        for hwnd, t in wins:
            if t.strip().lower().startswith(own):
                continue
            win32gui.ShowWindow(hwnd, win32con.SW_MINIMIZE)
            attempted.append((hwnd, t))
        remaining = [t for hwnd, t in attempted if win32gui.IsWindow(hwnd)
                     and win32gui.IsWindowVisible(hwnd)
                     and not win32gui.IsIconic(hwnd)]
        if remaining:
            return "ошибка: часть окон осталась открытой: " + ", ".join(remaining[:8])
        return f"свернула окна ({len(attempted)}), моя панель осталась"
    return "ошибка: action = list/focus/minimize_all"


# ---------- прочее ----------
_MONTHS = ["января", "февраля", "марта", "апреля", "мая", "июня", "июля",
           "августа", "сентября", "октября", "ноября", "декабря"]
_WEEKDAYS = ["понедельник", "вторник", "среда", "четверг", "пятница",
             "суббота", "воскресенье"]


def now(_args: dict) -> str:
    t = datetime.now()
    return (f"сейчас {t:%H:%M}, {t.day} {_MONTHS[t.month - 1]} {t.year} года, "
            f"{_WEEKDAYS[t.weekday()]}")


def _ungroup_numbers(text: str) -> str:
    # Only space-delimited groups of three digits belong to one number.
    return re.sub(r"(?<![\d.,])\d{1,3}(?:[ \u00a0\u202f]\d{3})+(?!\d)",
                  lambda match: "".join(match[0].split()), text)


def local_reply(text: str) -> tuple[str, list[str]] | None:
    """Однозначные вопросы без побочных эффектов не требуют загрузки модели."""
    phrase = _ungroup_numbers(text.strip().lower().rstrip(" .!?"))
    phrase = re.sub(r"^(?:эра|ера|квазар|qua[sz]ar)[,!\s]+", "", phrase)
    if (re.match(r"^(?:пожалуйста[,\s]+)?(?:удали(?:те)?|сотри(?:те)?|выброси(?:те)?)\s+"
                 r"(?:(?:(?:этот|эту|эти)\s+)?(?:файл|папк|документ|каталог)\w*\b|с\s+рабочего\s+стола\b|desktop[/\\])", phrase)
            and re.search(r"\b(?:рабоч\w*\s+стол\w*|desktop)\b", phrase)):
        return "Удалять файлы и папки с рабочего стола мне запрещено. Всё осталось на месте.", []
    if phrase in {"как тебя зовут", "как тебя сейчас зовут", "как твоё имя", "как твое имя",
                  "как к тебе обращаться", "как тебя называть", "как тебя звать"}:
        from era import config
        from era.voice_profiles import assistant_name

        return f"Меня зовут {assistant_name(config.load())}.", []
    if phrase in {"сколько времени", "который час", "какое сейчас время",
                  "сколько сейчас времени", "какая сегодня дата", "какой сегодня день",
                  "какое сегодня число", "какой сегодня день недели"}:
        return now({}), ["now"]
    # A trailing % in ordinary speech is a percentage, not Python modulo.
    numeric = r"\d+(?:[.,]\d+)?"
    clean = re.sub(r"^(?:посчитай|вычисли|сколько будет|сколько составит)[: ,]+", "", phrase)
    # Дата сама по себе и в вопросе «сколько будет» неоднозначна. При прямой
    # команде вычислить выражение дефис и косая черта остаются операторами.
    if (not re.match(r"^(?:посчитай|вычисли)[: ,]+", phrase)
            and re.fullmatch(r"\d{4}-\d{1,2}-\d{1,2}|\d{1,2}[-/]\d{1,2}[-/]\d{4}", clean)):
        return None
    pct = re.fullmatch(f"({numeric})\\s*(?:%|процент(?:а|ов)?)\\s*от\\s*({numeric})", clean)
    if pct:
        return calc({"expr": f"{pct[2]}*{pct[1]}/100"}), ["calc"]
    change = re.fullmatch(f"({numeric})\\s*([+−-])\\s*({numeric})\\s*%", clean)
    if change:
        return calc({"expr": f"{change[1]}*(100{change[2]}{change[3]})/100"}), ["calc"]
    if "%" in clean and not re.fullmatch(r"\d+\s*%\s*\d+", clean):
        # Ambiguous uses of % need the model to interpret the question.
        return None
    match = re.fullmatch(r"(?:посчитай|вычисли|сколько будет)[: ,]+([\d.,+*/()^%×÷ −-]+)", phrase)
    if match:
        expr = match[1]
    elif re.fullmatch(r"[\d.,+*/()^%×÷ −-]+", phrase) and re.search(r"[+*/^%×÷]|\d\s*[-−]", phrase):
        expr = phrase
    else:
        return None
    if not re.search(r"\d", expr):
        return None
    expr = expr.replace("×", "*").replace("÷", "/").replace("−", "-")
    return calc({"expr": expr}), ["calc"]


def open_url(args: dict, ui_getter=None) -> str:
    url = str(args.get("url", "")).strip()
    if not url:
        return "ошибка: пустой адрес"
    from era import pic

    candidate = url
    if candidate.lower().startswith("file:"):
        from urllib.parse import unquote, urlparse

        parsed = urlparse(candidate)
        if parsed.netloc and parsed.netloc.lower() != "localhost":
            return "ошибка: доступен только локальный путь файла"
        candidate = unquote(parsed.path)
        # urlparse оставляет ведущий слеш перед диском: «/C:/…» не существует
        if re.match(r"^/[A-Za-z]:", candidate):
            candidate = candidate[1:]
    path = Path(candidate)
    web = url.lower().startswith(("http://", "https://"))
    if not web and (path.anchor or "\\" in candidate or "/" in candidate
                    or candidate.casefold() in {"desktop", "рабочий стол"}
                    or url.lower().startswith("file:")):
        from era import desktop_files
        from era.ui_file_guard import checked_source

        # Bare hostnames with a path can be mistaken for relative files when
        # the assistant itself is installed on the desktop.
        domain = re.match(r"^[\w.-]+\.[\w-]+(?::\d+)?/", candidate)
        if not domain or path.exists():
            try:
                path = checked_source(candidate, preview=True)
            except (OSError, ValueError, RuntimeError) as exc:
                return f"ошибка: {exc}"
            if path.exists():
                if not path.is_dir() and (not path.is_file() or
                        path.suffix.casefold() not in desktop_files.TEXT | desktop_files.MEDIA):
                    return "ошибка: доступны только документы и медиафайлы, запуск программ и ярлыков запрещён"
                checkpoint()
                os.startfile(str(path))  # noqa: S606
                pic.link(path.name, str(path), ui_getter)
                return f"открываю {path.name}"
            if desktop_files.is_desktop(path):
                return "ошибка: объект на рабочем столе уже недоступен"
    if not web:
        url = "https://" + url
    checkpoint()
    os.startfile(url)  # noqa: S606 — открытие ссылки в браузере по умолчанию
    pic.link(re.sub(r"^https?://(www\.)?", "", url)[:48], url, ui_getter)
    return "открываю"


# ---------- точный расчёт ----------
def calc(args: dict) -> str:
    """Арифметика не в уме: маленькие модели врут даже в таблице умножения.
    Безопасный разбор выражения (AST), никаких eval."""
    import ast
    import math
    from decimal import Decimal, DecimalException, localcontext

    expr = _ungroup_numbers(str(args.get("expr", "")).strip()).replace("^", "**")
    expr = expr.replace("×", "*").replace("÷", "/").replace("−", "-")
    # A comma in round(value, digits) separates arguments. Replacing it
    # blindly with a dot used to silently turn round(123,2) into round(123.2).
    if not re.search(r"\bround\s*\(", expr):
        expr = re.sub(r"(?<=\d),(?=\d)", ".", expr)
    fns = {"sqrt": math.sqrt, "abs": abs, "sin": math.sin, "cos": math.cos,
           "round": round}

    decimal_math = bool("." in expr and re.fullmatch(r"[\d.+*/() \t-]+", expr)
                        and "**" not in expr and "//" not in expr)

    def ev(node):
        if isinstance(node, ast.Expression):
            return ev(node.body)
        if isinstance(node, ast.Constant) and type(node.value) in (int, float):
            if decimal_math and isinstance(node.value, float):
                return Decimal(ast.get_source_segment(expr, node))
            return node.value
        if isinstance(node, ast.BinOp):
            left, right = ev(node.left), ev(node.right)
            op = type(node.op)
            if op is ast.Add:
                return left + right
            if op is ast.Sub:
                return left - right
            if op is ast.Mult:
                return left * right
            if op is ast.Div:
                if decimal_math:
                    return Decimal(left) / right
                return left / right
            if op is ast.FloorDiv:
                return left // right
            if op is ast.Mod:
                return left % right
            if op is ast.Pow:
                # 10**10**10 считался бы минутами и навсегда занимал воркер
                # пула инструментов — целые степени ограничиваем заранее
                if abs(right) > 10_000 or (isinstance(left, int) and isinstance(right, int)
                                            and left.bit_length() * right > 16384):
                    raise ValueError("слишком большой показатель степени")
                return left ** right
            raise ValueError("неизвестная операция")
        if isinstance(node, ast.UnaryOp) and type(node.op) in (ast.UAdd, ast.USub):
            v = ev(node.operand)
            return v if isinstance(node.op, ast.UAdd) else -v
        if isinstance(node, ast.Call) and isinstance(node.func, ast.Name) and not node.keywords:
            if node.func.id == "round" and len(node.args) == 2:
                digits = ev(node.args[1])
                if type(digits) is not int or abs(digits) > 30:
                    raise ValueError("точность округления — целое число от -30 до 30")
                return round(ev(node.args[0]), digits)
            if node.func.id in fns and len(node.args) == 1:
                return fns[node.func.id](ev(node.args[0]))
        raise ValueError("в выражении недопустимое")

    if not expr:
        return "ошибка: пустое выражение"
    if len(expr) > 512:
        return "ошибка: слишком длинное выражение"
    try:
        with localcontext() as context:
            context.prec = 40
            val = ev(ast.parse(expr, mode="eval"))
            if isinstance(val, Decimal) and val.is_finite():
                result = format(val, "f")
                if "." in result:
                    result = result.rstrip("0").rstrip(".")
                return f"{expr} = {result}"
        if type(val) is not int and (type(val) is not float or not math.isfinite(val)):
            raise ValueError("результат не является конечным действительным числом")
        return f"{expr} = {val}"
    except ZeroDivisionError:
        return "ошибка: деление на ноль"
    except (ValueError, SyntaxError, TypeError, KeyError, OverflowError, DecimalException) as e:
        return f"ошибка: не смогла вычислить «{expr}»: {e}"


def quick_tools(ui_getter=None) -> list[Tool]:
    return [
        Tool("run_app", "Запустить программу по названию (ищет в меню Пуск).",
             {"type": "object",
              "properties": {"name": {"type": "string", "description": "Название программы"}},
              "required": ["name"]}, run_app),
        Tool("list_apps", "Показать, какие программы доступны для запуска.",
             {"type": "object", "properties": {}}, list_apps),
        Tool("set_volume", "Установить общую громкость.",
             {"type": "object",
              "properties": {"level": {"type": "integer", "description": "0–100"}},
              "required": ["level"]}, set_volume),
        Tool("set_mute", "Включить или выключить звук.",
             {"type": "object",
              "properties": {"on": {"type": "boolean", "description": "true = выключить звук"}},
              "required": ["on"]}, set_mute),
        Tool("media_key", "Медиа-клавиша: play/pause/next/prev/stop.",
             {"type": "object",
              "properties": {"key": {"type": "string",
                                     "enum": ["play", "pause", "next", "prev", "stop"]}},
              "required": ["key"]}, media_key),
        Tool("windows_action", "Окна: список (list), сфокусировать (focus, по части заголовка), свернуть все (minimize_all).",
             {"type": "object",
              "properties": {"action": {"type": "string",
                                        "enum": ["list", "focus", "minimize_all"]},
                             "title": {"type": "string"}},
              "required": ["action"]}, windows_action),
        Tool("now", "Текущие дата и время.", {"type": "object", "properties": {}}, now),
        Tool("calc",
             "Вычислить арифметическое выражение. Допустимы + - * / // % **, скобки "
             "и функции sqrt, abs, sin, cos, round. У round первый аргумент задаёт число, "
             "необязательный второй — целое количество знаков от -30 до 30.",
             {"type": "object",
              "properties": {"expr": {"type": "string",
                                      "description": "Арифметическое выражение с десятичной точкой"}},
              "required": ["expr"]}, calc),
        Tool("open_url",
             "Открыть сайт в основном браузере по адресу HTTP или HTTPS. "
             "Просматривать локальные документы, медиафайлы и папки по пути, "
             "в том числе на рабочем столе. Там можно менять только свои файлы через desktop_files.",
             {"type": "object",
              "properties": {"url": {"type": "string"}}, "required": ["url"]},
             lambda a: open_url(a, ui_getter)),
    ]
