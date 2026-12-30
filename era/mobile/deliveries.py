"""Read-only mobile access to files explicitly delivered in the main dialogue."""
from __future__ import annotations

import hashlib
import json
import os
import re
import secrets
import sqlite3
import stat
import unicodedata
from contextlib import ExitStack, closing, contextmanager
from pathlib import Path, PureWindowsPath

from era import config, desktop_files, job_results, model_api, studio
from era.memory import conversation_memory

_DENIED = "Файл недоступен или изменён."
_ERRORS = (ValueError, OSError, RuntimeError, sqlite3.Error, TypeError, KeyError, OverflowError)
_PRIVATE = re.compile(r"(^|[._ -])(passwords?|tokens?|secrets?|credentials?|api[_-]?keys?|"
                      r"парол[ьи]|секреты?)([._ -]|$)", re.I)


def _key(*parts):
    return hashlib.sha256(json.dumps(parts, ensure_ascii=True).encode()).hexdigest()


def _scope(brain):
    # All local models share one dialogue. Each remote provider/model has its own.
    return _key(os.path.normcase(str(conversation_memory(brain).dialogs_dir)))


def _ordinary(path, directory=False):
    """Reject reparse points, including junctions in ancestors, before opening anything."""
    if not path.is_absolute() or path.anchor.startswith(("\\\\", "//")) or ".." in path.parts:
        raise ValueError(_DENIED)
    here = Path(path.anchor)
    for part in path.parts[1:]:
        here /= part
        info = here.lstat()
        if stat.S_ISLNK(info.st_mode) or getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT:
            raise ValueError(_DENIED)
    if path == Path(path.anchor) or (not directory and (not stat.S_ISREG(info.st_mode) or info.st_nlink != 1)):
        raise ValueError(_DENIED)
    if directory and not stat.S_ISDIR(info.st_mode):
        raise ValueError(_DENIED)
    return info


@contextmanager
def _index(write=False):
    folder = Path(config.DATA_DIR) / "state"
    if write:
        _ordinary(folder.parent, directory=True)
        folder.mkdir(exist_ok=True)
    _ordinary(folder, directory=True)
    path = folder / "phone-deliveries.sqlite3"
    for suffix in ("", "-journal", "-wal", "-shm"):
        file = path.with_name(path.name + suffix)
        if os.path.lexists(file):
            _ordinary(file)
    uri = path.as_uri() + ("?mode=rwc" if write else "?mode=ro")
    # Each receipt is independent. Never hold a write transaction over the next
    # file's hash (a Studio video can be several gigabytes).
    with closing(sqlite3.connect(uri, uri=True, timeout=2, isolation_level=None)) as db:
        db.row_factory = sqlite3.Row
        if write:
            db.execute("""CREATE TABLE IF NOT EXISTS receipts (
                id TEXT PRIMARY KEY, scope TEXT, incoming INTEGER, path TEXT,
                stamp TEXT, digest TEXT, source TEXT)""")
            db.execute("CREATE INDEX IF NOT EXISTS by_source ON receipts(scope, source)")
            db.execute("""CREATE TABLE IF NOT EXISTS gallery (
                id TEXT PRIMARY KEY, recipient TEXT NOT NULL, created INTEGER NOT NULL)""")
        yield db


def _safe_part(part):
    return (part.strip() == part and not part.endswith(".") and not job_results.excluded(part)
            and not PureWindowsPath(part).is_reserved() and not re.search(r'[<>:"/\\|?*]', part)
            and not any(unicodedata.category(c).startswith("C") for c in part))


def _desktop_digest(path, info):
    # Check both the parent chain and the file against the existing ownership
    # registry before reading a single byte. The registry only stores digests.
    ledger = Path(config.DATA_DIR) / "state" / "desktop-files.sqlite3"
    _ordinary(ledger)
    with closing(sqlite3.connect(ledger.as_uri() + "?mode=ro", uri=True, timeout=1)) as db, ExitStack() as stack:
        parts = path.relative_to(desktop_files.desktop_root()).parts
        desktop_files._directory(db, stack, parts[:-1])
        return desktop_files._lookup(db, path, info)


