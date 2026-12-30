"""Мышь Эры: клики по координатам, перетаскивание, скролл, вставка текста.

Координаты Эра берёт у зрения (screen) — это пиксели СНИМКА, физические.
На масштабированных экранах (125/150%) pyautogui живет в логических
координатах, поэтому всё, что пришло со снимка, конвертируется автоматически.
ТЕКСТ вставляется напрямую Ctrl+V через виртуальные коды Windows;
текст, изображения и файлы в буфере сохраняются и восстанавливаются. Отдельные
КЛАВИШИ (enter/esc/комбинации) нажимает press() — виртуальные коды, раскладки нет. Failsafe включён: резкое движение мыши
в угол экрана прерывает действие — аварийная кнопка для пользователя.
"""
from __future__ import annotations

import threading
import time
from era import ui_file_guard
from era.runtime import checkpoint, sleep as cancellable_sleep

import pyautogui

pyautogui.PAUSE = 0  # без пауз между действиями — мышь живая
pyautogui.FAILSAFE = True  # резкое движение мыши в угол — аварийный стоп

_CORNER_MARGIN = 8  # Эра сама не ставит курсор в угол: угол там роняет следующий вызов pyautogui

_action_lock = threading.RLock()  # физические действия строго по одному:
                                 # параллельные ходы не должны дёргать мышь вместе

_SCALE: float | None = None  # физический пиксель / логический (кэш с TTL)
_SCALE_TS: float = 0.0


def screen_scale() -> float:
    """Скриншот mss — физические пиксели, pyautogui — логические. На экранах
    с масштабированием они различаются: координаты со снимка делятся на это.
    Кэш живёт 30 с: смена масштаба/подключение монитора подхватывается."""
    global _SCALE, _SCALE_TS
    now = time.monotonic()
    if _SCALE is None or now - _SCALE_TS > 30:
        try:
            import mss

            with mss.mss() as sct:
                phys_w = int(sct.monitors[1]["width"])
        except Exception:  # noqa: BLE001 — mss недоступен: считаем 1:1
            phys_w = pyautogui.size()[0]
        log_w = max(1, pyautogui.size()[0])
        _SCALE = max(0.5, min(4.0, phys_w / log_w))
        _SCALE_TS = now
    return _SCALE


def _virt_bounds() -> tuple[int, int, int, int]:
    """Границы виртуального стола (все мониторы): (x0, y0, x1, y1).
    pyautogui.size() знает только основной монитор — клик на второй монитор
    обрезался бы; берём метрики Win32."""
    try:
        import ctypes

        user32 = ctypes.windll.user32
        x0 = user32.GetSystemMetrics(76)   # SM_XVIRTUALSCREEN
        y0 = user32.GetSystemMetrics(77)   # SM_YVIRTUALSCREEN
        x1 = x0 + user32.GetSystemMetrics(78)  # SM_CXVIRTUALSCREEN
        y1 = y0 + user32.GetSystemMetrics(79)  # SM_CYVIRTUALSCREEN
        if x1 > x0 and y1 > y0:
            return x0, y0, x1, y1
    except Exception:  # noqa: BLE001 — не Windows/нет метрик: основной монитор
        pass
    w, h = pyautogui.size()
    return 0, 0, w, h


def to_screen_xy(x, y) -> tuple[int, int]:
    """Координаты со снимка экрана → координаты мыши (учёт масштабирования)."""
    s = screen_scale()
    return int(round(float(x) / s)), int(round(float(y) / s))


def _clamp(x: int, y: int) -> tuple[int, int]:
    """Держим курсор внутри виртуального стола, но не в самом углу:
    угол — аварийный стоп pyautogui (failsafe), Эра сама туда не целится."""
    x0, y0, x1, y1 = _virt_bounds()
    return (max(x0 + _CORNER_MARGIN, min(int(x), x1 - 1 - _CORNER_MARGIN)),
            max(y0 + _CORNER_MARGIN, min(int(y), y1 - 1 - _CORNER_MARGIN)))


