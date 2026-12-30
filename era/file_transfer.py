"""Real Windows file clipboard transfers and native file-dialog attachment.

Explorer performs copies; verification reads destination files and their hashes.
No filesystem-copy shortcut is used to make a failing GUI transfer appear successful.
"""
from __future__ import annotations

import hashlib
import json
import os
import re
import threading
from pathlib import Path
import subprocess
import time

from era.runtime import Cancelled, checkpoint, sleep, time_budget

_pending_lock = threading.RLock()
_pending: dict[tuple[int, tuple[str, ...]], dict] = {}


def _attachment_key(sources):
    from era import screen
    return (screen._active_window_id(), tuple(sorted(str(Path(p).resolve()).casefold() for p in sources)))


def pending_review(sources, *, state=None, block_any=False):
    """Refuse repeat uploads from current screen evidence, not only memory."""
    from era.screen_flow import observe, composer_attachments
    key = _attachment_key(sources)
    with _pending_lock:
        previous = _pending.get(key)
    if previous is None and not block_any:
        return None
    state = state if state is not None else observe()
    visible = composer_attachments(state)
    if previous is None and not visible["число"]:
        return None
    if previous is not None and visible["число"]:
        with _pending_lock:
            if key in _pending:
                _pending[key]["visible"] = True
    return {"ок": True, "выполнено": False, "файл_выбран": previous is not None,
            "повтор_заблокирован": True, "статус": "нужна_проверка",
            "вложения_у_поля": visible,
            "сообщение": ("В поле сообщения уже есть вложения. Новое вложение не добавлено. "
                          "Проверь получателя и переходи к отправке или убери лишнее."
                          if visible["число"] else
                          "Этот файл уже выбирался, но состояние вложения не подтверждено. "
                          "Сначала проверь поле сообщения через ui_files inspect; повтор не выполнялся."),
            "состояние": state}


def inspect(window=None):
    from era import screen
    from era.screen_flow import wait, composer_attachments
    screen._prepare_window(window)
    state = wait(state="ready")["состояние"]
    signals = composer_attachments(state)
    hwnd = screen._active_window_id()
    preview_disappeared = False
    with _pending_lock:
        for key, previous in list(_pending.items()):
            if key[0] != hwnd:
                continue
            if signals["число"]:
                previous["visible"] = True
            elif signals["поле_сообщения"] and previous["visible"]:
                preview_disappeared = True
                del _pending[key]
    send_buttons = [item["имя"] for item in state.get("элементы", [])
                    if item.get("тип") == "Button" and
                    re.search(r"\b(?:отправить|send)\b", item.get("имя", ""), re.I)]
    return {"ок": True, "статус": "готово" if signals["число"] else "нужна_проверка",
            "вложения_у_поля": signals, "готово_к_отправке": bool(signals["число"]),
            "предпросмотр_исчез": preview_disappeared,
            "следующий_шаг": ({"инструмент": "ui_click", "target": send_buttons[0]}
                              if signals["число"] and send_buttons else None),
            "сообщение": (f"У поля сообщения видно {signals['число']} миниатюр/ссылок вложения. "
                          "Если получатель проверен и пользователь просил отправить, следующий шаг — Отправить. "
                          "Повторно прикреплять файл не нужно." if signals["число"] else
                          "Предпросмотр исчез. Проверь, появилось ли отправленное вложение в переписке; "
                          "не повторяй отправку по одному лишь отсутствию предпросмотра." if preview_disappeared else
                          "У поля сообщения миниатюры не обнаружены. Осмотри фактическое состояние; "
                          "отсутствие имени файла не доказывает отсутствие вложения."),
            "состояние": state}


def record_selection(sources, *, visible=False):
    """Remember an attempted paste/selection until the composer is checked."""
    with _pending_lock:
        _pending[_attachment_key(sources)] = {"visible": bool(visible)}


def is_explorer_window():
    """Allow file paste into Explorer and the Windows desktop."""
    from era import screen
    import win32gui

    try:
        return win32gui.GetClassName(screen._active_window_id()) in {
            "CabinetWClass", "ExploreWClass", "Progman", "WorkerW"}
    except Exception:
        return False


