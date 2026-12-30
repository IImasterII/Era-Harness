"""Phone views of existing project runs and operations bound to an exact revision."""
from __future__ import annotations

from contextlib import contextmanager, closing
import hashlib
import json
import math
from pathlib import Path
import re
import sqlite3
import time

from era import config, job_results, jobs, project_runs as runs, project_space, run_files, workmode
from . import core, deliveries
from .access import LIFETIME

_ERROR = "Запуск недоступен в этом профиле или проект перемещён."
_STALE = "Версия уже изменилась. Открой актуальную карточку проекта."
_REPLIES = {
    "pause": "Переходы на паузе. Уже начатый этап может доработать.",
    "resume": "Переходы между этапами разрешены.",
    "stop": "Остановка запрошена. Состояние видно в проекте.",
    "accept": "Версия принята.",
    "redo": "Уточнение передано в очередь проекта.",
    "recover": "Этап продолжится из сохранённой сессии.",
    "retry_acceptance": "Проверка передачи выполнена.",
    "answer": "Ответ передан в очередь проекта.",
    "note": "Заметка сохранена у этой версии.",
}


def _member(run, target):
    if run["body"].get("api_target", "") != target:
        raise core.Problem(_ERROR)
    if str(runs.directory(run["id"])) != run["body"]["root"]:
        raise core.Problem(_ERROR)
    path = Path(project_space.database()).resolve()
    deliveries._ordinary(path)
    with closing(sqlite3.connect(path.as_uri() + "?mode=ro", uri=True, timeout=2)) as db:
        row = db.execute("SELECT mode,slug FROM members WHERE book=? AND project=?",
                         (run["book"], run["owner"])).fetchone()
    if not row or (run["body"]["mode"], run["body"]["project"]) != row:
        raise core.Problem(_ERROR)
    mode, slug = workmode.REGISTRY.get(row[0]), row[1]
    if not mode or not slug or Path(slug).name != slug or slug in (".", "..") or ":" in slug:
        raise core.Problem(_ERROR)
    root = workmode.projects_root(mode) / slug
    deliveries._ordinary(root, directory=True)
    deliveries._ordinary(root / "project.json")
    if project_space.identity(root)[0] != run["owner"]:
        raise core.Problem(_ERROR)


def _bound(store, rid):
    if not isinstance(rid, str) or not re.fullmatch(r"run_[a-f0-9]{16}", rid):
        raise core.Problem(_ERROR)
    try:
        run = runs.fetch(store, rid)
        _member(run, jobs.api_target())
        return run
    except (ValueError, KeyError, OSError, sqlite3.Error, RuntimeError):
        raise core.Problem(_ERROR) from None


def _stage(store, run):
    if run["jid"] is None:
        return None
    job = store.get(run["jid"])
    meta = job["meta"]
    stage = meta.get("project_run", {})
    if (stage.get("run") != run["id"] or stage.get("position") != run["position"]
            or meta.get("api_target", "") != run["body"].get("api_target", "")):
        raise core.Problem(_ERROR)
    return job


def _summary(run, job):
    body = run["body"]
    pos, steps = run["position"], body["steps"]
    step = steps[min(pos, len(steps)-1)]
    label = runs.STATES[run["state"]]
    if job and run["state"] == "working":
        label = jobs._STATUS_RU[job["status"]].capitalize()
    if run["paused"]:
        label = "Переходы на паузе"
    return dict(id=run["id"], epoch=run["epoch"], job=run["jid"], state=run["state"], label=label,
                paused=bool(run["paused"]), title=core.clean(body["title"], 140),
                profile=(job["meta"] if job else body).get("profile", ""),
                policy=body["policy"], position=pos, count=len(steps), role=step["mode"],
                task=core.clean(step["task"], project_space.STEP_LIMIT), updated=run["updated"],
                message=core.clean(body.get("message"), 440), status=job["status"] if job else "",
                progress=core.clean(job["progress"], 160) if job and run["state"] == "working" else "")