def _candidate(brain, raw, incoming):
    from .core import INPUTS
    from .download_policy import available

    if not isinstance(raw, (str, Path)) or len(str(raw)) > 4096:
        raise ValueError(_DENIED)
    path = Path(str(raw).replace("\\", "/"))
    if (path.anchor and not path.is_absolute()) or path.anchor.startswith(("\\\\", "//")):
        raise ValueError(_DENIED)
    root = Path(config.workdir())
    path = root / path
    owned = False
    if path.is_relative_to(root):
        parts = path.relative_to(root).parts
        if (not parts or parts[0].casefold().startswith(("job_", "phone-job-"))
                or (parts[0].casefold() in {"phone-input", "input"}) != incoming):
            raise ValueError(_DENIED)
    elif incoming and path.is_relative_to(Path(config.CACHE_DIR) / "attachments"):
        parts = path.relative_to(Path(config.CACHE_DIR) / "attachments").parts
    elif not incoming and path.is_relative_to(studio.root() / "results"):
        parts = path.relative_to(studio.root() / "results").parts
    elif (not incoming and brain.get("backend") != "api" and desktop_files.enabled()
          and path.is_relative_to(desktop_files.desktop_root())):
        parts = path.relative_to(desktop_files.desktop_root()).parts
        owned = True
    else:
        raise ValueError(_DENIED)
    if (not parts or len(parts) > 32 or not available(PureWindowsPath(*parts))
            or (incoming and path.suffix.lower() not in INPUTS)
            or any(not _safe_part(p) or _PRIVATE.search(p) for p in parts)
            or path.name.casefold() in {"project.json", "config.json", "settings.json"}
            or path.name.casefold().endswith(".gen.json")
            or (not incoming and path.is_relative_to(Path(config.DATA_DIR)))):
        raise ValueError(_DENIED)
    info = _ordinary(path)
    if not info.st_size or path.resolve(strict=True) != path:
        raise ValueError(_DENIED)
    return path, info, _desktop_digest(path, info) if owned else None


def _stamp(info):
    return f"{desktop_files._identity(info)}:{info.st_size}:{info.st_mtime_ns}"


def _checked(path, info, desktop_digest, expected=None):
    """Read, fingerprint and serve a single descriptor. Windows denies concurrent writes."""
    stream = desktop_files._open_file(path, "rb")
    try:
        stamp = _stamp(info)
        if _stamp(os.fstat(stream.fileno())) != stamp:
            raise ValueError(_DENIED)
        digest = hashlib.file_digest(stream, "sha256").hexdigest()
        if ((expected is not None and expected != digest)
                or (desktop_digest is not None and digest != desktop_digest)
                or _stamp(os.fstat(stream.fileno())) != stamp or _stamp(_ordinary(path)) != stamp):
            raise ValueError(_DENIED)
        stream.seek(0)
        return stream, digest
    except BaseException:
        stream.close()
        raise


def _studio_source(path, stamp, original, number):
    """Tag a real project snapshot, without trusting the name supplied by a client."""
    source = _key("studio", str(path), stamp)
    if (type(number) is int and 0 < number < 10**9 and path.parent.name == "versions"
            and original.suffix and _safe_part(original.name)
            and path.name == f"{original.stem}.v{number}{original.suffix}"):
        return f"version:{number}:{source}"
    return source


def _item(ident, path, info, source=None):
    data = {"id": ident, "name": path.name, "size": info.st_size}
    if source and source.startswith("share:"):
        _, kind, until, _, _ = source.split(":")
        data.update(expires=int(until), kind=kind)
        if kind in {"screen", "browser"}:
            data["name"] = ("Экран ПК" if kind == "screen" else "Страница") + "-" + ident[:6] + ".png"
    # The physical path (and every integrity check) still refers to the frozen
    # bytes. Present the original name only for a receipt tagged by the host.
    tag = re.fullmatch(r"version:([1-9]\d{0,8}):[0-9a-f]{64}", source or "")
    if tag and path.stem.endswith(".v" + tag[1]):
        name = path.stem.removesuffix(".v" + tag[1]) + path.suffix
        if _safe_part(name):
            data.update(name=name, version=int(tag[1]))
    return data


def _issue(db, scope, brain, raw, incoming, *, source=None, content=None, version=None, expected=None,
           shared=None):
    if shared:
        from . import shares
        path, info, desktop_digest = shares.candidate(brain, raw, shared)
    else:
        path, info, desktop_digest = _candidate(brain, raw, incoming)
    if version is not None and (info.st_size, info.st_mtime_ns) != version:
        raise ValueError(_DENIED)
    if content is not None and len(content) != info.st_size:
        raise ValueError(_DENIED)
    if content is not None:
        expected = hashlib.sha256(content).hexdigest()
    if source:
        row = db.execute("SELECT * FROM receipts WHERE scope=? AND source=? AND incoming=? AND path=?",
                         (scope, source, incoming, str(path))).fetchone()
        if row:
            if row["stamp"] != _stamp(info) or expected and row["digest"] != expected:
                raise ValueError(_DENIED)
            return _item(row["id"], path, info, source)
    stream, digest = _checked(path, info, desktop_digest, expected)
    stream.close()
    if source:
        match = db.execute("SELECT id FROM receipts WHERE scope=? AND incoming=? AND path=? "
                           "AND stamp=? AND digest=? AND source IS NULL LIMIT 1",
                           (scope, incoming, str(path), _stamp(info), digest)).fetchone()
        if match and source == _key("studio", str(path), (info.st_size, info.st_mtime_ns)):
            db.execute("UPDATE receipts SET source=? WHERE id=? AND source IS NULL", (source, match["id"]))
            return _item(match["id"], path, info)
    ident = secrets.token_hex(16)
    db.execute("INSERT INTO receipts VALUES(?,?,?,?,?,?,?)",
               (ident, scope, incoming, str(path), _stamp(info), digest, source))
    return _item(ident, path, info, source)