def click(x: int, y: int, button: str = "left", double: bool = False) -> str:
    # курсор прыгает мгновенно: видимое «ползание» к цели раздражало
    # пользователя («зачем ты двигаешь мышкой?») и ничего не даёт
    x, y = _clamp(x, y)
    for index in range(2 if double else 1):
        if index:
            cancellable_sleep(0.08)
        checkpoint()
        ui_file_guard.check_point(x, y)
        pyautogui.click(x, y, button=button)
    return f"{'двойной ' if double else ''}клик {button} в ({x}, {y})"


def drag(x1: int, y1: int, x2: int, y2: int) -> str:
    x1, y1 = _clamp(x1, y1)
    x2, y2 = _clamp(x2, y2)
    checkpoint()
    ui_file_guard.check_point(x1, y1)
    ui_file_guard.check_point(x2, y2)
    pyautogui.moveTo(x1, y1)  # мгновенно: само перетаскивание и так плавное
    checkpoint()
    pyautogui.mouseDown(button="left")
    try:
        cancellable_sleep(0.08)
        for step in range(1, 13):
            checkpoint()
            fraction = step / 12
            pyautogui.moveTo(round(x1 + (x2-x1)*fraction), round(y1 + (y2-y1)*fraction))
            cancellable_sleep(0.025)
        cancellable_sleep(0.08)
    finally:
        try:
            pyautogui.mouseUp(button="left")
        except pyautogui.FailSafeException:
            # Releasing a held button must still work during the corner stop.
            import win32api
            win32api.mouse_event(0x0004, 0, 0, 0, 0)
    return f"перетащила ({x1}, {y1}) → ({x2}, {y2})"


def scroll(x: int, y: int, dy: int, *, horizontal=False) -> str:
    """Windows consumes WHEEL_DELTA units at the actual cursor position."""
    import ctypes
    import win32gui
    from era.keyboard import INPUT, MOUSEINPUT, PAYLOAD, _modifiers_down

    x, y = _clamp(x, y)
    checkpoint()
    if not dy or abs(dy) > 10000:
        raise ValueError("Нужна ненулевая величина прокрутки до 10000 по модулю")
    pyautogui.failSafeCheck()
    if _modifiers_down() or any(ctypes.windll.user32.GetAsyncKeyState(i) & 0x8000 for i in (1, 2, 4)):
        raise RuntimeError("Отпусти кнопки мыши и модификаторы перед прокруткой")
    hwnd = win32gui.GetForegroundWindow()
    target = win32gui.WindowFromPoint((x, y))
    if not target:
        raise ValueError("Нет окна под указателем")
    pyautogui.moveTo(x, y)
    checkpoint()
    if (_modifiers_down() or win32gui.GetForegroundWindow() != hwnd
            or win32gui.GetCursorPos() != (x, y) or win32gui.WindowFromPoint((x, y)) != target):
        raise ValueError("Изменилась цель прокрутки, проверь окно")
    ticks = (1 if dy > 0 else -1) * max(1, round(abs(dy) / 100))
    wheel = MOUSEINPUT(0, 0, (ticks * 120) & 0xffffffff, 0x1000 if horizontal else 0x0800, 0, 0)
    event = INPUT(type=0, data=PAYLOAD(mi=wheel))
    if ctypes.windll.user32.SendInput(1, ctypes.byref(event), ctypes.sizeof(INPUT)) != 1:
        raise RuntimeError("Windows отклонила прокрутку")
    return f"Колесо мыши, делений {ticks} в ({x}, {y})"


def scroll_at(x: int, y: int, dy: int, *, expected_hwnd=None, horizontal=False) -> str:
    """Прокрутка по координатам снимка, с защитой от перекрытия окна."""
    import win32gui
    with _action_lock:
        point = to_screen_xy(x, y)
        if expected_hwnd:
            target = win32gui.WindowFromPoint(point)
            if (not target or win32gui.GetAncestor(target, 2) != expected_hwnd
                    or win32gui.GetForegroundWindow() != expected_hwnd):
                raise ValueError("Цель перекрыта или окно изменилось")
        return scroll(*point, dy, horizontal=True) if horizontal else scroll(*point, dy)