def recent():
    if not (Path(config.STATE_DIR)/"agent.sqlite3").is_file():
        return []
    store, target = jobs.store(), jobs.api_target()
    with jobs._db(store.path) as db:
        rows = db.execute("""SELECT * FROM project_runs ORDER BY
            (state NOT IN ('done','stopped')) DESC, updated DESC LIMIT 80""").fetchall()
    result = []
    for item in rows:
        try:
            run = runs._row(item)
            _member(run, target)
            result.append(_summary(run, _stage(store, run)))
        except (ValueError, KeyError, OSError, sqlite3.Error, RuntimeError):
            continue
        if len(result) == 24:
            break
    return result


def _publications(store, run):
    """A working folder and a failed attempt are never reviewable deliveries."""
    body = run["body"]
    if run["state"] == "review":
        job = _stage(store, run)
        if job["status"] == "completed" and job_results.verdict(job).get("code") == "pass":
            packet = job["meta"].get("published") or {}
            if packet.get("publication_id"):
                yield "review", run["position"], dict(packet, job=job["id"],
                                                        author=job["meta"].get("stage_model", ""))
    for i, packet in reversed(list(enumerate(body["accepted"]))):
        if packet.get("publication_id"):
            yield "accepted", i, packet
    for attempt in reversed(body["attempts"]):
        if not attempt.get("publication_id"):
            continue
        job = store.get(attempt["job"])
        packet = job["meta"].get("published") or {}
        stage = job["meta"].get("project_run") or {}
        if (stage.get("run") == run["id"] and stage.get("position") == attempt["step"]
                and packet.get("publication_id") == attempt["publication_id"]
                and job["status"] == "completed" and job_results.verdict(job).get("code") == "pass"):
            yield "previous", attempt["step"], dict(packet, job=job["id"], author=job["meta"].get("stage_model",""))


def _items(run, packet):
    for i, item in enumerate(packet["files"]):
        p = Path(item["file"])
        if (p.suffix.lower() not in core.READABLE or any(
                job_results.excluded(part) or deliveries._PRIVATE.search(part) for part in p.parts)):
            continue
        # 62 hex digits fit Documents.java's existing delivery allowlist.
        # 32 is used by chat attachments and 63 by APK updates.
        token = run["id"][4:] + deliveries._key(run["id"], packet["publication_id"], i, item["sha256"])[:46]
        yield token, item


def detail(rid):
    store = jobs.store()
    run = _bound(store, rid)
    job = _stage(store, run)
    result = _summary(run, job)
    result.update(publication="", versions=[], steps=[
        dict(role=s["mode"], task=core.clean(s["task"], project_space.STEP_LIMIT)) for s in run["body"]["steps"]])
    if job and run["state"] == "working" and job["status"] == "waiting_user":
        result.update(question=core.clean(job["result"], 12000),
                      questionVersion=jobs.question_version(job["id"], job["updated_at"], job["meta"]))
    for state, step, packet in _publications(store, run):
        publication = packet["publication_id"]
        if state == "review":
            result["publication"] = publication
        metrics = {item["file"]:packet.get("metrics",{}).get(str(i)) for i,item in enumerate(packet["files"])}
        files = [dict(id=t, name=core.clean(Path(f["file"]).name, 150), size=f["size"],
                      **({"metrics":metrics[f["file"]]} if metrics.get(f["file"]) else {}))
                 for t, f in _items(run, packet)]
        notes = [dict(item=n["item"], start=n["start"], end=n["end"], text=core.clean(n["text"], 600))
                 for n in runs.review_notes(run["body"], packet)]
        result["versions"].append(dict(id=publication, state=state, step=step, author=packet.get("author",""),
            summary=core.clean(packet.get("summary"), 1600), files=files, notes=notes,
            total=len(packet["files"])))
    result["actions"] = _actions(result)
    return result


