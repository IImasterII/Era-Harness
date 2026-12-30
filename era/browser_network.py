"""Read-only network for Era's temporary, signed-out browser.

Chromium has no direct transport. Its context routes GET/HEAD requests through
this module, including subresources. Resolve, validate and connect to the same
public IP. Preserve the original authority, certificate validation and SNI.
"""
from __future__ import annotations

import asyncio
import ipaddress
import socket
import ssl
import time
import zlib
import re
from urllib.parse import urljoin, urlsplit

import httpx

from era import web

_MAX_BODY = 8 * 1024 * 1024
_BLOCKED = {"media", "eventsource", "websocket", "manifest", "ping", "texttrack"}
_RESPONSE = {"content-type", "content-language", "content-security-policy", "permissions-policy",
             "x-content-type-options", "content-disposition", "access-control-allow-origin",
             "access-control-expose-headers", "cross-origin-resource-policy",
             "cross-origin-opener-policy", "cross-origin-embedder-policy", "x-frame-options",
             "location", "referrer-policy", "timing-allow-origin", "vary", "last-modified"}


def public_url(value):
    text = str(value or "").strip()
    if not text or len(text) > 8192 or "\\" in text or any(ord(ch) < 32 for ch in text):
        raise ValueError("Нужен обычный публичный HTTP(S) адрес.")
    try:
        parts = urlsplit(text)
        port = parts.port
        url = httpx.URL(text)
    except (ValueError, httpx.InvalidURL):
        raise ValueError("Не удалось разобрать публичный адрес.") from None
    host = url.host.rstrip(".").lower()
    if (parts.scheme not in {"http", "https"} or not host or parts.username is not None
            or parts.password is not None or "%" in host or host == "localhost"
            or host.endswith((".local", ".localhost", ".internal", ".lan", ".home.arpa", ".ts.net"))
            or port not in {None, 443 if parts.scheme == "https" else 80}):
        raise ValueError("Только публичные веб-страницы без учётных данных и нестандартных портов.")
    if web.is_blocked_rf("https://" + host) or web._proxy():
        raise ValueError("Браузер не меняет маршрут через прокси. Используй read_page или web_search.")
    try:
        address = ipaddress.ip_address(host)
    except ValueError:
        if "." not in host:
            raise ValueError("Нужен внешний домен.") from None
    else:
        _public(address)
    return url


def _public(address):
    ip = getattr(address, "ipv4_mapped", None) or address
    if (not ip.is_global or ip.is_loopback or ip.is_reserved or ip.is_multicast
            or ip.is_link_local or ip.is_unspecified or ip.is_private
            or getattr(ip, "sixtofour", None) or getattr(ip, "teredo", None)):
        raise ValueError("Локальные и служебные адреса закрыты для внутреннего браузера.")


async def resolve(host, port):
    infos = await asyncio.get_running_loop().getaddrinfo(host, port, type=socket.SOCK_STREAM)
    addresses = list(dict.fromkeys(ipaddress.ip_address(info[4][0]) for info in infos))
    if not addresses:
        raise ValueError("Не удалось найти сервер сайта.")
    for ip in addresses:
        _public(ip)
    return str(min(addresses, key=lambda ip: ip.version))


def _decoder(value):
    encoding = value.lower().strip()
    if encoding in ("", "identity"):
        return None
    if encoding == "gzip":
        return zlib.decompressobj(16 + zlib.MAX_WBITS)
    raise ValueError("Сайт прислал неподдерживаемое сжатие.")


