"""Bounded UIA reads and scroll-to-text. No click, edit or invocation in this worker.

Only primitive data crosses the pipe. COM wrappers live and die in the helper;
timeouts/cancellation discard the helper, the next request starts a clean one.
"""
from __future__ import annotations

import atexit
import json
import queue
import subprocess
import sys
import threading
import time
from collections import deque

from era.runtime import Cancelled, checkpoint, remaining


_INTERACTIVE = {"Button", "Edit", "Hyperlink", "MenuItem", "TabItem", "Image",
                "CheckBox", "ComboBox", "ListItem", "RadioButton"}


def _active_document(desktop, region):
    l,t,w,h = region
    item = desktop.from_point(l+w//2,t+h//2)
    try:
        for _ in range(24):
            if item is None:
                return None
            if item.element_info.control_type == "Document":
                return tuple(item.element_info.runtime_id or ())
            if item.element_info.control_type == "Window":
                return None
            item = item.parent()
    except Exception:
        return None
    return None


def _candidates(root, desktop, region, deadline, pages, terms=()):
    active = _active_document(desktop, region)
    if not active:
        for item in root.descendants():
            yield item, ""
        return
    queue = deque((child, 1, False) for child in root.children())
    visited = 0
    while queue and visited < 2500 and time.monotonic() < deadline:
        item, depth, page = queue.popleft()
        visited += 1
        try:
            kind = item.element_info.control_type
            if kind == "Document" and tuple(item.element_info.runtime_id or ()) != active:
                continue  # Prune entire inactive tab before querying its controls.
            rect = item.rectangle()
            l,t,w,h = region
            if rect.right > rect.left and rect.bottom > rect.top and (
                    rect.right <= l or rect.left >= l+w or rect.bottom <= t or rect.top >= t+h):
                continue  # Do not traverse a sidebar/toolbar outside the crop.
            if kind == "Document":
                page = True
                try:
                    from era.uia_page import collect
                    cached = collect(item, desktop, region, deadline, terms=terms)
                except Exception:
                    cached = []
                if cached:
                    pages.extend(cached)
                    continue
            yield item, "страница" if page else "окно"
            if depth < 32 and kind not in {"Button","Edit","Hyperlink","MenuItem","CheckBox","RadioButton"}:
                queue.extend((child, depth + 1, page) for child in item.children())
        except Exception:
            continue


def _hit_element(desktop, x, y, passive=False):
    """Nearest interactive control actually under the point, not a hidden tab."""
    for attempt in range(3):
        item = desktop.from_point(x, y)
        for _ in range(12):
            if item is None:
                break
            if item.element_info.control_type in _INTERACTIVE or (passive and item.element_info.control_type in {"Text","ProgressBar"}):
                return item
            if item.element_info.control_type in {"Window", "Document"}:
                break
            item = item.parent()
        # Chromium may return the document on its first lazy hit-test and
        # populate the actual child immediately afterwards. This is a read retry.
        if attempt < 2:
            time.sleep(0.005)
    return None


def _hit_runtime(desktop, x, y, passive=False):
    item = _hit_element(desktop, x, y, passive)
    return tuple(item.element_info.runtime_id or ()) if item is not None else ()


def _menu_target(desktop, hwnd, x, y, combo):
    """Revalidate a native select through its parent, never the covered page."""
    from era.uia_page import popup_at
    popup = popup_at(hwnd, x, y)
    identity, left, top = combo
    if not popup:
        return []
    field = _hit_element(desktop, left, top)
    if (not field or field.element_info.control_type != "ComboBox" or
            list(field.element_info.runtime_id or ()) != identity or
            field.element_info.element.CurrentIsPassword or not field.is_enabled()):
        return []
    handle, (a, b, c, d) = popup
    for child in field.children(control_type="ListItem"):
        rect = child.rectangle()
        if rect.left <= x < rect.right and rect.top <= y < rect.bottom:
            if (not child.is_visible() or not child.is_enabled() or child.element_info.element.CurrentIsPassword
                    or popup_at(hwnd, x, y) != popup):
                return []
            return [dict(тип="MenuItem", text=(child.element_info.name or "").strip()[:160],
                         runtime_id=list(child.element_info.runtime_id or ()), popup=[handle, a, b, c, d],
                         x0=max(a, rect.left), y0=max(b, rect.top),
                         x1=min(c, rect.right), y1=min(d, rect.bottom))]
    return []


def _target(hwnd, x, y, passive, combo=None):
    """Small last-moment check. No text value or password is returned."""
    import win32gui
    from era import window_controls

    if win32gui.GetForegroundWindow() != hwnd:
        return []
    native = window_controls.read(hwnd, (x, y, passive), point=True)
    if native is not None:
        return native
    from pywinauto import Desktop
    if combo:
        return _menu_target(Desktop(backend="uia"), hwnd, x, y, combo)
    item = _hit_element(Desktop(backend="uia"), x, y, passive)
    if item is None or not item.is_visible() or not item.is_enabled():
        return []
    rect = item.rectangle()
    kind = item.element_info.control_type
    row = dict(тип=kind, runtime_id=list(item.element_info.runtime_id or ()),
               x0=rect.left, y0=rect.top, x1=rect.right, y1=rect.bottom)
    if kind in ("Edit", "ComboBox"):
        row["фокус"] = bool(item.has_keyboard_focus())
        row["защищено"] = bool(item.element_info.element.CurrentIsPassword)
        try:
            row["только_чтение"] = bool(item.iface_value.CurrentIsReadOnly)
        except Exception:
            pass  # Some writable text areas only expose TextPattern.
    if not row.get("защищено"):
        name = item.element_info.name if kind in ("Edit", "ComboBox") else item.window_text()
        row["text"] = (name or "").strip()[:160]
    return [row] if win32gui.GetForegroundWindow()==hwnd else []


def _collect(hwnd, region, terms=()):
    import win32gui
    from era import window_controls

    if win32gui.GetForegroundWindow() != hwnd:
        return []
    native = window_controls.read(hwnd, region)
    if native is not None:
        return native
    from pywinauto import Desktop
    desktop = Desktop(backend="uia")
    root = desktop.window(handle=hwnd)
    out, seen = [], set()
    pages = []
    deadline = time.monotonic() + 3.15
    for item, scope in _candidates(root, desktop, region, deadline, pages, terms):
        if time.monotonic() >= deadline:
            break
        try:
            kind = item.element_info.control_type
            if kind not in _INTERACTIVE and kind not in {"Text","ProgressBar"}:
                continue
            if not item.is_visible() or not item.is_enabled():
                continue
            # Edit.window_text() can be the current value instead of its label.
            name = (item.element_info.name if kind in ("Edit", "ComboBox") else item.window_text()) or ""
            name = name.strip()
            # An unnamed editable control is still useful, especially in web apps.
            if not name and kind not in {"Edit","ComboBox","Image"}:
                continue
            if not name and kind == "Image":
                name = "[Изображение]"
            rect = item.rectangle()
            from era.desktop import control_point
            cx, cy = control_point(dict(тип=kind, text=name, x0=rect.left, y0=rect.top,
                                        x1=rect.right, y1=rect.bottom))
            l, t, w, h = region
            key = (name, cx, cy)
            if (rect.right <= rect.left or rect.bottom <= rect.top
                    or not (l <= cx < l + w and t <= cy < t + h) or key in seen):
                continue
            runtime = tuple(item.element_info.runtime_id or ())
            hit = (_hit_runtime(desktop,cx,cy,passive=True) if kind in {"Text","ProgressBar"}
                   else _hit_runtime(desktop,cx,cy))
            if not runtime or hit != runtime:
                continue
            seen.add(key)
            line = {"text": name[:160], "тип": kind, "область": scope,
                    "x0": rect.left, "y0": rect.top, "x1": rect.right, "y1": rect.bottom,
                    "runtime_id": list(runtime)}
            try:
                line["handle"] = int(item.element_info.handle or 0)
            except Exception:
                pass
            try:
                line["фокус"] = bool(item.has_keyboard_focus())
            except Exception:
                pass
            if kind in ("Edit", "ComboBox"):
                try:
                    if item.element_info.element.CurrentIsPassword:
                        line["защищено"] = True
                    else:
                        value = str(item.iface_value.CurrentValue)
                        line["значение"] = value[:4096]
                        line["значение_обрезано"] = len(value) > 4096
                except Exception:
                    pass
            if kind in {"CheckBox", "RadioButton"}:
                try:
                    line["выбрано"] = bool(item.get_toggle_state() if kind == "CheckBox"
                                           else item.iface_selection_item.CurrentIsSelected)
                except Exception:
                    pass
            out.append(line)
            if len(out) >= 400:
                break
        except Exception:
            continue
    return (pages + out) if win32gui.GetForegroundWindow() == hwnd else []


def _worker():
    import pythoncom
    pythoncom.CoInitialize()
    try:
        for request in sys.stdin:
            try:
                hwnd, region = json.loads(request)
                if hwnd == "page_scroll":
                    from era.ui_seek import seek
                    try:
                        lines = seek(*region)
                    except ValueError as exc:
                        lines = [{"reason": str(exc)[:220]}]
                elif hwnd == "translation_offer":
                    from era.uia_page import translation_offer
                    lines = translation_offer(region)
                elif hwnd == "page_index":
                    lines = _collect(*region)
                elif hwnd=="point":
                    lines=_target(*region)
                else:
                    lines=_shell_windows() if hwnd=="shell" else _collect(hwnd, region)
                response={"lines":lines,"error":""}
            except Exception as exc:
                response = {"lines": [], "error": str(exc)[:180]}
            print(json.dumps(response, ensure_ascii=True), flush=True)
    finally:
        pythoncom.CoUninitialize()


def _shell_windows():
    from win32com.client import Dispatch
    out = []
    for window in Dispatch("Shell.Application").Windows():
        try:
            out.append({"hwnd": int(window.HWND), "path": str(window.Document.Folder.Self.Path)})
        except Exception:
            continue
    return out


class Reader:
    def __init__(self, command=None):
        self.lock = threading.Lock()
        self.process = self.responses = self.receiver = None
        self.error = ""
        self.command = command or [sys.executable, "-u", "-m", "era.accessibility", "--worker"]

    def close(self):
        process, receiver = self.process, self.receiver
        self.process = self.responses = self.receiver = None
        if process is not None:
            if process.poll() is None:
                process.terminate()
            try:
                process.wait(timeout=0.5)
            except subprocess.TimeoutExpired:
                process.kill()
                process.wait(timeout=1)
            if receiver is not None:
                receiver.join(timeout=0.5)
            process.stdin.close()
            process.stdout.close()

    @staticmethod
    def _receive(process, responses):
        try:
            for line in process.stdout:
                responses.put(json.loads(line))
        except (OSError, ValueError):
            pass
        finally:
            responses.put(None)

    def read(self, hwnd, region, timeout=None):
        while not self.lock.acquire(timeout=0.05):
            checkpoint()
        try:
            checkpoint()
            if self.process is None or self.process.poll() is not None:
                self.close()
                self.process = subprocess.Popen(
                    self.command,
                    stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                    text=True, encoding="utf-8",
                    creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
                self.responses = queue.Queue()
                self.receiver = threading.Thread(target=self._receive,
                    args=(self.process, self.responses), daemon=True, name="era-uia-reader")
                self.receiver.start()
            self.process.stdin.write(json.dumps([hwnd, region]) + "\n")
            self.process.stdin.flush()
            deadline = None if timeout is None else time.monotonic() + timeout
            while True:
                checkpoint()
                try:
                    response = self.responses.get(timeout=0.03)
                    break
                except queue.Empty:
                    if deadline is not None and time.monotonic() >= deadline:
                        raise TimeoutError("Accessibility не ответила вовремя; доступен OCR")
            if response is None:
                raise EOFError("Accessibility worker завершился")
            self.error = response["error"]
            return response["lines"]
        except Cancelled:
            self.close()
            raise
        except (OSError, EOFError, TimeoutError) as exc:
            self.error = str(exc)
            self.close()
            return []
        finally:
            self.lock.release()


reader = Reader()
atexit.register(reader.close)

if __name__ == "__main__":
    _worker()
