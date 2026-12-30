"""Project-local media. Only a matching receipt seals a completed take."""
from __future__ import annotations

import hashlib
import json
import os
import tempfile
from contextlib import contextmanager
from contextvars import ContextVar
from pathlib import Path

from era import runtime

_recipe = ContextVar("studio_asset_recipe", default=None)


@contextmanager
def recipe(key: str, inputs: dict):
    """Bind a take to exact parameters and source bytes, even across a process restart."""
    token = _recipe.set({"key": key, "inputs": inputs})
    try:
        yield
    finally:
        _recipe.reset(token)


def digest(path: Path) -> str:
    """Hash even large sources in full. Detect writes during the read."""
    runtime.checkpoint()
    h = hashlib.sha256()
    with path.open("rb") as stream:
        before = os.fstat(stream.fileno())
        for chunk in iter(lambda: stream.read(2 ** 20), b""):
            runtime.checkpoint()
            h.update(chunk)
    after = path.stat()
    if (before.st_dev, before.st_ino, before.st_mtime_ns, before.st_size) != (
            after.st_dev, after.st_ino, after.st_mtime_ns, after.st_size):
        raise OSError(f"Файл изменился при чтении. Повтори проверку {path.name}")
    return h.hexdigest()


def vacant(path: Path) -> bool:
    return not any(os.path.lexists(p) for p in (path, path.with_suffix(".gen.json")))


def take_path(base: Path, *, cache=False) -> Path:
    """A changed/legacy take stays where it was. Keep the extension for long names."""
    for version in range(1, 10001):
        path = base if version == 1 else base.with_name(f"{base.stem}-{version}{base.suffix}")
        if vacant(path) or (cache and verified(path)):
            return path
    raise ValueError("Слишком много вариантов под одним именем, выбери другое")


def publish(src: Path, dst: Path) -> None:
    """Same volume only. A late writer must never replace an existing file."""
    if src.is_symlink() or not src.is_file() or not src.stat().st_size:
        raise ValueError(f"Пустой или некорректный материал {src.name}")
    if os.name == "nt":
        src.rename(dst)  # MoveFile on Windows always fails if the destination exists.
    else:
        os.link(src, dst)
        src.unlink()


def receipt(path: Path, payload: dict) -> dict:
    """Commit the receipt last. A crash can leave unsealed media, never a cache hit."""
    size = path.stat().st_size
    if not size or path.is_symlink():
        raise ValueError(f"Файл не готов для регистрации {path.name}")
    data = dict(payload, bytes=size, filename=path.name)
    if _recipe.get() is not None:
        data["recipe"] = _recipe.get()
    if not data.get("sha256"):
        data["sha256"] = digest(path)
    sidecar = path.with_suffix(".gen.json")
    with tempfile.NamedTemporaryFile(dir=path.parent, delete=False, suffix=".tmp") as fp:
        tmp = Path(fp.name)
    try:
        tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2, allow_nan=False), "utf-8")
        publish(tmp, sidecar)
    finally:
        tmp.unlink(missing_ok=True)
    return data


def verified(path: Path) -> dict | None:
    """Never follow paths from receipts or trust size, timestamps or the cache key alone."""
    sidecar = path.with_suffix(".gen.json")
    try:
        if (not path.is_file() or path.is_symlink() or not sidecar.is_file() or sidecar.is_symlink()
                or sidecar.stat().st_size > 2 ** 20):
            return None
        meta = json.loads(sidecar.read_text("utf-8"))
        if (isinstance(meta, dict) and meta.get("filename") == path.name
                and meta.get("bytes") and path.stat().st_size == meta["bytes"]
                and meta.get("sha256") == digest(path)):
            return meta
    except (OSError, ValueError, RecursionError):
        return None
    return None