def publish(brain: dict, paths: list, *, incoming=False) -> list[dict]:
    """Paths come from confirmed application events only, never from assistant prose."""
    if not isinstance(paths, (list, tuple)) or not paths:
        return []
    try:
        scope = _scope(brain)
        with _index(True) as db:
            items = {}
            for raw in paths[:100]:
                try:
                    key = os.path.normcase(str(raw))
                    if key not in items:
                        items[key] = _issue(db, scope, brain, raw, incoming)
                except _ERRORS:
                    continue
            return list(items.values())
    except _ERRORS:
        return []


def mark_images(items, device):
    """Only images returned to the initiating device are eligible for automatic saving."""
    if not device:
        return
    import time
    try:
        with _index(True) as db:
            for item in items:
                if (item.get("kind") not in {"screen", "browser"} and
                        Path(item["name"]).suffix.lower() in {".jpg", ".jpeg", ".png", ".webp",
                            ".gif", ".bmp", ".avif", ".heic", ".heif"}):
                    db.execute("INSERT OR IGNORE INTO gallery VALUES(?,?,?)",
                               (item["id"], _key("gallery", device), int(time.time()*1000)))
    except _ERRORS:
        pass


def gallery_time(ident, device, *, db=None):
    if not device:
        return 0
    try:
        if db is None:
            with _index() as database:
                return gallery_time(ident, device, db=database)
        row = db.execute("SELECT created FROM gallery WHERE id=? AND recipient=?",
                         (ident, _key("gallery", device))).fetchone()
        return row[0] if row else 0
    except _ERRORS:
        return 0


def _lookup(db, scope, brain, ident, incoming, *, device=None):
    if not isinstance(ident, str) or not re.fullmatch("[0-9a-f]{32}", ident):
        raise ValueError(_DENIED)
    row = db.execute("SELECT * FROM receipts WHERE id=? AND scope=? AND incoming=?",
                     (ident, scope, incoming)).fetchone()
    if not row:
        raise ValueError(_DENIED)
    if (row["source"] or "").startswith("share:"):
        from . import shares
        kind = shares.authorize(row["source"], device)
        path, info, desktop_digest = shares.candidate(brain, row["path"], kind)
    else:
        path, info, desktop_digest = _candidate(brain, row["path"], incoming)
    if _stamp(info) != row["stamp"] or (desktop_digest is not None and desktop_digest != row["digest"]):
        raise ValueError(_DENIED)
    return path, info, desktop_digest, row["digest"], row["source"]


def visible(brain, items, *, incoming=False, device=None) -> list[dict]:
    """Lightweight polling. Ignore names, sizes and paths supplied by callers."""
    if not isinstance(items, (tuple, list)) or not items:
        return []
    try:
        scope = _scope(brain)
        with _index() as db:
            found = {}
            for item in items[:100]:
                ident = item.get("id") if isinstance(item, dict) else item
                try:
                    path, info, _, _, source = _lookup(db, scope, brain, ident, incoming, device=device)
                    found[ident] = _item(ident, path, info, source)
                    if not incoming and device and (created := gallery_time(ident, device, db=db)):
                        found[ident]["galleryAt"] = created
                except _ERRORS:
                    continue
            return list(found.values())
    except _ERRORS:
        return []


def distinct_captures(brain, items, device, kind):
    """Count available, non-identical receipts without exposing their content digests."""
    if kind not in ("screen", "browser") or not device or not items:
        return 0
    try:
        scope = _scope(brain)
        with _index() as db:
            digests = set()
            for item in items[:24]:
                try:
                    _, _, _, digest, source = _lookup(db, scope, brain, item.get("id"), False, device=device)
                    if source and source.startswith(f"share:{kind}:"):
                        digests.add(digest)
                except _ERRORS:
                    continue
            return len(digests)
    except _ERRORS:
        return 0


