"""Фоновые задачи (jobs): реестр, запуск worker-процесса, отмена и статусы.

Голосовой ход не должен жить час. Модель вызывает job_start, получает id и
сразу отвечает пользователю; работа продолжается в отдельном процессе,
переживает перезапуск Эры и пишет прогресс в общий журнал сессии.

Это упрощённый аналог subagent/task-менеджера из deepseek-harness.
"""
from __future__ import annotations

import json
import hashlib
import os
import re
import signal
import sqlite3
import subprocess
import sys
import threading
import time
import uuid
from contextlib import contextmanager, nullcontext
from decimal import Decimal, ROUND_HALF_UP

from era import config

_SCHEMA = """
CREATE TABLE IF NOT EXISTS jobs (
    id TEXT PRIMARY KEY,
    parent_id TEXT,
    kind TEXT NOT NULL DEFAULT 'agent',
    prompt TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT 'queued',
    pid INTEGER,
    created_at REAL NOT NULL,
    updated_at REAL NOT NULL,
    started_at REAL,
    finished_at REAL,
    progress TEXT NOT NULL DEFAULT '',
    result TEXT NOT NULL DEFAULT '',
    error TEXT NOT NULL DEFAULT '',
    session_id TEXT NOT NULL,
    cwd TEXT NOT NULL DEFAULT '',
    depth INTEGER NOT NULL DEFAULT 0,
    cancel_requested INTEGER NOT NULL DEFAULT 0,
    plan_json TEXT NOT NULL DEFAULT '[]',
    meta TEXT NOT NULL DEFAULT '{}'
);
CREATE TABLE IF NOT EXISTS dispatch_control (
    id INTEGER PRIMARY KEY CHECK(id=1), paused INTEGER NOT NULL DEFAULT 0
);
CREATE INDEX IF NOT EXISTS idx_jobs_updated ON jobs(updated_at DESC);
"""

_TERMINAL = {"completed", "incomplete", "failed", "cancelled", "interrupted"}


class StaleQuestion(ValueError):
    """The caller is answering a question that is no longer current."""


def question_version(job_id: str, updated_at: float, meta: dict) -> str:
    # Older waiting jobs have no per-question identifier.
    token = meta.get("question_version")
    return token if isinstance(token, str) and token else f"{job_id}:{updated_at}"


def _connect(path: str) -> sqlite3.Connection:
    conn = sqlite3.connect(path, timeout=30)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA busy_timeout=30000")
    return conn


@contextmanager
def _db(path: str):
    conn = _connect(path)
    try:
        yield conn
        conn.commit()
    finally:
        conn.close()


def api_target(cfg: dict | None = None) -> str:
    """Отпечаток получателя. Старые задания без него остаются локальными."""
    from era.model_api import target_id

    return target_id((config.load() if cfg is None else cfg).get("brain") or {})


def target_error(kind: str, meta: dict, target: str) -> str:
    """Один допуск для очереди, ручного продолжения и дочернего процесса."""
    if kind == "render":
        return ""
    if meta.get("api_target", "") != target:
        if meta.get("api_target"):
            return "Верните исходный адрес API и модель для этой задачи."
        return "Для локальной задачи выберите локальную модель."
    if target and (meta.get("backend") == "dsh" or kind in ("shift", "improvement")):
        return "Для «Смены», самоулучшения и DeepSeek Harness нужна локальная модель."
    return ""


def _now() -> float:
    return time.time()


def _acknowledge_stop(conn, job_id: str) -> None:
    """Release a stopped sequence only after the stage has acknowledged cancellation."""
    conn.execute("""UPDATE project_runs SET state='stopped',epoch=epoch+1,updated=?
                    WHERE state='stopping' AND jid=? AND EXISTS (
                    SELECT 1 FROM jobs WHERE id=? AND status='cancelled' AND pid IS NULL)""",
                 (_now(), job_id, job_id))


def normalize_cwd(cwd: str | None, root: str | None = None) -> str:
    """Абсолютная рабочая папка задачи внутри рабочей папки Эры.

    Модель часто передаёт «site-voice» вместо полного пути; раньше worker
    трактовал его относительно каталога Era и писал файлы не туда. Теперь
    относительный путь считается от workdir, а выход наружу запрещён.
    """
    base = os.path.realpath(root or config.workdir())
    raw = str(cwd or "").strip() or base
    raw = os.path.expandvars(os.path.expanduser(raw))
    target = raw if os.path.isabs(raw) else os.path.join(base, raw)
    target = os.path.realpath(target)
    try:
        inside = os.path.commonpath([os.path.normcase(base),
                                     os.path.normcase(target)]) == os.path.normcase(base)
    except ValueError:
        inside = False
    if not inside:
        raise ValueError(f"рабочая папка задачи вне рабочей папки Эры: {cwd}")
    return target


