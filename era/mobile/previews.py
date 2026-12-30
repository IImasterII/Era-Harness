"""Temporary low-bandwidth copies for a single running phone server."""
from __future__ import annotations

import os
from pathlib import Path
import secrets
import tempfile
import threading
import time

from era import runtime
from . import core, deliveries


class Previews:
    """One CPU encode at a time. No user-visible cache, no scanning old folders."""

    def __init__(self):
        self._lock = threading.Lock()
        self._closing = threading.Event()
        self._folder = None
        self._items = {}

    def close(self):
        self._closing.set()
        with self._lock:
            self._items.clear()
            if self._folder:
                self._folder.cleanup()
                self._folder = None

    def _prune(self):
        now = time.monotonic()
        retained = 0
        for index, (token, (at, path, _, size)) in enumerate(
                sorted(self._items.items(), key=lambda item: -item[1][0])):
            retained += size
            if index < 4 and retained <= 512 * 2**20 and now - at < 1800:
                continue
            try:
                path.unlink(missing_ok=True)
            except OSError:
                continue  # The browser still has a stream on Windows.
            self._items.pop(token, None)

    def expire(self):
        if self._lock.acquire(blocking=False):
            try:
                self._prune()
            finally:
                self._lock.release()

    def open(self, token, path, master, allowed):
        """The caller has already validated owner, version, digest and opened the master."""
        from era import video_proxy, videomake as vm

        with self._lock:
            if self._closing.is_set() or not allowed():
                raise core.Problem("Телефон больше не подключён.")
            self._prune()
            hit = self._items.get(token)
            if hit:
                _, copy, digest, size = hit
                try:
                    fp, _ = deliveries._checked(copy, deliveries._ordinary(copy), None, digest)
                except (OSError, ValueError):
                    self._items.pop(token, None)
                else:
                    self._items[token] = (time.monotonic(), copy, digest, size)
                    return copy, fp
            if self._folder is None:
                self._folder = tempfile.TemporaryDirectory(prefix="era-phone-", ignore_cleanup_errors=True)
            folder = Path(self._folder.name)
            deliveries._ordinary(folder, directory=True)
            copy = folder / (secrets.token_hex(16) + ".mp4")
            try:
                before = deliveries._stamp(os.fstat(master.fileno()))
                if deliveries._stamp(deliveries._ordinary(path)) != before:
                    raise core.Problem("Версия изменилась.")
                with runtime.executing(runtime.Execution(self._closing)):
                    video_proxy.make(path, copy)
                if not allowed() or deliveries._stamp(deliveries._ordinary(path)) != before:
                    raise core.Problem("Доступ к ролику изменился.")
                info = deliveries._ordinary(copy)
                fp, digest = deliveries._checked(copy, info, None)
                self._items[token] = (time.monotonic(), copy, digest, info.st_size)
                return copy, fp
            except (vm.VideoError, OSError, runtime.Cancelled):
                raise core.Problem("Не удалось подготовить копию. Открой оригинал.") from None
            finally:
                if token not in self._items:
                    copy.unlink(missing_ok=True)
