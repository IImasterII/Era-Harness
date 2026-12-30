"""Журнал агентной сессии: append-only события + вывод истории для модели.

Идея заимствована из deepseek-harness: «model-visible means logged». Модель
видит не отдельный список сообщений, а проекцию журнала; поэтому сессию можно
продолжить после падения, сжать и разобрать инцидент по одному файлу.

События (data — произвольный JSON):
  system/message     {content}
  user/message       {content}
  assistant/message  {content, tool_calls?}
  tool/result        {call_id, name, content, error?, sha256?}
  compaction        {summary, until_seq, shadowed}
  plan              {items}
  progress          {tool, done, text?}
  turn/start|end    {…}
  job/start|end     {…}
  error             {message}

Сообщения выводятся только из surface-событий; служебные события в историю
не попадают. Компакция заменяет старую часть истории сводкой, но сам журнал
остаётся нетронутым.
"""
from __future__ import annotations

import json
import os
import sqlite3
import threading
import time
import uuid
from contextlib import contextmanager
from typing import Iterable

from era import config

_SCHEMA = """
CREATE TABLE IF NOT EXISTS sessions (
    id TEXT PRIMARY KEY,
    created_at REAL NOT NULL,
    updated_at REAL NOT NULL,
    status TEXT NOT NULL DEFAULT 'open',
    title TEXT NOT NULL DEFAULT '',
    meta TEXT NOT NULL DEFAULT '{}'
);
CREATE TABLE IF NOT EXISTS events (
    seq INTEGER PRIMARY KEY AUTOINCREMENT,
    session_id TEXT NOT NULL,
    ts REAL NOT NULL,
    type TEXT NOT NULL,
    data TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_events_session ON events(session_id, seq);
"""

_SURFACE = {"system/message", "user/message", "assistant/message", "tool/result"}
_IGNORED = {
    "turn/start", "turn/end", "step", "progress", "plan", "job/start",
    "job/end", "job/interrupted", "compaction", "error",
}


def _connect(path: str) -> sqlite3.Connection:
    conn = sqlite3.connect(path, timeout=30)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA busy_timeout=30000")
    return conn


@contextmanager
def _db(path: str):
    """Соединение на операцию с гарантированным закрытием.

    `with sqlite3.connect(...)` коммитит, но НЕ закрывает дескриптор; при
    сотнях событий долгой задачи это копило бы открытые handles.
    """
    conn = _connect(path)
    try:
        yield conn
        conn.commit()
    finally:
        conn.close()