class JobStore:
    def __init__(self, path: str | None = None) -> None:
        self.path = path or config.path_in_data("state", "agent.sqlite3")
        os.makedirs(os.path.dirname(self.path), exist_ok=True)
        self._lock = threading.RLock()
        with self._lock, _db(self.path) as conn:
            conn.executescript(_SCHEMA)
            from era.project_runs import _SCHEMA as run_schema
            conn.executescript(run_schema)

    # ---------- CRUD ----------
    def create(self, prompt: str, *, kind: str = "agent", parent_id: str | None = None,
               cwd: str | None = None, depth: int = 0, meta: dict | None = None) -> dict:
        from era import runtime
        from era.session import store as session_store

        runtime.checkpoint()
        jid = "job_" + uuid.uuid4().hex[:12]
        cfg = config.load()
        target = api_target(cfg) if kind != "render" else ""
        meta = {"backend": (cfg.get("agent") or {}).get("backend", "native"), **(meta or {})}
        if target:
            meta.setdefault("api_target", target)
        if reason := target_error(kind, meta, target):
            raise ValueError(reason)
        if not target:
            meta.pop("api_target", None)
        if parent_id and kind != "render":
            parent = self.get(parent_id)
            if reason := target_error(parent["kind"], parent["meta"], target):
                raise ValueError(reason)
            cwd = cwd or parent["cwd"]
        # An ordinary root job gets its own directory regardless of model.
        # Subtasks still inherit the parent, and explicit paths are respected.
        if not str(cwd or "").strip() and (kind == "agent" or target or meta["backend"] == "dsh"):
            cwd = jid
        work_cwd = normalize_cwd(cwd)
        os.makedirs(work_cwd, exist_ok=True)
        sid = session_store().create(
            title=prompt[:120], meta={"job_id": jid, "kind": kind}).id
        now = _now()
        with self._lock, _db(self.path) as conn:
            conn.execute("BEGIN IMMEDIATE")
            runtime.checkpoint()
            if parent_id and conn.execute(
                    "SELECT 1 FROM jobs WHERE id=? AND (cancel_requested=1 OR status='cancelled')",
                    (parent_id,)).fetchone():
                raise runtime.Cancelled("Родительская задача остановлена")
            conn.execute(
                "INSERT INTO jobs(id, parent_id, kind, prompt, status, created_at, "
                "updated_at, session_id, cwd, depth, meta) "
                "VALUES (?, ?, ?, ?, 'queued', ?, ?, ?, ?, ?, ?)",
                (jid, parent_id, kind, prompt, now, now, sid,
                 work_cwd, int(depth),
                 json.dumps(meta, ensure_ascii=False)))
            if meta.get("project_run"):
                from era.project_runs import claim
                claim(conn,meta["project_run"],jid)
            elif not parent_id and (linked := runtime.turn_jobs.get()):
                linked.created(self, jid)
        return self.get(jid)

    def get(self, job_id: str) -> dict:
        with self._lock, _db(self.path) as conn:
            row = conn.execute("SELECT * FROM jobs WHERE id=?", (job_id,)).fetchone()
        if row is None:
            raise KeyError(f"задача не найдена: {job_id}")
        return self._row(row)

    def list(self, limit: int = 20, status: str | None = None,
             roots_only: bool = False, *, target: str | None = None,
             statuses=(), parent_id: str | None = None) -> list[dict]:
        sql = "SELECT * FROM jobs"
        where, args = [], []
        if status:
            where.append("status=?")
            args.append(status)
        if statuses:
            where.append("status IN (" + ",".join("?" for _ in statuses) + ")")
            args.extend(statuses)
        if parent_id:
            where.append("parent_id=?")
            args.append(parent_id)
        if roots_only:
            where.append("parent_id IS NULL")
        # Панель владельца видит всё. Модель получает только свою историю.
        if target is not None:
            where.append("COALESCE(json_extract(meta, '$.api_target'), '')=?")
            args.append(target)
        if where:
            sql += " WHERE " + " AND ".join(where)
        sql += " ORDER BY updated_at DESC LIMIT ?"
        args.append(max(1, int(limit)))
        with self._lock, _db(self.path) as conn:
            rows = conn.execute(sql, args).fetchall()
        return [self._row(r) for r in rows]

    def matching_task(self, task: str, preset: str, cwd: str, parent: str | None, target: str):
        """Resolve full instruction + execution scope before treating a call as a retry."""
        if parent and not cwd:
            cwd = self.get(parent)["cwd"]
        directory = os.path.normcase(normalize_cwd(cwd)) if cwd else None
        with self._lock, _db(self.path) as conn:
            rows = conn.execute("""SELECT * FROM jobs WHERE kind='agent' AND parent_id IS ?
                          AND status IN ('queued','running','waiting_user') AND prompt=?
                          AND COALESCE(json_extract(meta, '$.api_target'),'')=?
                          ORDER BY created_at DESC""", (parent, task, target)).fetchall()
        for row in rows:
            meta = self._meta(row["meta"])
            if meta.get("project_run") or meta.get("preset", "builder") != preset:
                continue
            # Root jobs with no explicitly chosen directory get a folder named after their id.
            expected = directory or os.path.normcase(normalize_cwd(row["id"]))
            if os.path.normcase(row["cwd"]) == expected:
                return self._row(row)
        return None

    def latest(self, roots_only: bool = True) -> dict | None:
        rows = self.list(limit=1, roots_only=roots_only)
        return rows[0] if rows else None

    @staticmethod
    def _row(row: sqlite3.Row) -> dict:
        out = dict(row)
        try:
            out["meta"] = json.loads(out.get("meta") or "{}")
        except ValueError:
            out["meta"] = {}
        try:
            out["plan"] = json.loads(out.get("plan_json") or "[]")
        except ValueError:
            out["plan"] = []
        return out

    # ---------- transitions ----------
    def mark_running(self, job_id: str, pid: int | None = None,
                     launcher_pid: int | None = None) -> bool:
        now = _now()
        pid = pid if pid is not None else os.getpid()
        with self._lock, _db(self.path) as conn:
            changed = conn.execute(
                "UPDATE jobs SET status='running', pid=?, started_at=COALESCE(started_at, ?), "
                "updated_at=?, error='' WHERE id=? AND status='queued' "
                "AND cancel_requested=0 AND (pid IS NULL OR pid IN (?, ?))",
                (pid, now, now, job_id, pid, launcher_pid)).rowcount
        return bool(changed)

    def touch(self, job_id: str, progress: str | None = None) -> None:
        with self._lock, _db(self.path) as conn:
            if progress is None:
                conn.execute("UPDATE jobs SET updated_at=? WHERE id=? AND cancel_requested=0", (_now(), job_id))
            else:
                conn.execute("UPDATE jobs SET updated_at=?, progress=? WHERE id=? AND cancel_requested=0",
                             (_now(), progress[:500], job_id))

    def set_progress(self, job_id: str, progress: str) -> None:
        self.touch(job_id, progress)

    def set_plan(self, job_id: str, items: list) -> None:
        with self._lock, _db(self.path) as conn:
            conn.execute(
                "UPDATE jobs SET plan_json=?, updated_at=? WHERE id=?",
                (json.dumps(items, ensure_ascii=False), _now(), job_id))

    def get_meta(self, job_id: str) -> dict:
        """Служебные данные задачи: реестр этапов, базовый размер тестов, границы."""
        with self._lock, _db(self.path) as conn:
            row = conn.execute("SELECT meta FROM jobs WHERE id=?", (job_id,)).fetchone()
        if not row:
            return {}
        return self._meta(row["meta"])

    def set_meta(self, job_id: str, key: str, value) -> None:
        """Одна запись в meta задачи; чтение-изменение-запись под блокировкой store."""
        with self._lock, _db(self.path) as conn:
            row = conn.execute("SELECT meta FROM jobs WHERE id=?", (job_id,)).fetchone()
            if not row:
                return
            meta = self._meta(row["meta"])
            meta[key] = value
            conn.execute("UPDATE jobs SET meta=?, updated_at=? WHERE id=?",
                         (json.dumps(meta, ensure_ascii=False), _now(), job_id))

    @staticmethod
    def _meta(raw) -> dict:
        try:
            data = json.loads(raw or "{}")
        except (ValueError, TypeError):
            return {}
        return data if isinstance(data, dict) else {}

    def ask(self, job_id: str, question: str, *, unless_cancelled: bool = False) -> bool:
        """Park a worker until the owner answers; the question is durable."""
        question = question.strip()
        if not question:
            raise ValueError("пустой вопрос")
        with self._lock, _db(self.path) as conn:
            conn.execute("BEGIN IMMEDIATE")
            row = conn.execute("SELECT status, meta FROM jobs WHERE id=?", (job_id,)).fetchone()
            if not row or row["status"] in _TERMINAL:
                return False
            meta = self._meta(row["meta"])
            stage = meta.get("project_run")
            if stage and not conn.execute(
                    "SELECT 1 FROM project_runs WHERE id=? AND jid=? AND state='working'",
                    (stage["run"], job_id)).fetchone():
                # The owner stopped this run while the stage was still working.
                # It can no longer receive an answer through the queue.
                now = _now()
                conn.execute("""UPDATE jobs SET status='cancelled', cancel_requested=1, pid=NULL,
                             progress='', result=?, finished_at=?, updated_at=? WHERE id=?""",
                             ("Последовательность остановлена", now, now, job_id))
                _acknowledge_stop(conn, job_id)
                return False
            # Two successive questions can have identical text, even within one clock tick.
            meta["question_version"] = uuid.uuid4().hex
            changed = conn.execute(
                "UPDATE jobs SET status='waiting_user', progress=?, result=?, meta=?, "
                "updated_at=?, pid=NULL WHERE id=? AND (?=0 OR cancel_requested=0)",
                ("жду ответа пользователя", question[:2000], json.dumps(meta, ensure_ascii=False),
                 _now(), job_id, unless_cancelled)).rowcount
        return bool(changed)

    def answer(self, job_id: str, text: str, *, expected_question: str | None = None,
               authorize=nullcontext) -> int:
        """Save the answer before relaunching so a crash cannot lose it."""
        text = text.strip()
        if not text:
            raise ValueError("пустой ответ")
        with authorize() as record, self._lock, _db(self.path) as conn:
            conn.execute("BEGIN IMMEDIATE")
            if record:
                record(conn)
            row = conn.execute("SELECT status, kind, started_at, updated_at, cancel_requested, meta, result "
                               "FROM jobs WHERE id=?",
                               (job_id,)).fetchone()
            if row is None:
                raise KeyError(job_id)
            meta = json.loads(row["meta"] or "{}")
            if expected_question is not None and (
                    row["status"] != "waiting_user" or row["cancel_requested"]
                    or expected_question != question_version(job_id, row["updated_at"], meta)):
                raise StaleQuestion("Вопрос уже изменился или закрыт. Проверь карточку задачи.")
            if row["status"] != "waiting_user":
                raise ValueError("задача сейчас не ждёт ответа")
            if shift_expired(row):
                raise ValueError("время смены истекло, запусти новую смену")
            if reason := target_error(row["kind"], meta, api_target()):
                raise ValueError(reason)
            if meta.get("project_run"):
                flow=conn.execute("SELECT state,jid FROM project_runs WHERE id=?",
                                  (meta["project_run"]["run"],)).fetchone()
                if not flow or flow["state"]!="working" or flow["jid"]!=job_id:
                    raise ValueError("Последовательность остановлена")
                meta["dispatch"]["resume_stage"]=True
            elif meta.get("dispatch"):
                # Save the continuation intent in the same transaction as
                # the answer. A scheduled job cannot be launched directly.
                meta["dispatch"]["resume_job"] = True
            meta["pending_question"] = {
                "id": question_version(job_id, row["updated_at"], meta),
                "text": str(row["result"] or "")[:4000],
            }
            meta.pop("question_version", None)
            meta["pending_answer"] = text[:12000]
            progress = "Ответ получен. В очереди на продолжение." if meta.get("dispatch") else "Ответ получен. Продолжаю."
            conn.execute("UPDATE jobs SET status='queued', meta=?, result='', progress=?, updated_at=? WHERE id=?",
                         (json.dumps(meta, ensure_ascii=False), progress, _now(), job_id))
        if meta.get("dispatch"):
            return 0  # goes through the serial scheduler, including its pause rules
        try:
            return self.start(job_id, resume=True)
        except OSError as exc:
            # Keep pending_answer for the next resume. No PID will arrive.
            self.finish(job_id, "interrupted", error=f"Не удалось продолжить задачу: {exc}",
                        unless_cancelled=True)
            raise

    def clear_answer(self, job_id: str) -> None:
        with self._lock, _db(self.path) as conn:
            conn.execute("BEGIN IMMEDIATE")
            row = conn.execute("SELECT meta FROM jobs WHERE id=?", (job_id,)).fetchone()
            if row is None:
                return
            meta = json.loads(row["meta"] or "{}")
            meta.pop("pending_answer", None)
            meta.pop("pending_question", None)
            conn.execute("UPDATE jobs SET meta=? WHERE id=?",
                         (json.dumps(meta, ensure_ascii=False), job_id))

    def finish(self, job_id: str, status: str, result: str = "",
               error: str = "", *, unless_cancelled: bool = False) -> bool:
        now = _now()
        with self._lock, _db(self.path) as conn:
            changed = conn.execute(
                "UPDATE jobs SET status=?, result=?, error=?, finished_at=?, "
                "updated_at=?, pid=NULL, progress='' WHERE id=? AND status != 'cancelled' "
                "AND (?=0 OR cancel_requested=0)",
                (status, (result or "")[:12000], (error or "")[:4000],
                 now, now, job_id, unless_cancelled or status != "cancelled")).rowcount
            if changed and status == "cancelled":
                _acknowledge_stop(conn, job_id)
        return bool(changed)

    def request_cancel(self, job_id: str) -> bool:
        with self._lock, _db(self.path) as conn:
            conn.execute("BEGIN IMMEDIATE")
            job = conn.execute("SELECT status,pid,session_id,kind,meta,cancel_requested FROM jobs WHERE id=?",
                               (job_id,)).fetchone()
            if job is None:
                raise KeyError(job_id)
            if job["status"] in _TERMINAL and not (job["kind"] == "shift" and job["status"] == "interrupted"):
                return False
            conn.execute("UPDATE jobs SET cancel_requested=1, updated_at=? WHERE id=? AND cancel_requested=0",
                         (_now(), job_id))
        pid = job["pid"]
        if pid and _is_job_process(pid, job_id):
            if (job["status"] == "running" and
                    (job["kind"] in ("shift", "render") or self._meta(job["meta"]).get("project_run"))):
                return True  # These workers stop the exact tool/Comfy prompt and release their leases.
            _terminate_tree(int(pid))
            # Windows taskkill /F убивает сразу, но дадим ОС секунду
            # освободить процесс; статус ставим только после реальной смерти,
            # иначе UI покажет «отменена», а работа продолжится.
            for _ in range(20):
                if not _pid_alive(int(pid)):
                    break
                time.sleep(0.1)
            if _pid_alive(int(pid)):
                return True
        now = _now()
        with self._lock, _db(self.path) as conn:
            changed = conn.execute(
                "UPDATE jobs SET status='cancelled', result=?, error='', pid=NULL, "
                "updated_at=?, finished_at=? WHERE id=? AND cancel_requested=1 "
                "AND pid IS ? AND status IN ('queued', 'running', 'waiting_user', 'interrupted')",
                ("остановлена пользователем", now, now, job_id, pid)).rowcount
            if changed:
                _acknowledge_stop(conn, job_id)
        if not changed:
            return True
        try:
            from era.session import store as session_store

            sess = session_store().open(job["session_id"])
            sess.append("job/end", status="cancelled",
                        result="остановлена пользователем")
        except Exception:  # noqa: BLE001 — журнал не важнее статуса
            pass
        return True

    def cancelled(self, job_id: str) -> bool:
        with self._lock, _db(self.path) as conn:
            row = conn.execute("SELECT cancel_requested FROM jobs WHERE id=?", (job_id,)).fetchone()
        return row is None or bool(row["cancel_requested"])

    def recover_stale(self, stale_after_s: float = 90.0) -> list[str]:
        """Пометить running-задачи, чей процесс умер, как interrupted."""
        out: list[str] = []
        now = _now()
        with self._lock, _db(self.path) as conn:
            rows = conn.execute("SELECT * FROM jobs WHERE status IN ('running', 'queued')").fetchall()
        for row in rows:
            job = self._row(row)
            pid = job.get("pid")
            if not pid and job["status"] == "queued" and job["meta"].get("dispatch") and not job["cancel_requested"]:
                continue
            stale = now - float(job.get("updated_at") or 0) > stale_after_s
            if pid:
                if (job["cancel_requested"] and (job["kind"] == "render" or job["meta"].get("project_run"))
                        and now - job["updated_at"] > 120 and _is_job_process(pid, job["id"])):
                    # Allow a full Comfy interrupt and GPU restoration before a guarded fallback.
                    # Do not terminate arbitrary PIDs, shared model servers or unrelated workers.
                    from era import strata
                    protected = strata.shared_processes(config.load()["brain"])
                    fresh = self.get(job["id"])
                    if (fresh["pid"] == pid and fresh["cancel_requested"] and fresh["status"] == "running"
                            and _is_job_process(pid, job["id"])):
                        _terminate_tree(pid, shared_server=protected)
                if _pid_alive(int(pid)):
                    if (not job["cancel_requested"] and (not stale or job["kind"] != "shift")) or _is_job_process(
                            int(pid), job["id"], allow_inaccessible=True):
                        continue  # a stale heartbeat alone does not permit a duplicate worker
                stale = True
            if not stale:
                continue
            cancelled = bool(job["cancel_requested"])
            status = "cancelled" if cancelled else "interrupted"
            result = "остановлена пользователем" if cancelled else ""
            error = "" if cancelled else "процесс задачи завершился неожиданно"
            with self._lock, _db(self.path) as conn:
                changed = conn.execute(
                    "UPDATE jobs SET status=?, result=?, error=?, finished_at=?, "
                    "updated_at=?, pid=NULL WHERE id=? AND status=? AND pid IS ? "
                    "AND updated_at=? AND cancel_requested=?",
                    (status, result, error, now, now, job["id"], job["status"],
                     pid, job["updated_at"], job["cancel_requested"])).rowcount
                if changed and cancelled:
                    _acknowledge_stop(conn, job["id"])
            if not changed:
                continue
            try:
                from era.session import store as session_store

                sess = session_store().open(job["session_id"])
                if cancelled:
                    sess.append("job/end", status=status, result=result)
                else:
                    sess.append("job/interrupted", reason="pid died")
            except Exception:  # noqa: BLE001
                pass
            out.append(job["id"])
        return out

    # ---------- process launch ----------
    def start(self, job_id: str, resume: bool = False, *, automatic: bool = False,
              without_deadline: bool = False, dispatch: bool = False) -> int:
        spawn_error = None
        with self._lock, _db(self.path) as conn:
            # Register the child PID before its first write can claim the job.
            conn.execute("BEGIN IMMEDIATE")
            row = conn.execute("SELECT status,pid,cancel_requested,kind,started_at,meta,"
                               "session_id,updated_at "
                               "FROM jobs WHERE id=?",
                               (job_id,)).fetchone()
            if row is None:
                raise KeyError(job_id)
            flow=self._meta(row["meta"]).get("project_run")
            if flow and resume:
                raise ValueError("Для повторного этапа используй «Запуски» в общем плане проекта.")
            if dispatch:
                from .jobqueue import next_id
                if next_id(conn) != job_id:
                    raise ValueError("Очередь уже изменилась")
            elif not row["pid"] and (row["status"] == "queued" or resume and row["kind"] == "agent") and (
                    self._meta(row["meta"]).get("dispatch")):
                raise ValueError("Для запуска используй управление очередью")
            if row["status"] == "waiting_user":
                raise ValueError("сначала ответь на вопрос агента")
            if row["status"] == "completed":
                raise ValueError("задача уже завершена")
            if without_deadline and (not resume or automatic or row["kind"] != "shift"
                                     or row["status"] not in _TERMINAL or not shift_expired(row)):
                raise ValueError("продолжение без срока доступно для смены с истёкшим сроком")
            if row["status"] in {"queued", "running"} and _pid_alive(row["pid"] or 0):
                return int(row["pid"])
            meta = json.loads(row["meta"] or "{}")
            if reason := target_error(row["kind"], meta, api_target()):
                raise ValueError(reason)
            if flow and dispatch and meta["dispatch"].pop("resume_stage",False):
                resume=True
                if not meta["dispatch"].pop("recover_in_place",False):
                    meta.pop("published",None)
            elif dispatch and not flow:
                # pending_answer also covers an accepted answer from older
                # builds which failed between saving and launching.
                resume = bool(meta["dispatch"].pop("resume_job", False) or meta.get("pending_answer") or resume)
            if without_deadline:
                meta["max_minutes"] = None
            elif shift_expired(row):
                raise ValueError("время смены истекло, выбери «Продолжить без срока»")
            if automatic:
                self._prepare_shift_recovery(conn, row, meta)
            elif resume and row["kind"] == "shift":
                meta.pop("recovery_attempts", None)
            if not resume and (row["status"] != "queued" or row["cancel_requested"]):
                raise ValueError("задача уже запускалась")
            if resume:
                meta.pop("owner_decision",None)
                meta.pop("delivery",None)
            try:
                proc = self._spawn(job_id, resume)
            except OSError as exc:
                if not automatic:
                    raise
                spawn_error = exc
                conn.execute("UPDATE jobs SET meta=?, error=?, updated_at=? WHERE id=?",
                             (json.dumps(meta, ensure_ascii=False), str(exc)[:4000], _now(), job_id))
            else:
                conn.execute(
                    "UPDATE jobs SET status='queued', pid=?, cancel_requested=0, "
                    "finished_at=NULL, updated_at=?, error='', result='', progress=?, meta=? WHERE id=?",
                    (proc.pid, _now(), "продолжаю задачу" if resume else "",
                     json.dumps(meta, ensure_ascii=False), job_id))
        if spawn_error is not None:
            raise spawn_error
        return int(proc.pid)

    @staticmethod
    def _prepare_shift_recovery(conn: sqlite3.Connection, row: sqlite3.Row, meta: dict) -> None:
        if row["kind"] != "shift" or row["status"] != "interrupted" or row["cancel_requested"]:
            raise ValueError("автоматическое продолжение недоступно")
        seq = conn.execute(
            "SELECT COALESCE(MAX(seq), 0) FROM events WHERE session_id=? AND "
            "(type IN ('shift/primary', 'shift/audit', 'shift/expand') OR (type='shift/slice' AND "
            "(json_extract(data, '$.changed') OR json_array_length(data, '$.receipts') > 0)))",
            (row["session_id"],)).fetchone()[0]
        attempts = meta.get("recovery_attempts", 0) if meta.get("recovery_seq") == seq else 0
        if attempts >= 2 or (attempts and _now() < row["updated_at"] + 5):
            raise ValueError("ожидание восстановления или повторный сбой на том же этапе")
        meta.update(recovery_seq=seq, recovery_attempts=attempts + 1,
                    auto_restarts=meta.get("auto_restarts", 0) + 1)

    def recover_shifts(self) -> None:
        with self._lock, _db(self.path) as conn:
            rows = conn.execute("SELECT * FROM jobs WHERE kind='shift' AND status IN "
                                "('interrupted', 'waiting_user')").fetchall()
        for row in rows:
            job = self._row(row)
            if shift_expired(job):
                self._close_expired_shift(job)
            elif job["status"] == "interrupted":
                try:
                    self.start(job["id"], resume=True, automatic=True)
                except (OSError, ValueError):
                    continue
            elif job["status"] == "waiting_user" and self._wait_timed_out(job):
                self._close_unanswered_shift(job)

    @staticmethod
    def _wait_timed_out(job: dict) -> bool:
        hours = int((config.load().get("agent") or {}).get("shift_wait_timeout_h", 12))
        return _now() - float(job.get("updated_at") or 0) >= 3600 * hours

    def _close_unanswered_shift(self, job: dict) -> None:
        """Parked forever is not a state: close with the report and the question."""
        from era.session import store as session_store
        from era.shift import Shift

        journal = session_store().open(job["session_id"])
        runner = Shift(job, journal, self, threading.Event())
        reason = "Смена ждала ответ владельца дольше срока и закрылась."
        report = runner.report(runner.checkpoint(), reason)
        reply = report.reply
        if question := str(job.get("result") or "").strip():
            reply += "\n\nБез ответа остался вопрос: " + question
        now = _now()
        with self._lock, _db(self.path) as conn:
            changed = conn.execute(
                "UPDATE jobs SET status='incomplete', finished_at=?, updated_at=?, "
                "progress='', result=?, error=? WHERE id=? AND status='waiting_user' "
                "AND updated_at=? AND cancel_requested=0",
                (now, now, reply[:12000], reason, job["id"], job["updated_at"])).rowcount
        if changed:
            journal.append("job/end", status="incomplete", result=reply[:4000], error=reason)

    def _close_expired_shift(self, job: dict) -> None:
        from era.session import store as session_store
        from era.shift import Shift

        journal = session_store().open(job["session_id"])
        outcome = Shift(job, journal, self, threading.Event()).at_deadline()
        now = _now()
        with self._lock, _db(self.path) as conn:
            changed = conn.execute(
                "UPDATE jobs SET status=?, finished_at=?, updated_at=?, progress='', "
                "result=?, error=? WHERE id=? AND status=? AND updated_at=? AND cancel_requested=0",
                (outcome.status, now, now, outcome.reply[:12000], outcome.reason,
                 job["id"], job["status"], job["updated_at"])).rowcount
        if changed:
            journal.append("job/end", status=outcome.status, result=outcome.reply[:4000],
                           error=outcome.reason)

    def _spawn(self, job_id: str, resume: bool):
        base = config.BASE
        log_dir = config.path_in_data("logs", "jobs")
        os.makedirs(log_dir, exist_ok=True)
        log_path = os.path.join(log_dir, f"{job_id}.log")
        cmd = [sys.executable, "-m", "era.worker", job_id]
        if resume:
            cmd.append("--resume")
        env = dict(os.environ)
        env["PYTHONPATH"] = base + os.pathsep + env.get("PYTHONPATH", "")
        env["PYTHONUNBUFFERED"] = "1"
        # воркер наследует PATH era.exe: без venv команды Harness тоже упирались
        # в WindowsApps-заглушку python (exit=9009). PATH тот же, что у bash-инструмента
        from era.workspace import _subprocess_env

        env["PATH"] = _subprocess_env().get("PATH", env["PATH"])
        log = open(log_path, "a", encoding="utf-8")
        kwargs: dict = {"cwd": base, "env": env, "stdin": subprocess.DEVNULL,
                        "stdout": log, "stderr": subprocess.STDOUT,
                        "close_fds": True}
        if os.name == "nt":
            kwargs["creationflags"] = (
                getattr(subprocess, "DETACHED_PROCESS", 0)
                | getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0))
        else:
            kwargs["start_new_session"] = True
        try:
            return subprocess.Popen(cmd, **kwargs)
        finally:
            log.close()

    def resume(self, job_id: str, *, without_deadline: bool = False) -> int:
        if not without_deadline:
            from . import jobqueue
            job = self.get(job_id)
            if version := jobqueue.continuation(job, from_phone=False):
                jobqueue.resume_scheduled(self, job_id, version)
                return 0
        return self.start(job_id, resume=True, without_deadline=without_deadline)

    def wait(self, job_id: str, timeout_s: float | None = 3600.0,
             poll_s: float = 1.0, on_tick=None) -> dict:
        from era.runtime import sleep

        deadline = float("inf") if timeout_s is None else time.monotonic() + timeout_s
        while True:
            job = self.get(job_id)
            if job["status"] in _TERMINAL or job["status"] == "waiting_user":
                return job
            if time.monotonic() >= deadline:
                return job
            if on_tick is not None:
                try:
                    on_tick(job)
                except Exception:  # noqa: BLE001
                    pass
            sleep(min(poll_s, max(0.0, deadline - time.monotonic())))