def open_download(brain, ident, *, incoming=False, device=None):
    return open_transfer(brain, ident, incoming=incoming, device=device)[:3]


def open_transfer(brain, ident, *, incoming=False, device=None):
    """The saved name is never used as a filesystem path."""
    try:
        with _index() as db:
            path, info, desktop_digest, digest, source = _lookup(db, _scope(brain), brain, ident, incoming, device=device)
        filename = _item(ident, path, info, source)["name"]
        stream, _ = _checked(path, info, desktop_digest, digest)
        if (source or "").startswith("share:"):
            from . import shares
            try:
                shares.authorize(source, device)
            except BaseException:
                stream.close()
                raise
        grant = source if (source or "").startswith("share:") else None
        return path, stream, filename, grant, digest
    except _ERRORS:
        raise ValueError(_DENIED) from None


def open_verified(brain, ident, *, incoming=False):
    """Return the path and a verified, rewound binary stream. The caller closes it."""
    path, stream, _ = open_download(brain, ident, incoming=incoming)
    return path, stream


def resolve(brain, ident, *, incoming=False) -> Path:
    path, stream = open_verified(brain, ident, incoming=incoming)
    stream.close()
    return path


def _projects(parent):
    try:
        _ordinary(parent, directory=True)
        for child in parent.iterdir():
            try:
                _ordinary(child, directory=True)
                yield child
            except _ERRORS:
                continue
    except _ERRORS:
        return


def _results(brain):
    """Only workmode.add_result records. An ordinary file in out/ is insufficient."""
    root = Path(config.workdir())
    target = model_api.target_id(brain)
    for mode in _projects(root / "work"):
        for project in _projects(mode):
            manifest = project / "project.json"
            try:
                info = _ordinary(manifest)
                if info.st_size > 2 << 20:
                    continue
                with desktop_files._open_file(manifest, "rb") as stream:
                    if not os.path.samestat(info, os.fstat(stream.fileno())):
                        continue
                    data = json.loads(stream.read((2 << 20) + 1))
            except _ERRORS:
                continue
            if not isinstance(data, dict) or not isinstance(data.get("results"), list):
                continue
            for item in data["results"]:
                if (not isinstance(item, dict) or item.get("api_target", data.get("api_target", "")) != target
                        or not isinstance(item.get("path"), str)
                        or type(item.get("size")) is not int or type(item.get("mtime")) is not int):
                    continue
                path = Path(item["path"])
                if (item.get("sha256") and isinstance(item.get("saved"), str)
                        and Path(item["saved"]).is_relative_to(project / "versions")):
                    path = Path(item["saved"])
                if path.is_relative_to(root) and ".." not in path.parts:
                    yield project, path, item


def publish_versions(brain, versions):
    """Bind a live work_deliver event to its immutable snapshot if the project has one."""
    wanted = dict(list(versions.items())[:24])
    rows = {}
    root = Path(config.workdir()) / "work"
    for _, path, item in _results(brain):
        original = Path(item["path"])
        if original in wanted and item.get("version") == wanted[original]:
            rows.setdefault(original, set()).add(
                (path, item["size"], item["mtime"], item.get("sha256")))
    scope = _scope(brain)
    files = []
    with _index(True) as db:
        for original in wanted:
            matches = rows.get(original)
            try:
                if matches and len(matches) == 1:
                    path, size, mtime, digest = matches.pop()
                    source = _studio_source(path, (size, mtime), original, wanted[original])
                    files.append(_issue(db, scope, brain, path, False, version=(size, mtime),
                                        source=source if source.startswith("version:") else None,
                                        expected=digest))
                elif not matches and not original.is_relative_to(root):
                    # Older modes can hand over a plain workspace file without a project.
                    files.append(_issue(db, scope, brain, original, False))
            except _ERRORS:
                continue
    return files


def _description(text, limit):
    from .core import clean

    if not isinstance(text, str):
        return ""
    # Summaries occasionally contain absolute paths or Markdown file links.
    text = re.sub(r"(?i)(?:file:/+|[a-z]:[\\/]|\\\\|(?<![\w:/])/)[^\r\n]*", "…", text)
    return clean(text, limit).strip()