def paths(values):
    from era.ui_file_guard import checked_source

    if not isinstance(values, list) or not 1 <= len(values) <= 100:
        raise ValueError("нужен список от 1 до 100 путей файлов")
    result, names = [], set()
    for value in values:
        if not isinstance(value, str) or not value.strip() or "\0" in value:
            raise ValueError("неверный путь файла")
        path = checked_source(value)
        if not path.is_file():
            raise ValueError(f"ожидался обычный файл: {path}")
        if path.name.casefold() in names:
            raise ValueError("одинаковые имена файлов в одном переносе неоднозначны")
        names.add(path.name.casefold())
        result.append(path)
    return result


def _recheck_sources(sources):
    # File dialogs and Explorer can take a long time to appear. Recheck
    # desktop ownership after that wait, before exposing names or content.
    if paths([str(source) for source in sources]) != list(sources):
        raise ValueError("исходный путь изменился перед передачей файла")


def digest(path):
    sha = hashlib.sha256()
    with Path(path).open("rb") as handle:
        while chunk := handle.read(1024*1024):
            checkpoint()
            sha.update(chunk)
    return sha.hexdigest()


def _shell_windows():
    from era.accessibility import reader
    return reader.read("shell", None)


def _folder_for(hwnd):
    # Explorer tabs can share a single window handle. Never infer the active
    # directory from the first tab when the shell reports several destinations.
    matches = {Path(item["path"]).resolve() for item in _shell_windows() if item["hwnd"] == hwnd}
    return matches.pop() if len(matches) == 1 else None


def _focus(hwnd):
    import win32gui
    from era.quick import focus_handle
    if not focus_handle(hwnd):
        raise ValueError("не удалось сфокусировать точное окно Проводника")
    while win32gui.GetForegroundWindow() != hwnd:
        sleep(0.05)