# ---------- helpers ----------
def _is_job_process(pid: int, job_id: str, *, allow_inaccessible: bool = False) -> bool:
    import psutil

    try:
        args = psutil.Process(pid).cmdline()
        return ("-m", "era.worker", job_id) in zip(args, args[1:], args[2:])
    except psutil.AccessDenied:
        return allow_inaccessible
    except psutil.NoSuchProcess:
        return False


def _pid_alive(pid: int) -> bool:
    if not pid:
        return False
    import psutil

    try:
        return psutil.Process(pid).status() != psutil.STATUS_ZOMBIE
    except psutil.NoSuchProcess:
        return False
    except (psutil.AccessDenied, OSError):
        return True


def _terminate_tree(pid: int, *, shared_server: str | tuple[str, ...] | None = None) -> None:
    """Убить процесс и всех детей. ThreadPool-потоки Python так не убить,
    поэтому долгие инструменты запускаем отдельными процессами.
    shared_server — пути процессов, которые переживают убийство: модельный
    сервер, поднятый Эрой, общий для всех её процессов."""
    if not pid:
        return
    if shared_server:
        import psutil

        try:
            worker = psutil.Process(pid)
            shared = ({shared_server} if isinstance(shared_server, str) else set(shared_server))
            server_paths = {os.path.normcase(os.path.abspath(path)) for path in shared}
            for child in worker.children():
                try:
                    command = child.cmdline()
                except (psutil.NoSuchProcess, psutil.AccessDenied):
                    continue
                if any(os.path.normcase(arg) in server_paths for arg in command):
                    continue
                _terminate_tree(child.pid)
            worker.kill()
        except (psutil.NoSuchProcess, psutil.AccessDenied):
            pass
        return
    if os.name == "nt":
        try:
            subprocess.run(["taskkill", "/PID", str(pid), "/T", "/F"],
                           capture_output=True, timeout=15)
            return
        except Exception:  # noqa: BLE001
            pass
    try:
        import psutil

        proc = psutil.Process(pid)
        children = proc.children(recursive=True)
        for child in children:
            try:
                child.terminate()
            except psutil.Error:
                pass
        proc.terminate()
        gone, alive = psutil.wait_procs(children + [proc], timeout=5)
        for p in alive:
            try:
                p.kill()
            except psutil.Error:
                pass
    except Exception:  # noqa: BLE001
        try:
            if os.name == "nt":
                os.kill(pid, signal.SIGTERM)
            else:
                os.killpg(os.getpgid(pid), signal.SIGTERM)
        except OSError:
            pass


