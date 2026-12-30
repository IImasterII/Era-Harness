"""Persistent, opt-in serial queue on the existing SQLite job ledger."""
from __future__ import annotations

import json
import math
import threading
import time
from datetime import datetime

from . import jobs


# The GUI's queue watcher and model selector share this short reservation.
# Never hold it for model loading or while a worker is doing its work.
dispatch_lock = threading.RLock()


def pause(store, value=None):
    with store._lock,jobs._db(store.path) as conn:
        if value is not None:
            conn.execute("BEGIN IMMEDIATE")
            conn.execute("INSERT OR REPLACE INTO dispatch_control(id,paused) VALUES(1,?)",(int(bool(value)),))
        return paused(conn)


def paused(conn):
    value=conn.execute("SELECT paused FROM dispatch_control WHERE id=1").fetchone()
    return bool(value and value[0])


def options(store, params):
    params = params or {}
    after = str(params.get("after") or "")
    if after:
        parent = store.get(after)
        if parent.get("parent_id"):
            raise ValueError("Укажи самостоятельную задачу")
    due = float(params.get("due") or 0)
    if not math.isfinite(due) or not 0 <= due <= 4102444800:
        raise ValueError("Дата запуска вне диапазона")
    if params.get("approval") and (not after or parent["kind"]=="render"):
        raise ValueError("Для ручной приёмки выбери предыдущую задачу или смену")
    return dict(after=after, due=due, hold=bool(params.get("hold")),
                approval=bool(params.get("approval")),
                priority=max(0,min(2,int(params.get("priority",1)))))


def state(job):
    if job["status"]=="queued" and not job.get("pid") and not job.get("cancel_requested"):
        return job.get("meta",{}).get("dispatch")


def rank(job):
    q = state(job)
    return (-q["priority"], job["created_at"], job["id"])


def ready(conn, q, now, jid=None):
    if q.get("run"):
        from era.project_runs import dispatchable
        if not dispatchable(conn,q["run"],jid):
            return False
    if q["hold"] or q["due"] > now:
        return False
    if q["after"]:
        row = conn.execute("SELECT status,meta FROM jobs WHERE id=?", (q["after"],)).fetchone()
        return bool(row and row["status"]=="completed" and
                    (not q.get("approval") or jobs.JobStore._meta(row["meta"]).get("owner_decision")=="accepted"))
    return True


def next_id(conn):
    if paused(conn):
        return None
    # Re-evaluated by start() under BEGIN IMMEDIATE so multiple watchers cannot claim two jobs.
    if conn.execute("""SELECT 1 FROM jobs WHERE parent_id IS NULL AND
                (status='running' OR (status='queued' AND pid IS NOT NULL)) LIMIT 1""").fetchone():
        return None
    now = time.time()
    waiting = [jobs.JobStore._row(row) for row in conn.execute(
        "SELECT * FROM jobs WHERE parent_id IS NULL AND status='queued' AND pid IS NULL AND cancel_requested=0")]
    if not waiting:
        return None
    target = jobs.api_target()
    best = min((j for j in waiting if state(j)
                and not jobs.target_error(j["kind"], j["meta"], target)
                and ready(conn,state(j),now,j["id"])), key=rank, default=None)
    return best["id"] if best else None


def tick(store):
    from . import backends
    with dispatch_lock:
        if not backends.busy():
            _dispatch(store)


def _dispatch(store):
    with jobs._db(store.path) as conn:
        jid = next_id(conn)
    if not jid:
        return
    try:
        store.start(jid, dispatch=True)
    except (ValueError, KeyError):
        return  # cancelled, changed, or claimed elsewhere
    except OSError as exc:
        with store._lock, jobs._db(store.path) as conn:
            now = time.time()
            conn.execute("""UPDATE jobs SET status='failed',finished_at=?,updated_at=?,error=?
                            WHERE id=? AND pid IS NULL AND status='queued' AND cancel_requested=0""",
                         (now, now, str(exc)[:800], jid))


def continuation(job, *, from_phone=True):
    """A handset may only retry its ordinary, unfinished jobs. Cancellation stands."""
    if not job or job["kind"] != "agent" or job.get("pid") or job.get("parent_id"):
        return ""
    if job["status"] not in ("incomplete", "interrupted", "failed") and (
            from_phone or job["status"] != "cancelled"):
        return ""
    if from_phone and (not job["meta"].get("phone") or job.get("cancel_requested")):
        return ""
    if job["meta"].get("project_run") or not job["meta"].get("dispatch"):
        return ""
    seq = (job["meta"].get("delivery") or {}).get("seq", 0)
    return f"{job['id']}:{job['status']}:{job['updated_at']}:{seq}"


def resume_from_phone(store, jid, version):
    resume_scheduled(store, jid, version, from_phone=True)