def _open_folder(destination):
    from era import screen
    from era.keyboard import combo, type_text
    from era.ui_file_guard import checked_destination

    destination = checked_destination(destination)
    candidates = [item for item in _shell_windows() if Path(item["path"]).resolve() == destination]
    if not candidates:
        subprocess.Popen(["explorer.exe", str(destination)],
                         creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    while not candidates:
        checkpoint()
        candidates = [item for item in _shell_windows() if Path(item["path"]).resolve() == destination]
        if not candidates:
            sleep(0.15)
    current = screen._active_window_id()
    hwnd = next((item["hwnd"] for item in candidates if item["hwnd"] == current), candidates[-1]["hwnd"])
    _focus(hwnd)
    # Navigation leaves focus in the folder view, including when an existing
    # Explorer window previously had its address/search field focused.
    # The public mouse tool cannot type into Explorer. Only navigate to this
    # verified existing directory in its own already matching Explorer window.
    if _folder_for(hwnd) != destination or not destination.is_dir():
        raise ValueError("папка назначения изменилась перед вводом")
    combo(["ctrl", "l"], expected_hwnd=hwnd)
    sleep(0.2)
    type_text(str(destination), expected_hwnd=hwnd)
    sleep(0.1)
    combo(["enter"], expected_hwnd=hwnd)
    sleep(0.25)
    if screen._active_window_id() != hwnd or _folder_for(hwnd) != destination:
        raise ValueError("активная папка не совпадает с назначением")
    return hwnd


def _manifest(sources, destination):
    from era.ui_file_guard import checked_destination

    if not destination.is_dir():
        raise ValueError("папка назначения должна существовать")
    result = []
    for source in sources:
        target = destination / source.name
        checked_destination(target)
        before = source.stat()
        sha = digest(source)
        after = source.stat()
        if (before.st_size, before.st_mtime_ns) != (after.st_size, after.st_mtime_ns):
            raise ValueError("исходный файл изменился во время проверки")
        exists = target.exists()
        if exists and (not target.is_file() or target.stat().st_size != after.st_size or digest(target) != sha):
            raise ValueError(f"файл назначения уже существует и отличается: {target.name}; перезапись не выполнялась")
        result.append({"source": source, "target": target, "size": after.st_size,
                       "mtime": after.st_mtime_ns, "sha256": sha, "exists": exists})
    return result


def _verify(manifest):
    verified = []
    cache = {}
    while len(verified) != len(manifest):
        checkpoint()
        verified = []
        for item in manifest:
            source = item["source"].stat()
            if (source.st_size, source.st_mtime_ns) != (item["size"], item["mtime"]):
                raise ValueError("исходный файл изменился во время копирования")
            try:
                stat = item["target"].stat()
                key = (str(item["target"]), stat.st_size, stat.st_mtime_ns)
                if stat.st_size != item["size"]:
                    continue
                if key not in cache:
                    cache[key] = digest(item["target"])
                if cache[key] == item["sha256"]:
                    verified.append(str(item["target"]))
            except (FileNotFoundError, PermissionError):
                continue
        if len(verified) != len(manifest):
            sleep(0.1)
    return verified


def transfer(sources, destination, *, preserve_clipboard=True):
    from era import clipboard, screen
    from era.keyboard import combo
    from era.ui_file_guard import checked_destination
    destination = checked_destination(destination)
    manifest = _manifest(sources, destination)  # All conflicts checked before GUI input.
    pending = [item["source"] for item in manifest if not item["exists"]]
    if not pending:
        return {"ок":True,"подтверждено":True,"файлы":[str(item["target"]) for item in manifest],
                "проверка":"размер и SHA-256", "сообщение":"Все файлы уже совпадают; повторное копирование не потребовалось."}
    hwnd = _open_folder(destination)
    _recheck_sources(pending)
    saved, seq = clipboard.prepare_files(pending, preserve=preserve_clipboard)
    try:
        current_folder = _folder_for(hwnd)
        if screen._active_window_id() != hwnd or current_folder != destination:
            raise ValueError("фокус/папка изменились перед вставкой файлов")
        checked_destination(current_folder)
        if clipboard.sequence() != seq:
            raise ValueError("буфер обмена изменён до вставки")
        combo(["ctrl", "v"], expected_hwnd=hwnd)
        screen._invalidate()
        verified = _verify(manifest)
        return {"ок": True, "подтверждено": True, "файлы": verified,
                "проверка": "размер и SHA-256", "операция": "копирование"}
    finally:
        if preserve_clipboard:
            clipboard.restore(saved, seq)


_FILE_PICKER_LABEL = re.compile(
    r"прикреп|влож|файл|фото|изображен|загруз|выбра|обзор|скреп|📎|документ|attach|upload|file|photo|image|browse|choose|select|document",
    re.I)


def _attachment_review(message, *, clicked=False, state=None):
    from era.screen_flow import observe
    return {"ок": True, "выполнено": False, "файл_выбран": False,
            "клик_выполнен": clicked, "статус": "нужна_проверка",
            "сообщение": message, "состояние": state if state is not None else observe()}


def attach(sources, target, window=None, expect=None):
    from era import screen, mouse
    import win32gui
    parent_region = screen._prepare_window(window)
    parent = screen._active_window_id()
    guarded = pending_review(sources, block_any=True)
    if guarded is not None:
        return guarded
    controls = screen._uia_lines(parent_region)
    hit = screen._match_target(target,controls)
    selected = [item for item in controls if hit and screen._line_center(item) == hit[0]]
    if (not _FILE_PICKER_LABEL.search(target) or
            any(item.get("тип") in {"Edit", "ListItem", "TabItem"} for item in selected)):
        return _attachment_review(
            "target не является кнопкой выбора файла. Сначала открой нужный диалог с собеседником через ui_click, "
            "проверь его заголовок и найди кнопку вложения/выбора файла. Клик и вставка не выполнялись.")
    clicked = json.loads(screen.ui_click(target, window=window))
    if not clicked.get("выполнено"):
        return clicked
    # ui_click has already observed rendering/loading. Continue according to
    # that actual state: an attachment menu is not a native file dialog.
    hwnd = screen._active_window_id()
    if hwnd == parent or win32gui.GetClassName(hwnd) != "#32770":
        return _attachment_review(
            "Кнопка нажата, экран осмотрен, но родной диалог выбора файлов не открыт. "
            "Если появилось меню вложений, выбери в нём пункт фото/файла через ui_click или attach с его точной подписью. "
            "Файл пока не выбран; предыдущий клик не повторяй.", clicked=True, state=clicked.get("состояние"))
    if win32gui.GetAncestor(hwnd, 3) != win32gui.GetAncestor(parent, 3):
        return _attachment_review("Открыто другое окно. Проверь его, прежде чем выбирать файл.", clicked=True)
    leave_dialog_open = False
    try:
        from era import desktop
        observation = json.loads(screen.read_window(mode="controls"))
        candidates = [item for item in desktop.elements(observation["observation_id"]) if item.get("тип") == "Edit"
                      and any(label in item["text"].casefold() for label in ("имя файла", "file name", "filename"))]
        if len(candidates) != 1:
            raise ValueError("не удалось однозначно определить поле имени файла")
        _recheck_sources(sources)
        text = " ".join('"' + str(source) + '"' for source in sources)
        from era.ui_file_guard import attachment_picker
        with attachment_picker(hwnd):
            field = candidates[0].get("handle",0)
            if field and win32gui.GetClassName(field).casefold() == "edit":
                box = candidates[0]
                mouse.click_at((box["x0"]+box["x1"])//2,(box["y0"]+box["y1"])//2)
                _set_filename(field, hwnd, text)
            else:
                entered = json.loads(screen.ui_type(text, ref=candidates[0]["ref"],
                                     observation_id=observation["observation_id"], replace=True))
                if not entered.get("ок") or not entered.get("выполнено"):
                    return entered
            result = mouse.press("enter", expected_hwnd=hwnd)
            if result.startswith("ошибка"):
                raise ValueError(result)
        from era.screen_flow import wait
        submitted = wait(state="ready")
        if screen._active_window_id() == hwnd:
            leave_dialog_open = True
            return _attachment_review(
                "Диалог выбора файлов остался открыт после подтверждения. Проверь видимое сообщение: "
                "выбор файла не подтверждён, повторная вставка не выполнялась.", clicked=True,
                state=submitted.get("состояние"))
    finally:
        # A failed attempt must not leave our file dialog trapping later steps.
        if not leave_dialog_open and win32gui.IsWindow(hwnd) and win32gui.GetClassName(hwnd) == "#32770" and win32gui.GetAncestor(hwnd,3) == win32gui.GetAncestor(parent,3):
            win32gui.PostMessage(hwnd,0x0010,0,0)  # WM_CLOSE cancels this owned dialog.
    if screen._active_window_id() != parent:
        return _attachment_review("После выбора файла активно другое окно; проверь фактическое состояние.", clicked=True)
    screen._invalidate()
    result = json.loads(screen.ui_wait(expect or "", state="ready", scroll=False))
    result.update(выполнено=True, файл_выбран=True)
    from era.screen_flow import composer_attachments
    signals = composer_attachments(result.get("состояние") or {})
    result["вложения_у_поля"] = signals
    # Приложение само подтвердило приём ожидаемым текстом (expect) — это
    # доказательство сильнее эвристики предпросмотра VK-чата: не всякое окно
    # с полем ввода показывает миниатюры вложений.
    confirmed_expect = bool(expect and result.get("условие_выполнено"))
    record_selection(sources, visible=bool(signals["число"] or confirmed_expect))
    if signals["число"] or confirmed_expect:
        result.update(готово_к_отправке=True, вложение_подтверждено=True,
                      подтверждено=True, статус="готово")
        result["сообщение"] = (f"Файл выбран через Windows; у поля сообщения видно {signals['число']} "
                                "вложений. Проверь получателя и переходи к отправке; не добавляй файл повторно."
                                if signals["число"] else
                                "Файл выбран через Windows; приём подтверждён реакцией окна "
                                f"(«{expect}»). Проверь получателя и переходи к отправке; не добавляй файл повторно.")
    else:
        result.update(готово_к_отправке=False, вложение_подтверждено=False,
                      подтверждено=False, статус="нужна_проверка")
        result["сообщение"] = ("Файл выбран через Windows, но вложение у поля сообщения пока не подтверждено. "
                               "Вызови ui_files inspect; не выбирай и не вставляй файл повторно.")
    return result


def _set_filename(field, dialog, text):
    import ctypes
    from ctypes import wintypes
    import win32gui, win32con
    if win32gui.GetForegroundWindow() != dialog or win32gui.GetAncestor(field,2) != dialog:
        raise ValueError("поле имени файла принадлежит другому окну")
    # GetWindowText deliberately cannot read another process's Edit text.
    # Use the marshalled WM_GETTEXT message for the value verification too.
    send = ctypes.WinDLL("user32",use_last_error=True).SendMessageTimeoutW
    send.argtypes = [wintypes.HWND,wintypes.UINT,wintypes.WPARAM,wintypes.LPARAM,
                     wintypes.UINT,wintypes.UINT,ctypes.POINTER(ctypes.c_size_t)]
    send.restype = wintypes.LPARAM
    result = ctypes.c_size_t()
    value = ctypes.create_unicode_buffer(text)
    while not send(field,win32con.WM_SETTEXT,0,ctypes.addressof(value),win32con.SMTO_ABORTIFHUNG,1000,ctypes.byref(result)):
        checkpoint()
    actual = ctypes.create_unicode_buffer(len(text)+1)
    while not send(field,win32con.WM_GETTEXT,len(actual),ctypes.addressof(actual),win32con.SMTO_ABORTIFHUNG,1000,ctypes.byref(result)):
        checkpoint()
    if actual.value != text:
        raise ValueError("Windows не подтвердила список имён файлов")


def run(args):
    from era import desktop, clipboard
    try:
        action = args.get("action", "transfer")
        if action not in {"copy", "paste", "transfer", "attach", "inspect"}:
            raise ValueError("неизвестная файловая операция")
        timeout = None
        with desktop.access("ui_files"), time_budget(timeout):
            if action == "inspect":
                return json.dumps(inspect(args.get("window")), ensure_ascii=False)
            sources = paths(clipboard.files() if action == "paste" else args.get("paths"))
            if action == "copy":
                guarded = pending_review(sources)
                if guarded is not None:
                    return json.dumps(guarded, ensure_ascii=False)
                _recheck_sources(sources)
                clipboard.prepare_files(sources, preserve=False)
                actual = [Path(path).resolve() for path in clipboard.files()]
                return json.dumps({"ок": actual == sources, "файлы": list(map(str, sources)),
                                   "сообщение": "Файлы находятся в буфере Windows CF_HDROP."}, ensure_ascii=False)
            if action == "attach":
                if not args.get("target"):
                    raise ValueError("attach требует подпись кнопки target, открывающей диалог файлов")
                result = attach(sources, args["target"], args.get("window"), args.get("expect"))
            else:
                if not args.get("destination"):
                    raise ValueError("нужна точная папка destination")
                result = transfer(sources, args["destination"], preserve_clipboard=action != "paste")
            return json.dumps(result, ensure_ascii=False)
    except Cancelled:
        raise
    except Exception as exc:
        return json.dumps({"ок": False, "подтверждено": False, "сообщение": str(exc)[:400],
                           "совет": "проверь фактический результат перед повтором; операция не откатывается"}, ensure_ascii=False)


def tool():
    from era.brain import Tool
    return Tool("ui_files", "Реальные файлы через буфер Windows: copy(paths), paste(destination), "
                "transfer(paths,destination) — Проводник и проверка SHA-256 без перезаписи; "
                "с рабочего стола передаются только собственные файлы помощника; "
                "для копирования на рабочий стол используй desktop_files copy; "
                "inspect(window) — проверить вложения рядом с полем сообщения перед отправкой; без путей; "
                "attach(paths,target,window,expect) — target только кнопка выбора фото/файла в уже открытом чате, "
                "не имя собеседника и не поле сообщения. Если кнопка открыла меню, вернёт его для следующего шага. "
                "Путь как текст не является вставкой файла. Поддерживаются обычные файлы.",
        {"type":"object", "properties": {
            "action":{"type":"string","enum":["copy","paste","transfer","attach","inspect"]},
            "paths":{"type":"array","items":{"type":"string"},"minItems":1,"maxItems":100},
            **{key:{"type":"string"} for key in ("destination","target","window","expect")}},
            "required":["action"]}, run, timeout_s=None, exclusive=True)