# ---------- default store ----------
_default: JobStore | None = None
_default_lock = threading.Lock()


def store() -> JobStore:
    global _default
    if _default is None:
        with _default_lock:
            if _default is None:
                _default = JobStore()
    return _default


# ---------- human status ----------
_STATUS_RU = {
    "queued": "в очереди", "running": "работает", "completed": "готова",
    "incomplete": "не завершена", "waiting_user": "ждёт ответа",
    "failed": "сбой", "cancelled": "отменена", "interrupted": "прервана",
}


def elapsed_text(job: dict) -> str:
    start = job.get("started_at") or job.get("created_at") or _now()
    sec = max(0, int((job.get("finished_at") or _now()) - float(start)))
    if sec < 60:
        return f"{sec} с"
    if sec < 3600:
        return f"{sec // 60} мин"
    return f"{sec // 3600} ч {sec % 3600 // 60} мин"


def shift_deadline(job) -> float:
    job = dict(job)
    if job.get("kind") != "shift" or job.get("started_at") is None:
        return float("inf")
    meta = job["meta"]
    if isinstance(meta, str):
        meta = json.loads(meta)
    maximum = meta.get("max_minutes")
    return float("inf") if maximum is None else job["started_at"] + 60 * maximum


def shift_expired(job) -> bool:
    return _now() >= shift_deadline(job)


