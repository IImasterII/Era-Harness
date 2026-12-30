"""Publish only the installer produced by the local, verified Android build."""
from __future__ import annotations

import hashlib
import json
import os
import re
import stat
import tempfile
from pathlib import Path
from xml.etree import ElementTree

from . import identity

_LIMIT = 8 * 1024 * 1024
_ANDROID = "{http://schemas.android.com/apk/res/android}"
_RECORD = "release.dpapi"


def _protect(data: bytes) -> bytes:
    import win32crypt
    return win32crypt.CryptProtectData(data, "Era Android release", None, None, None, 1)


def _unprotect(data: bytes) -> bytes:
    import pywintypes
    import win32crypt
    try:
        return win32crypt.CryptUnprotectData(data, None, None, None, 1)[1]
    except pywintypes.error as exc:
        raise ValueError("Недоступна запись о сборке") from exc


def record(verified_apk: Path, manifest: Path, cert: bytes):
    """Build only. Sign.java must have verified both APK signatures first."""
    root = ElementTree.parse(manifest).getroot()
    code = int(root.attrib[_ANDROID + "versionCode"])
    name = root.attrib[_ANDROID + "versionName"]
    if (root.get("package") != "local.era.companion" or code <= 0 or
            not re.fullmatch(r"\d{1,6}\.\d{1,4}(?:\.\d{1,4})?", name)):
        raise ValueError("Некорректная версия приложения")
    data = verified_apk.read_bytes()
    if not 0 < len(data) <= _LIMIT:
        raise ValueError("Размер APK вне допустимого диапазона")
    meta = dict(code=code, name=name, size=len(data), sha256=hashlib.sha256(data).hexdigest(),
                ca=hashlib.sha256(cert).hexdigest())
    folder = identity.directory()
    sealed = _protect(json.dumps(meta).encode("ascii"))
    with tempfile.NamedTemporaryFile(dir=folder, delete=False) as out:
        out.write(sealed)
    Path(out.name).replace(folder / _RECORD)


def release(item: str | None = None):
    """A single immutable snapshot. No user-supplied paths, fallback installers or redirects."""
    try:
        folder = identity.directory()
        receipt = folder / _RECORD
        if not receipt.is_file() or receipt.stat().st_size > 8192 or not (folder / "wifi.dpapi").is_file():
            return None
        meta = json.loads(_unprotect(receipt.read_bytes()))
        if meta.pop("ca") != hashlib.sha256(identity.anchor()).hexdigest():
            return None
        # Installed 4.x and 5.x allow only the existing download routes. Reserve
        # length 63 for this delivery, distinct from regular 64-digit file ids.
        ident = meta["sha256"][:63]
        if item is not None and item != ident:
            return None
        path = identity.package()
        fileinfo = path.lstat()
        if not stat.S_ISREG(fileinfo.st_mode) or fileinfo.st_nlink != 1 or not 0 < fileinfo.st_size <= _LIMIT:
            return None
        with path.open("rb") as stream:
            if not os.path.samestat(fileinfo, os.fstat(stream.fileno())):
                return None
            data = stream.read(_LIMIT+1)
        if len(data) != meta["size"] or hashlib.sha256(data).hexdigest() != meta["sha256"]:
            return None
        return dict(**meta, id=ident), data
    except (OSError, ValueError, TypeError, KeyError, AttributeError):
        return None
