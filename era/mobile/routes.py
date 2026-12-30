"""Private listeners of a single mobile application. Never bind a wildcard address."""
from __future__ import annotations

import asyncio
import os
import re
import time

from aiohttp import web

from . import identity, network, tailnet

ROUTE = web.RequestKey("era_transport", object)


def enrolled() -> str:
    try:
        value = (identity.directory() / "tailscale.binding").read_text(encoding="ascii").strip()
        return value if re.fullmatch(r"[a-f0-9]{64}", value) else ""
    except (OSError, UnicodeError):
        return ""


def remember(tail):
    """Opt in during a local build only. No name, addresses or Tailscale keys are stored here."""
    dest = identity.directory() / "tailscale.binding"
    if tail is None:
        dest.unlink(missing_ok=True)
        return
    tmp = dest.with_suffix(".new")
    with tmp.open("w", encoding="ascii") as out:
        out.write(tail.binding)
    os.replace(tmp, dest)


def detect_wifi():
    import subprocess
    try:
        return network.detect()
    except (OSError, ValueError, subprocess.SubprocessError, RuntimeError):
        return None


class Routes:
    """Keep Wi-Fi and the approved private network independent, including after sleep."""
    def __init__(self, wifi, binding=""):
        self.wifi = wifi
        self.binding = binding
        self.tail = None
        self.active = {}
        self._sites = {}
        self._check = 0.0
        self._poll = None

    def route(self, request):
        sock = request.transport.get_extra_info("sockname") if request.transport else None
        return self.active.get(sock[0]) if sock else None

    def permits(self, route, peer):
        return self.active.get(route.ip) is route and route.contains(peer)

    @property
    def summary(self):
        return ("Wi-Fi" if self.wifi and self.wifi.ip in self.active else "",
                "Tailscale" if self.tail and self.tail.ip in self.active else "")

    async def _listen(self, runner, route):
        ctx = await asyncio.to_thread(identity.context, route.ip)
        site = web.TCPSite(runner, route.ip, network.PORT, ssl_context=ctx)
        try:
            await site.start()
        except BaseException:
            await site.stop()
            raise
        self._sites[route.ip] = site
        self.active[route.ip] = route

    async def _refresh_tail(self, runner):
        tail = self.tail
        if tail is not None:
            if not await asyncio.to_thread(tail.connected):
                await self._remove(tail)
                return
        else:
            tail = await asyncio.to_thread(tailnet.detect)
            if tail is None or self.binding != tail.binding:
                return
            self.tail = tail
        if tail.ip not in self.active:
            await self._listen(runner, tail)

    async def _remove(self, route):
        self.active.pop(route.ip, None)
        site = self._sites.pop(route.ip, None)
        if site:
            await site.stop()

    async def start(self, runner):
        if self.wifi:
            try:
                await self._listen(runner, self.wifi)
            except OSError:
                if not self.binding:
                    raise
                self.wifi = None
        if self.binding:
            await self._check_tail(runner)
        if not self.active and not self.binding:
            raise ValueError("Нет доступной частной сети.")

    async def _check_tail(self, runner):
        self._check = time.monotonic()
        try:
            await self._refresh_tail(runner)
        except (OSError, RuntimeError, ValueError):
            if self.tail:
                await self._remove(self.tail)

    async def tick(self, runner):
        if self._poll and self._poll.done():
            await self._poll
            self._poll = None
        if self.binding and time.monotonic() - self._check >= 4 and not self._poll:
            # A slow Windows service must not stall the desktop heartbeat.
            self._poll = asyncio.create_task(self._check_tail(runner))
        for item in tuple(self.active.values()):
            if isinstance(item, network.Wifi) and item is not self.wifi:
                await self._remove(item)

    async def close(self):
        if self._poll:
            self._poll.cancel()
            await asyncio.gather(self._poll, return_exceptions=True)
        self.active.clear()
