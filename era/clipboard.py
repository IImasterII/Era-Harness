"""Clipboard transaction preserving text, images, file lists and custom byte formats."""
from contextlib import contextmanager
import struct
import time
import uuid
import threading

from era.runtime import checkpoint, sleep


_OWNER_FORMAT = "Era Clipboard Transaction"
_owners = {}
_owners_lock = threading.Lock()


def _mark(cb):
    marker = uuid.uuid4().bytes
    cb.SetClipboardData(cb.RegisterClipboardFormat(_OWNER_FORMAT), marker)
    seq = cb.GetClipboardSequenceNumber()
    with _owners_lock:
        _owners[seq] = marker
        if len(_owners) > 128:
            del _owners[next(iter(_owners))]
    return seq


@contextmanager
def opened(*, cancellable=True):
    import win32clipboard as cb
    import pywintypes
    deadline = time.monotonic() + 0.6
    while True:
        if cancellable:
            checkpoint()
        try:
            cb.OpenClipboard()
            break
        except (OSError, pywintypes.error):
            if time.monotonic() >= deadline:
                raise TimeoutError("буфер обмена занят, попробуй ещё раз") from None
            (sleep if cancellable else time.sleep)(0.02)
    try:
        yield cb
    finally:
        cb.CloseClipboard()


def _snapshot_content(cb):
    data = []
    size = 0
    fmt = 0
    formats = []
    while True:
        fmt = cb.EnumClipboardFormats(fmt)
        if not fmt:
            break
        formats.append(fmt)
        if len(formats) > 128:
            raise RuntimeError("слишком много форматов буфера обмена")
    for fmt in formats:
        # Windows synthesizes bitmap/palette from DIB; never reuse GDI handles.
        if fmt in (2, 9) and any(f in formats for f in (8, 17)):
            continue
        value = cb.GetClipboardData(fmt)
        if fmt == 15 and isinstance(value, tuple):  # CF_HDROP
            value = struct.pack("<IiiII", 20, 0, 0, 0, 1) + ("\0".join(value) + "\0\0").encode("utf-16-le")
        if not isinstance(value, (bytes, str)):
            raise RuntimeError("не удалось сохранить формат буфера; вставка отменена")
        size += len(value) * (2 if isinstance(value, str) else 1)
        if size > 32 * 1024 * 1024:
            raise RuntimeError("буфер слишком велик для безопасной временной замены")
        data.append((fmt, value))
    return data


def snapshot():
    """Materialize formats before replacing the clipboard; refuse unknown handles."""
    with opened() as cb:
        return _snapshot_content(cb)


def prepare_text(text):
    """Read and replace under the same clipboard lock, with rollback on failure."""
    with opened() as cb:
        saved = _snapshot_content(cb)
        checkpoint()
        try:
            cb.EmptyClipboard()
            cb.SetClipboardData(13, text)  # CF_UNICODETEXT
            seq = _mark(cb)
        except BaseException:
            cb.EmptyClipboard()
            for fmt, value in saved:
                cb.SetClipboardData(fmt, value)
            raise
        return saved, seq


def encode_files(paths):
    return struct.pack("<IiiII", 20, 0, 0, 0, 1) + ("\0".join(map(str, paths)) + "\0\0").encode("utf-16-le")


def prepare_files(paths, *, preserve=True):
    with opened() as cb:
        saved = _snapshot_content(cb) if preserve else []
        effect = cb.RegisterClipboardFormat("Preferred DropEffect")
        try:
            cb.EmptyClipboard()
            cb.SetClipboardData(15, encode_files(paths))
            cb.SetClipboardData(effect, struct.pack("<I", 1))  # COPY, never CUT
            seq = _mark(cb) if preserve else cb.GetClipboardSequenceNumber()
        except BaseException:
            if preserve:
                cb.EmptyClipboard()
                for fmt, value in saved:
                    cb.SetClipboardData(fmt, value)
            raise
        return saved, seq


def files():
    with opened() as cb:
        if not cb.IsClipboardFormatAvailable(15):
            raise ValueError("в буфере нет файлов CF_HDROP; строка пути не является скопированным файлом")
        return list(cb.GetClipboardData(15))


def sequence():
    import win32clipboard
    return win32clipboard.GetClipboardSequenceNumber()


def restore(data, expected_sequence):
    # Do not overwrite something the user copied while the paste was in progress.
    with opened(cancellable=False) as cb:
        with _owners_lock:
            marker = _owners.pop(expected_sequence, None)
        if cb.GetClipboardSequenceNumber() != expected_sequence:
            # Explorer/OLE may synthesize formats or record a performed drop
            # without replacing our data. A new user copy discards this marker.
            if marker is None:
                return False
            fmt = cb.RegisterClipboardFormat(_OWNER_FORMAT)
            if not cb.IsClipboardFormatAvailable(fmt) or cb.GetClipboardData(fmt) != marker:
                return False
        cb.EmptyClipboard()
        for fmt, value in data:
            cb.SetClipboardData(fmt, value)
    return True