class SessionStore:
    """Хранилище сессий в SQLite. Один экземпляр на процесс, потоки — через lock."""

    def __init__(self, path: str | None = None) -> None:
        self.path = path or config.path_in_data("state", "agent.sqlite3")
        os.makedirs(os.path.dirname(self.path), exist_ok=True)
        self._lock = threading.RLock()
        with self._lock, _db(self.path) as conn:
            conn.executescript(_SCHEMA)

    def create(self, title: str = "", meta: dict | None = None) -> "Session":
        sid = "ses_" + uuid.uuid4().hex[:16]
        now = time.time()
        with self._lock, _db(self.path) as conn:
            conn.execute(
                "INSERT INTO sessions(id, created_at, updated_at, status, title, meta) "
                "VALUES (?, ?, ?, 'open', ?, ?)",
                (sid, now, now, title[:200], json.dumps(meta or {}, ensure_ascii=False)))
        return Session(self, sid)

    def open(self, session_id: str) -> "Session":
        with self._lock, _db(self.path) as conn:
            row = conn.execute("SELECT id FROM sessions WHERE id=?", (session_id,)).fetchone()
        if row is None:
            raise KeyError(f"сессия не найдена: {session_id}")
        return Session(self, session_id)

    def exists(self, session_id: str) -> bool:
        with self._lock, _db(self.path) as conn:
            row = conn.execute("SELECT 1 FROM sessions WHERE id=?", (session_id,)).fetchone()
        return row is not None

    def list(self, limit: int = 20) -> list[dict]:
        with self._lock, _db(self.path) as conn:
            rows = conn.execute(
                "SELECT * FROM sessions ORDER BY updated_at DESC LIMIT ?", (limit,)).fetchall()
        return [dict(r) for r in rows]

    def append(self, session_id: str, type_: str, data: dict) -> int:
        now = time.time()
        payload = json.dumps(data, ensure_ascii=False)
        with self._lock, _db(self.path) as conn:
            cur = conn.execute(
                "INSERT INTO events(session_id, ts, type, data) VALUES (?, ?, ?, ?)",
                (session_id, now, type_, payload))
            conn.execute("UPDATE sessions SET updated_at=? WHERE id=?", (now, session_id))
            return int(cur.lastrowid)

    def events(self, session_id: str, after_seq: int = 0) -> list[dict]:
        with self._lock, _db(self.path) as conn:
            rows = conn.execute(
                "SELECT seq, ts, type, data FROM events "
                "WHERE session_id=? AND seq>? ORDER BY seq", (session_id, after_seq)).fetchall()
        return self._decode_events(rows)

    @staticmethod
    def _decode_events(rows: list[sqlite3.Row]) -> list[dict]:
        out = []
        for r in rows:
            try:
                data = json.loads(r["data"])
            except ValueError:
                data = {"raw": r["data"]}
            out.append({"seq": int(r["seq"]), "ts": float(r["ts"]),
                        "type": r["type"], "data": data})
        return out

    def event_page(self, session_id: str, types: tuple[str, ...], *,
                   after: int | None = None, before: int | None = None,
                   limit: int = 50) -> tuple[list[dict], bool]:
        """Read the latest page, an older page, or new events in forward order."""
        filters = ["session_id=?", "type IN (" + ",".join("?" for _ in types) + ")"]
        params = [session_id, *types]
        if after is not None:
            filters.append("seq>?")
            params.append(after)
        if before is not None:
            filters.append("seq<?")
            params.append(before)
        order = "ASC" if after is not None else "DESC"
        with self._lock, _db(self.path) as conn:
            rows = conn.execute(
                "SELECT seq, ts, type, data FROM events WHERE " + " AND ".join(filters)
                + f" ORDER BY seq {order} LIMIT ?", (*params, limit + 1)).fetchall()
        page = self._decode_events(rows[:limit])
        if after is None:
            page.reverse()
        return page, len(rows) > limit

    def job_metrics(self, session_id: str) -> dict:
        with self._lock, _db(self.path) as conn:
            row = conn.execute(
                "SELECT MAX(CASE WHEN type IN ('job/start', 'job/resume') THEN ts END) AS run_since, "
                "COALESCE(SUM(CASE WHEN type IN ('shift/primary', 'shift/audit', 'shift/expand') AND "
                "json_valid(data) THEN json_extract(data, '$.seconds') END), 0) AS verified_s "
                "FROM events WHERE session_id=? AND type IN "
                "('job/start', 'job/resume', 'shift/primary', 'shift/audit', 'shift/expand')",
                (session_id,)).fetchone()
        return dict(row)

    def last_seq(self, session_id: str) -> int:
        with self._lock, _db(self.path) as conn:
            row = conn.execute(
                "SELECT COALESCE(MAX(seq), 0) AS s FROM events WHERE session_id=?",
                (session_id,)).fetchone()
        return int(row["s"] if row else 0)

    def close(self, session_id: str, status: str = "closed") -> None:
        with self._lock, _db(self.path) as conn:
            conn.execute("UPDATE sessions SET status=?, updated_at=? WHERE id=?",
                         (status, time.time(), session_id))