def _paste_text(text: str, *, expected_hwnd: int | None = None) -> str:
    """Enter a short line directly; paste larger text in a clipboard transaction."""
    import win32gui
    from era import clipboard

    saved = []
    hwnd = win32gui.GetForegroundWindow()
    if expected_hwnd is not None and hwnd != expected_hwnd:
        return "ошибка: активное окно изменилось; ввод отменён"
    try:
        ui_file_guard.check_input(hwnd)
    except ValueError as exc:
        return f"ошибка: {exc}"
    if len(text) <= 200 and text.isprintable():
        from era.keyboard import type_text

        type_text(text, expected_hwnd=hwnd)
        cancellable_sleep(0.1)
        return "текст вставила"
    written_sequence = None
    try:
        saved, written_sequence = clipboard.prepare_text(text)
        checkpoint()
        if win32gui.GetForegroundWindow() != hwnd:
            return "ошибка: фокус изменился перед вставкой"
        if clipboard.sequence() != written_sequence:
            return "ошибка: буфер обмена изменился перед вставкой текста"
        from era.keyboard import combo
        combo(["ctrl", "v"], expected_hwnd=hwnd)
        cancellable_sleep(0.18)
        return "текст вставила"
    finally:
        if written_sequence is not None:
            clipboard.restore(saved, written_sequence)


def click_at(x: int, y: int, button: str = "left", double: bool = False) -> str:
    """Клик по координатам СНИМКА экрана (конвертация масштаба внутри).
    Для инструментов верхнего уровня (ui_click и др.): с общим локом."""
    with _action_lock:
        return click(*to_screen_xy(x, y), button=button, double=double)


# клавиша-комбинация → имена pyautogui; раскладка не важна (виртуальные коды)
_KEY_ALIASES = {
    "ввод": "enter", "энтер": "enter", "enter": "enter", "return": "enter",
    "escape": "esc", "эскейп": "esc", "esc": "esc",
    "таб": "tab", "tab": "tab",
    "пробел": "space", "space": "space",
    "вверх": "up", "вниз": "down", "влево": "left", "вправо": "right",
    "backspace": "backspace", "delete": "delete", "дел": "delete",
    "control": "ctrl", "контрол": "ctrl", "шифт": "shift",
}


def press(keys: str, *, expected_hwnd=None) -> str:
    """Нажать клавишу или комбинацию («enter», «ctrl+enter», «esc») в активном
    окне. ТЕКСТ так не вводим (раскладка/язык): текст — только paste."""
    parts = []
    for p in str(keys or "").split("+"):
        p = p.strip().lower()
        if p:
            parts.append(_KEY_ALIASES.get(p, p))
    if not parts or len(parts) > 3:
        return "ошибка: примеры: enter, esc, tab, ctrl+enter"
    for p in parts:
        from era.keyboard import _KEYS
        if p not in _KEYS:
            return (f"ошибка: неизвестная клавиша «{p}»; примеры: enter, esc, "
                    "tab, space, up, ctrl+enter")
    with _action_lock:
        from era.keyboard import _foreground, guarded_input
        hwnd = _foreground() if expected_hwnd is None else expected_hwnd
        field_selection = parts == ["ctrl", "a"] and expected_hwnd is not None and guarded_input()
        if not field_selection:
            cancellable_sleep(0.15)  # При ui_type фокус поля уже проверен.
        checkpoint()
        from era.keyboard import combo
        try:
            ui_file_guard.check_input(hwnd, parts)
        except ValueError as exc:
            return f"ошибка: {exc}"
        combo(parts, expected_hwnd=hwnd)
        cancellable_sleep(0.035 if field_selection else 0.2)
    return f"нажала {'+'.join(parts)}"


def paste(text: str, *, expected_hwnd: int | None = None) -> str:
    """Вставить текст в активное поле (поле уже кликнуто)."""
    with _action_lock:
        return _paste_text(text, expected_hwnd=expected_hwnd)


def type_at(x: int, y: int, text: str) -> str:
    """Кликнуть в поле и вставить текст через Ctrl+V."""
    with _action_lock:
        x, y = _clamp(*to_screen_xy(x, y))
        click(x, y)
        cancellable_sleep(0.5)
        res = _paste_text(text)
    if res != "текст вставила":
        return res
    return f"Вставила текст в поле в ({x}, {y}). Проверь взглядом (screen), если нужно."