def recent(brain, limit=24) -> list[dict]:
    """Verified Studio deliveries, newest first, scoped to the active dialogue."""
    try:
        if type(limit) is not int or limit <= 0:
            return []
        scope = _scope(brain)
        rows = sorted(_results(brain), key=lambda r: (str(r[2].get("at", "")), r[2]["mtime"]), reverse=True)
        if not rows:
            return []
        with _index(True) as db:
            found = {}
            for _, path, item in rows:
                if path in found:
                    continue
                version = (item["size"], item["mtime"])
                try:
                    source = _studio_source(path, version, Path(item["path"]), item.get("version"))
                    file = _issue(db, scope, brain, path, False, source=source,
                                  version=version, expected=item.get("sha256"))
                except _ERRORS:
                    continue
                number = item.get("version")
                at = str(item.get("at") or "")
                found[path] = dict(file, title=_description(item.get("title"), 160) or file["name"],
                                   summary=_description(item.get("summary"), 1200),
                                   at=at if re.fullmatch(r"\d{4}-\d\d-\d\d[ T]\d\d:\d\d(:\d\d)?", at) else "",
                                   version=number if type(number) is int and number > 0 else 1)
                if len(found) >= min(limit, 100):
                    break
            return list(found.values())
    except _ERRORS:
        return []


def _old_actions(acts):
    for entry in acts[:8]:
        if not isinstance(entry, str):
            continue
        name, _, raw = entry.partition(" ")
        if name not in {"fs_write", "write", "desktop_files", "work_deliver"}:
            continue
        try:
            args = json.loads(raw)
        except _ERRORS:
            # The old journal truncated arguments at 200 characters. Only recover
            # a complete first field if a separate signed-off project record exists.
            match = re.match(r'^\{\s*"path"\s*:\s*("(?:[^"\\]|\\.)*")\s*,', raw)
            if name != "work_deliver" or not match or len(raw) != 200:
                continue
            try:
                args = {"path": json.loads(match[1])}
            except _ERRORS:
                continue
        if isinstance(args, dict):
            path = args.get("file_path") if name == "write" else args.get("path")
            if isinstance(path, str) and path and len(path) <= 4096:
                yield name, Path(path), args


def _proofs(brain, actions):
    for name, path, args in actions:
        if name == "work_deliver":
            # A short path can occur in multiple projects. Do not guess the intended one.
            absolute = Path(config.workdir()) / path
            matches = {(p, item["size"], item["mtime"], item.get("sha256"))
                       for project, p, item in _results(brain)
                       if (p in (project / path, absolute) or
                           Path(item["path"]) in (project / path, absolute))}
            if len(matches) == 1:
                target, size, ns, digest = matches.pop()
                yield target, {"version": (size, ns), "expected": digest}
        elif name == "desktop_files":
            if args.get("action") in ("write", "copy", "append", "edit") and not path.anchor:
                yield desktop_files.desktop_root() / path, {}
        elif isinstance(args.get("content"), str) and args["content"]:
            # Historic native calls logged arguments on failure too. Require
            # exact bytes, not just a plausible filename from the message.
            yield path, {"content": args["content"].encode()}


def legacy(brain, user, reply, acts) -> dict:
    """Backfill only strongly evidenced old turns. Free-form replies grant no access."""
    empty = {"files": [], "inputs": []}
    if not isinstance(user, str) or not isinstance(reply, str) or not isinstance(acts, (list, tuple)):
        return empty
    if "job:completed" in acts or user.startswith("[уведомление о завершении фоновой задачи]"):
        return empty
    try:
        actions = list(_old_actions(acts))
        marker = re.search(r"\n\[прикреплённые файлы: ([^\r\n\[\]]+)\]\Z", user)
        if not actions and not marker:
            return empty
        scope = _scope(brain)
        source = _key("turn", user, reply, acts)
        with _index(True) as db:
            old = db.execute("SELECT id,incoming FROM receipts WHERE scope=? AND source=?",
                             (scope, source)).fetchall()
            if old:
                return {key: visible(brain, [r["id"] for r in old if r["incoming"] == incoming],
                                     incoming=incoming) for key, incoming in (("files", False), ("inputs", True))}
            out = {"files": [], "inputs": []}
            seen = set()
            for path, proof in _proofs(brain, actions):
                if path not in seen:
                    try:
                        out["files"].append(_issue(db, scope, brain, path, False, source=source, **proof))
                        seen.add(path)
                    except _ERRORS:
                        continue
            if marker:
                base = Path(config.workdir()) / "phone-input"
                for raw in marker[1].split("; ")[:6]:
                    path = Path(raw)
                    # Only the generated names/directories of the phone uploader.
                    if not ((path.parent == base and re.fullmatch(r"phone-[0-9a-f]{12}\.\w+", path.name))
                            or (path.parent.parent == base and re.fullmatch(r"[0-9a-f]{16}", path.parent.name))):
                        continue
                    try:
                        out["inputs"].append(_issue(db, scope, brain, path, True, source=source))
                    except _ERRORS:
                        continue
            return out
    except _ERRORS:
        return empty
