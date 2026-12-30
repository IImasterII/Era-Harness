"""Short-lived IPC with the already running desktop. No model dependencies."""
from __future__ import annotations

import json
import secrets
import sqlite3
import threading
import time
from contextlib import contextmanager
from pathlib import Path

from era import config

SCHEMA = """
CREATE TABLE IF NOT EXISTS devices(
 key TEXT PRIMARY KEY, until REAL NOT NULL, created REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS command_grants(
 device TEXT PRIMARY KEY, until REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS capture_grants(
 device TEXT PRIMARY KEY, until REAL NOT NULL, automatic INTEGER NOT NULL DEFAULT 0,
 grant_id TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS desktop_recipient(
 slot INTEGER PRIMARY KEY CHECK (slot=1), device TEXT NOT NULL, until REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS bridge(
 name TEXT PRIMARY KEY, updated REAL NOT NULL, value TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS commands(
 id TEXT PRIMARY KEY, device TEXT NOT NULL, created REAL NOT NULL, kind TEXT NOT NULL,
 payload TEXT NOT NULL, result TEXT NOT NULL DEFAULT ''
);
CREATE TABLE IF NOT EXISTS receipts(
 device TEXT NOT NULL, id TEXT NOT NULL, created REAL NOT NULL, result TEXT NOT NULL,
 PRIMARY KEY(device, id)
);
"""


def database() -> Path:
    return Path(config.STATE_DIR) / "mobile" / "access.sqlite3"


@contextmanager
def db(*, write=False, create=False):
    path = database()
    if create:
        path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(path.as_uri() + ("?mode=rwc" if create else "?mode=rw"), uri=True,
                           isolation_level=None, timeout=2)
    conn.row_factory = sqlite3.Row
    try:
        if create:
            conn.execute("PRAGMA journal_mode=WAL")
            conn.executescript(SCHEMA)
            if "grant_id" not in {row[1] for row in conn.execute("PRAGMA table_info(capture_grants)")}:
                conn.execute("ALTER TABLE capture_grants ADD COLUMN grant_id TEXT NOT NULL DEFAULT ''")
        if write:
            conn.execute("BEGIN IMMEDIATE")
        yield conn
        if write:
            conn.commit()
    finally:
        conn.close()


def desktop_recipient(conn):
    """No fallback to another phone after an explicit choice expires or is revoked."""
    selected = conn.execute("SELECT device,until FROM desktop_recipient WHERE slot=1").fetchone()
    now = time.time()
    if selected is not None:
        row = conn.execute("SELECT key FROM devices WHERE key=? AND until=? AND until>?",
                           (*selected, now)).fetchone()
        return row[0] if row else None
    rows = conn.execute("SELECT key FROM devices WHERE until>? LIMIT 2", (now,)).fetchall()
    return rows[0][0] if len(rows) == 1 else None


def signal(conn, name, state):
    conn.execute("INSERT OR REPLACE INTO bridge VALUES(?,?,?)",
                 (name, time.time(), json.dumps(state)))


def fresh(conn, name):
    row = conn.execute("SELECT value FROM bridge WHERE name=? AND updated BETWEEN ? AND ?",
                       (name, time.time() - 6, time.time() + 1)).fetchone()
    return json.loads(row[0]) if row else {}


def starting(conn):
    """A display hint only. A delayed heartbeat can never authorise a command."""
    now = time.time()
    row = conn.execute("SELECT updated,value FROM bridge WHERE name='desktop' "
                       "AND updated BETWEEN ? AND ?", (now - 45, now + 1)).fetchone()
    if row and (json.loads(row["value"]).get("models") or {}).get("phase") == "loading":
        return True
    return bool(conn.execute("SELECT 1 FROM bridge WHERE name='launch' AND updated BETWEEN ? AND ?",
                             (now - 30, now + 1)).fetchone())


def _owned(conn, key, ident):
    return bool(ident and conn.execute(
        "SELECT 1 FROM commands WHERE id=? AND device=? AND kind IN ('chat','follow')",
        (ident, key)).fetchone())


