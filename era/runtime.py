"""Cancellation shared with tools and a cross-process model request budget."""
from __future__ import annotations

from contextlib import contextmanager
from contextvars import ContextVar
import os
import subprocess
import threading
import time


class Cancelled(RuntimeError):
    pass


class TurnJobs:
    """Root jobs actually submitted by this local turn. Never infer ownership from time."""
    def __init__(self, *, mobile=False):
        self._lock = threading.Lock()
        self._closed = False
        self._roots = []
        self._references = {}
        self.mobile = mobile
        self.delivery = None
        self.inputs = None

    def ids(self, *, include_references=False):
        """Only ids observed by the host, never guesses from the model's reply."""
        with self._lock:
            ids = [jid for _, jid in self._roots]
            if include_references:
                ids.extend(jid for jid in self._references if jid not in ids)
            return ids

    def reference(self, job):
        """A status link does not grant cancellation rights to the current turn."""
        if self.mobile and not job.get("parent_id") and not job["meta"].get("project_run"):
            with self._lock:
                if not self._closed:
                    self._references[job["id"]] = None

    def created(self, store, jid):
        # Called inside the insert transaction. A simultaneous stop either sees
        # the submitted ID or aborts the insert before a dispatcher can claim it.
        with self._lock:
            if self._closed:
                raise Cancelled("Поручение уже остановлено")
            self._roots.append((store, jid))

    def stop(self):
        with self._lock:
            if self._closed:
                return []
            self._closed = True
            return list(self._roots)


turn_jobs: ContextVar[TurnJobs | None] = ContextVar("era_turn_jobs", default=None)


class Execution:
    def __init__(self, *signals: threading.Event, turn_id: str = "") -> None:
        self.turn_id = turn_id
        self.turn_jobs = turn_jobs.get()
        self.signals = signals
        self.cancelled = threading.Event()
        self.done = threading.Event()
        self._lock = threading.Lock()
        self._processes: set = set()

    def stopping(self) -> bool:
        return self.cancelled.is_set() or any(s.is_set() for s in self.signals)

    def check(self) -> None:
        if self.stopping():
            raise Cancelled("действие отменено")

    def cancel(self) -> None:
        self.cancelled.set()
        with self._lock:
            processes = list(self._processes)
        for proc in processes:
            if proc.poll() is None:
                from era.jobs import _terminate_tree

                _terminate_tree(proc.pid)

    @contextmanager
    def process(self, proc):
        with self._lock:
            self._processes.add(proc)
        try:
            if self.stopping():
                self.cancel()
            self.check()
            yield
        finally:
            with self._lock:
                self._processes.discard(proc)


_execution: ContextVar[Execution | None] = ContextVar("era_execution", default=None)
_deadline: ContextVar[float | None] = ContextVar("era_deadline", default=None)


@contextmanager
def time_budget(seconds=None):
    # Legacy arguments are accepted; only explicit cancellation stops work.
    yield


def remaining(default):
    return default


@contextmanager
def executing(execution: Execution):
    token = _execution.set(execution)
    jobs_token = turn_jobs.set(execution.turn_jobs)
    try:
        execution.check()
        yield
    finally:
        turn_jobs.reset(jobs_token)
        _execution.reset(token)
        execution.done.set()


def checkpoint() -> None:
    execution = _execution.get()
    if execution is not None:
        execution.check()


def current_turn() -> str:
    execution = _execution.get()
    return execution.turn_id if execution else ""


def sleep(seconds: float) -> None:
    until = time.monotonic() + seconds
    while True:
        checkpoint()
        left = until - time.monotonic()
        if left <= 0:
            return
        time.sleep(min(left, 0.05))


@contextmanager
def managed_process(proc):
    execution = _execution.get()
    if execution is None:
        yield
    else:
        with execution.process(proc):
            yield


def communicate(proc, timeout, *, terminate=None):
    """Drain pipes and notice both cancel() and external stop events while waiting."""
    until = time.monotonic() + timeout
    try:
        with managed_process(proc):
            while True:
                checkpoint()
                left = until - time.monotonic()
                if left <= 0:
                    raise subprocess.TimeoutExpired(proc.args, timeout)
                try:
                    wait = min(left, .25) if _execution.get() is not None else left
                    result = proc.communicate(timeout=wait)
                    checkpoint()
                    return result
                except subprocess.TimeoutExpired:
                    if time.monotonic() >= until:
                        raise subprocess.TimeoutExpired(proc.args, timeout) from None
    except BaseException:
        if proc.poll() is None:
            if terminate is None:
                proc.kill()
            else:
                terminate(proc)
        proc.communicate()
        raise


def model_request_slot(cancelled=lambda: False):
    """Общий бюджет: один тяжёлый запрос к модели на все процессы Эры.

    Мозг, зрение и сжатие страниц стартуют из разных потоков и процессов —
    все идут через один байтовый замок, чтобы очередь к серверу не душила
    основной ход (config: brain.request_timeout_s)."""
    from era import config

    brain = config.load().get("brain") or {}
    wait = brain.get("request_timeout_s")
    # без потолка (null/0): очередь к занятой модели ждёт, пока не освободится
    # или пока ход не перебьют — отмена проверяется на каждом обороте
    wait = None if wait in (None, 0, "", False) else float(wait)
    def stopped():
        checkpoint()
        return cancelled()
    return model_slot(config.path_in_data("state", "model-request.lock"),
                      wait, stopped)


@contextmanager
def model_slot(path: str, timeout: float, cancelled=lambda: False, resource="модель"):
    """OS releases this byte lock even when a worker crashes."""
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "a+b") as lock:
        lock.seek(0, os.SEEK_END)
        if lock.tell() == 0:
            lock.write(b"0")
            lock.flush()
        deadline = None if timeout is None else time.monotonic() + timeout
        acquired = False
        try:
            while not acquired:
                if cancelled():
                    raise Cancelled(f"ожидание ресурса «{resource}» отменено")
                try:
                    lock.seek(0)
                    if os.name == "nt":
                        import msvcrt

                        msvcrt.locking(lock.fileno(), msvcrt.LK_NBLCK, 1)
                    else:
                        import fcntl

                        fcntl.flock(lock.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
                    acquired = True
                except (OSError, BlockingIOError):
                    if deadline is not None and time.monotonic() >= deadline:
                        raise TimeoutError(f"ресурс «{resource}» занят: истёк срок ожидания")
                    time.sleep(0.05)
            yield
        finally:
            if acquired:
                lock.seek(0)
                if os.name == "nt":
                    import msvcrt

                    msvcrt.locking(lock.fileno(), msvcrt.LK_UNLCK, 1)
                else:
                    import fcntl

                    fcntl.flock(lock.fileno(), fcntl.LOCK_UN)