def mouse_tool_fn(args: dict) -> str:
    with _action_lock:
        try:
            if args.get("x") is not None and args.get("y") is not None:
                from era import desktop
                try:
                    desktop.validate_mouse(args)
                except (ValueError, KeyError, TypeError) as e:
                    return f"ошибка: {e}"
            return _dispatch(args)
        except ValueError as e:
            return f"ошибка: {e}"
        finally:
            from era.screen import _invalidate

            _invalidate()  # после сырого mouse старые OCR/снимок тоже неверны


def _dispatch(args: dict) -> str:
    action = str(args.get("action") or "click").strip().lower()
    # без x/y int(args.get("x", 0)) молча кликал в угол (8, 8) после клампа
    if action in ("click", "double", "right", "right_click", "move", "drag",
                  "scroll", "type") and (args.get("x") is None
                                         or args.get("y") is None):
        return "ошибка: нужны координаты x, y (пиксели снимка экрана)"
    try:
        x = int(args.get("x", 0))
        y = int(args.get("y", 0))
    except (TypeError, ValueError):
        return "ошибка: координаты x, y должны быть числами"
    # координаты инструмента — это пиксели СНИМКА экрана (screen look/read):
    # на масштабированных экранах их надо перевести в координаты мыши
    x, y = to_screen_xy(x, y)
    if action == "click":
        return click(x, y, button="left")
    if action == "double":
        return click(x, y, button="left", double=True)
    if action in ("right", "right_click"):
        return click(x, y, button="right")
    if action == "move":
        x, y = _clamp(x, y)
        checkpoint()
        pyautogui.moveTo(x, y)
        return f"курсор в ({x}, {y})"
    if action == "drag":
        try:
            tx, ty = to_screen_xy(args["to_x"], args["to_y"])
        except (KeyError, TypeError, ValueError):
            return "ошибка: для drag нужны to_x, to_y"
        return drag(x, y, tx, ty)
    if action == "scroll":
        try:
            return scroll(x, y, int(args.get("dy", 0)))
        except (TypeError, ValueError):
            return "ошибка: dy должно быть числом"
    if action == "type":
        text = str(args.get("text", ""))
        if not text:
            return "ошибка: пустой текст"
        # type_at принимает исходные физические координаты и сам их переводит.
        return type_at(int(args["x"]), int(args["y"]), text)
    return f"неизвестное действие: {action}"


def mouse_tools() -> list:
    from era.brain import Tool

    return [
        Tool(
            name="mouse",
            description=(
                "Мышь по координатам экрана (запасной способ после ui_click). "
                "action: \"click\", \"double\", \"right\", \"move\", \"drag\" "
                "(нужны to_x, to_y), \"scroll\" (dy>0 вверх), \"type\" — кликнуть "
                "в поле и вставить текст. Нужен observation_id из последнего "
                "screen read/look или ui_read; после действия прочитай заново. "
                "Курсор в угол экрана — аварийный стоп."
            ),
            parameters={
                "type": "object",
                "properties": {
                    "action": {"type": "string",
                               "enum": ["click", "double", "right", "move", "drag",
                                        "scroll", "type"],
                               "description": "Что сделать (по умолчанию click)"},
                    "x": {"type": "integer", "description": "X в пикселях экрана"},
                    "y": {"type": "integer", "description": "Y в пикселях экрана"},
                    "to_x": {"type": "integer", "description": "Конец drag: X"},
                    "to_y": {"type": "integer", "description": "Конец drag: Y"},
                    "dy": {"type": "integer",
                           "description": "scroll: насколько прокрутить (плюс — вверх)"},
                    "text": {"type": "string", "description": "type: текст для вставки"},
                    "observation_id": {"type": "string", "description": "ID свежего наблюдения"},
                },
                "required": ["action", "x", "y", "observation_id"],
            },
            fn=mouse_tool_fn,
            timeout_s=60.0,
            exclusive=True,  # единственный хозяин мыши — не параллелить
        )
    ]
