"""Read-only references for owner-selected media inside one project run.

A source is snapshotted once. Stages can resolve a catalog reference only while
owning the active job. Neither the caller nor the catalog supplies a base path.
"""
from __future__ import annotations

from contextlib import contextmanager
from contextvars import ContextVar
import json
import math
from pathlib import Path
import re

from . import job_results, run_files, runtime

MAX_ITEMS = 750
_PREFIX = "@media/"
_scope = ContextVar("era_run_media", default=None)


def eligible(name):
    from .videomake import MEDIA_EXT
    suffix = Path(name).suffix.casefold()
    return suffix in MEDIA_EXT and suffix != ".ts"  # may be TypeScript


def partition(items, *, use_library=False):
    """Regular attachments keep the original size and count limits."""
    from .project_runs import FILE_LIMIT, BATCH
    if len(items) > MAX_ITEMS:
        raise ValueError(f"Выбери не более {MAX_ITEMS} материалов")
    ordinary, media = [], []
    use_library = use_library or len(items) > BATCH or sum(v[0]["size"] for v in items) > FILE_LIMIT
    for row in items:
        collection = media if use_library and eligible(row[0]["file"]) else ordinary
        collection.append(row)
    if len(ordinary) > BATCH or sum(v[0]["size"] for v in ordinary) > FILE_LIMIT:
        raise ValueError("Для обычных вложений предел 32 файла и 256 МиБ. Медиа хранятся отдельно.")
    return ordinary, media


def metadata(src, entry, *, with_origins=True):
    """Keep non-personal technical facts of a matching take. No local paths or prompts."""
    side = src.with_suffix(".gen.json")
    try:
        if not side.is_file() or job_results.linked(side) or side.stat().st_size > 2**20:
            return
        data = json.loads(side.read_text("utf-8"))
        if not isinstance(data, dict) or data.get("sha256") != entry["sha256"]:
            return
        if (data.get("kind") not in ("image", "video", "music", "song", "sfx", "speech", "audio")
                and not (with_origins and data.get("kind") == "edit")):
            return
        selected = ("kind", "audio", "seconds", "duration_s", "fps", "frames", "width",
                    "height", "seed", "sample_rate", "sha256")
        entry["take"] = {key: data[key] for key in selected if key in data
                         and (type(data[key]) in (int, float, bool) or key in ("sha256", "kind"))
                         and (type(data[key]) is not float or math.isfinite(data[key]))
                         and len(str(data[key])) < 150}
        if data.get("model") in ("MiniMax H3", "Эра · статичный фон"):
            entry["take"]["model"] = data["model"]
        if with_origins:
            from . import media_terms
            entry["take"]["origins"] = media_terms.markers(data)
        if data.get("fit") in ("cover", "contain", "auto"):
            entry["take"]["fit"] = data["fit"]
        keys = data.get("keyframes")
        if isinstance(keys, list):
            entry["take"]["keyframes"] = [dict(frame=0, sha256=item["sha256"]) for item in keys[:8]
                if isinstance(item, dict) and type(item.get("frame")) is int and item["frame"] == 0
                and isinstance(item.get("sha256"), str) and re.fullmatch("[0-9a-f]{64}", item["sha256"])]
        if data.get("first_frame"):
            entry["take"]["first_frame"] = True
    except (OSError, ValueError, RecursionError):
        return


def sources(entries, folder):
    from .professions.handover import copy_one
    if not entries:
        return []
    folder.mkdir()
    taken, files = set(), []
    for row in entries:
        runtime.checkpoint()
        if row[1].stat().st_nlink != 1:
            raise ValueError("Ссылки на сторонние файлы не поддерживаются")
        entry = copy_one(row, folder, taken)
        inspect(folder / entry["file"])
        entry["media"] = True
        metadata(row[1], entry)
        files.append(entry)
    return files


def inspect(path):
    """An extension alone cannot lift the limit for ordinary files."""
    from . import videomake as vm
    try:
        facts = vm.probe(path)
        if facts["kind"] == "photo":
            return
        if (not math.isfinite(facts["dur"]) or facts["dur"] <= 0 or
                (facts["kind"] == "music" and not facts["audio"]) or
                (facts["kind"] == "video" and min(facts["w"], facts["h"]) < 1)):
            raise ValueError("Пустая запись")
    except (ValueError, vm.VideoError, OSError) as exc:
        raise ValueError("Проверь формат и длительность материала " + path.name) from exc


def refs(run):
    for i, entry in enumerate(run["body"].get("library", ()), 1):
        yield f"0.{i}", (None, entry)
    for ref, _, packet, entry in run_files.references(run):
        if entry.get("media"):
            yield ref, (packet, entry)
    attempts = run["body"].get("attempts", [])
    if attempts and attempts[-1].get("reuse") and attempts[-1]["step"] == run["position"]:
        for i, entry in enumerate(attempts[-1].get("media", []), 1):
            yield f"r.{i}", (attempts[-1], entry)