def resume_scheduled(store, jid, version, *, from_phone=False):
    """Requeue, never spawn here. A stale confirmation must not rerun a later attempt."""
    with store._lock, jobs._db(store.path) as conn:
        conn.execute("BEGIN IMMEDIATE")
        row = conn.execute("SELECT * FROM jobs WHERE id=?", (jid,)).fetchone()
        job = store._row(row) if row else None
        if not version or version != continuation(job, from_phone=from_phone):
            raise ValueError("Задача уже изменилась. Проверь карточку перед продолжением.")
        if reason := jobs.target_error(job["kind"], job["meta"], jobs.api_target()):
            raise ValueError(reason)
        if conn.execute("SELECT 1 FROM jobs WHERE parent_id=? AND status IN ('queued','running','waiting_user')",
                        (jid,)).fetchone():
            raise ValueError("В задаче ещё есть незавершённые поручения. Проверь их на ПК.")
        job["meta"]["dispatch"].update(resume_job=True, hold=False)
        conn.execute("""UPDATE jobs SET status='queued', updated_at=?, finished_at=NULL, cancel_requested=0,
                     progress='Продолжу с сохранённого этапа', error='', result='', meta=? WHERE id=?""",
                     (time.time(), json.dumps(job["meta"], ensure_ascii=False), jid))


def change(store, jid, action):
    with store._lock, jobs._db(store.path) as conn:
        conn.execute("BEGIN IMMEDIATE")
        row = conn.execute("SELECT * FROM jobs WHERE id=?", (jid,)).fetchone()
        job = store._row(row) if row else None
        q = state(job) if job else None
        if not q:
            raise ValueError("Задача уже покинула очередь")
        if action=="hold":
            q["hold"] = True
        elif action=="release":
            q["hold"] = False
        elif action=="priority":
            q["priority"] = (q["priority"]+1)%3
        elif action=="detach":
            q["after"] = ""
            q["approval"] = False
        elif action=="due_now":
            q["due"] = 0
        else:
            raise ValueError("Неизвестное действие с очередью")
        conn.execute("UPDATE jobs SET meta=?,updated_at=? WHERE id=?",
                     (json.dumps(job["meta"], ensure_ascii=False), time.time(), jid))


def describe(store, rows):
    pending = sorted((j for j in rows if state(j)), key=rank)
    known = {j["id"]:j for j in rows}
    notes = {}
    target = jobs.api_target() if pending else ""
    for index, j in enumerate(pending):
        q = state(j)
        parts = [("Низкий","Обычный","Высокий")[q["priority"]] + " приоритет"]
        if q.get("run"):
            parts.append("Этап проекта · "+q["run"])
        if q["hold"]:
            parts.append("На паузе")
        delayed = q["due"] > time.time()
        if delayed:
            parts.append(datetime.fromtimestamp(q["due"]).strftime("Не раньше %d.%m в %H:%M"))
        dependency = q["after"]
        blocked = False
        approval=False
        if dependency:
            try:
                parent = known.get(dependency) or store.get(dependency)
                blocked = parent["status"] != "completed"
                if blocked:
                    prefix = "Заблокирована" if parent["status"] in jobs._TERMINAL else "Ждёт"
                    parts.append(f"{prefix} · {parent['prompt'][:50]} ({jobs._STATUS_RU[parent['status']]})")
                elif q.get("approval") and parent["meta"].get("owner_decision")!="accepted":
                    approval=blocked=True
                    parts.append(f"Ждёт приёмки владельцем · {parent['prompt'][:50]}")
            except KeyError:
                blocked = True
                parts.append("Предыдущая задача недоступна")
        if reason := jobs.target_error(j["kind"], j["meta"], target):
            blocked = True
            parts.append(reason)
        notes[j["id"]] = dict(approve=dependency if approval else "",text=" · ".join(parts),hold=q["hold"],blocked=blocked,
                               delayed=delayed, order=index+(100000 if blocked or delayed or q["hold"] else 0))
    return notes


def command(text):
    import re
    compact=text.lower().strip().rstrip(".!?")
    if compact in ("приостанови очередь","поставь очередь на паузу","возобнови очередь","продолжи очередь"):
        hold=compact.startswith(("приостанови","поставь"))
        pause(jobs.store(),hold)
        return ("Очередь на паузе. Запущенные задачи продолжают работу." if hold
                else "Автоматический запуск из очереди возобновлён.")
    match = re.fullmatch(r"(?:поставь|добавь)\s+(?:задачу\s+)?в очередь[\s:—,-]+(.+)",text,re.I|re.S)
    if match:
        prompt = match[1].strip()
        if not prompt:
            return "Какое задание добавить?"
        job = jobs.launch(prompt,meta={"dispatch":options(jobs.store(),{})})
        state_text="Очередь на паузе." if pause(jobs.store()) else "Запущу, когда освободится исполнитель."
        reference = "" if job["meta"].get("phone") else " " + job["id"]
        return f"Задача{reference} принята. {state_text}"
    if text.lower().rstrip(".!?") in ("очередь задач","покажи очередь","что в очереди"):
        store = jobs.store()
        rows = store.list(limit=1000,status="queued",roots_only=True,target=jobs.api_target())
        notes = describe(store,rows)
        prompts = {j["id"]:j["prompt"] for j in rows}
        header="Автозапуск на паузе.\n" if pause(store) else ""
        return header+("\n".join(f"{jid} · {prompts[jid][:90]} — {n['text']}" for jid,n in
                         sorted(notes.items(),key=lambda x:x[1]["order"])) or "Очередь пуста.")
    return None