def follow_state(conn, key, desktop):
    """Keep a waiting draft private until the corresponding turn really starts."""
    waiting = desktop.get("waiting")
    if waiting:
        return "", waiting if _owned(conn, key, waiting.get("id")) else None
    parent = desktop.get("afterId")
    active = desktop.get("activity") or {}
    if (not parent or parent != desktop.get("stopId") or not active or desktop.get("in_call")
            or not desktop.get("busy") or (desktop.get("models") or {}).get("phase") != "ready"):
        return "", None
    request = active.get("requestId")
    if request and (request != parent or not _owned(conn, key, request)):
        return "", None
    return parent, None


def claim_follow(ident):
    """Recheck revocation and device expiration just before running a queued message."""
    try:
        with db(write=True) as conn:
            return bool(fresh(conn, "server").get("live") and conn.execute(
                "UPDATE commands SET result='sent' WHERE id=? AND kind='follow' AND result='queued' "
                "AND device IN (SELECT key FROM devices WHERE until>?)", (ident, time.time())).rowcount)
    except (OSError, ValueError, sqlite3.Error):
        return False


def finished(ident, result):
    """The desktop worker can finish before the IPC thread returns from submit."""
    if not ident:
        return
    try:
        with db(write=True) as conn:
            conn.execute("UPDATE commands SET result=? WHERE id=? AND kind IN ('chat','follow') "
                         "AND result IN ('sending','sent','queued')", (result, ident))
    except (OSError, ValueError, sqlite3.Error):
        pass  # No phone host. Never block the desktop's next turn on a receipt.


def submit(conn, key, command, kind, payload):
    desktop = fresh(conn, "desktop")
    if not desktop:
        raise ValueError("Открой Эру на ПК для диалога.")
    if kind in ("chat", "model", "follow"):
        model = desktop.get("models") or {}
        if model.get("phase") == "loading":
            raise ValueError("На ПК загружается модель. Дождись окончания.")
        if payload.get("modelVersion") and payload["modelVersion"] != model.get("version"):
            raise ValueError("Модель изменилась. Проверь выбор и повтори запрос.")
        if kind == "model" and (desktop.get("in_call") or fresh(conn, "talk")):
            raise ValueError("Заверши разговор перед сменой модели.")
        if kind == "follow":
            parent, _ = follow_state(conn, key, desktop)
            if (not parent or payload.get("afterId") != parent or not payload.get("modelVersion")
                    or payload.get("provider") or fresh(conn, "talk")):
                raise ValueError("Запрос уже сменился. Проверь ответ и отправь уточнение отдельно.")
        if (desktop.get("busy") and kind != "follow") or conn.execute(
                "SELECT 1 FROM commands WHERE result IN ('','sending') AND kind IN ('chat','model','follow') "
                "AND created>?", (time.time() - 8,)).fetchone():
            raise ValueError("Эра уже приняла запрос. Дождись окончания или нажми «Стоп».")
    if kind == "stop":
        selected = payload.get("stopId")
        if not isinstance(selected, str) or not selected or desktop.get("in_call"):
            raise ValueError("Для остановки выбери текущий запрос. Обнови диалог.")
        # A newly submitted chat can still be in transit to the desktop.
        if payload.get("waitingOnly"):
            _, waiting = follow_state(conn, key, desktop)
            if not waiting or waiting.get("id") != selected:
                raise ValueError("Уточнения уже нет в очереди. Проверь диалог.")
        elif selected != desktop.get("stopId") and not conn.execute(
                "SELECT 1 FROM commands WHERE device=? AND kind='chat' AND id=? "
                "AND result IN ('','sending','sent') AND created>?", (key,selected,time.time()-10)).fetchone():
            raise ValueError("Запрос уже сменился. Обнови диалог.")
    payload["target"] = desktop["id"]
    conn.execute("INSERT INTO commands(id, device, created, kind, payload) VALUES(?,?,?,?,?)",
                 (command, key, time.time(), kind, json.dumps(payload)))


