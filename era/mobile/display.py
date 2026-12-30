"""One explicitly approved device, one primary monitor, short-lived frames in memory."""
from __future__ import annotations

import io
import math
import os
import secrets
import threading
import time

from .core import Problem


def desktop():
    import ctypes
    import win32gui
    import win32service

    try:
        current = win32service.OpenInputDesktop(0, False, 1)
        try:
            buf = ctypes.create_unicode_buffer(256)
            needed = ctypes.c_ulong()
            if not ctypes.windll.user32.GetUserObjectInformationW(
                    ctypes.c_void_p(int(current)), win32service.UOI_NAME, buf,
                    ctypes.sizeof(buf), ctypes.byref(needed)) or buf.value.lower() != "default":
                raise Problem("Рабочий стол Windows недоступен.")
        finally:
            current.CloseDesktop()
        hwnd = win32gui.GetForegroundWindow()
        if not hwnd:
            raise Problem("Окно недоступно.")
        return hwnd
    except Exception:
        raise Problem("Рабочий стол заблокирован или недоступен.") from None


def capture():
    import mss
    from PIL import Image
    hwnd = desktop()
    with mss.mss() as grab:
        screen = next(m for m in grab.monitors[1:] if m["left"] == 0 and m["top"] == 0)
        raw = grab.grab(screen)
        image = Image.frombytes("RGB", raw.size, raw.bgra, "raw", "BGRX")
    image.thumbnail((1600, 1000), Image.Resampling.BILINEAR)
    out = io.BytesIO()
    image.save(out, format="JPEG", quality=81)
    return out.getvalue(), (raw.width, raw.height, hwnd)


def act(shape, action, x, y):
    from era import mouse, ui_file_guard
    import win32gui
    import win32process
    import win32api
    if desktop() != shape[2]:
        raise Problem("Активное окно изменилось. Обнови экран.")
    if any(win32api.GetAsyncKeyState(key) & 0x8000 for key in (1, 2, 16, 17, 18, 91, 92)):
        raise Problem("Дождись освобождения мыши и клавиш ПК.")
    point = mouse.to_screen_xy(round((shape[0]-1)*x), round((shape[1]-1)*y))
    target = win32gui.WindowFromPoint(point)
    if not target or win32process.GetWindowThreadProcessId(target)[1] == os.getpid():
        raise Problem("Окно подключения управляется только на ПК.")
    try:
        with mouse._action_lock:
            ui_file_guard.check_point(*point)
            if action in ("up","down"):
                mouse.scroll(*point, 300 if action == "up" else -300)
            elif action in ("click","double"):
                mouse.click(*point, double=action=="double")
    except Exception:
        raise Problem("Это действие заблокировано защитой рабочего стола.") from None


class Display:
    def __init__(self):
        self.lock = threading.RLock()
        self.clear()

    def clear(self):
        with self.lock:
            self.key = self.code = self.mode = ""
            self.until = self.last = 0
            self.ticket = None

    def status(self, key=None):
        with self.lock:
            left = int(self.until - time.monotonic())
            if left <= 0:
                self.clear()
            if key and key != self.key:
                return {"mode":""}
            return dict(mode=self.mode, code=self.code, seconds=max(0,left))

    def ask(self, key):
        with self.lock:
            if not key:
                raise Problem("Нет привязки телефона.")
            if self.status()["mode"]:
                if key == self.key:
                    return self.status(key)
                raise Problem("Другой телефон уже запросил экран.")
            self.key = key
            self.code = f"{secrets.randbelow(1000000):06}"
            self.until = time.monotonic()+90
            self.mode = "pending"
            return self.status(key)

    def decide(self, code, mode):
        with self.lock:
            if self.status()["mode"] != "pending" or self.code != code:
                return False
            if mode not in ("view","mouse"):
                self.clear()
                return False
            self.mode = mode
            self.until = time.monotonic()+600
            return True

    def frame(self, key):
        with self.lock:
            if not key or self.status(key)["mode"] not in ("view","mouse"):
                raise Problem("Разреши показ экрана в окне на ПК.")
            if time.monotonic() - self.last < .45:
                raise Problem("Подожди обновления кадра.")
            self.last = time.monotonic()
            try:
                data, shape = capture()
            except Exception:
                self.clear()
                raise Problem("Показ остановлен. Проверь разблокировку ПК.") from None
            token = secrets.token_hex(12)
            self.ticket = (token, shape)
            return data,token

    def pointer(self, key, command):
        with self.lock:
            if not key or self.status(key)["mode"] != "mouse":
                raise Problem("Управление мышью не разрешено.")
            if not self.ticket or self.ticket[0] != command.get("frame") or time.monotonic()-self.last > 5:
                raise Problem("Обнови снимок перед действием.")
            action = command.get("action")
            x,y = command.get("x"),command.get("y")
            if action not in ("click","double","up","down") or not all(
                    type(v) in (float,int) and 0 <= v <= 1 and math.isfinite(v) for v in (x,y)):
                raise Problem("Выбери точку на экране.")
            _, shape = self.ticket
            self.ticket = None
            act(shape,action,x,y)
