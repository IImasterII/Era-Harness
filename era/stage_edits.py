"""Reopen an exact project edit without regenerating, overwriting or copying its takes."""
from __future__ import annotations

import copy
import hashlib
import json
from pathlib import Path

from . import job_results, jobs, project_runs, run_media, runtime, videomake as vm
from .studio.assets import digest

VERSION = 1


def _paths(timeline, convert):
    """Only actual source slots. Captions, SRT cue text and notes are never paths."""
    def path(row, key, skip=()):
        raw = row.get(key)
        if isinstance(raw, str) and raw and raw not in skip:
            row[key] = convert(raw, key)

    def inset(row):
        if isinstance(row.get("pip"), dict):
            path(row["pip"], "src", ("host",))
        else:
            path(row, "pip", ("host",))

    tl = copy.deepcopy(timeline)
    path(tl, "music", ("none",))
    path(tl, "soundtrack")
    path(tl, "narration")
    path(tl, "cues")
    inset(tl)
    for scene in tl["scenes"]:
        path(scene, "src")
        path(scene, "audio")
        inset(scene)
        def sound(value):
            row = value if isinstance(value, dict) else {"sound": value}
            path(row, "sound", ("air", "tap", "tick", "rise", "none"))
            return row if isinstance(value, dict) else row["sound"]
        if "sfx" in scene:
            fx = scene["sfx"]
            scene["sfx"] = [sound(v) for v in fx] if isinstance(fx, list) else sound(fx)
    return tl


def capture(w, timeline, roots, *, resolve=None):
    """Resolve in the renderer's search order. Save relative paths only inside the sealed receipt."""
    folder = project_runs.stage_folder(w.job).parent
    assets, known = {}, {}

    def visit(raw, field):
        runtime.checkpoint()
        path = resolve(raw) if resolve else vm.resolve(raw, roots)
        if path in known:
            return known[path]
        if not path.is_relative_to(folder):
            raise ValueError("Файл за пределами запуска")
        name = path.relative_to(folder).as_posix()
        if job_results.file_inside(folder, name) != path or path.stat().st_nlink != 1:
            raise ValueError("Проверка источника не прошла")
        if field == "cues":
            if path.suffix.casefold() not in (".srt", ".vtt", ".json"):
                raise ValueError("Для cues нужна разметка SRT, VTT или JSON")
        elif not run_media.eligible(path):
            raise ValueError("Укажи медиафайл в поле " + field)
        sha = digest(path)
        ident = "e." + hashlib.sha256((name + "\0" + sha).encode()).hexdigest()[:24]
        item = dict(file=name, size=path.stat().st_size, sha256=sha)
        if take := run_media.technical(path):
            item["take"] = take
        else:
            run_media.metadata(path, item)
        assets[ident] = item
        known[path] = "@media/" + ident
        return known[path]

    portable = _paths(timeline, visit)
    return dict(version=VERSION, timeline=portable, sources=assets)


def check_sources(job, edit):
    root = project_runs.stage_folder(job).parent
    for item in edit["sources"].values():
        run_media._check(job_results.file_inside(root, item["file"]), item)


def changes(before, after):
    """Compare two portable timelines by position, including moves and removed fields."""
    def diff(old, new):
        rows = {}
        for k in sorted(old.keys() | new.keys()):
            if k == "scenes" or (k in old and k in new and old[k] == new[k]):
                continue
            # Do not feed freeform captions or filenames back as trusted verifier instructions.
            if k in ("music_volume", "original_volume", "duration", "take", "length", "at"):
                rows[k] = [old.get(k), new.get(k)]
            else:
                rows[k] = "добавлено" if k not in old else "удалено" if k not in new else "изменено"
        return rows

    left, right = before["scenes"], after["scenes"]
    delta = []
    for i in range(max(len(left), len(right))):
        if i >= len(left) or i >= len(right):
            delta.append(dict(n=i+1, action="добавлено" if i >= len(left) else "удалено"))
        elif row := diff(left[i], right[i]):
            delta.append(dict(n=i+1, fields=row))
    return dict(settings=diff(before, after), positions=len(delta), scenes=delta)


def _grant(w, edit):
    """Only dependencies of a verified selected edit become readable in the active job."""
    store = jobs.store()
    with store._lock, jobs._db(store.path) as db:
        db.execute("BEGIN IMMEDIATE")
        row = db.execute("""SELECT j.meta FROM jobs j JOIN project_runs r ON j.id=r.jid
            WHERE j.id=? AND r.id=? AND j.status='running' AND j.cancel_requested=0
            AND r.state='working'""", (w.job["id"], w.job["meta"]["project_run"]["run"])).fetchone()
        if not row:
            raise ValueError("Исполнитель уже не владеет этапом.")
        meta = store._meta(row["meta"])
        known = meta.setdefault("edit_media", {})
        for ident, item in edit["sources"].items():
            if ident in known and known[ident] != item:
                raise ValueError("У двух материалов совпал номер. Открой новую версию.")
            known[ident] = item
        db.execute("UPDATE jobs SET meta=? WHERE id=?", (project_runs.dumps(meta), w.job["id"]))


