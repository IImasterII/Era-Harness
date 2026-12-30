"""Local-only approval and revocation. No administrative route exists on the network."""
from __future__ import annotations

import hashlib
import secrets
import threading
import time

from aiohttp import web

from .bridge import db, desktop_recipient, signal

LIFETIME = 30 * 24 * 60 * 60
SESSION_STATE = web.RequestKey("session_state", str)
DEVICE_KEY = web.RequestKey("device_key", str)


def digest(value):
    return hashlib.sha256(value.encode()).hexdigest()


def device_label(key):
    """Non-secret, non-authorizing label shared by the settings views."""
    short = digest("era-phone-label:" + key)[:8].upper()
    return short[:4] + " " + short[4:]


class Access:
    def __init__(self):
        from .display import Display
        self.display = Display()
        self.lock = threading.RLock()
        self.live = False
        self.version = 0
        self.pending = None
        self.window = 0
        with db(create=True, write=True) as conn:
            conn.execute("DELETE FROM devices WHERE until<=?", (time.time(),))
            conn.execute("DELETE FROM receipts WHERE created<?", (time.time() - LIFETIME,))
            conn.execute("DELETE FROM commands")
            # A server heartbeat is never permission. Only an explicit approval on the PC
            # for the exact, unexpired pairings can restore this group-wide switch.
            conn.execute("""DELETE FROM command_grants WHERE NOT EXISTS (
                SELECT 1 FROM devices d WHERE d.key=command_grants.device AND d.until=command_grants.until)""")
            conn.execute("""DELETE FROM capture_grants WHERE grant_id='' OR NOT EXISTS (
                SELECT 1 FROM devices d WHERE d.key=capture_grants.device AND d.until=capture_grants.until)""")
            total, trusted = conn.execute("""SELECT count(*), count(g.device) FROM devices d
                LEFT JOIN command_grants g ON g.device=d.key AND g.until=d.until""").fetchone()
            self.live = bool(total and total == trusted)
            if not self.live:
                conn.execute("DELETE FROM capture_grants")
                conn.execute("DELETE FROM command_grants")
        self.heartbeat()

    def heartbeat(self):
        with self.lock, db(write=True) as conn:
            signal(conn, "server", {"live": self.live})
            # Long tasks must keep their owner and final receipt even if they
            # finish more than five minutes after acceptance. Never extend
            # retention for payloads, control messages or model switches.
            now = time.time()
            conn.execute("""DELETE FROM commands WHERE created<? AND (
                created<? OR payload<>'' OR kind NOT IN ('chat','follow') OR
                (result NOT IN ('queued','sent') AND id NOT IN (
                    SELECT c.id FROM commands c WHERE c.device=commands.device
                    ORDER BY c.created DESC,c.rowid DESC LIMIT 8)))""", (now-300, now-43200))

    def _set_live(self, conn, enabled):
        self.live = bool(enabled)
        signal(conn, "server", {"live": self.live})
        if not enabled:
            self.version += 1
            self.display.clear()
            conn.execute("UPDATE commands SET result='rejected', payload='' WHERE result IN ('','queued')")

    def suspend(self):
        """Stop this server and its outstanding commands without granting anything on restart."""
        with self.lock, db(write=True) as conn:
            self._set_live(conn, False)

    def allow_commands(self, enabled, *, remember=False):
        with self.lock, db(write=True) as conn:
            conn.execute("DELETE FROM command_grants")
            if not enabled:
                conn.execute("DELETE FROM capture_grants")
            if enabled and remember:
                inserted = conn.execute("""INSERT INTO command_grants(device,until)
                    SELECT key,until FROM devices WHERE until>?""", (time.time(),))
                enabled = inserted.rowcount > 0
            self._set_live(conn, enabled)

    def captures(self):
        with self.lock, db() as conn:
            return self.live and bool(conn.execute("""SELECT 1 FROM capture_grants g
                JOIN devices d ON d.key=g.device AND d.until=g.until WHERE d.until>? LIMIT 1""",
                (time.time(),)).fetchone())

    def allow_captures(self, enabled):
        """Only a local PC action may grant still images to currently paired phones."""
        with self.lock, db(write=True) as conn:
            conn.execute("DELETE FROM capture_grants")
            if self.live and enabled:
                conn.execute("""INSERT INTO capture_grants(device,until,grant_id)
                    SELECT key,until,lower(hex(randomblob(16))) FROM devices WHERE until>?""", (time.time(),))

    def handoff_status(self, key):
        with self.lock, db() as conn:
            return {"label": device_label(key), "recipient": bool(self.live and
                    desktop_recipient(conn) == key)}

    @staticmethod
    def _bindings(conn):
        return tuple(tuple(row) for row in conn.execute("""
            SELECT d.key,d.until,d.created,g.device IS NOT NULL FROM devices d
            LEFT JOIN capture_grants g ON g.device=d.key AND g.until=d.until
            WHERE d.until>? ORDER BY d.created DESC,d.key""", (time.time(),)))

    def handoff_choices(self):
        with self.lock, db() as conn:
            return self._bindings(conn), desktop_recipient(conn)

    def configure_handoff(self, expected, recipient, captures):
        """Apply only the exact bindings reviewed in the local PC window."""
        with self.lock, db(write=True) as conn:
            rows = self._bindings(conn)
            options = {key: until for key, until, _, _ in rows}
            if (not self.live or not rows or rows != expected or
                    recipient is not None and recipient not in options or
                    not set(captures).issubset(options) or
                    len({device_label(key) for key in options}) != len(options)):
                raise ValueError("Список привязок изменился. Открой выбор заново и сверь метки.")
            conn.execute("INSERT OR REPLACE INTO desktop_recipient VALUES (1,?,?)",
                         (recipient or "", options.get(recipient, 0)))
            for key, until, _, enabled in rows:
                if key not in captures:
                    conn.execute("DELETE FROM capture_grants WHERE device=?", (key,))
                elif not enabled:
                    conn.execute("""INSERT OR REPLACE INTO capture_grants(device,until,grant_id)
                        VALUES(?,?,lower(hex(randomblob(16))))""", (key, until))

    def auto_captures(self, key, enabled):
        with self.lock, db(write=True) as conn:
            if not self.live or type(enabled) is not bool:
                raise ValueError("Недоступно.")
            updated = conn.execute("""UPDATE capture_grants SET automatic=? WHERE device=?
                AND until>? AND until=(SELECT until FROM devices WHERE key=?)""",
                (enabled, key, time.time(), key)).rowcount
            if not updated:
                raise ValueError("Сначала разреши снимки в окне телефона на ПК.")

    def arm(self):
        with self.lock:
            self.window = time.monotonic() + 180
            self.pending = None

    def standby(self):
        with self.lock:
            if self.pending and self.pending["end"] <= time.monotonic():
                self.pending = None
            return max(0, int(self.window - time.monotonic())), self.pending

    def request(self, ip):
        with self.lock:
            remains, waiting = self.standby()
            if not remains:
                raise ValueError("Нажми «Добавить телефон» в окне Эры на ПК.")
            if waiting:
                raise ValueError("На ПК уже ожидает запрос. Отклони его перед новой попыткой.")
            secret = secrets.token_urlsafe(32)
            self.pending = {"key": digest(secret), "ip": ip, "code": f"{secrets.randbelow(10**6):06}",
                            "end": time.monotonic() + min(90, remains)}
            return secret, self.pending["code"]

    def decide(self, key, accept):
        with self.lock:
            _, pending = self.standby()
            if not pending or pending["key"] != key:
                return False
            if accept:
                with db(write=True) as conn:
                    # The toggle applies to the entire group. Never extend a prior grant
                    # to an additional device or network by accepting a pairing code.
                    conn.execute("DELETE FROM capture_grants")
                    if conn.execute("DELETE FROM command_grants").rowcount:
                        self._set_live(conn, False)
                    conn.execute("INSERT INTO devices VALUES(?,?,?)",
                                 (key, time.time() + LIFETIME, time.time()))
            self.pending = None
            self.window = 0
            return True

    def check(self, secret):
        if not secret or len(secret) > 64:
            return "guest", ""
        key = digest(secret)
        with self.lock:
            _, pending = self.standby()
            if pending and secrets.compare_digest(pending["key"], key):
                return "pending", key
            with db() as conn:
                if conn.execute("SELECT 1 FROM devices WHERE key=? AND until>?",
                                (key, time.time())).fetchone():
                    return "ok", key
            return "guest", ""

    def count(self):
        with db() as conn:
            return conn.execute("SELECT count(*) FROM devices WHERE until>?", (time.time(),)).fetchone()[0]

    def revoke(self, key=None):
        with self.lock, db(write=True) as conn:
            if not key or self.display.key == key:
                self.display.clear()
            if key is None:
                self.version += 1
                self.pending = None
                self.window = 0
                self.live = False
                signal(conn, "server", {"live": False})
                conn.execute("DELETE FROM capture_grants")
                conn.execute("DELETE FROM desktop_recipient")
                conn.execute("DELETE FROM devices")
                conn.execute("DELETE FROM command_grants")
                conn.execute("DELETE FROM commands")
            else:
                conn.execute("DELETE FROM capture_grants WHERE device=?", (key,))
                conn.execute("UPDATE desktop_recipient SET device='',until=0 WHERE device=?", (key,))
                conn.execute("DELETE FROM devices WHERE key=?", (key,))
                conn.execute("DELETE FROM command_grants WHERE device=?", (key,))
                conn.execute("DELETE FROM commands WHERE device=?", (key,))
                if not conn.execute("SELECT 1 FROM devices WHERE until>?", (time.time(),)).fetchone():
                    self._set_live(conn, False)
                if self.pending and self.pending["key"] == key:
                    self.pending = None
