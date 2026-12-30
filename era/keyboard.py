"""Windows virtual-key input independent of the active Russian/English layout."""
import ctypes
from contextlib import contextmanager
from contextvars import ContextVar
from ctypes import wintypes

from era.runtime import checkpoint, sleep


_focus_check = ContextVar("era_input_focus", default=None)


@contextmanager
def bound_to(check):
    """Recheck after clipboard preparation and delayed key presses, in this action only."""
    token = _focus_check.set(check)
    try:
        yield
    finally:
        _focus_check.reset(token)


def _check_target():
    check = _focus_check.get()
    if check is not None:
        check()


def guarded_input() -> bool:
    """Does a field-specific focus check run before the next keystroke?"""
    return _focus_check.get() is not None


_KEYS = {"ctrl": 0x11, "ctrlleft": 0xA2, "ctrlright": 0xA3,
         "shift": 0x10, "shiftleft": 0xA0, "shiftright": 0xA1,
         "alt": 0x12, "altleft": 0xA4, "altright": 0xA5,
         "win": 0x5B, "winleft": 0x5B, "winright": 0x5C,
         "enter": 0x0D, "esc": 0x1B, "tab": 0x09, "space": 0x20,
         "backspace": 0x08, "delete": 0x2E, "insert": 0x2D,
         "home": 0x24, "end": 0x23, "pageup": 0x21, "pagedown": 0x22,
         "left": 0x25, "up": 0x26, "right": 0x27, "down": 0x28,
         "capslock": 0x14, "printscreen": 0x2C}
_KEYS.update({chr(i).lower(): i for i in range(65, 91)})
_KEYS.update({str(i): 48+i for i in range(10)})
_KEYS.update({f"f{i}": 0x6F+i for i in range(1, 25)})
_EXTENDED = {"ctrlright", "altright", "delete", "insert", "home", "end", "pageup",
             "pagedown", "left", "right", "up", "down", "win", "winleft", "winright"}


class KEYBDINPUT(ctypes.Structure):
    _fields_ = [("wVk", wintypes.WORD), ("wScan", wintypes.WORD),
                ("dwFlags", wintypes.DWORD), ("time", wintypes.DWORD),
                ("dwExtraInfo", ctypes.c_size_t)]


class MOUSEINPUT(ctypes.Structure):
    _fields_ = [("dx", wintypes.LONG), ("dy", wintypes.LONG),
                ("mouseData", wintypes.DWORD), ("dwFlags", wintypes.DWORD),
                ("time", wintypes.DWORD), ("dwExtraInfo", ctypes.c_size_t)]


class PAYLOAD(ctypes.Union):
    _fields_ = [("ki", KEYBDINPUT), ("mi", MOUSEINPUT)]


class INPUT(ctypes.Structure):
    _fields_ = [("type", wintypes.DWORD), ("data", PAYLOAD)]


def _event(key, up=False):
    flags = (2 if up else 0) | (1 if key in _EXTENDED else 0)
    event = INPUT(type=1, data=PAYLOAD(ki=KEYBDINPUT(_KEYS[key], 0, flags, 0, 0)))
    sent = ctypes.windll.user32.SendInput(1, ctypes.byref(event), ctypes.sizeof(INPUT))
    if sent != 1:
        raise RuntimeError("Windows отклонила ввод клавиши (возможно, окно запущено от администратора)")


def _modifiers_down():
    return any(ctypes.windll.user32.GetAsyncKeyState(vk) & 0x8000
               for vk in (0xA0, 0xA1, 0xA2, 0xA3, 0xA4, 0xA5, 0x5B, 0x5C))


def _foreground():
    import win32gui
    return win32gui.GetForegroundWindow()


def type_text(text: str, *, expected_hwnd: int) -> None:
    """Enter Unicode in the focused control without using the keyboard layout."""
    import pyautogui

    pyautogui.failSafeCheck()
    if _modifiers_down():
        raise RuntimeError("модификатор удерживается пользователем; ввод отложен")
    for offset in range(0, len(text), 12):
        checkpoint()
        _check_target()
        if _foreground() != expected_hwnd:
            raise RuntimeError("фокус изменился во время ввода")
        chunk = text[offset:offset + 12].encode("utf-16-le")
        events = []
        for i in range(0, len(chunk), 2):
            unit = int.from_bytes(chunk[i:i + 2], "little")
            for flags in (4, 6):  # KEYEVENTF_UNICODE, followed by its key-up.
                events.append(INPUT(type=1, data=PAYLOAD(ki=KEYBDINPUT(0, unit, flags, 0, 0))))
        batch = (INPUT * len(events))(*events)
        if ctypes.windll.user32.SendInput(len(batch), batch, ctypes.sizeof(INPUT)) != len(batch):
            raise RuntimeError("Windows отклонила часть ввода. Проверь значение поля.")


def combo(parts, *, expected_hwnd=None):
    import pyautogui
    if not parts or any(part not in _KEYS for part in parts):
        raise ValueError("неподдерживаемая клавиша")
    pyautogui.failSafeCheck()
    if _modifiers_down():
        raise RuntimeError("модификатор удерживается пользователем; ввод отложен")
    hwnd = _foreground() if expected_hwnd is None else expected_hwnd
    pressed = []
    try:
        for part in parts:
            checkpoint()
            _check_target()
            if _foreground() != hwnd:
                raise RuntimeError("фокус изменился во время сочетания; ввод остановлен")
            _event(part)
            pressed.append(part)
            sleep(0.025)
    finally:
        # Release our keys even when cancellation arrives between keyDown/keyUp.
        error = None
        for part in reversed(pressed):
            try:
                _event(part, up=True)
            except Exception as exc:
                error = exc
        if error is not None:
            raise error