def _take(conn, target, busy, *, allow_follow=False):
    now = time.time()
    conn.execute("UPDATE commands SET result='expired', payload='' WHERE result='' AND created<?",
                 (now - 8,))
    row = conn.execute("SELECT id,kind,device,payload FROM commands WHERE result='' "
                       "ORDER BY (kind='stop') DESC,created LIMIT 1").fetchone()
    if not row:
        return
    data = json.loads(row["payload"])
    valid = (data.get("target") == target and fresh(conn, "server").get("live")
             and conn.execute("SELECT 1 FROM devices WHERE key=? AND until>?",
                              (row["device"], now)).fetchone())
    ready = allow_follow if row["kind"] == "follow" else not busy or row["kind"] == "stop"
    state = "sending" if valid and ready else "rejected"
    if state == "sending" and row["kind"] == "stop" and not data.get("waitingOnly"):
        # Overtake only the named pending message, even across a slow poll.
        data["removed"] = bool(conn.execute("UPDATE commands SET result='rejected', payload='' WHERE result='' "
                     "AND kind='chat' AND device=? AND id=? AND rowid < (SELECT rowid FROM commands WHERE id=?)",
                     (row["device"], data.get("stopId"), row["id"])).rowcount)
    # Reserve before waking the worker. A very short turn can finish in this thread's gap.
    saved = "queued" if state == "sending" and row["kind"] == "follow" else state
    conn.execute("UPDATE commands SET result=?, payload='' WHERE id=?", (saved, row["id"]))
    if state == "sending":
        return row["id"], row["kind"], data


