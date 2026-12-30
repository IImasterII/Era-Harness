"""Frozen media dependencies and restartable, all-format queue releases."""
from __future__ import annotations

import hashlib
import json
import os
import tempfile
import time
from pathlib import Path

from . import jobs, media_terms, project_store, runtime, videomake as vm
from .studio import assets

_FORMATS = (("render.mp4", ".mp4"), ("render.jpg", ".jpg"), ("speech.srt", ".srt"),
            ("chapters.txt", ".chapters.txt"), ("timeline.json", ".json"),
            ("quality.json", ".quality.json"))
_BUILTIN_SOUNDS = {"tick", "tap", "rise", "air", "none"}
_NO_MUSIC = {"none", "нет", "no", "off", "без", "без музыки"}


def fingerprint(plan):
    return hashlib.sha256(json.dumps(plan, sort_keys=True, ensure_ascii=False,
                                     allow_nan=False).encode("utf-8")).hexdigest()


def freeze(timeline, roots):
    """Resolve paths once. Keep a unique digest even when a source appears in many cuts."""
    captured = {}

    def record(path):
        path = path.resolve()
        if path not in captured:
            if not vm._inside(path, roots):
                raise vm.VideoError(f"Материал {path.name} за пределами проекта")
            captured[path] = dict(path=str(path), size=path.stat().st_size, sha256=assets.digest(path))
            if path.suffix.lower() in vm.MEDIA_EXT:
                captured[path]["origins"] = media_terms.read(path, captured[path]["sha256"])
        return str(path)

    def visit(value, key=""):
        if isinstance(value, list):
            return [visit(item, key) for item in value]
        if isinstance(value, dict):
            return {k: (v if key == "pip" and k == "src" and v == "host" else visit(v, k))
                    for k, v in value.items()}
        if not isinstance(value, str) or not value.strip():
            return value
        if key in ("sound", "sfx") and value.casefold() in _BUILTIN_SOUNDS:
            return value
        if key == "pip" and value == "host":
            return value
        if key in ("src", "images", "audio", "narration", "sound", "soundtrack", "sfx", "pip"):
            path = vm.resolve(value, roots)
            saved = record(path)
            if path.suffix.lower() in vm.VIDEO_EXT:
                receipt = path.with_suffix(".gen.json")
                if receipt.is_symlink():
                    raise vm.VideoError(f"Описание {receipt.name} должно находиться рядом с роликом")
                if receipt.is_file():
                    record(receipt)
                else:
                    captured[receipt] = dict(path=str(receipt), absent=True)
            return saved
        return value

    result = dict(timeline)
    for key in ("scenes", "inserts", "narration", "soundtrack", "pip"):
        if key in result:
            result[key] = visit(result[key], key)
    for key in ("cues", "source_text"):
        if isinstance(result.get(key), str) and result[key].strip():
            result[key] = record(vm.resolve(result[key], roots))
    music = str(result.get("music") or "none").strip()
    if music.casefold() not in _NO_MUSIC | set(vm.MUSIC_KINDS):
        if result.get("production") and music.casefold() in ("studio", "auto"):
            pass  # A request for synthesis, not an existing track.
        else:
            track, note = vm.music_track(music, 0, roots[0], roots, None)
            if not track and music.casefold() != "auto":
                raise vm.VideoError(note)
            result["music"] = record(track) if track else "none"
    return result, list(captured.values())


def verify(inputs, roots):
    for entry in inputs:
        runtime.checkpoint()
        path = Path(entry["path"])
        if entry.get("absent") and not os.path.lexists(path):
            continue
        if (entry.get("absent") or not path.is_absolute() or not vm._inside(path, roots)
                or path.resolve() != path or path.is_symlink()
                or not path.is_file() or path.stat().st_size != entry["size"]
                or assets.digest(path) != entry["sha256"]):
            raise vm.VideoError(f"Материал {path.name} изменился после постановки в очередь. "
                                "Проверь файл и создай новый экспорт.")


def directory(root, *parts):
    current = root.resolve()
    for part in parts:
        if not part or Path(part).name != part or part in (".", ".."):
            raise ValueError("Неверное имя папки экспорта")
        current = current / part
        if current.resolve() != current or current.is_symlink():
            raise ValueError("Папка экспорта ведёт за пределы проекта")
        current.mkdir(exist_ok=True)
    return current


def record(directory, fmt, report, plan_hash):
    files = {}
    for source, suffix in _FORMATS:
        path = directory / source
        if path.is_file() and path.stat().st_size and not path.is_symlink():
            files[fmt + suffix] = dict(source=source, size=path.stat().st_size, sha256=assets.digest(path))
    if not {fmt + ext for ext in (".mp4", ".jpg", ".json")} <= files.keys():
        raise ValueError("В сборке нет ролика, обложки или монтажного листа")
    return dict(folder=directory.name, plan=plan_hash, seconds=report["duration"],
                warnings=report.get("warnings", []), files=files)


def intact(root, fmt, entry, plan_hash, *, published=False):
    """A cache hit requires a whole, matching set of files for this exact format."""
    if not entry or entry.get("plan") != plan_hash:
        return False
    try:
        base = root if published else root / entry["folder"]
        if base.resolve() != base or (not published and base.parent != root):
            return False
        allowed = {fmt + ext: source for source, ext in _FORMATS}
        table = entry["files"]
        if not {fmt + ext for ext in (".mp4", ".jpg", ".json")} <= table.keys():
            return False
        for name, item in table.items():
            if allowed.get(name) != item["source"]:
                return False
            path = base / (name if published else item["source"])
            if (path.is_symlink() or not path.is_file() or path.stat().st_size != item["size"]
                    or assets.digest(path) != item["sha256"]):
                return False
    except (OSError, ValueError, KeyError, TypeError):
        return False
    return True