def catalog(run):
    return [dict(id=ref, step=0, role="source" if packet is None else "revision",
                 name=entry.get("original", entry["file"]),
                 bytes=entry["size"], path=_PREFIX+ref)
            for ref, (packet, entry) in refs(run) if packet is None or ref.startswith("r.")]


def reference(raw):
    text = str(raw or "").replace("\\", "/")
    return text[len(_PREFIX):] if text.startswith(_PREFIX) else None


def _lookup(store, run, ident, job=None):
    if job and re.fullmatch(r"e\.[0-9a-f]{24}", ident or ""):
        meta = job["meta"]
        item = meta.get("edit_media", {}).get(ident)
        if not item or meta["project_run"]["run"] != run["id"]:
            raise ValueError("Сначала открой доступную версию через video_edit.")
        return job_results.file_inside(run_files.archive_root(run), item["file"]), item
    if not re.fullmatch(r"(?:r|0|[1-9]\d?)\.[1-9]\d{0,2}", ident or ""):
        raise ValueError("Неизвестный номер материала")
    packet, item = dict(refs(run)).get(ident, (None, None))
    if not item or not item.get("media") or not eligible(item["file"]):
        raise ValueError("Материала нет в каталоге этого запуска")
    if packet is None:
        root = run_files.safe_folder(run_files.archive_root(run), "library")
    else:
        root = run_files.packet_root(store, run, packet)
        if not root.is_relative_to(run_files.archive_root(run)):
            raise ValueError("Материал от другого запуска")
    file = job_results.file_inside(root, item["file"])
    return file, item


def _check(file, entry):
    from .studio.assets import digest
    runtime.checkpoint()
    stat = file.stat()
    if (stat.st_nlink != 1 or stat.st_size != entry["size"] or digest(file) != entry["sha256"]):
        raise ValueError("Изменился материал запуска. Повтори выбор после проверки оригинала.")


def check_inputs(store, run, job):
    for ident, expected in job["meta"].get("stage_media", {}).items():
        file, entry = _lookup(store, run, ident, job)
        if expected != entry["sha256"]:
            raise ValueError("Изменилась выбранная версия материала")
        _check(file, entry)


def resolve(store, job, ident):
    from . import jobs, project_runs
    info = job["meta"]["project_run"]
    run = project_runs.fetch(store, info["run"])
    if (run["state"] != "working" or run["jid"] != job["id"]
            or run["position"] != info["position"] or store.cancelled(job["id"])):
        raise ValueError("Этап уже закрыт")
    if ident and ident.startswith("e."):
        job = store.get(job["id"])
    path, entry = _lookup(store, run, ident, job)
    _check(path, entry)
    with store._lock, jobs._db(store.path) as db:
        db.execute("BEGIN IMMEDIATE")
        row = db.execute("""SELECT j.meta FROM jobs j JOIN project_runs r ON r.jid=j.id
            WHERE j.id=? AND r.id=? AND j.status='running' AND j.cancel_requested=0
            AND r.state='working' AND r.position=?""",
            (job["id"], run["id"], info["position"])).fetchone()
        if not row:
            raise ValueError("Доступ к материалам этого этапа закрыт")
        meta = store._meta(row["meta"])
        marked = meta.setdefault("stage_media", {})
        if marked.get(ident) != entry["sha256"]:
            marked[ident] = entry["sha256"]
            db.execute("UPDATE jobs SET meta=? WHERE id=?", (project_runs.dumps(meta), job["id"]))
    return path, entry


@contextmanager
def access(job):
    token = _scope.set((job, {}, {}))
    try:
        yield
    finally:
        _scope.reset(token)


def source(raw, job=None):
    """Return None for ordinary paths. Absolute paths only reuse this call's prior grants."""
    if not isinstance(raw, (Path, str)) or not raw:
        return None
    ident = reference(raw)
    active = _scope.get()
    if ident is None:
        if active and Path(raw) in active[2]:
            return Path(raw)
        return None
    from . import jobs
    job = job or (active[0] if active else None)
    if not job:
        raise ValueError("Для ссылки на медиатеку нужен текущий этап проекта")
    if active and active[0]["id"] != job["id"]:
        raise ValueError("Этап не совпадает с текущим исполнителем")
    if active and ident in active[1]:
        return active[1][ident]
    path, entry = resolve(jobs.store(), job, ident)
    if active:
        active[1][ident] = path
        active[2][path] = entry.get("take") or {}
    return path


def technical(path):
    active = _scope.get()
    return active[2].get(path) if active else None