class DesktopLink:
    def __init__(self, owner):
        self.owner = owner
        self.ident = secrets.token_hex(12)
        self.closed = threading.Event()
        self.call = None
        self._last_call = ""
        self._model_menu = None
        self.worker = threading.Thread(target=self._run, name="era-phone", daemon=True)

    def start(self):
        self.worker.start()

    def stop(self):
        self.closed.set()
        if self.call is not None:
            self.call.stop()
        if self.worker.is_alive():
            self.worker.join(1)

    def _target(self):
        if self.talking():
            return ""
        owner = self.owner
        selected = getattr(owner.turns,"target",lambda:"")()
        if selected or owner.state().value != "speaking":
            return selected
        # Speech can outlive the request. Each interruption changes its generation.
        generation = getattr(owner,"speak_gen",None)
        number, source = getattr(owner,"_speech_target",(None,""))
        return source if source and number == generation else f"{self.ident}-{generation}"

    def _stop_selected(self, data):
        if data.get("removed"):
            return True
        selected = data.get("stopId")
        owner = self.owner
        if not selected or self.talking():
            return False
        if data.get("waitingOnly"):
            if owner.turns.cancel_after(selected):
                finished(selected, "removed")
                return True
            return False
        if owner.turns.stop_selected(selected,owner._stop_from_panel):
            finished(selected, "stopped")
            return True
        # A late stop during playback must not halt a subsequent model request.
        generation = getattr(owner, "speak_gen", None)
        if (generation is not None and owner.state().value == "speaking"
                and selected == self._target() and not owner.turns.target()):
            return owner._stop_speech(expected_generation=generation)
        return False

    def _models(self):
        from . import models

        state = models.snapshot(self.owner)
        if state is not None:
            # Parsing the inactive profile on every voice heartbeat is unnecessary.
            if not self._model_menu or self._model_menu[0] != state["version"]:
                try:
                    self._model_menu = state["version"], models.choices()
                except Exception:
                    # Other commands, especially Stop, must remain available.
                    self._model_menu = state["version"], []
            state["choices"] = self._model_menu[1]
        return state

    def step(self):
        if not database().is_file() or self.closed.is_set():
            return False
        _, follower = getattr(self.owner.turns, "follow_slot", lambda: ("",""))()
        with db() as conn:
            server = fresh(conn, "server")
            discard = follower and server and (not server.get("live") or not conn.execute(
                "SELECT 1 FROM commands c JOIN devices d ON c.device=d.key "
                "WHERE c.id=? AND c.kind='follow' AND c.result='queued' AND d.until>?",
                (follower, time.time())).fetchone())
        if discard and self.owner.turns.cancel_after(follower):
            finished(follower, "cancelled")
        if not server:
            return False
        selected = self._target()
        busy = self.owner.turns.busy() or self.owner.turns.pending() is not None
        activity = getattr(self.owner, "_mobile_activity", None) if busy else None
        preview = activity.snapshot() if activity else None
        model = self._models()
        after, follower = getattr(self.owner.turns, "follow_slot", lambda: ("",""))()
        waiting = None
        if follower:
            from .core import clean
            item = self.owner.turns.pending()
            if item and len(item) >= 6 and item[5] == follower:
                waiting = dict(id=follower, text=clean(item[0], 600), attachments=len(item[1] or []))
        if not preview or not model or model.get("id") == "api" or after != selected:
            after, waiting = "", None
        stable = selected if selected == self._target() else ""
        with db(write=True) as conn:
            conn.execute("DELETE FROM bridge WHERE name='launch'")
            signal(conn, "desktop", dict(id=self.ident, busy=busy, state=self.owner.state().value,
                                         talk=True, activity=preview, in_call=self.talking(),
                                         models=model, afterId=after, waiting=waiting, stopId=stable))
            invite = fresh(conn, "talk")
            if (not invite or invite.get("id") != self.ident or invite.get("token") == self._last_call
                    or not fresh(conn, "server").get("live") or not conn.execute(
                        "SELECT 1 FROM devices WHERE key=? AND until>?",
                        (invite.get("device"), time.time())).fetchone()):
                invite = None
            loading = (model or {}).get("phase") == "loading"
            if loading:
                invite = None
            cmd = _take(conn, self.ident, busy or loading or bool(invite),
                        allow_follow=bool(after and not follower and not invite and not loading
                                          and not self.talking()))
        if invite and not self.closed.is_set() and not self.talking():
            from .live_desktop import DesktopCall
            self._last_call = invite["token"]
            self.call = DesktopCall(self.owner, invite)
            self.call.start()
        if cmd:
            ident, kind, data = cmd
            result = "rejected"
            try:
                if self.closed.is_set() or self.owner.turns.closed():
                    return False
                if kind == "stop":
                    result = "sent" if self._stop_selected(data) else "rejected"
                elif kind == "model":
                    if self.talking() or not model:
                        return False
                    answer = self.owner._select_backend(data["backend"], phone=data)
                    if answer == "ок":
                        result = "sent"
                elif kind in ("chat", "follow"):
                    from era import jobs
                    if data.get("modelVersion") and data["modelVersion"] != (model or {}).get("version"):
                        return False
                    if data.get("provider", "") != jobs.api_target(getattr(self.owner, "cfg", {})):
                        return False
                    attachments = data.get("attachments") or None
                    handle_mobile = getattr(self.owner, "handle_mobile", None)
                    if kind == "follow":
                        if not handle_mobile or not after or data["afterId"] != after or data.get("provider"):
                            return False
                        result = handle_mobile(data["text"], attachments, ident, after=after,
                                               version=data["modelVersion"])
                    elif handle_mobile is not None:
                        result = handle_mobile(data["text"], attachments, ident)
                    else:
                        self.owner.handle(data["text"], attachments)
                        result = "sent"
                else:
                    return False
            finally:
                updated = self._models() if kind == "model" else None
                with db(write=True) as conn:
                    conn.execute("UPDATE commands SET result=? WHERE id=? AND result=?",
                                 (result, ident, "queued" if kind == "follow" else "sending"))
                    if updated:
                        desktop = fresh(conn, "desktop")
                        if desktop.get("id") == self.ident:
                            signal(conn, "desktop", dict(desktop, models=updated))
        return True

    def talking(self):
        return self.call is not None and self.call.active.is_set()

    def _run(self):
        # Publish on launch, including the first second when a phone may
        # already be showing the composer. Closing interrupts either interval.
        while not self.closed.is_set():
            try:
                beat = self.step()
            except Exception:
                # IPC failures must not terminate the desktop or replay a claimed turn.
                beat = False
            if self.closed.wait(0.45 if beat else 2):
                break
        try:
            if database().is_file():
                with db(write=True) as conn:
                    if fresh(conn, "desktop").get("id") == self.ident:
                        conn.execute("DELETE FROM bridge WHERE name='desktop'")
        except sqlite3.Error:
            pass
