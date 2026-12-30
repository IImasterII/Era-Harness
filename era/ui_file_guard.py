"""Policy at the Windows input boundary. File ownership cannot be inferred from pixels."""
from __future__ import annotations

import re
from contextlib import contextmanager
from contextvars import ContextVar
from pathlib import Path


_DENIED = ("Действие с файлами через оболочку Windows запрещено. "
           "Для просмотра рабочего стола и правки своих файлов используй desktop_files.")
_SHELL_CLASSES = {"progman", "workerw", "cabinetwclass", "explorewclass",
                  "shelldll_defview", "consolewindowclass", "cascadia_hosting_window_class"}
_SHELL_PROCESSES = {"explorer.exe", "shellexperiencehost.exe", "searchhost.exe",
                    "startmenuexperiencehost.exe", "windowsterminal.exe",
                    "cmd.exe", "powershell.exe", "powershell_ise.exe", "pwsh.exe",
                    "totalcmd.exe", "totalcmd64.exe", "doublecmd.exe", "7zfm.exe"}
_FILE_DIALOG = re.compile(
    r"удал|замен|перезапис|перемещ|корзин|сохран|открыт|выбор файл|выберите файл|"
    r"\b(delete|replace|overwrite|move|recycle bin|save|open|choose files?|select files?)\b", re.I)
_PICKER = re.compile(r"^(?:открыть|открытие|выбрать|выберите|загрузка файла|"
                     r"open|select|choose|file upload|upload|attach)\b", re.I)
_NAVIGATION = {"up", "down", "left", "right", "home", "end", "pageup", "pagedown"}
_MODIFIERS = {base + side: base for base in ("ctrl", "win", "shift")
              for side in ("left", "right")}
_picker_hwnd = ContextVar("era_attachment_picker", default=None)


def checked_source(value, *, preview=False) -> Path:
    """Viewing an ordinary file locally does not authorize copying or uploading it."""
    from era import desktop_files

    path = desktop_files.expand_path(value, Path.cwd())
    if desktop_files.is_desktop(path):
        return desktop_files.check_read(path) if preview else desktop_files.check_owned(path)
    if path.is_file() and path.stat().st_nlink != 1:
        raise ValueError(_DENIED)
    return path.resolve()


def checked_destination(value) -> Path:
    from era import desktop_files

    path = desktop_files.expand_path(value, Path.cwd())
    if desktop_files.is_desktop(path):
        raise ValueError(_DENIED)
    return path.resolve()


@contextmanager
def attachment_picker(hwnd):
    """Only ui_files.attach can enter a validated filename into this exact picker."""
    import win32gui

    title = win32gui.GetWindowText(hwnd).strip()
    if (not hwnd or win32gui.GetClassName(hwnd) != "#32770"
            or not _PICKER.match(title)
            or re.search(r"сохран|удал|замен|save|delete|replace|overwrite", title, re.I)):
        raise ValueError("Не удалось подтвердить диалог открытия файла. Ввод отменён.")
    token = _picker_hwnd.set(hwnd)
    try:
        yield
    finally:
        _picker_hwnd.reset(token)


def _restricted(hwnd):
    import psutil
    import win32gui
    import win32process

    if not hwnd:
        raise ValueError("Не удалось проверить окно перед вводом.")
    root = win32gui.GetAncestor(hwnd, 2)  # GA_ROOT
    if not root:
        raise ValueError("Не удалось проверить окно перед вводом.")
    cls = win32gui.GetClassName(root).casefold()
    if cls in _SHELL_CLASSES or win32gui.GetClassName(hwnd).casefold() in _SHELL_CLASSES:
        return True
    if cls == "#32768":  # Native context menu may sit in a separate popup window.
        foreground = win32gui.GetForegroundWindow()
        if (foreground and win32gui.GetAncestor(foreground, 2) != root
                and win32gui.GetClassName(foreground) != "#32768" and _restricted(foreground)):
            return True
    if cls == "#32770":
        if root == _picker_hwnd.get():
            return False
        if _FILE_DIALOG.search(win32gui.GetWindowText(root)):
            return True
        # The native common file dialog also accepts a custom application title.
        try:
            if win32gui.GetDlgItem(root, 1148):  # cmb13 (filename)
                return True
        except win32gui.error:
            pass  # No such control in an ordinary application dialog.
    _, pid = win32process.GetWindowThreadProcessId(root)
    try:
        process = psutil.Process(pid).name().casefold()
    except psutil.Error as exc:
        raise ValueError("Не удалось проверить приложение перед вводом.") from exc
    if process == "explorer.exe" and cls in {"shell_traywnd", "shell_secondarytraywnd"}:
        return False
    return process in _SHELL_PROCESSES


def check_point(x, y):
    """The window under the pointer can differ from the foreground application."""
    import win32gui

    if _restricted(win32gui.WindowFromPoint((x, y))):
        raise ValueError(_DENIED)


def _check_clipboard_files():
    from era import clipboard

    with clipboard.opened() as cb:
        if not cb.IsClipboardFormatAvailable(15):  # CF_HDROP
            return
        files = cb.GetClipboardData(15)
        effect = cb.RegisterClipboardFormat("Preferred DropEffect")
        if cb.IsClipboardFormatAvailable(effect) and int.from_bytes(
                cb.GetClipboardData(effect), "little") != 1:
            raise ValueError("В буфере нет подтверждённой операции копирования файлов.")
        sequence = cb.GetClipboardSequenceNumber()
    # Do not tie up the user's clipboard while verifying file contents.
    for path in files:
        if not checked_source(path).is_file():
            raise ValueError("Из буфера обмена доступны только отдельные проверенные файлы.")
    if clipboard.sequence() != sequence:
        raise ValueError("Буфер обмена изменился перед вставкой файлов.")


def check_input(hwnd, keys=()):
    """An empty key list denotes typing text. Navigation and Escape are harmless."""
    if tuple(keys) == ("esc",):
        return
    parts = {_MODIFIERS.get(key, key) for key in keys}
    if {"win", "r"} <= parts:
        raise ValueError("Системное окно запуска недоступно. Для отчёта в рабочей папке используй "
                         "fs_write и fs_read. Для рабочего стола используй desktop_files.")
    if _restricted(hwnd) and not (len(keys) == 1 and keys[0] in _NAVIGATION):
        raise ValueError(_DENIED)
    if {"ctrl", "v"} <= parts or {"shift", "insert"} <= parts:
        _check_clipboard_files()