def shift_limits(job: dict) -> str:
    if job.get("kind") != "shift":
        return ""
    meta = job["meta"]
    maximum = meta.get("max_minutes")
    end = "без срока" if maximum is None else f"предел {shift_hours(maximum)}"
    return f"Смена · минимум {shift_hours(meta['min_minutes'])} · {end}"


def shift_hours(minutes: int) -> str:
    hours = f"{Decimal(minutes) / 60:.2f}".rstrip("0").rstrip(".")
    return hours.replace(".", ",") + " ч"


# --- Реестр этапов смены ---------------------------------------------------------
# Каждый срез смены попадает в реестр: сколько длился, засчитан ли и почему.
# Реестр нужен для трёх вещей: честного зачёта (видно, из чего сложен засчитанный
# объём), отчёта владельцу (таблица этапов) и планирования объёма следующего этапа
# (средняя длительность принятых этапов — реальная мера, а не догадка).
_LEDGER_LIMIT = 400


def shift_ledger(job: dict) -> list[dict]:
    """Сохранённый реестр этапов смены (пустой список у обычной задачи)."""
    meta = (job or {}).get("meta") or {}
    if isinstance(meta, str):
        try:
            meta = json.loads(meta)
        except (ValueError, TypeError):
            return []
    entries = meta.get("shift_ledger")
    return list(entries) if isinstance(entries, list) else []