def _actions(row):
    if row["state"] in ("done", "stopping", "stopped"):
        return []
    if row["paused"]:
        return ["resume", "stop"]
    actions = ["pause", "stop"]
    if row["state"] == "review" and row["publication"]:
        actions[:0] = ["accept", "note", "redo"]
    if row["state"] == "blocked":
        actions.insert(0, "redo")
        if row["status"] == "interrupted":
            actions.insert(0, "recover")
        if row["status"] == "completed":
            actions.insert(0, "retry_acceptance")
    if row.get("questionVersion"):
        actions.insert(0, "answer")
    return actions


def open_file(rid, item, *, current=False):
    if not isinstance(item, str) or not re.fullmatch("[0-9a-f]{62}", item):
        raise core.Problem("Проверь выбранный файл проекта.")
    store = jobs.store()
    run = _bound(store, rid)
    for state, _, packet in _publications(store, run):
        if current and state != "review":
            continue
        for token, entry in _items(run, packet):
            if item != token:
                continue
            root = run_files.packet_root(store, run, packet)
            if not root.is_relative_to(run_files.archive_root(run)):
                raise core.Problem(_ERROR)
            path = job_results.file_inside(root, entry["file"])
            info = deliveries._ordinary(path)
            if info.st_size != entry["size"]:
                raise core.Problem(_STALE)
            stream, _ = deliveries._checked(path, info, None, entry["sha256"])
            return path, stream
    raise core.Problem(_STALE)


def receipt(key, operation, signature=None):
    if not isinstance(operation, str) or not re.fullmatch(r"[0-9a-f]{32}", operation):
        raise core.Problem("Нет номера запроса.")
    with jobs._db(jobs.store().path) as db:
        row = db.execute("""SELECT request,result FROM project_receipts WHERE device=? AND operation=?
                            AND created>?""", (key, operation, time.time()-LIFETIME)).fetchone()
    if row and signature and row["request"] != signature:
        raise core.Problem("Этот номер уже использован для другого действия.")
    return json.loads(row["result"]) if row else None


def _note(run, payload, text):
    if not text or len(text) > 600:
        raise core.Problem("Для заметки нужно от 1 до 600 знаков.")
    start, end = payload.get("start"), payload.get("end")
    if (not all(type(v) in (int, float) and 0 <= v <= 86400 and math.isfinite(v) for v in (start, end))
            or end < start):
        raise core.Problem("Проверь начало и конец отрывка.")
    from era import videomake as vm
    item = payload.get("item")
    path, handle = open_file(run["id"], item, current=True)
    with handle:
        if path.suffix.casefold() not in vm.VIDEO_EXT | vm.AUDIO_EXT:
            raise core.Problem("Время можно указать у видео или аудио.")
        length = vm.probe(path)["dur"]
        if not (0 <= start <= end <= length + .04):
            raise core.Problem("Секунды должны находиться в пределах записи.")
    notes = run["body"].setdefault("notes", [])
    if sum(n["publication"] == payload["publication"] for n in notes) >= 40:
        raise core.Problem("У этой версии уже 40 отметок. Сформулируй общую правку.")
    notes.append(dict(item=item, publication=payload["publication"], name=path.name, text=text,
                      start=round(start, 3), end=round(end, 3), created=time.time()))


def _feedback(run, payload, text):
    if payload.get("includeNotes") is True:
        notes = runs.review_notes(run["body"], {"publication_id": payload.get("publication")})
        selected = payload.get("notes")
        if selected is not None:
            if not isinstance(selected, list) or not all(type(i) is int and 0 <= i < len(notes) for i in selected):
                raise core.Problem(_STALE)
            notes = [n for i, n in enumerate(notes) if i in selected]
        for n in notes:
            text += f"\n{n['name']}, {n['start']:g}–{n['end']:g} с — {n['text']}"
    text = text.strip()
    if not 1 <= len(text) <= 1200:
        raise core.Problem("Нужна правка с учётом выбранных заметок от 1 до 1200 знаков.")
    return dict(epoch=run["epoch"], reuse=payload.get("reuse") is True, feedback=text)


