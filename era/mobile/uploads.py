"""Validate phone attachments in memory and stage them before dispatch."""
from __future__ import annotations

import io
import os
import re
import stat
import unicodedata
import zipfile
import zlib
from contextlib import ExitStack, contextmanager, suppress
from pathlib import Path, PureWindowsPath
from urllib.parse import unquote
from xml.parsers import expat

from era import config, desktop_files, job_results
from .core import Problem

MAX_FILES = 6
TOTAL = 32 * 1024 * 1024
OFFICE = {
    ".docx": ("word/document.xml", "wordprocessingml.document", "document"),
    ".xlsx": ("xl/workbook.xml", "spreadsheetml.sheet", "workbook"),
    ".pptx": ("ppt/presentation.xml", "presentationml.presentation", "presentation"),
}


def safe_name(name):
    if not isinstance(name, str) or not 1 <= len(name) <= 255:
        raise Problem("Проверь имя вложения.")
    name = unicodedata.normalize("NFC", name).strip(" ")
    if (not name or name.startswith(".") or name.endswith(".")
            or re.search(r'[<>:"/\\|?*]', name) or PureWindowsPath(name).is_reserved()
            or any(unicodedata.category(c).startswith("C") or c in "\u2028\u2029" for c in name)
            or job_results.excluded(name)):
        raise Problem("Выбери файл с обычным именем без пути и служебных знаков.")
    # Keep the attachment marker unambiguous and avoid path variable expansion in tools.
    return re.sub(r"[;\[\]$]|%(?=[^%]+%)", "_", name)


def batch(attachment, validate, limit):
    if attachment is None:
        return []
    items = [attachment] if isinstance(attachment, tuple) else attachment
    if not isinstance(items, list) or len(items) > MAX_FILES:
        raise Problem("За один раз можно отправить до 6 файлов.")
    total, names, files = 0, set(), []
    for item in items:
        if not isinstance(item, (list, tuple)) or len(item) != 2:
            raise Problem("Проверь вложения.")
        name, data = item
        if not isinstance(data, bytes) or not 0 < len(data) <= limit:
            raise Problem("Каждый файл должен быть непустым и не больше 12 МиБ.")
        total += len(data)
        if total > TOTAL:
            raise Problem("Суммарный размер вложений не должен превышать 32 МиБ.")
        stem, ext = os.path.splitext(safe_name(name))
        stem = stem[:100].rstrip(" .")
        name = stem + ext
        number = 1
        while name.casefold() in names:
            number += 1
            name = f"{stem} ({number}){ext}"
        names.add(name.casefold())
        files.append((name, data))
    for name, data in files:
        validate(name, data)
    return files


def _reject(*_):
    raise Problem("Документ содержит макросы, внешние объекты или небезопасные данные.")