def append_shift_ledger(job_id: str, entry: dict) -> list[dict]:
    """Дописать этап в реестр. Реестр укорачивается с сохранением статистики.

    Длинная смена (7+ часов) даёт десятки записей; старые не выбрасываем молча —
    их свёртка остаётся в ``shift_ledger_rollup``, чтобы зачёт и отчёт не «усохли»
    вместе с хвостом реестра.
    """
    entry = {key: value for key, value in dict(entry).items()
             if key in ("i", "kind", "s", "charged", "plan", "why", "t")}
    jstore = store()
    meta = dict(jstore.get_meta(job_id) or {})
    entries = list(meta.get("shift_ledger") or [])
    rollup = dict(meta.get("shift_ledger_rollup") or {})
    entries.append(entry)
    if len(entries) > _LEDGER_LIMIT:
        head, entries = entries[:-_LEDGER_LIMIT], entries[-_LEDGER_LIMIT:]
        for old in head:
            rollup["count"] = int(rollup.get("count") or 0) + 1
            rollup["s"] = int(rollup.get("s") or 0) + int(old.get("s") or 0)
            if old.get("charged"):
                rollup["charged"] = int(rollup.get("charged") or 0) + int(old.get("s") or 0)
        rollup["through_i"] = int(head[-1].get("i") or 0)
    meta["shift_ledger"] = entries
    if rollup:
        meta["shift_ledger_rollup"] = rollup
    jstore.set_meta(job_id, "shift_ledger", entries)
    jstore.set_meta(job_id, "shift_ledger_rollup", rollup)
    return entries


def shift_rollup(job: dict) -> dict:
    """Свёртка свёрнутых этапов: старые этапы длинной смены не теряются из зачёта."""
    meta = (job or {}).get("meta") or {}
    if isinstance(meta, str):
        try:
            meta = json.loads(meta)
        except (ValueError, TypeError):
            return {}
    rollup = meta.get("shift_ledger_rollup")
    return rollup if isinstance(rollup, dict) else {}


def ledger_charged(entries: list[dict], rollup: dict | None = None) -> int:
    """Сумма засчитанных секунд: хвост реестра плюс свёртка старых этапов."""
    total = sum(int(entry.get("s") or 0) for entry in entries or [] if entry.get("charged"))
    return total + int((rollup or {}).get("charged") or 0)


def ledger_worked(entries: list[dict], rollup: dict | None = None) -> int:
    """Сумма всей зафиксированной работы — принятой и не принятой."""
    total = sum(int(entry.get("s") or 0) for entry in entries or [])
    return total + int((rollup or {}).get("s") or 0)


def dur_text(seconds: float) -> str:
    """Длительность для реестра: с секундами до часа, иначе минуты «съедают» разницу."""
    seconds = max(0, int(seconds))
    hours, rest = divmod(seconds, 3600)
    if hours:
        return f"{hours} ч {rest // 60} мин"
    if rest >= 60:
        return f"{rest // 60} мин {rest % 60} с"
    return f"{seconds} с"


def shift_ledger_text(entries: list[dict], rollup: dict | None = None) -> str:
    """компактная таблица этапов для отчёта: этап · длительность · судьба."""
    rollup = rollup or {}
    lines = []
    if rollup.get("count"):
        lines.append(f"· свёрнуто первых {rollup['count']} этапов "
                     f"(работа {dur_text(int(rollup.get('s') or 0))}, "
                     f"зачтено {dur_text(int(rollup.get('charged') or 0))})")
    for entry in entries:
        mark = "зачтено" if entry.get("charged") else "не засчитано"
        lines.append(f"· этап {entry.get('i', '?')} · {entry.get('kind', '?')} · "
                     f"{dur_text(int(entry.get('s') or 0))} · {mark}"
                     + (f" · {entry['why']}" if entry.get("why") else ""))
    return "\n".join(lines)


def _parse_shift_hours(hours: str) -> Decimal:
    value = str(hours).strip().replace(",", ".")
    if not re.fullmatch(r"[0-9]+(?:\.[0-9]+)?", value):
        raise ValueError("укажи неотрицательное время в часах, например 1,5")
    return Decimal(value)


def launch_shift_hours(prompt: str, minimum: str = "0", maximum: str | None = None,
                       *, cwd: str | None = None, dispatch: dict | None = None) -> dict:
    lower = _parse_shift_hours(minimum)
    upper = _parse_shift_hours(maximum) if maximum is not None and str(maximum).strip() else None
    if upper is not None and (not upper or lower > upper):
        raise ValueError("предел должен быть больше нуля, а минимум не может превышать предел")
    min_minutes, max_minutes = (None if hours is None else
                                int((hours * 60).to_integral_value(rounding=ROUND_HALF_UP))
                                for hours in (lower, upper))
    if (lower and not min_minutes) or max_minutes == 0:
        raise ValueError("слишком малое значение в часах, укажи от 0,01")
    return launch_shift(prompt, min_minutes, max_minutes, cwd=cwd, dispatch=dispatch)


def status_text(job: dict) -> str:
    parts = [f"{job['id']} — {_STATUS_RU.get(job['status'], job['status'])}, "
             f"{elapsed_text(job)}"]
    if limits := shift_limits(job):
        parts.append(limits)
    if job.get("kind") == "shift" and (entries := shift_ledger(job)):
        # Реестр этапов прямо в статусе: видно, из чего сложен зачёт и что не принято.
        rollup = shift_rollup(job)
        parts.append(
            f"этапов {len(entries) + int(rollup.get('count') or 0)}, "
            f"зачтено {dur_text(ledger_charged(entries, rollup))} из "
            f"{dur_text(ledger_worked(entries, rollup))} зафиксированной работы")
    if job.get("progress"):
        parts.append(str(job["progress"]))
    plan = job.get("plan") or []
    if plan:
        done = sum(1 for p in plan if p.get("status") == "done")
        parts.append(f"план {done}/{len(plan)}")
    if job.get("result"):
        parts.append("результат: " + str(job["result"])[:800])
    if job.get("error"):
        parts.append("ошибка: " + str(job["error"])[:300])
    return "\n".join(parts)


def launch(prompt: str, *, wait_for_result=False, **options) -> dict:
    from era import runtime, jobqueue

    text = prompt.strip()
    if not text:
        raise ValueError("напиши, что должна сделать задача")
    jstore = store()
    links = runtime.turn_jobs.get()
    meta = options.get("meta") or {}
    if (links and links.mobile and not options.get("parent_id") and options.get("kind", "agent") == "agent"
            and not meta.get("project_run")):
        meta = dict(meta, phone=True)
        if not meta.get("dispatch") and (not wait_for_result or jobqueue.pause(jstore)):
            meta["dispatch"] = jobqueue.options(jstore, {})
        options["meta"] = meta
        if links.inputs:
            from era.mobile.core import handoff
            job = handoff(jstore, text, links.inputs, options)
        else:
            job = jstore.create(text, **options)
    else:
        job = jstore.create(text, **options)
    if job["meta"].get("dispatch"):
        return job
    try:
        jstore.start(job["id"])
    except OSError as exc:
        jstore.finish(job["id"], "failed", error=f"Не удалось запустить задачу: {exc}")
        raise
    return job


def launch_shift(prompt: str, min_minutes: int = 0, max_minutes: int | None = None,
                 *, cwd: str | None = None, dispatch: dict | None = None) -> dict:
    if (type(min_minutes) is not int or min_minutes < 0 or
            (max_minutes is not None and (type(max_minutes) is not int
             or max_minutes <= 0 or max_minutes < min_minutes))):
        raise ValueError("укажи целые минуты: минимум от 0, предел не меньше минимума")
    if max(min_minutes, max_minutes or 0) > (2**53 - 1) // 60:
        raise ValueError("длительность слишком велика для хранения с точностью до минуты")
    return launch(prompt, kind="shift", cwd=cwd, meta={
        **({"dispatch":dispatch} if dispatch else {}),
        "backend": "dsh", "min_minutes": min_minutes, "max_minutes": max_minutes,
    })


_START_COMMAND = re.compile(
    r"^(?:запусти|создай|начни)\s+(?:фоновую\s+задачу|задачу\s+в\s+фоне)"
    r"(?:[\s:.,—-]+|$)(.*)$", re.I | re.S,
)
_JOB_COMMAND = re.compile(
    r"^(статус задачи|останови задачу|отмени задачу|продолжи задачу)"
    r"(?:\s+(job_[0-9a-f]+))?[.!?]?$", re.I,
)
_ANSWER_COMMAND = re.compile(
    r"^ответ для задачи(?:\s+(job_[0-9a-f]+))?\s*[:—-]\s*(.+)$", re.I | re.S,
)
_IMPROVE_COMMAND = re.compile(
    r"^запусти самоулучшение\s+(era[/\\][\w-]+\.py)\s*[:—]\s*(.+)$", re.I | re.S,
)