class PublicReader:
    def __init__(self):
        self.ssl = ssl.create_default_context()
        self.lock = asyncio.Semaphore(26)
        self.static = {}
        self.static_size = 0
        self.clients = {}
        self.addresses = {}
        self.running_scripts = 0
        self.script_update = 0.0
        self.reset()
        self.closed = False

    def reset(self):
        self._redirects = {}
        self.error = ""
        self.blocked = 0
        self.requests = 0
        self.bytes = 0

    def redirect(self, page, *, source=None):
        pending = self._redirects.pop(page, None)
        if not pending or self.closed:
            return None
        initial, target = pending
        if source is not None:
            requested = httpx.URL(source)
            # A URL with just an authority acquires a slash in Chromium.
            if (initial.scheme, initial.netloc, initial.raw_path) != (
                    requested.scheme, requested.netloc, requested.raw_path):
                return None
        return public_url(target)

    async def close(self):
        self.closed = True
        self._redirects.clear()
        await asyncio.gather(*(s.aclose() for s in self.clients.values()), return_exceptions=True)
        self.clients.clear()
        self.static.clear()
        self.static_size = 0

    async def interactive(self, timeout=8.0):
        """Wait for the initial batch of script imports before JS-dependent input.

        Unrelated polling, images, analytics and live data need not finish.
        """
        until = time.monotonic() + timeout
        while (not self.closed and time.monotonic() < until and
               (self.running_scripts or time.monotonic() - self.script_update < .26)):
            await asyncio.sleep(.08)

    async def fetch(self, request):
        url = public_url(request.url)
        host = url.raw_host.decode("ascii")
        port = 443 if url.scheme == "https" else 80
        if host not in self.addresses:
            if len(self.addresses) >= 100:
                raise ValueError("Слишком много разных серверов на странице.")
            self.addresses[host] = await resolve(host, port)
        key = (host, port)
        if key not in self.clients:
            self.clients[key] = httpx.AsyncClient(
                verify=self.ssl, timeout=httpx.Timeout(9, connect=5), trust_env=False,
                follow_redirects=False, limits=httpx.Limits(max_connections=18, max_keepalive_connections=10, keepalive_expiry=25))
        headers = {key: value for key, value in request.headers.items()
                   if key in {"user-agent", "accept", "accept-language", "sec-fetch-dest",
                              "sec-fetch-mode", "sec-fetch-site", "origin", "x-requested-with",
                              "x-github-next-global-id", "x-github-target"}}
        headers.update({"host": url.netloc.decode("ascii"), "accept-encoding": "gzip, identity"})
        # Playwright routing disables Chromium's HTTP cache. Share only explicitly
        # public, cacheable assets, with identical request headers, inside this turn.
        static = (request.method == "GET" and request.resource_type in
                  {"script", "stylesheet", "font", "image"})
        cache_key = (str(url), tuple(sorted(headers.items())))
        if static and cache_key in self.static:
            expiry, item = self.static[cache_key]
            if time.monotonic() < expiry:
                return item
            self.static_size -= len(item["body"])
            del self.static[cache_key]
        remote = httpx.Request(request.method, url.copy_with(host=self.addresses[host]), headers=headers,
                               extensions={"sni_hostname": host})
        response = await self.clients[key].send(remote, stream=True)
        try:
            headers = {k: v for k, v in response.headers.items() if k in _RESPONSE}
            if "attachment" in headers.get("content-disposition", "").lower():
                raise ValueError("Сайт предложил загрузку файла. Встроенный браузер только читает страницы.")
            if response.is_redirect:
                if response.status_code not in {301, 302, 303, 307, 308} or not headers.get("location"):
                    raise ValueError("Сайт вернул неверное перенаправление.")
                dest = public_url(urljoin(str(url), headers["location"]))
                if url.scheme == "https" and dest.scheme != "https":
                    raise ValueError("Сайт перенаправляет на незащищённое соединение.")
                headers["location"] = str(dest)
            if request.is_navigation_request() and response.status_code in {401, 403, 429}:
                raise ValueError("Сайт ограничил доступ. Выбери другой источник без обхода ограничения.")
            if int(response.headers.get("content-length") or 0) > _MAX_BODY:
                raise ValueError("Ресурс больше 8 МБ.")
            buf = bytearray()
            decoder = _decoder(response.headers.get("content-encoding", ""))
            async for chunk in response.aiter_raw(65536):
                if decoder:
                    chunk = decoder.decompress(chunk, _MAX_BODY + 1 - len(buf))
                self.bytes += len(chunk)
                if len(buf) + len(chunk) > _MAX_BODY or self.bytes > 64 * 1024 * 1024:
                    raise ValueError("Слишком большой объём данных на странице.")
                buf.extend(chunk)
            if decoder and request.method != "HEAD" and response.status_code == 200 and not decoder.eof:
                raise ValueError("Обрыв при чтении сжатого ресурса.")
            item = dict(status=response.status_code, headers=headers, body=bytes(buf))
            if static and response.status_code == 200 and self.static_size + len(buf) <= 28 * 1024 * 1024:
                cc = response.headers.get("cache-control", "").lower()
                ttl = re.search(r"\bmax-age\s*=\s*(\d{1,10})\b", cc)
                if (ttl and ("public" in cc or "immutable" in cc)
                        and not any(k in cc for k in ("private", "no-store", "no-cache"))
                        and "*" not in headers.get("vary", "") and "set-cookie" not in response.headers
                        and cache_key not in self.static and not self.closed):
                    self.static[cache_key] = (time.monotonic() + min(600, int(ttl[1])), item)
                    self.static_size += len(buf)
            return item
        finally:
            await response.aclose()

    async def route(self, route):
        request = route.request
        redirects = self._redirects
        script = request.resource_type == "script"
        if script:
            self.running_scripts += 1
        try:
            self.requests += 1
            if (self.closed or self.requests > 380 or request.method not in {"GET", "HEAD"}
                    or request.resource_type in _BLOCKED or request.post_data_buffer):
                self.blocked += 1
                return await route.abort()
            async with self.lock:
                async with asyncio.timeout(13):
                    item = await self.fetch(request)
            if 300 <= item["status"] < 400:
                # No redirect may escape the pinned connection via Chromium.
                # Only an active top-level GET can be resumed by the browser.
                if (request.is_navigation_request() and request.method == "GET"
                        and request.resource_type == "document" and request.frame.parent_frame is None
                        and item["headers"].get("location") and redirects is self._redirects):
                    redirects[request.frame.page] = (httpx.URL(request.url), item["headers"]["location"])
                    return await route.abort("aborted")
                self.blocked += 1
                return await route.abort()
            await route.fulfill(**item)
        except Exception as exc:
            if request.is_navigation_request() and not self.closed:
                self.error = str(exc) if type(exc) is ValueError else (
                    "Не удалось получить веб-страницу. Проверь адрес или выбери другой источник.")
            try:
                await route.abort()
            except Exception:
                pass  # The tab closed or navigated before its subrequest returned.
        finally:
            if script:
                self.running_scripts -= 1
                self.script_update = time.monotonic()
