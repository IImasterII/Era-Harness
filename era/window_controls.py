"""Read classic Win32 forms from the UIA helper, without a COM call per property.

Only stock, direct child controls with a real HWND qualify. A mixed/custom tree
is left to UI Automation as a whole. No input, focus changes or cross-process
memory access here. All messages are bounded and use system-marshalled data.
"""
from __future__ import annotations

import ctypes as ct
from ctypes import wintypes as wt

import win32con as C
import win32gui as gui


class _ThreadInfo(ct.Structure):
    _fields_ = [("size", wt.DWORD), ("flags", wt.DWORD),
                *((n, wt.HWND) for n in ("active", "focus", "capture", "menu", "move", "caret")),
                ("rect", wt.RECT)]


def _focused(hwnd):
    info = _ThreadInfo()
    info.size = ct.sizeof(info)
    if not ct.windll.user32.GetGUIThreadInfo(0, ct.byref(info)) or info.active != hwnd:
        raise ValueError("Сменилось активное окно")
    return info.focus


def _message(hwnd, message, count=0, data=0):
    value = ct.c_size_t()
    if not ct.windll.user32.SendMessageTimeoutW(
            wt.HWND(hwnd), message, count, data, 0x22, 120, ct.byref(value)):
        raise TimeoutError
    return value.value


def _edit_value(handle):
    limit = 4096
    buf = ct.create_unicode_buffer(limit + 2)
    count = _message(handle, C.WM_GETTEXT, len(buf), buf)
    return {"значение": buf.value[:limit], "значение_обрезано": count > limit}


def _kind(handle):
    name = gui.GetClassName(handle).lower()
    style = gui.GetWindowLong(handle, C.GWL_STYLE)
    if name == "edit":
        return "Edit"
    if name == "static" and style & C.SS_TYPEMASK in {0, 1, 2, 12}:
        return "Text"
    if name == "button":
        return {0: "Button", 1: "Button", 2: "CheckBox", 3: "CheckBox", 4: "RadioButton",
                9: "RadioButton"}.get(style & 15)
    return None


def _read(root, handle, kind, focus, *, value):
    if gui.GetParent(handle) != root or not gui.IsWindowEnabled(handle) or not gui.IsWindowVisible(handle):
        return None
    left, top, right, bottom = gui.GetWindowRect(handle)
    if (left >= right or top >= bottom
            or gui.WindowFromPoint(((left + right)//2, (top + bottom)//2)) != handle):
        return None
    item = dict(тип=kind, x0=left, y0=top, x1=right, y1=bottom, фокус=handle == focus,
                runtime_id=["win32", handle, gui.GetDlgCtrlID(handle)], handle=handle)
    if kind == "Edit":
        style = gui.GetWindowLong(handle, C.GWL_STYLE)
        if style & C.ES_PASSWORD or _message(handle, C.EM_GETPASSWORDCHAR):
            item["защищено"] = True
        elif value:
            item.update(_edit_value(handle))
        if style & C.ES_READONLY:
            item["только_чтение"] = True
        prev = gui.GetWindow(handle, C.GW_HWNDPREV)
        name = (gui.GetWindowText(prev) if prev and gui.IsWindowVisible(prev)
                and _kind(prev) == "Text" else "")
    else:
        name = gui.GetWindowText(handle)
        if kind in {"CheckBox", "RadioButton"}:
            item["выбрано"] = _message(handle, C.BM_GETCHECK) == C.BST_CHECKED
    item["text"] = name.replace("&&", "\0").replace("&", "").replace("\0", "&").strip()[:160]
    return item


def _children(hwnd):
    children = []
    def visit(handle, _):
        if gui.IsWindowVisible(handle):
            children.append(handle)
        return len(children) <= 100
    gui.EnumChildWindows(hwnd, visit, None)
    if not children or len(children) > 100:
        return []
    form = [(handle, _kind(handle)) for handle in children]
    if not all(kind and gui.GetParent(handle) == hwnd for handle, kind in form):
        return []
    return form if any(kind == "Edit" for _, kind in form) else []


def read(hwnd, region, *, point=False):
    """None selects the standard UIA reader. [] is a checked miss."""
    try:
        form = _children(hwnd)
        if not form:
            return None
        focus = _focused(hwnd)
        if point:
            x, y, passive = region
            target = gui.WindowFromPoint((x, y))
        else:
            l, t, w, h = region
        out = []
        for handle, kind in form:
            if point:
                if handle != target or kind == "Text" and not passive:
                    continue
            else:
                x0, y0, x1, y1 = gui.GetWindowRect(handle)
                if not (l <= (x0+x1)//2 < l+w and t <= (y0+y1)//2 < t+h):
                    continue
            item = _read(hwnd, handle, kind, focus, value=not point)
            if item and (kind == "Edit" or item["text"]):
                out.append(item)
        return out if _focused(hwnd) == focus else []
    except (OSError, ValueError, gui.error):
        return None