def command(text: str) -> str | None:
    """Explicit job commands execute locally, including while the model is offline."""
    text = text.strip()
    from . import jobqueue, runtime
    try:
        queued = jobqueue.command(text)
    except (KeyError, ValueError, OSError, sqlite3.Error) as exc:
        return f"Команда очереди не выполнена. {exc}"
    if queued is not None:
        return queued
    start, action, answer = (_START_COMMAND.match(text), _JOB_COMMAND.match(text),
                             _ANSWER_COMMAND.match(text))
    improvement = _IMPROVE_COMMAND.match(text)
    listing = text.lower().rstrip(".!?") in {"задачи", "список задач", "покажи задачи"}
    if not (start or action or answer or improvement or listing):
        return None
    try:
        if improvement:
            from era.improve import start as improve_start

            run = improve_start(improvement[1], improvement[2])
            return (f"Самоулучшение {run['id']} запущено в отдельной копии. "
                    f"Фоновая задача {run['job']}.")
        if start:
            job = launch(start[1])
            meta = job.get("meta") or {}
            if meta.get("dispatch"):
                return ("Задача поставлена в очередь на ПК." if meta.get("phone") else
                        f"Фоновая задача {job['id']} поставлена в очередь на ПК.")
            return f"Фоновая задача запущена. ID {job['id']}. Папка результата: {job['cwd']}"
        jstore = store()
        jstore.recover_stale()
        if listing:
            return "\n".join(f"{j['id']} — {_STATUS_RU[j['status']]} — {j['prompt'][:80]}"
                             for j in jstore.list(limit=10, roots_only=True, target=api_target())) or "Задач пока нет."
        verb, job_id = ("ответ", answer[1]) if answer else (action[1].lower(), action[2])
        if not job_id:
            statuses = {
                "ответ": {"waiting_user"},
                "останови задачу": {"queued", "running", "waiting_user"},
                "отмени задачу": {"queued", "running", "waiting_user"},
                "продолжи задачу": {"failed", "interrupted", "incomplete"},
            }
            rows = jstore.list(limit=2, roots_only=verb != "ответ", target=api_target(),
                               statuses=statuses.get(verb, ()))
            if not rows:
                return "Нет задачи для этой команды."
            if verb != "статус задачи" and len(rows) > 1:
                return "Подходит несколько задач. Укажи ID или выбери задачу в панели."
            job_id = rows[0]["id"]
        selected = jstore.get(job_id)
        if selected["meta"].get("api_target", "") != api_target():
            return "Задача не найдена в текущем профиле."
        if links := runtime.turn_jobs.get():
            links.reference(selected)
        if verb == "ответ":
            version = question_version(job_id, selected["updated_at"], selected["meta"])
            if not jstore.answer(job_id, answer[2], expected_question=version):
                return f"Ответ сохранён. Задача {job_id} поставлена в очередь на продолжение."
            return f"Ответ передан. Задача {job_id} продолжена."
        if verb == "статус задачи":
            return status_text(selected)
        if verb == "продолжи задачу":
            if not jstore.resume(job_id):
                return f"Задача {job_id} поставлена в очередь на продолжение."
            return f"Задача {job_id} продолжена."
        return (f"Остановка задачи {job_id} запрошена." if jstore.request_cancel(job_id)
                else f"Задача {job_id} уже завершена.")
    except (KeyError, ValueError, OSError, sqlite3.Error) as exc:
        return f"Команда задачи не выполнена. {exc}"


# ---------- tools ----------
def _fix_user_paths(text: str) -> str:
    """Заменяем выдуманное моделью имя профиля Windows на имя текущего пользователя."""
    import os
    import re

    home = os.path.expanduser("~")
    real = re.split(r"[\\/]+", home.rstrip("\\/"))[-1]
    if not real:
        return text

    def sub(m: "re.Match") -> str:
        name = m.group(2)
        return m.group(1) + (name if name.lower() == real.lower() else real)

    return re.sub(r"(?i)([a-z]:[\\/]+users[\\/]+)([^\\/:\"'\s,;)(]+)", sub, text)