def _copy_file(src, target, expected):
    # Keep a single copy on NTFS. Do not link the published file to a surviving
    # editable work file. The private link is detached only after the commit.
    try:
        os.link(src, target)
    except OSError:
        pass  # FAT and some network drives do not support hard links.
    else:
        if assets.digest(target) != expected:
            raise ValueError("Собранный файл изменился при подготовке к выдаче")
        return
    check = hashlib.sha256()
    with src.open("rb") as stream, target.open("xb") as out:
        for buf in iter(lambda: stream.read(2 ** 20), b""):
            runtime.checkpoint()
            check.update(buf)
            out.write(buf)
    if check.hexdigest() != expected:
        raise ValueError("Собранный файл изменился при подготовке к выдаче")


def _detach(build, dest, records):
    for fmt, entry in records.items():
        for name, item in entry["files"].items():
            src = build / entry["folder"] / item["source"]
            try:
                if (src.parent.parent == build and src.resolve() == src
                        and dict(_FORMATS).get(item["source"]) and name == fmt + dict(_FORMATS)[item["source"]]
                        and src.samefile(dest / name)):
                    src.unlink()
            except OSError:
                pass  # Only housekeeping. Never invalidate an already committed job.


def _commit(store, job, source, dest, exported, reply):
    """Linearize publication against request_cancel. The lock covers just the rename."""
    with store._lock, jobs._db(store.path) as db:
        db.execute("BEGIN IMMEDIATE")
        row = db.execute("SELECT * FROM jobs WHERE id=?", (job["id"],)).fetchone()
        if (not row or row["kind"] != "render" or row["status"] != "running"
                or row["pid"] != job["pid"] or row["cancel_requested"]):
            raise runtime.Cancelled("Экспорт больше не активен")
        meta = store._meta(row["meta"])
        meta.update(export_folder=str(dest), exported=exported)
        now = time.time()
        db.execute("""UPDATE jobs SET status='completed',result=?,progress='',pid=NULL,error='',
                      updated_at=?,finished_at=?,meta=? WHERE id=?""",
                   (reply[:12000], now, now, json.dumps(meta, ensure_ascii=False), job["id"]))
        runtime.checkpoint()
        if source is not None:
            if os.path.lexists(dest) or dest.parent.resolve() != dest.parent:
                raise ValueError("Путь выпуска уже занят или изменился. Продолжи экспорт.")
            source.rename(dest)


def deliver(store, job, build, out, formats, records, key, roots):
    base = build.name
    dest = out / base
    origins = media_terms.combine(*(f.get("origins") for f in job["meta"]["export"].get("inputs", ())))
    release = {fmt: dict(file=fmt + ".mp4", seconds=records[fmt]["seconds"],
                         warnings=records[fmt]["warnings"], plan=key,
                         sha256=records[fmt]["files"][fmt + ".mp4"]["sha256"])
               for fmt in formats}
    if origins:
        for entry in release.values():
            entry["origins"] = origins
            entry["before_publish"] = media_terms.notes(origins)
    exists = False
    for n in range(1, 1001):
        dest = out / (base if n == 1 else f"{base}-{n}")
        if not os.path.lexists(dest):
            break
        # If the worker died between the rename and the SQLite commit, adopt only
        # a matching release, never a same-name folder belonging to a different job.
        manifest = dest / "release.json"
        try:
            if (dest.resolve() == dest and not manifest.is_symlink() and manifest.is_file()
                    and manifest.stat().st_size < 2 ** 20
                    and json.loads(manifest.read_text("utf-8")) == release
                    and all(intact(dest, fmt, records[fmt], key, published=True) for fmt in formats)):
                exists = True
                break
        except (OSError, ValueError):
            continue
    else:
        raise ValueError("Нет свободного имени выпуска")
    exported = {fmt: dict(item, file=str(dest / item["file"])) for fmt, item in release.items()}
    notes = ["Собраны форматы " + ", ".join(formats) + ".", str(dest)]
    notes.extend(media_terms.messages(origins))
    for fmt in formats:
        notes.extend(f"{fmt} · {w}" for w in records[fmt]["warnings"])
    reply = "\n".join(notes)
    if exists:
        verify(job["meta"]["export"].get("inputs", ()), roots)
        _commit(store, job, None, dest, exported, reply)
        _detach(build, dest, records)
        return reply
    # The temporary directory is outside out/. Cancelled jobs never expose a partial release.
    with tempfile.TemporaryDirectory(dir=build, prefix=".publish-") as tmp:
        package = Path(tmp) / "ready"
        package.mkdir()
        for fmt in formats:
            record_data = records[fmt]
            for name, item in record_data["files"].items():
                src = build / record_data["folder"] / item["source"]
                if (src.resolve() != src or src.parent.parent != build or item["source"] not in dict(_FORMATS)
                        or name != fmt + dict(_FORMATS)[item["source"]] or Path(name).name != name):
                    raise ValueError("Материалы выпуска сместились во время экспорта")
                _copy_file(src, package / name, item["sha256"])
        project_store.write(package / "release.json", release)
        verify(job["meta"]["export"].get("inputs", ()), roots)
        _commit(store, job, package, dest, exported, reply)
    _detach(build, dest, records)
    return reply
