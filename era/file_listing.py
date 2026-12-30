"""Bounded name searches. No indexing, reading file bodies or following links."""
from __future__ import annotations

import fnmatch
import os
import stat
import time
from collections import deque
from pathlib import Path

from era import config, desktop_files
from era.runtime import checkpoint


OPTIONS = {
    "pattern": {"type": "string", "description": "Часть имени или маска имени. Регистр не важен."},
    "recursive": {"type": "boolean", "description": "Искать также во вложенных папках."},
    "kind": {"type": "string", "enum": ["all", "files", "folders"]},
    "order": {"type": "string", "enum": ["newest", "name"]},
    "offset": {"type": "integer", "minimum": 0, "description": "Пропустить столько совпадений."},
}
_SKIP = frozenset((".git", ".hg", ".svn", "__pycache__", ".venv", "node_modules",
                   ".pytest_cache", ".mypy_cache", "$recycle.bin", "system volume information"))
_MAX_DIRS = 3000
_MAX_ENTRIES = 80000
_MAX_DEPTH = 16


def known_folder(place: str) -> Path:
    if place == "desktop":
        return desktop_files.desktop_root()
    if place not in ("documents", "downloads"):
        raise ValueError("Выбери рабочую папку, рабочий стол, документы или загрузки.")
    if os.name == "nt":
        import pywintypes
        from win32com.shell import shell, shellcon

        key = shell.FOLDERID_Documents if place == "documents" else shell.FOLDERID_Downloads
        try:
            return Path(shell.SHGetKnownFolderPath(key, shellcon.KF_FLAG_DONT_VERIFY, None))
        except pywintypes.com_error:
            raise ValueError("Windows не сообщила путь к папке.") from None
    return Path.home() / place.capitalize()


def _fold(text):
    return text.casefold().replace("ё", "е")


def _match(pattern):
    if not isinstance(pattern, str) or len(pattern) > 300:
        raise ValueError("Нужна короткая строка для поиска по имени.")
    mask = _fold(pattern.strip()).replace("\\", "/")
    if "/" in mask:
        raise ValueError("Задай папку в path, а в pattern оставь только имя или маску.")
    if any(char in mask for char in "*?["):
        return lambda name: fnmatch.fnmatchcase(_fold(name), mask)
    return lambda name: mask in _fold(name)


def listing(folder: Path, args: dict, *, desktop: bool, limit=40, default_order="newest"):
    """Return one page of matches. Count before paging and label partial searches."""
    recursive = args.get("recursive", False)
    mask = args.get("pattern", "")
    # Local models sometimes quote JSON booleans and page offsets. Coerce
    # only unambiguous read-only options. In particular "false" is false.
    if isinstance(recursive, str):
        recursive = {"true": True, "false": False}.get(recursive.strip().lower(), recursive)
    if isinstance(mask, str) and mask.replace("\\", "/").startswith("**/"):
        recursive, mask = True, mask[3:]
    matches = _match(mask)
    kind = args.get("kind", "all")
    offset = args.get("offset", 0)
    if isinstance(offset, str) and len(offset) <= 8 and offset.isascii() and offset.isdigit():
        offset = int(offset)
    order = args.get("order", default_order)
    if type(offset) is not int or offset < 0 or type(recursive) is not bool:
        raise ValueError("offset должен быть целым от нуля, recursive — логическим значением.")
    if kind not in ("all", "files", "folders") or order not in ("name", "newest"):
        raise ValueError("Проверь тип и порядок результатов поиска.")
    if not folder.is_dir():
        raise ValueError("Для поиска нужна существующая папка.")

    folder = folder.absolute()
    # A broad Desktop query need not descend into the assistant's cache or logs.
    ignored = {Path(config.DATA_DIR).absolute(), Path(config.BASE).absolute() / "tests" / "artifacts"}
    pending = deque([(folder, 0)])
    found = []
    count = scanned = skipped = 0
    limited = False
    until = time.monotonic() + 6
    while pending:
        checkpoint()
        directory, depth = pending.popleft()
        if scanned >= _MAX_DIRS or time.monotonic() > until:
            limited = True
            break
        try:
            if depth:
                # Recheck before opening a queued directory. A folder can change
                # into a junction between discovery and this iteration.
                desktop_files._identity(directory.lstat())
                if not directory.resolve(strict=True).is_relative_to(folder.resolve(strict=True)):
                    skipped += 1
                    continue
            scanned += 1
            with os.scandir(directory) as entries:
                children = []
                for entry in entries:
                    count += 1
                    if count % 128 == 0:
                        checkpoint()
                        if count > _MAX_ENTRIES or time.monotonic() > until:
                            limited = True
                            break
                    name = entry.name
                    if not desktop and name.startswith("."):
                        continue
                    try:
                        meta = entry.stat(follow_symlinks=False)
                        if (stat.S_ISLNK(meta.st_mode) or getattr(meta, "st_file_attributes", 0)
                                & stat.FILE_ATTRIBUTE_REPARSE_POINT):
                            continue
                        is_dir = stat.S_ISDIR(meta.st_mode)
                        if not is_dir and (not stat.S_ISREG(meta.st_mode) or meta.st_nlink > 1):
                            continue
                        if is_dir and not desktop and desktop_files.is_desktop(entry.path):
                            continue
                    except (ValueError, OSError):
                        skipped += 1
                        continue
                    if is_dir and recursive and name.casefold() not in _SKIP:
                        child = directory / name
                        if child in ignored:
                            continue
                        if depth >= _MAX_DEPTH:
                            limited = True
                        else:
                            children.append(child)
                    if (kind == "files" and is_dir or kind == "folders" and not is_dir
                            or not matches(name)):
                        continue
                    rel = (directory / name).relative_to(folder).as_posix()
                    found.append((meta.st_mtime_ns, rel + ("/" if is_dir else "")))
                if count > _MAX_ENTRIES or time.monotonic() > until:
                    limited = True
                    break
                pending.extend((path, depth+1) for path in sorted(children, key=lambda p: p.name.casefold()))
        except (OSError, ValueError):
            if not depth:
                raise
            skipped += 1
    found.sort(key=lambda v: (-v[0] if order == "newest" else 0, v[1].casefold(), v[1]))
    result = {"matches": len(found), "order": order}
    if limited or skipped:
        result["partial"] = True
        result["note"] = "Проверена часть папок. Уточни путь для продолжения."
    if offset + limit < len(found):
        result["next_offset"] = offset + limit
    result["items"] = [item for _, item in found[offset:offset+limit]]
    return result
