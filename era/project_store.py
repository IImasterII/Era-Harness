"""Atomic changes to local project metadata shared by UI, model and MCP processes."""
from __future__ import annotations

import hashlib
import json
import os
import tempfile
import threading
from contextlib import contextmanager
from pathlib import Path

from . import config, runtime

_local = threading.local()


@contextmanager
def transaction(path):
    """One project at a time per file, reentrant for nested register/save calls."""
    key = hashlib.sha256(os.path.normcase(str(Path(path).resolve())).encode()).hexdigest()[:24]
    held = getattr(_local, "held", ())
    if key in held:
        yield
        return
    lock = config.path_in_data("state", "projects", key + ".lock")
    with runtime.model_slot(lock, 20, runtime.checkpoint, "запись проекта"):
        _local.held = (*held, key)
        try:
            yield
        finally:
            _local.held = held


def write(path: Path, data: dict):
    """The previous revision survives failed writes and out-of-space errors."""
    if path.is_symlink():
        raise ValueError("Нельзя заменить ссылку в папке проекта")
    tmp = None
    try:
        with tempfile.NamedTemporaryFile("w", dir=path.parent, encoding="utf-8",
                                         suffix=".tmp", delete=False) as stream:
            tmp = Path(stream.name)
            json.dump(data, stream, ensure_ascii=False, indent=1, allow_nan=False)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(tmp, path)
    finally:
        if tmp:
            tmp.unlink(missing_ok=True)


def read(folder) -> dict:
    path = Path(folder) / "project.json"
    if path.is_symlink():
        raise ValueError("Вместо описания проекта найдена ссылка")
    data = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(data, dict):
        raise ValueError("Повреждено описание проекта")
    return data


def save(folder, data: dict, stamp: str) -> None:
    path = Path(folder) / "project.json"
    with transaction(folder):
        current = read(folder) if path.exists() else {}
        previous = current.get("revision", 0)
        if data.get("revision", 0) != previous:
            raise ValueError("Проект изменился. Открой свежую версию перед правкой.")
        new = dict(data, revision=previous + 1, updated=stamp)
        runtime.checkpoint()
        write(path, new)
        data.update(revision=new["revision"], updated=stamp)
