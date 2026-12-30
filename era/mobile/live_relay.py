"""One short-lived, authenticated WSS link between a foreground phone and VoiceLoop.

The desktop dials the existing private TLS listener. No new port or audio files.
Only a single-use invitation is exchanged through the existing IPC database.
"""
from __future__ import annotations

import asyncio
import contextlib
import json
import secrets
import time

from aiohttp import web, WSMsgType

from era import jobs, tlog
from . import bridge
from .access import DEVICE_KEY
from .core import Problem
from .routes import ROUTE

LINK = "/api/talk/desktop"


def _desktop():
    with bridge.db() as conn:
        return bridge.fresh(conn, "desktop")


def _publish(value):
    with bridge.db(write=True) as conn:
        bridge.signal(conn, "talk", value)


class LiveRelay:
    def __init__(self, routes, access):
        self.routes, self.access = routes, access
        self.route = self.peer = None
        self.phone = self.desk = None
        self.secret = None
        self.joined = asyncio.Event()
        self.ended = asyncio.Event()
        self.stopping = False

    def _permitted(self):
        # The desktop connects from our own address. Keep checking the original
        # phone too, even if it left the allowed peer list after the handshake.
        return (not self.stopping and self.access.live and self.route is not None
                and self.routes.permits(self.route, self.peer))

    async def desktop(self, request):
        # A browser, even a paired one, cannot take the desktop side of a call.
        if (request.method != "GET" or request[ROUTE] is not self.route
                or request.remote != self.route.ip or "Origin" in request.headers
                or not self.secret or not self._permitted() or self.desk
                or not secrets.compare_digest(self.secret, request.headers.get("X-Era-Link", ""))):
            raise web.HTTPForbidden()
        self.secret = None
        ws = web.WebSocketResponse(heartbeat=20, max_msg_size=256 * 1024, compress=False)
        self.desk = ws
        try:
            await ws.prepare(request)
            self.joined.set()
            await self.ended.wait()
        finally:
            await ws.close()
        return ws

    async def _copy(self, source, dest, microphone):
        started, size = time.monotonic(), 0
        async for msg in source:
            if not self._permitted():
                raise Problem("Доступ к разговору отозван.")
            if msg.type == WSMsgType.BINARY:
                if microphone:
                    size += len(msg.data)
                    elapsed = time.monotonic() - started
                    if (not 0 < len(msg.data) <= 8192 or len(msg.data) % 2
                            or size > 32000 * (elapsed + 2.5)):
                        raise Problem("Неверный поток с микрофона.")
                    if elapsed > 10:
                        started, size = time.monotonic(), 0
                async with asyncio.timeout(15):
                    await dest.send_bytes(msg.data)
            elif msg.type == WSMsgType.TEXT:
                if microphone:
                    if len(msg.data) > 150:
                        return
                    cmd = json.loads(msg.data)
                    if not isinstance(cmd, dict) or cmd.get("action") not in (
                            "stop", "mute", "resume", "playing", "drained"):
                        return
                async with asyncio.timeout(15):
                    await dest.send_str(msg.data)
            else:
                break
        # Record only transport metadata. Never persist peer addresses or frame contents.
        error = source.exception()
        tlog.event("phone.link_closed", side="phone" if microphone else "desktop",
                   code=source.close_code, error=type(error).__name__ if error else "")

    async def _monitor(self, cookie, key, owner, target, version):
        while True:
            await asyncio.sleep(.45)
            if (not self._permitted() or self.access.version != version or
                    await asyncio.to_thread(self.access.check, cookie) != ("ok", key)):
                raise Problem("Доступ к разговору отозван.")
            if (await asyncio.to_thread(_desktop)).get("id") != owner:
                raise Problem("Нет связи с настольной Эрой.")
            if await asyncio.to_thread(jobs.api_target) != target:
                raise Problem("Модель изменилась. Начни разговор заново.")

    async def _start(self, request, ws, tasks, version):
        hello = await asyncio.wait_for(ws.receive_json(), 6)
        if not isinstance(hello, dict) or hello.get("action") != "start":
            return
        desktop = await asyncio.to_thread(_desktop)
        if not desktop.get("talk") or not desktop.get("id"):
            raise Problem("Открой обновлённую Эру на ПК. Если она уже открыта, перезапусти её.")
        if (desktop.get("models") or {}).get("phase") == "loading":
            raise Problem("Модель ещё загружается. Дождись её запуска.")
        if desktop.get("busy"):
            raise Problem("Эра занята. Дождись ответа и начни разговор.")
        target = await asyncio.to_thread(jobs.api_target)
        if target != hello.get("target") or (target and hello.get("confirmed") is not True):
            raise Problem("Проверь модель и подтверди разговор.")
        key = request[DEVICE_KEY]
        cookie = request.cookies["__Host-era"]
        if (await asyncio.to_thread(self.access.check, cookie) != ("ok",key)
                or self.access.version != version or not self._permitted()):
            raise Problem("Сеанс завершён.")
        tasks.append(asyncio.create_task(self._monitor(cookie, key, desktop["id"], target, version)))
        self.secret = secrets.token_hex(32)
        await asyncio.to_thread(_publish, dict(id=desktop["id"], device=key, token=self.secret,
                                               ip=self.route.ip, target=target,
                                               background=hello.get("background") is True))
        joining = asyncio.create_task(self.joined.wait())
        early = asyncio.create_task(ws.receive())
        tasks.extend([joining,early])
        done, _ = await asyncio.wait(tasks, timeout=6, return_when=asyncio.FIRST_COMPLETED)
        if early in done:
            return
        early.cancel()
        await asyncio.gather(early, return_exceptions=True)
        tasks.remove(early)
        if tasks[0] in done:
            tasks[0].result()
        if not joining.done() or self.desk is None:
            raise Problem("Настольная Эра не подключилась. Перезапусти её на ПК.")
        tasks.remove(joining)
        await asyncio.to_thread(_publish, {})
        if not self._permitted() or self.access.version != version:
            raise Problem("Доступ к разговору отозван.")
        tasks.extend((asyncio.create_task(self._copy(ws, self.desk, True)),
                      asyncio.create_task(self._copy(self.desk, ws, False))))
        done, _ = await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
        for task in done:
            task.result()

    async def connect(self, request):
        if not self.access.live or self.stopping or request.headers.get("Origin") != request[ROUTE].origin:
            raise web.HTTPForbidden()
        # A muted handset sends no microphone frames. The former 2.5 s pong
        # deadline was shorter than a temporary stall while loading a result.
        ws = web.WebSocketResponse(heartbeat=20, max_msg_size=8192, compress=False)
        if not ws.can_prepare(request).ok:
            raise web.HTTPBadRequest()
        if self.phone is not None:
            await ws.prepare(request)
            await ws.send_json({"event":"error", "message":"Другой разговор уже идёт."})
            await ws.close()
            return ws
        self.phone = ws
        self.route, self.peer = request[ROUTE], request.remote
        self.joined, self.ended = asyncio.Event(), asyncio.Event()
        version = self.access.version
        tasks = []
        try:
            await ws.prepare(request)
            await self._start(request, ws, tasks, version)
        except (Problem, OSError, ValueError, TypeError, RuntimeError, KeyError) as exc:
            if ws.prepared and not ws.closed:
                message = str(exc) if isinstance(exc, Problem) else "Разговор прерван. Проверь связь с ПК."
                with contextlib.suppress(OSError, RuntimeError):
                    await ws.send_json({"event":"error", "message":message})
        finally:
            self.secret = None
            for task in tasks:
                task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)
            self.ended.set()
            try:
                await asyncio.to_thread(_publish, {})
                if ws.prepared:
                    await ws.close()
            finally:
                self.phone = self.desk = self.route = self.peer = None
        return ws

    async def shutdown(self, app):
        self.stopping = True
        if self.phone:
            await self.phone.close(code=1001)
        self.ended.set()

    def register(self, app):
        app.router.add_get("/api/talk", self.connect, allow_head=False)
        app.router.add_get(LINK, self.desktop, allow_head=False)
        app.on_shutdown.append(self.shutdown)