def perform(access, secret, payload):
    """Hash/copy without holding the access lock. Recheck device, job and epoch at commit."""
    if not isinstance(payload, dict):
        raise core.Problem("Проверь команду проекта.")
    operation = payload.get("id")
    action = payload.get("command")
    if not isinstance(action, str) or action not in _REPLIES:
        raise core.Problem("Действие не поддерживается в проекте.")
    signature = hashlib.sha256(json.dumps(payload, sort_keys=True, ensure_ascii=True,
                                          separators=(",", ":")).encode()).hexdigest()
    with access.lock:
        state, key = access.check(secret)
        version = access.version
        if state != "ok":
            raise core.Problem("Подключи телефон заново.")
        if answer := receipt(key, operation, signature):
            return answer
        if not access.live:
            raise core.Problem("На компьютере включён режим просмотра.")
    store = jobs.store()
    run = _bound(store, payload.get("run"))
    current = detail(run["id"])
    if (type(payload.get("epoch")) is not int or payload["epoch"] != run["epoch"]
            or payload["epoch"] != current["epoch"] or payload.get("job") != run["jid"]
            or payload.get("publication") != current["publication"] or action not in current["actions"]):
        raise core.Problem(_STALE)
    target = run["body"].get("api_target", "")
    if payload.get("target", "") != target:
        raise core.Problem("Профиль модели изменился. Обнови данные на телефоне.")
    if target and action not in ("pause","stop","note") and payload.get("confirmed") is not True:
        raise core.Problem("Подтверди отправку внешней модели.")
    text = payload.get("text", "")
    if not isinstance(text, str) or len(text) > 12000:
        raise core.Problem("Проверь длину текста.")
    text = text.strip()
    answer = dict(run=run["id"], operation=operation, message=_REPLIES[action])
    version_id = current["publication"]

    def record(db):
        # Called within the exact transaction performing the stage or question transition.
        row = db.execute("""SELECT r.epoch,r.jid,r.state,r.owner,r.book,j.meta FROM project_runs r
                            LEFT JOIN jobs j ON j.id=r.jid WHERE r.id=?""", (run["id"],)).fetchone()
        if not row or any(row[k] != run[k] for k in ("epoch", "jid", "state", "owner", "book")):
            raise core.Problem(_STALE)
        if version_id and (store._meta(row["meta"]).get("published") or {}).get("publication_id") != version_id:
            raise core.Problem(_STALE)
        now = time.time()
        db.execute("DELETE FROM project_receipts WHERE created<=?", (now-LIFETIME,))
        db.execute("INSERT INTO project_receipts VALUES(?,?,?,?,?)",
                   (key, operation, now, signature, runs.dumps(answer)))

    @contextmanager
    def authorize():
        with access.lock:
            if (access.version != version or not access.live or access.check(secret) != ("ok", key)):
                raise core.Problem("Доступ изменён. Проверь подключение телефона.")
            _member(run, jobs.api_target())
            yield record

    try:
        if action == "answer":
            question = payload.get("questionVersion")
            if not question or question != current.get("questionVersion") or not text:
                raise core.Problem("Проверь актуальный вопрос и введи ответ.")
            store.answer(run["jid"], text, expected_question=question, authorize=authorize)
        elif action == "note":
            _note(run, payload, text)
            runs.change(store, run, "review", jid=run["jid"], authorize=authorize)
        else:
            args = _feedback(run, payload, text) if action == "redo" else dict(epoch=run["epoch"])
            runs.command(store, run, action, args, authorize=authorize)
    except (ValueError, KeyError, OSError, RuntimeError, sqlite3.Error) as exc:
        if access.check(secret) == ("ok", key) and (previous := receipt(key, operation, signature)):
            return previous
        if isinstance(exc, core.Problem):
            raise
        if isinstance(exc, (ValueError, jobs.StaleQuestion)):
            raise core.Problem(core.clean(str(exc), 320) or _STALE) from None
        raise core.Problem("Не удалось изменить проект. Проверь доступ к файлам и свободное место.") from None
    return answer