def job_tools(parent_job_id: str | None = None, depth: int = 0,
              subagent_only: bool = False, *, cfg: dict | None = None) -> list:
    from era import runtime
    from era.brain import Tool, ToolResult

    if cfg is None:
        cfg = config.load()
    max_depth = int((cfg.get("agent") or {}).get("max_depth", 2))
    target = api_target(cfg)
    stale = "ошибка: профиль изменился. Выбери задачу заново в текущем профиле."

    def find_job(args: dict, statuses=(), *, writing=False) -> tuple[dict | None, str]:
        """Never guess which concurrent task the user wants to modify."""
        if target != api_target():
            return None, stale
        jid = str(args.get("job_id") or "").strip()
        if jid:
            try:
                job = store().get(jid)
            except KeyError:
                job = None
            if (not job or job["meta"].get("api_target", "") != target
                    or parent_job_id and job.get("parent_id") != parent_job_id):
                return None, "ошибка: задача не найдена в текущем профиле."
            if statuses and job["status"] not in statuses:
                return None, f"ошибка: задача {jid} уже сменила состояние. Проверь job_status."
        else:
            rows = store().list(limit=4 if writing else 1, target=target, statuses=statuses,
                                parent_id=parent_job_id, roots_only=not parent_job_id)
            if not rows:
                return None, "ошибка: подходящей задачи нет." if writing else "задача не найдена"
            if writing and len(rows) > 1:
                choices = "\n".join(f"{r['id']} · {r['prompt'][:90].strip()}" for r in rows)
                return None, ("ошибка: подходят несколько задач. Уточни выбор у владельца, "
                              "затем укажи job_id. Ничего не изменено.\n" + choices)
            job = rows[0]
        if writing and job["meta"].get("project_run"):
            return None, "ошибка: это этап проекта. Используй управление его запуском."
        if links := runtime.turn_jobs.get():
            links.reference(job)
        return job, ""

    def start_job(args: dict) -> str | ToolResult:
        if target != api_target():
            return stale
        task = str(args.get("task") or "").strip()
        if not task:
            return "ошибка: пустая задача"
        if depth >= max_depth:
            return f"ошибка: достигнут предел вложенности подзадач ({max_depth})"
        if not target:
            task = _fix_user_paths(task)
        preset = str(args.get("preset") or "builder").strip().lower()
        if preset not in ("general", "builder", "explore", "reviewer"):
            preset = "builder"
        wait = args.get("wait")
        if wait is None:
            wait = parent_job_id is not None
        elif isinstance(wait, str) and wait.strip().lower() in ("true", "false"):
            wait = wait.strip().lower() == "true"
        elif not isinstance(wait, bool):
            return "ошибка: для wait нужно логическое значение."
        timeout_s = None
        if wait and args.get("timeout_s") is not None:
            timeout_s = args["timeout_s"]
            if type(timeout_s) is not int or not 1 <= timeout_s <= 2**31 - 1:
                return "ошибка: timeout_s должен быть положительным целым числом секунд."
        folder = str(args.get("cwd") or "").strip()
        try:
            other = None
            meta = {"preset": preset, "parent_depth": depth, "api_target": target}
            links = runtime.turn_jobs.get()
            if links and links.inputs and not parent_job_id:
                # The staged prompt/folder are deliberately different from
                # the chat request. Compare only within this attached turn.
                token = hashlib.sha256(json.dumps([task, preset, folder, target]).encode()).hexdigest()
                meta["submission"] = token
                for jid in links.ids():
                    row = store().get(jid)
                    if row["meta"].get("submission") == token and row["status"] not in _TERMINAL:
                        other = row
                        break
            else:
                other = store().matching_task(task, preset, folder, parent_job_id, target)
            if other:
                if links:
                    links.reference(other)
                held = other["status"] == "queued" and (other["meta"].get("dispatch") or {}).get("hold")
                state = "отложена" if held else _STATUS_RU.get(other["status"], other["status"])
                return (f"Поручение уже принято. {other['id']} · {state}. "
                        "Повторно не запускалось. Проверь состояние через job_status.")
            job = launch(
                task, kind="agent", parent_id=parent_job_id,
                cwd=folder or None,
                depth=depth + 1, meta=meta, wait_for_result=wait)
        except Exception as e:  # noqa: BLE001
            return f"ошибка запуска задачи: {e}"
        if job["meta"].get("dispatch"):
            from era import jobqueue
            when = " Очередь на паузе." if jobqueue.pause(store()) else ""
            return f"Задача {job['id']} поставлена в очередь на ПК.{when} Проверь статус через job_status."
        if wait:
            out = store().wait(job["id"], timeout_s=timeout_s)
            if out["status"] in {"queued", "running"}:
                return (f"Время ожидания истекло. Задача {job['id']} продолжает работу в фоне. "
                        "Проверь состояние через job_status, повторно не запускай.")
            if out["status"] == "completed":
                text = "подзадача готова:\n" + (out.get("result") or "")
                # Только завершённая задача диалога. Фоновый старт и дубликаты
                # не подтверждают результат, текст исполнителя не источник ID.
                if parent_job_id is None and not subagent_only:
                    return ToolResult(text, completed_job_id=job["id"])
                return text
            return f"подзадача {out['id']}: {_STATUS_RU.get(out['status'], out['status'])}" + (
                "\n" + (out.get("error") or out.get("result") or ""))
        return (f"задача запущена: {job['id']} ({preset}). Работает в фоне; "
                f"статус — job_status, отмена — job_cancel. Не жди её в этом ходе.")

    def status(args: dict) -> str:
        job, issue = find_job(args)
        return status_text(job) if job else issue

    def listing(args: dict) -> str:
        if target != api_target():
            return stale
        try:
            limit = min(100, max(1, int(args.get("limit") or 10)))
        except (TypeError, ValueError, OverflowError):
            return "ошибка: укажи число задач от 1 до 100."
        rows = store().list(limit=limit, target=target, parent_id=parent_job_id)
        if not rows:
            return "задач нет"
        return "\n".join(
            f"{j['id']} · {_STATUS_RU.get(j['status'], j['status'])} · "
            f"{j['prompt'][:70]} · {elapsed_text(j)}" for j in rows)

    def cancel(args: dict) -> str:
        job, issue = find_job(args, ("queued", "running", "waiting_user"), writing=True)
        if not job:
            return issue
        jid = job["id"]
        ok = store().request_cancel(jid)
        return f"отмена отправлена: {jid}" if ok else f"задача {jid} уже завершена"

    def resume(args: dict) -> str:
        statuses = ("failed", "interrupted", "incomplete")
        if str(args.get("job_id") or "").strip():
            statuses += ("cancelled",)
        job, issue = find_job(args, statuses, writing=True)
        if not job:
            return issue
        jid = job["id"]
        try:
            if not store().resume(jid):
                return f"Задача {jid} поставлена в очередь на продолжение."
            return f"задача продолжена: {jid}"
        except Exception as e:  # noqa: BLE001
            return f"ошибка продолжения: {e}"

    def answer(args: dict) -> str:
        job, issue = find_job(args, ("waiting_user",), writing=True)
        if not job:
            return issue
        jid = job["id"]
        try:
            version = question_version(jid, job["updated_at"], job["meta"])
            pid = store().answer(jid, str(args.get("answer") or ""), expected_question=version)
            return (f"Ответ передан. Задача {jid} продолжена." if pid else
                    f"Ответ сохранён. Задача {jid} поставлена в очередь на продолжение.")
        except (KeyError, ValueError, OSError) as e:
            return f"не удалось передать ответ: {e}"

    out = [
        Tool("job_start",
             "Запустить ДОЛГУЮ задачу в отдельном фоновом процессе (до часа и больше). "
             "Используй для сайта, программы, проекта, большого исследования — всего, "
             "что требует много шагов. Задача должна быть самодостаточной: опиши "
             "цель, файлы, критерий готовности. Верни пользователю короткий статус, "
             "не жди выполнения.",
             {"type": "object",
              "properties": {
                  "task": {"type": "string", "description": "полное описание задачи"},
                  "preset": {"type": "string", "enum": ["builder", "explore", "reviewer", "general"]},
                  "cwd": {"type": "string", "description": "Папка задачи внутри рабочей папки Эры. "
                          "Укажи её для существующих файлов. По умолчанию создаётся отдельная пустая папка."},
                  "wait": {"type": "boolean", "description": "ждать результат (для подзадач)"},
                  "timeout_s": {"type": "integer", "minimum": 1, "maximum": 2147483647,
                                "description": "Сколько секунд ждать при wait. Саму работу не останавливает."}},
              "required": ["task"]},
             start_job, timeout_s=None,
             exclusive=True),
        Tool("job_status", "Статус фоновой задачи: что делает, сколько идёт, план, результат.",
             {"type": "object", "properties": {"job_id": {"type": "string"}}},
             status),
        Tool("job_list", "Список фоновых задач.",
             {"type": "object", "properties": {"limit": {"type": "integer"}}},
             listing),
        Tool("job_cancel", "Остановить фоновую задачу и её процессы.",
             {"type": "object", "properties": {"job_id": {"type": "string"}}},
             cancel, exclusive=True),
        Tool("job_resume", "Продолжить прерванную задачу с последнего шага.",
             {"type": "object", "properties": {"job_id": {"type": "string"}}},
             resume, exclusive=True),
        Tool("job_answer", "Ответить на вопрос фонового агента и продолжить задачу. "
             "Если ответа ждут несколько задач, уточни выбор владельца и передай job_id.",
             {"type": "object", "properties": {
                 "job_id": {"type": "string"}, "answer": {"type": "string"}},
              "required": ["answer"]}, answer, exclusive=True),
    ]
    if subagent_only:
        # исполнителю не нужен job_start (иначе бесконечная матрёшка);
        # оставляем возможность делегировать подзадачу и смотреть статус
        keep = {"job_status", "job_cancel"}
        out = [t for t in out if t.name in keep]
        out.insert(0, Tool(
            "subagent",
            "Делегировать узкую подзадачу отдельному агенту. Он получит свежий "
            "контекст, выполнит работу и вернёт сжатый результат. Используй для "
            "параллельного исследования или проверки; не делегируй всю задачу.",
            {"type": "object",
             "properties": {
                 "task": {"type": "string"},
                 "preset": {"type": "string", "enum": ["builder", "explore", "reviewer"]},
                 "cwd": {"type": "string"},
                 "timeout_s": {"type": "integer"}},
             "required": ["task"]},
            lambda a: start_job({**a, "wait": True}),
            timeout_s=None,
            exclusive=True))
        if parent_job_id:
            def ask_user(args: dict) -> str:
                question = str(args.get("question") or "").strip()
                if not question:
                    return "ошибка: задай конкретный вопрос"
                if not store().ask(parent_job_id, question, unless_cancelled=True):
                    return "ошибка: задача остановлена, вопрос не передан"
                return "Вопрос передан пользователю. Остановись и жди ответа."

            out.insert(0, Tool(
                "ask_user", "Задать владельцу один конкретный вопрос, если без ответа "
                "нельзя продолжать или цена неверного предположения велика. "
                "Работа остановится и продолжится после ответа.",
                {"type": "object", "properties": {
                    "question": {"type": "string"}}, "required": ["question"]},
                ask_user, exclusive=True))
    return out