def _open(w, path):
    from .stage_video import receipt
    if not isinstance(path, str):
        raise ValueError("Укажи path собранного MP4.")
    src = w.source(path)
    if src.suffix.casefold() != ".mp4":
        raise ValueError("Нужен смонтированный MP4.")
    store = jobs.store()
    job = store.get(w.job["id"])
    run = project_runs.fetch(store, job["meta"]["project_run"]["run"])
    ident = run_media.reference(path)
    if ident is None and src.is_relative_to(w.project):
        filename = src.relative_to(w.project).as_posix()
        sha = digest(src)
    else:
        packet, item = dict(run_media.refs(run)).get(ident, (None, None))
        if not packet or not item or not packet.get("publication_id"):
            raise ValueError("Открой предыдущий результат через stage_import. Потребуется приёмка или передача для правки.")
        job = store.get(packet["job"])
        published = job["meta"].get("published", {})
        if (job["meta"]["project_run"]["run"] != run["id"]
                or packet["publication_id"] != published.get("publication_id")
                or item not in published.get("files", [])):
            raise ValueError("Переданная версия изменилась.")
        filename, sha = item["file"], item["sha256"]
    data = receipt(job, filename, sha)
    if data.get("version") != VERSION:
        raise ValueError("Сохранённой схемы монтажа нет. Этот файл можно использовать целиком или взять отрывок.")
    _grant(w, data)
    return data


def _update(row, changes, allowed):
    if not isinstance(changes, dict) or changes.keys() - set(allowed):
        raise ValueError("Изменяй только известные поля монтажа.")
    for key, value in changes.items():
        if value is None:
            row.pop(key, None)
        else:
            row[key] = value


def revise(w, args):
    from .stage_video import _FIELDS, _SCENE, _make

    data = _open(w, args["path"])
    tl = copy.deepcopy(data["timeline"])
    base = data["sha256"]
    scenes = tl["scenes"]
    settings = {k: v for k, v in tl.items() if k not in ("scenes", "direction")}
    if args.get("action", "inspect") == "inspect":
        offset = args.get("offset", 0)
        if type(offset) is not int or not 0 <= offset < len(scenes):
            raise ValueError("offset отсчитывается от нуля, в пределах списка сцен.")
        end = min(len(scenes), offset + 10)
        rows = [dict(n=i+1, scene=scenes[i], timing=data["timing"][i]) for i in range(offset, end)]
        used = json.dumps([rows,settings,data.get("mix")], ensure_ascii=False)
        return dict(base=base, settings=settings, count=len(scenes), scenes=rows,
                    mix=data.get("mix"), output=data.get("output"),
                    next=end if end < len(scenes) else None,
                    sources=[dict(path="@media/"+i, name=Path(a["file"]).name, sha256=a["sha256"])
                             for i,a in data["sources"].items() if i in used])
    if args.get("action") != "render":
        raise ValueError("Выбери inspect или render.")
    if args.get("base") != base:
        raise ValueError("Сначала прочитай текущий монтаж через inspect и передай его base.")
    _update(tl, args.get("settings", {}), set(_FIELDS)-{"scenes"})
    seen = set()
    patches = args.get("changes", [])
    if not isinstance(patches, list):
        raise ValueError("changes должен быть списком изменений.")
    for patch in patches:
        if not isinstance(patch, dict) or patch.keys() != {"n","set"}:
            raise ValueError("Для каждой правки нужны n и set.")
        n = patch["n"]
        if type(n) is not int or not 1 <= n <= len(scenes) or n in seen:
            raise ValueError("Номера сцен с единицы, без повторов.")
        seen.add(n)
        _update(scenes[n-1], patch["set"], _SCENE)
    if "order" in args:
        order = args["order"]
        if not isinstance(order, list) or not 1 <= len(order) <= vm.MAX_SCENES or not all(
                type(i) is int and 1 <= i <= len(scenes) for i in order):
            raise ValueError("В order укажи номера сцен исходного монтажа в нужном порядке.")
        tl["scenes"] = [copy.deepcopy(scenes[i-1]) for i in order]
    if args.get("mix_changes") or args.get("mix_settings"):
        from . import stage_mix
        tl["soundtrack"] = stage_mix.replace_tracks(w, data, args)
    tl.pop("direction", None)
    result = _make(w, dict(timeline=tl, name=args.get("name"), draft=args.get("draft", False)),
                   previous=data, prior_path=args["path"])
    return result