def office(data, ext):
    """Check the package and CRCs without extracting parts or expanding XML entities."""
    main, kind, root = OFFICE[ext]
    mime = f"application/vnd.openxmlformats-officedocument.{kind}.main+xml"
    found = set()
    seen_root = False

    def element(tag, attrs):
        nonlocal seen_root
        local = tag.rsplit("}", 1)[-1]
        if path == main and not seen_root:
            seen_root = True
            if local == root:
                found.add("main")
        if path == "[Content_Types].xml" and local in ("Default", "Override"):
            ctype = attrs.get("ContentType", "")
            if re.search("macro|vba|activex|oleobject", ctype, re.I):
                _reject()
            if attrs.get("PartName") == "/" + main and ctype == mime:
                found.add("type")
        if local == "Relationship":
            relation = attrs.get("Type", "").rsplit("/", 1)[-1].lower()
            target = attrs.get("Target", "")
            if re.search("macro|vba|activex|oleobject|attachedtemplate", relation):
                _reject()
            if attrs.get("TargetMode", "").casefold() == "external":
                if relation != "hyperlink" or not re.match(r"^(?:https?://|mailto:)", target, re.I):
                    _reject()
            if path == "_rels/.rels" and relation == "officedocument" and target.lstrip("/") == main:
                found.add("link")

    try:
        # Reject excessive directory counts before ZipFile allocates each ZipInfo.
        if not data.startswith(b"PK\x03\x04") or data.count(b"PK\x01\x02") > 2048:
            raise ValueError
        with zipfile.ZipFile(io.BytesIO(data)) as package:
            if len(package.infolist()) > 2048:
                _reject()
            names, size = set(), 0
            for info in package.infolist():
                path = info.filename
                key = unquote(path).casefold()
                size += info.file_size
                if (size > 64 * 1024**2 or info.file_size > 32 * 1024**2
                        or info.file_size > 1024**2 + 200 * info.compress_size):
                    raise Problem("Слишком большой документ после распаковки.")
                if (info.orig_filename != path or key in names or ":" in key or "\\" in key
                        or any(p in ("", ".", "..") for p in key.rstrip("/").split("/"))
                        or stat.S_ISLNK(info.external_attr >> 16) or info.flag_bits & 1
                        or info.compress_type not in (zipfile.ZIP_STORED, zipfile.ZIP_DEFLATED)
                        or re.search(r"vba|macrosheets/|activex/|embeddings/", key)
                        or key.endswith((".exe", ".dll", ".xlsm", ".docm", ".pptm", ".zip"))
                        or (key.endswith(".bin") and not re.search(r"/printersettings\d+\.bin$", key))):
                    _reject()
                names.add(key)
                parser = None
                if key.endswith((".xml", ".rels", ".vml", ".svg")):
                    parser = expat.ParserCreate(namespace_separator="}")
                    parser.StartDoctypeDeclHandler = _reject
                    parser.StartElementHandler = element
                with package.open(info) as part:
                    while block := part.read(65536):
                        if parser:
                            parser.Parse(block, False)
                    if parser:
                        parser.Parse(b"", True)
        if found != {"main", "type", "link"}:
            raise ValueError
    except Problem:
        raise
    except (OSError, EOFError, RuntimeError, ValueError, LookupError,
            zipfile.BadZipFile, expat.ExpatError, zlib.error):
        raise Problem("Проверь расширение и целостность документа Office.") from None


def checked_dir(folder):
    if not folder.is_dir() or job_results.linked(folder) or folder.resolve(strict=True) != folder:
        raise Problem("Не удалось подготовить папку вложений без ссылок.")


@contextmanager
def staged(files, *, chat, token, save, parent=None, editable=False):
    """No job or bridge command can see a partly written batch."""
    if not files:
        yield []
        return
    owned = []
    locks = ExitStack()

    def lock(path):
        desktop_files._lock_dir(locks, path)
        checked_dir(path)

    try:
        base = Path(config.workdir())
        if base.resolve() != base:
            raise Problem("Проверь рабочую папку Эры.")
        base.mkdir(parents=True, exist_ok=True)
        lock(base)
        if parent is not None:
            folder = Path(parent)
            if chat or not folder.is_relative_to(base) or ".." in folder.parts:
                raise Problem("Проверь папку задания.")
            for part in folder.relative_to(base).parts:
                base = base / part
                base.mkdir(exist_ok=True)
                lock(base)
        if chat:
            base = base / ("phone-edits" if editable else "phone-input")
            base.mkdir(exist_ok=True)
            lock(base)
        folder = base / (token if chat else "phone-job-" + token)
        folder.mkdir()
        owned.append((folder, folder.lstat()))
        lock(folder)
        if not chat:
            folder = folder / "input"
            folder.mkdir()
            owned.append((folder, folder.lstat()))
            lock(folder)
        paths = []
        for name, data in files:
            path = save(folder, name, data)
            owned.append((path, path.lstat()))
            stream = locks.enter_context(desktop_files._open_file(path, "rb"))
            info = os.fstat(stream.fileno())
            if (not os.path.samestat(info, owned[-1][1]) or info.st_nlink != 1
                    or stream.read(len(data) + 1) != data):
                raise Problem("Вложение изменилось во время передачи.")
            paths.append(path)
        checked_dir(folder)
        for path, info in owned:
            if not os.path.samestat(path.lstat(), info) or job_results.linked(path):
                raise Problem("Вложение изменилось во время передачи.")
        yield paths
    except BaseException:
        locks.close()
        # Never recursively delete an input folder or unlink a replacement.
        for path, info in reversed(owned):
            with suppress(OSError, ValueError, RuntimeError):
                checked_dir(path.parent)
                if os.path.samestat(path.lstat(), info) and not job_results.linked(path):
                    if stat.S_ISDIR(info.st_mode):
                        path.rmdir()
                    else:
                        path.unlink()
        raise
    finally:
        locks.close()