class Session:
    def __init__(self, store: SessionStore, session_id: str) -> None:
        self.store = store
        self.id = session_id
        self._lock = threading.RLock()
        self.job_card = None  # одна карточка native-задачи на весь запуск worker

    # ---------- запись ----------
    def append(self, type_: str, **data) -> int:
        with self._lock:
            return self.store.append(self.id, type_, data)

    def system(self, content: str) -> None:
        """Записать системный промпт один раз (повторный вызов — no-op)."""
        if not self.system_prompt():
            self.append("system/message", content=content)

    def user(self, content: str) -> None:
        self.append("user/message", content=content)

    def owner_answer(self, question: dict, answer: str) -> None:
        """A confirmed reply is evidence for both executors, keyed by the question, not its wording."""
        events = self.events()
        if not question.get("id"):
            # A reply accepted before the update may only have the older journal entry.
            last = next((e for e in reversed(events) if e["type"] == "job/waiting_user"), None)
            question = {"id": "legacy-" + str(last["seq"] if last else 0),
                        "text": last["data"].get("question", "") if last else ""}
        if any(e["type"] == "user/message" and e["data"].get("answer_id") == question["id"]
               for e in events):
            return
        self.append("user/message", content="[ОТВЕТ ВЛАДЕЛЬЦА НА ВОПРОС АГЕНТА] " + answer,
                    answer_id=question["id"], question=str(question.get("text") or "")[:4000])

    def assistant(self, content: str, tool_calls: list | None = None,
                  *, reasoning_content: str = "") -> None:
        data = {"content": content or ""}
        if tool_calls:
            data["tool_calls"] = tool_calls
        if reasoning_content:
            data["reasoning_content"] = reasoning_content
        self.append("assistant/message", **data)

    def tool_result(self, call_id: str, name: str, content: str,
                    error: bool = False, *, sha256: str = "") -> None:
        self.append("tool/result", call_id=call_id, name=name,
                    content=content or "", error=bool(error),
                    **({"sha256": sha256} if sha256 and not error else {}))

    def restore_job_card(self, prompt: str, cwd: str) -> list[str]:
        """Восстановить исходную просьбу и подтверждения из полного журнала.

        У старых задач карточки может не быть вовсе. Не доверяем ни ответу
        модели, ни прежней отметке done без соответствующего tool/result.
        """
        from era import task_card

        card = self.job_card = task_card.build(prompt, worker=True)
        if card is None:
            return []
        calls = {}
        for event in self.events():
            data = event["data"]
            if event["type"] == "assistant/message":
                calls = {c["id"]: c.get("function") for c in data.get("tool_calls") or []
                         if isinstance(c, dict) and c.get("id")}
            elif event["type"] == "tool/result":
                fn = calls.pop(data.get("call_id"), None)
                if not isinstance(fn, dict) or fn.get("name") != data.get("name"):
                    continue
                try:
                    args = json.loads(fn.get("arguments") or "{}")
                except (ValueError, TypeError):
                    continue
                if isinstance(args, dict):
                    card.observe(data["name"], args, bool(data.get("error")), workdir=cwd,
                                 digest=data.get("sha256", ""))
        issues = card.write_issues(cwd, recorded_only=True)
        self.append("task_card", **card.to_event())
        return issues

    def progress(self, tool: str, done: bool = False, text: str = "") -> None:
        self.append("progress", tool=tool, done=done, text=text[:300])

    def plan(self, items: list) -> None:
        self.append("plan", items=items)

    def error(self, message: str) -> None:
        self.append("error", message=str(message)[:1000])

    def close(self, status: str = "closed") -> None:
        self.store.close(self.id, status)

    # ---------- чтение ----------
    def events(self) -> list[dict]:
        return self.store.events(self.id)

    def seq(self) -> int:
        return self.store.last_seq(self.id)

    def system_prompt(self) -> str:
        for ev in reversed(self.events()):
            if ev["type"] == "system/message":
                return str(ev["data"].get("content") or "")
        return ""

    def has_user(self, text: str) -> bool:
        text = (text or "").strip()
        if not text:
            return False
        return any(ev["type"] == "user/message"
                   and str(ev["data"].get("content") or "").strip() == text
                   for ev in self.events())

    def repair_unanswered(self) -> int:
        """Дописать synthetic tool/result для вызовов, оставшихся без ответа.

        После падения процесса история не должна содержать assistant с
        tool_calls без tool/result: OpenAI-совместимый API такую сессию
        отвергает, а модель теряет нить. Возвращает число восстановленных.
        """
        events, cutoff, _ = self._surface()
        answered = {str(ev["data"].get("call_id") or "")
                    for ev in events if ev["type"] == "tool/result"}
        missing: list[tuple[str, str]] = []
        for ev in events:
            # вызовы до последней компакции уже скрыты сводкой; synthetic
            # tool/result к ним стал бы orphan-сообщением и сломал API
            if ev["seq"] <= cutoff or ev["type"] != "assistant/message":
                continue
            for call in (ev["data"].get("tool_calls") or []):
                cid = str(call.get("id") or "")
                name = str((call.get("function") or {}).get("name") or "")
                if cid and cid not in answered and (cid, name) not in missing:
                    missing.append((cid, name))
        for cid, name in missing:
            self.tool_result(
                cid, name,
                "ошибка: результат вызова потерян из-за сбоя процесса. "
                "Проверь фактическое состояние (файл/команда) перед повтором.",
                error=True)
        return len(missing)

    def _surface(self) -> tuple[list[dict], int, str]:
        """(события после последней компакции, seq среза, сводка)."""
        events = self.events()
        cutoff = 0
        summary = ""
        for ev in events:
            if ev["type"] == "compaction":
                cutoff = int(ev["data"].get("until_seq") or 0)
                summary = str(ev["data"].get("summary") or "")
        return events, cutoff, summary

    def messages_with_seq(self) -> list[tuple[dict, int]]:
        events, cutoff, summary = self._surface()
        out: list[tuple[dict, int]] = []
        sys_txt = ""
        sys_seq = 0
        # системный промпт берём всегда, даже если он оказался до среза
        for ev in events:
            if ev["type"] == "system/message":
                sys_txt = str(ev["data"].get("content") or "")
                sys_seq = ev["seq"]
        if sys_txt:
            out.append(({"role": "system", "content": sys_txt}, sys_seq))
        if summary:
            # The summary replaces the prefix, so its logical position is
            # the cut, not the later timestamp at which the summary was saved.
            out.append(({"role": "user",
                         "content": "[СЖАТАЯ ИСТОРИЯ ХОДА]\n" + summary}, cutoff))
        for ev in events:
            if ev["seq"] <= cutoff:
                continue
            typ = ev["type"]
            data = ev["data"]
            if typ == "user/message":
                out.append(({"role": "user",
                             "content": str(data.get("content") or "")}, ev["seq"]))
            elif typ == "assistant/message":
                msg = {"role": "assistant", "content": str(data.get("content") or "")}
                calls = data.get("tool_calls") or []
                if calls:
                    msg["tool_calls"] = calls
                if data.get("reasoning_content"):
                    msg["reasoning_content"] = data["reasoning_content"]
                out.append((msg, ev["seq"]))
            elif typ == "tool/result":
                out.append(({"role": "tool",
                             "tool_call_id": str(data.get("call_id") or ""),
                             "content": str(data.get("content") or "")}, ev["seq"]))
        return out

    def messages(self) -> list[dict]:
        return [m for m, _ in self.messages_with_seq()]

    def chars(self) -> int:
        return self._size(self.messages())

    @staticmethod
    def _size(messages) -> int:
        return sum(len(str(m.get("content") or "")) + len(str(m.get("reasoning_content") or ""))
                   + (len(json.dumps(m["tool_calls"], ensure_ascii=False)) if m.get("tool_calls") else 0)
                   for m in messages)

    @staticmethod
    def _prefix(convo, keep_last):
        # Keep a whole multi-tool exchange, even when it straddles the cut.
        n = max(0, len(convo) - max(1, keep_last))
        while n and convo[n][0]["role"] == "tool":
            n -= 1
        if n == 1 and convo[0][0]["content"].startswith("[СЖАТАЯ ИСТОРИЯ ХОДА]"):
            return []
        return convo[:n]

    def compact(self, summary: str, until_seq: int | None = None,
                keep_last: int = 6) -> bool:
        """Заменить старую часть истории сводкой; журнал не трогаем."""
        summary = (summary or "").strip()
        if not summary:
            return False
        msgs = self.messages_with_seq()
        # системный промпт не считается частью диалога
        convo = [(m, s) for m, s in msgs if m.get("role") != "system"]
        if until_seq is None:
            prefix = self._prefix(convo, keep_last)
            if not prefix:
                return False
            until_seq = prefix[-1][1]
        if until_seq <= 0:
            return False
        # Срез не должен открывать историю tool-сообщением без assistant:
        # OpenAI-совместимый API отвергает такой диалог. Если сразу после
        # среза идут результаты инструментов, сдвигаем срез за них (сводка
        # уже содержит их смысл, поэтому потеря деталей допустима).
        while True:
            visible = [(m, s) for m, s in convo if s > until_seq]
            if not visible or visible[0][0].get("role") != "tool":
                break
            until_seq = visible[0][1]
        self.append("compaction", summary=summary, until_seq=int(until_seq),
                    shadowed=sum(1 for _, s in convo if s <= until_seq))
        return True

    def maybe_compact(self, summarizer, max_chars: int = 24000,
                      keep_last: int = 6) -> bool:
        """Проактивная компакция по оценке объёма (символы, не токены)."""
        messages = self.messages_with_seq()
        if self._size(m for m, _ in messages) <= max_chars:
            return False
        prefix = self._prefix([(m, s) for m, s in messages if m["role"] != "system"], keep_last)
        if not prefix:
            return False
        try:
            summary = summarizer([m for m, _ in prefix])
        except Exception:  # noqa: BLE001 — сжатие не должно ронять задачу
            return False
        return self.compact(summary, until_seq=prefix[-1][1])


_default_store: SessionStore | None = None
_default_lock = threading.Lock()


def store() -> SessionStore:
    global _default_store
    if _default_store is None:
        with _default_lock:
            if _default_store is None:
                _default_store = SessionStore()
    return _default_store


def open_or_create(session_id: str | None, title: str = "",
                   meta: dict | None = None) -> Session:
    st = store()
    if session_id and st.exists(session_id):
        return st.open(session_id)
    return st.create(title=title, meta=meta)
