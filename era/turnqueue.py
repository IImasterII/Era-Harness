"""Последовательная обработка принятых сообщений и вложений без потерь."""
from __future__ import annotations

import threading
import uuid
from collections import deque


class TurnQueue:
    def __init__(self) -> None:
        self._lock = threading.RLock()
        self._cond = threading.Condition(self._lock)
        self._busy = False
        self._pending: deque = deque()
        self._closed = False
        self._active_id = ""
        self._after_id = ""
        self._interrupted = threading.Event()

    def submit(self, text, *, request_id=None) -> bool:
        """Поставить фразу. True — она встала в очередь (занято/уже ждали),
        False — очередь свободна и её возьмут немедленно."""
        with self._cond:
            if self._closed:
                return False
            had_pending = bool(self._pending)
            self._pending.append((request_id or uuid.uuid4().hex, text))
            busy = self._busy
            self._cond.notify_all()
        return busy or had_pending

    def submit_if_idle(self, item) -> bool:
        """A live phone utterance must never wait behind an unrelated turn."""
        with self._cond:
            if self._closed or self._busy or self._pending:
                return False
            self._pending.append((uuid.uuid4().hex, item))
            self._cond.notify_all()
            return True

    def follow_slot(self):
        """Read both IDs under the same lock. Only an active turn can have a follower."""
        with self._lock:
            if self._closed or not self._busy or self._interrupted.is_set():
                return "", ""
            if self._pending and not self._after_id:
                return "", ""
            return self._active_id, self._after_id

    def submit_after(self, active, request_id, item) -> bool:
        with self._lock:
            if not active or not request_id or active == request_id or self.follow_slot() != (active, ""):
                return False
            self._pending.append((request_id, item))
            self._after_id = request_id
            return True

    def cancel_after(self, request_id) -> bool:
        """An expired 'remove from queue' tap must never interrupt a running task."""
        with self._lock:
            if not request_id or self._after_id != request_id:
                return False
            self._pending.popleft()
            self._after_id = ""
            return True

    def take(self):
        """Забрать следующую фразу (блокирует, пока очередь пуста)."""
        with self._cond:
            while not self._pending and not self._closed:
                self._cond.wait()
            if self._closed:
                return None
            self._active_id, text = self._pending.popleft()
            self._interrupted.clear()
            self._busy = True
        return text

    def close(self) -> None:
        self.drain(close=True)

    def done(self, *, answered=False):
        with self._cond:
            dropped = ""
            if self._after_id and (not answered or self._interrupted.is_set()):
                dropped = self._after_id
                self._pending.popleft()
            self._after_id = ""
            self._busy = False
            self._active_id = ""
            self._interrupted.clear()
            self._cond.notify_all()
            return dropped

    def closed(self) -> bool:
        with self._lock:
            return self._closed

    def pending(self):
        with self._lock:
            return self._pending[0][1] if self._pending else None

    def target(self):
        with self._lock:
            return self._active_id or (self._pending[0][0] if self._pending else "")

    def interrupted(self):
        return self._interrupted.is_set()

    def stop_selected(self, ident, interrupt):
        """Keep take/done from switching requests during the short interrupt signal."""
        with self._lock:
            if not ident or self._closed:
                return False
            if ident == self._active_id:
                self._interrupted.set()
                interrupt()
                return True
            for index, (key, _) in enumerate(self._pending):
                if key == ident:
                    del self._pending[index]
                    if self._after_id == ident:
                        self._after_id = ""
                    return True
            return False

    def busy(self) -> bool:
        with self._lock:
            return self._busy

    def cancel_pending(self) -> bool:
        """Снять все ожидающие запросы, не прерывая текущий."""
        return bool(self.drain())

    def drain(self, *, close=False):
        """Return discarded turns so their senders can be notified outside the lock."""
        with self._cond:
            items = tuple(self._pending)
            self._pending.clear()
            self._after_id = ""
            if close:
                self._closed = True
                self._cond.notify_all()
            return items
