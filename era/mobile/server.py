"""HTTPS API for a paired WebView. Nothing is mounted as a directory."""
from __future__ import annotations

import asyncio
import codecs
import hashlib
import json
import mimetypes
import os
import re
import sqlite3
import time
from functools import lru_cache
from pathlib import Path
from urllib.parse import quote

from aiohttp import web

from era import config, jobs
from . import core, deliveries, metrics, previews, projects, updates, uploads
from .recordings import MAX_FILE, Recordings
from .lecture_jobs import DELIVERY_LENGTH as NOTES_LENGTH
from .access import DEVICE_KEY, LIFETIME, SESSION_STATE, Access
from .forge import Gallery, thumbnail
from .network import PORT, Wifi
from .live_relay import LINK, LiveRelay
from .routes import ROUTE, Routes

WEB = Path(__file__).parent / "web"
SHARED = WEB.parents[1] / "ui"
FILES = {"/": WEB / "index.html", "/app.js": WEB / "app.js", "/app.css": WEB / "app.css",
         "/icons.js": SHARED / "icons.js", "/quasar.js": SHARED / "quasar.js",
         "/identity.css": SHARED / "identity.css", "/identity.js": SHARED / "identity.js",
         "/era-mark.svg": SHARED / "era-mark.svg",
         "/capabilities.js": SHARED / "capabilities.js", "/capabilities.css": SHARED / "capabilities.css",
         **{"/" + name: WEB / name for name in ("monitor.js","monitor.css","companion.js","companion.css",
             "live-audio.js","live-capture.js","talk.js","talk.css","work.js","work.css",
             "projects.js","projects.css","lectures.js","models.js","handoff.js")}}
COOKIE = "__Host-era"
SECURITY = {
    "Cache-Control": "no-store, private",
    "X-Content-Type-Options": "nosniff",
    "X-Frame-Options": "DENY",
    "Referrer-Policy": "no-referrer",
    "Permissions-Policy": "camera=(), microphone=(self), geolocation=(), payment=()",
    "Content-Security-Policy": ("default-src 'none'; script-src 'self'; style-src 'self'; "
                                "img-src 'self' blob:; media-src 'self'; connect-src 'self'; frame-ancestors 'none'; "
                                "form-action 'none'; base-uri 'none'; object-src 'none'"),
    "Cross-Origin-Resource-Policy": "same-origin",
}


def revision():
    return _revision(tuple((path, info.st_mtime_ns, info.st_size)
                           for path in FILES.values() for info in (path.stat(),)))


@lru_cache(maxsize=2)
def _revision(files):
    digest = hashlib.sha256()
    for path, _, _ in files:
        digest.update(path.read_bytes())
    return digest.hexdigest()[:16]


def _compact_json(value):
    return json.dumps(value, ensure_ascii=False, separators=(",", ":")).encode("utf-8", "backslashreplace")


def _snapshot(key, access, previous, salt, submission=None):
    # Recompute permissions and attachment visibility on every poll. The phone
    # can reuse only the exact sanitized history it already holds in memory.
    data = core.snapshot(key, access)
    if submission:
        data["submission"] = core.check_submission(key, submission)
    history = _compact_json([data["profile"]["target"], data["history"]])
    version = hashlib.blake2s(history, key=salt, digest_size=16).hexdigest()
    data["historyVersion"] = version
    if previous == version:
        del data["history"]
    return data


def failure(message, status=400):
    return web.json_response({"error": message}, status=status)


async def _read(request):
    if request.content_type == "application/json":
        if not request.content_length or request.content_length > 82000:
            raise core.Problem("Слишком большой запрос.")
        return await request.json(), None
    if request.content_type != "multipart/form-data":
        raise core.Problem("Ожидается текст или файл.")
    body = await request.post()
    items = body.getall("file", [])
    meta = body.get("request")
    if (not 1 <= len(items) <= uploads.MAX_FILES or len(body) != 1 + len(items)
            or not isinstance(meta, str) or len(meta) > 82000):
        raise core.Problem("Можно приложить от одного до шести файлов.")
    parts = []
    total = 0
    for item in items:
        if not isinstance(item, web.FileField) or not item.filename:
            raise core.Problem("Не удалось прочитать вложение.")
        data = await asyncio.to_thread(item.file.read, core.UPLOAD + 1)
        total += len(data)
        if len(data) > core.UPLOAD or total > uploads.TOTAL:
            raise core.Problem("До 12 МБ на файл и до 32 МБ на весь запрос.")
        parts.append((item.filename, data))
    return json.loads(meta), parts


_MEDIA = {".mp4": "video/mp4", ".mov": "video/quicktime", ".webm": "video/webm",
          ".mp3": "audio/mpeg", ".m4a": "audio/mp4", ".ogg": "audio/ogg", ".opus": "audio/ogg",
          ".flac": "audio/flac", ".wav": "audio/wav", ".aac": "audio/aac"}
_TEXT = {".md", ".txt", ".json", ".srt", ".vtt", ".csv", ".tsv", ".html", ".htm"}


def _image(stream, thumb):
    from io import BytesIO
    from PIL import Image, ImageOps

    side = 512 if thumb else 1920
    with Image.open(stream, formats=["JPEG", "PNG", "WEBP", "BMP", "GIF", "AVIF"]) as im:
        if im.width * im.height > 40_000_000:
            raise core.Problem("Слишком большое изображение. Сохрани оригинал.")
        im.draft("RGB", (side, side))
        im.thumbnail((side, side), Image.Resampling.LANCZOS, reducing_gap=2)
        out = BytesIO()
        ImageOps.exif_transpose(im).convert("RGB").save(out, "JPEG", quality=85 if thumb else 93)
        return out.getvalue()


async def _send_file(request, path, stream=None, *, allowed=None, audio=None, filename=None, digest=None):
    view = "media" if audio else request.query.get("view", "")
    ext = path.suffix.lower()
    with stream or path.open("rb") as fp:
        info = os.fstat(fp.fileno())
        if info.st_nlink != 1 or not os.path.samestat(info, path.lstat()):
            raise core.Problem("Файл изменён.")
        size = info.st_size
        if view == "text" and ext in uploads.OFFICE:
            from .document_preview import extract
            return web.json_response(await asyncio.to_thread(extract, fp, ext, structured=True))
        if view == "text" and ext in _TEXT:
            limit = 1024 * 1024
            data = await asyncio.to_thread(fp.read, limit)
            try:
                text = codecs.getincrementaldecoder("utf-8-sig")().decode(data, final=size <= limit)
            except UnicodeDecodeError:
                text = data.decode("cp1251", errors="replace")
            result = dict(text=text, truncated=size > limit)
            if ext in {".csv", ".tsv"} and not result["truncated"]:
                from .document_preview import delimited
                if blocks := await asyncio.to_thread(delimited, text, ext):
                    result["blocks"] = blocks
            return web.json_response(result)
        if view in {"thumb", "image"} and ext in {".jpg", ".jpeg", ".webp", ".png", ".gif", ".avif", ".bmp"}:
            body = await asyncio.to_thread(_image, fp, view == "thumb")
            return web.Response(body=body, content_type="image/jpeg")
        start, stop, status = 0, size, 200
        if view == "media" and ext in _MEDIA:
            headers = {"Content-Type": _MEDIA[ext]}
            if audio:
                headers.update(audio)
        elif view:
            raise core.Problem("Для этого файла доступно только сохранение.")
        else:
            kind = (mimetypes.guess_type(str(path))[0] if ext in core.READABLE
                    and ext not in {".htm", ".html"} else None)
            headers = {"Content-Disposition": "attachment; filename*=UTF-8''" + quote(filename or path.name, safe=""),
                       "Content-Type": kind or "application/octet-stream",
                       "X-Content-Type-Options": "nosniff"}
        headers["Accept-Ranges"] = "bytes"
        if digest and not view:
            headers["ETag"] = f'"sha256-{digest}"'
        if ("Range" in request.headers and ("If-Range" not in request.headers or
                                            request.headers["If-Range"] == headers.get("ETag"))):
            try:
                if re.fullmatch(r"bytes=-0+", request.headers["Range"], re.I):
                    raise ValueError
                part = request.http_range
                start = part.start or 0
                if start < 0:
                    start = max(0, size + start)
                stop = min(size, part.stop if part.stop is not None else size)
                if start >= stop:
                    raise ValueError
            except ValueError:
                return web.Response(status=416, headers={"Content-Range": f"bytes */{size}"})
            status = 206
            headers["Content-Range"] = f"bytes {start}-{stop-1}/{size}"
            fp.seek(start)
        remaining = stop - start
        headers["Content-Length"] = str(remaining)
        response = web.StreamResponse(status=status, headers=headers)
        await response.prepare(request)
        next_check = time.monotonic() + 1
        while remaining and request.method != "HEAD":
            if request.transport is None or request.transport.is_closing():
                response.force_close()
                return response
            if allowed and time.monotonic() >= next_check:
                if not await asyncio.to_thread(allowed):
                    response.force_close()
                    if request.transport:
                        request.transport.close()
                    return response
                next_check = time.monotonic() + 1
            chunk = await asyncio.to_thread(fp.read, min(remaining, 64 * 1024))
            if not chunk:
                break
            if request.transport is None or request.transport.is_closing():
                response.force_close()
                return response
            try:
                await response.write(chunk)
            except ConnectionResetError:
                # A seek can abandon an already prepared response. Do not write
                # a second error response or keep reading the old range.
                response.force_close()
                return response
            remaining -= len(chunk)
        await response.write_eof()
        return response


def create_app(wifi: Wifi | Routes, access: Access, gallery=None):
    routes = wifi if isinstance(wifi, Routes) else Routes(wifi)
    if routes is not wifi:
        routes.active[wifi.ip] = wifi
    gallery = gallery or Gallery()
    recordings = Recordings(access)
    limited = asyncio.Semaphore(2)
    last_capture = {}
    preview_store = previews.Previews()
    large = asyncio.Semaphore(1)
    mutation = asyncio.Semaphore(1)
    history_salt = os.urandom(16)
    hits = {}

    @web.middleware
    async def guard(request, handler):
        ip = request.remote
        wifi = routes.route(request)
        if (not request.secure or not wifi or not wifi.contains(ip or "") or request.host != wifi.origin[8:]
                or request.headers.get("Origin", wifi.origin) != wifi.origin
                or request.headers.get("Sec-Fetch-Site") == "cross-site"):
            return failure("Доступ закрыт.", 403)
        request[ROUTE] = wifi
        if request.method == "POST":
            if (request.headers.get("Origin") != wifi.origin or request.headers.get("X-Era") != "mobile"
                    or request.headers.get("Content-Encoding")):
                return failure("Обнови страницу.", 403)
            now = time.monotonic()
            recent = [stamp for stamp in hits.get(ip, []) if stamp > now - 30]
            if len(recent) >= 65:
                return failure("Слишком много запросов. Попробуй через полминуты.", 429)
            hits[ip] = recent + [now]
            limit = MAX_FILE if request.path.startswith("/api/audio/upload/") else uploads.TOTAL+128*1024
            if request.content_length is None or request.content_length > limit:
                return failure("Размер файла превышает предел загрузки.", 413)
        try:
            if request.path == "/favicon.ico":
                return web.Response(status=204)
            if request.path not in FILES and request.path != LINK:
                secret = request.cookies.get(COOKIE, "")
                state, key = await asyncio.to_thread(access.check, secret)
                if state != "ok" and request.path not in {"/api/session", "/api/pair", "/api/logout"}:
                    return failure("Нужно подключить телефон.", 401)
                request[SESSION_STATE], request[DEVICE_KEY] = state, key
            return await handler(request)
        except core.Problem as exc:
            return failure(str(exc), 409)
        except web.HTTPRequestEntityTooLarge:
            return failure("Уменьши размер вложения.", 413)
        except web.HTTPException:
            return failure("Нет такой страницы.", 404)
        except (ValueError, TypeError, KeyError, OSError, sqlite3.Error, RuntimeError):
            return failure("Данные недоступны. Проверь состояние Эры на ПК.", 409)

    app = web.Application(middlewares=[guard], client_max_size=uploads.TOTAL + 128 * 1024,
                          handler_args={"auto_decompress": False})

    async def headers(request, response):
        response.headers.update(SECURITY)
        if request.path == "/" and ROUTE in request:
            wifi = request[ROUTE]
            response.headers["Content-Security-Policy"] = SECURITY["Content-Security-Policy"].replace(
                "connect-src 'self';", f"connect-src 'self' wss://{wifi.origin[8:]}; worker-src 'self';")
        response.headers.pop("Server", None)

    app.on_response_prepare.append(headers)

    async def assets(request):
        path = FILES[request.path]
        mime = {".js": "text/javascript", ".html": "text/html", ".css": "text/css",
                ".svg": "image/svg+xml"}[path.suffix]
        data = path.read_bytes()
        if path.suffix == ".html":
            data = data.replace(b"@VERSION@", revision().encode())
        return web.Response(body=data, content_type=mime, charset="utf-8")

    async def session(request):
        body = {"status": request[SESSION_STATE], "revision": revision(),
                "network": "tailscale" if request[ROUTE] is routes.tail else "wifi"}
        if request[SESSION_STATE] == "pending":
            _, pending = access.standby()
            if pending and request[DEVICE_KEY] == pending["key"]:
                body["code"] = pending["code"]
        return web.json_response(body)

    async def pair(request):
        if request[SESSION_STATE] != "guest":
            return await session(request)
        try:
            secret, code = await asyncio.to_thread(access.request, request.remote)
        except ValueError as exc:
            return failure(str(exc), 409)
        result = web.json_response({"status": "pending", "code": code})
        result.set_cookie(COOKIE, secret, max_age=LIFETIME, secure=True, httponly=True,
                          samesite="Strict", path="/")
        return result

    async def logout(request):
        if request[DEVICE_KEY]:
            await asyncio.to_thread(access.revoke, request[DEVICE_KEY])
        result = web.json_response({"status": "guest"})
        result.set_cookie(COOKIE, "", max_age=0, secure=True, httponly=True, samesite="Strict", path="/")
        return result

    async def snapshot(request):
        data = await asyncio.to_thread(_snapshot, request[DEVICE_KEY], access,
                                       request.headers.get("X-Era-History"), history_salt,
                                       request.headers.get("X-Era-Check"))
        data["network"] = "tailscale" if request[ROUTE] is routes.tail else "wifi"
        data["display"] = access.display.status(request[DEVICE_KEY])
        from . import shares
        rights = await asyncio.to_thread(shares.state, request[DEVICE_KEY])
        data["captures"] = {"allowed": bool(rights.get("allowed")), "automatic": bool(rights.get("automatic"))}
        data["handoff"] = await asyncio.to_thread(access.handoff_status, request[DEVICE_KEY])
        data["revision"] = revision()
        return web.Response(body=_compact_json(data), content_type="application/json", charset="utf-8")

    async def act(request):
        async with mutation:
            async with asyncio.timeout(60):
                payload, attachment = await _read(request)
            if not isinstance(payload, dict):
                return failure("Проверь сообщение.")
            result = await asyncio.to_thread(core.perform, access, request.cookies[COOKIE], payload, attachment)
        return web.json_response(result)

    async def earlier(request):
        return web.json_response(await asyncio.to_thread(core.earlier, request.query.get("before", ""), request[DEVICE_KEY]))

    async def recent(request):
        cfg = await asyncio.to_thread(config.load)
        async with large:
            items = await asyncio.to_thread(deliveries.recent, cfg["brain"])
        for entry in items:
            entry["title"] = core.clean(entry.get("title"), 180)
            entry["summary"] = core.clean(entry.get("summary"), 3000)
        return web.json_response(dict(target=jobs.api_target(cfg), files=items))

    async def update(request):
        async with limited:
            release = await asyncio.to_thread(updates.release)
            return web.json_response({"release": release[0] if release else None})

    async def delivery(request):
        ident = request.match_info["item"]
        if not re.fullmatch("[a-f0-9]{32,64}", ident):
            raise core.Problem("Неизвестный файл.")
        incoming = request.match_info["kind"] == "inputs"
        if "X-Era-Gallery" in request.headers:
            since = request.headers["X-Era-Gallery"]
            if (incoming or len(ident) != 32 or not re.fullmatch(r"[0-9]{12,14}", since)
                    or not access.live or int(since) > await asyncio.to_thread(
                        deliveries.gallery_time, ident, request[DEVICE_KEY])):
                raise core.Problem("Это изображение можно сохранить вручную.")
        if not incoming and len(ident)==NOTES_LENGTH:
            if request.query or request.method!="GET":
                raise web.HTTPNotFound()
            async with limited:
                return await asyncio.to_thread(recordings.notes_file,ident,request[DEVICE_KEY])
        if not incoming and len(ident)==62:
            return await project_file(request)
        if not incoming and len(ident) == 63:
            if request.query or request.method != "GET":
                raise web.HTTPNotFound()
            async with limited:
                release = await asyncio.to_thread(updates.release, ident)
                if not release:
                    raise core.Problem("Сборка недоступна. Проверь обновление заново.")
                meta, data = release
                return web.Response(body=data, content_type="application/vnd.android.package-archive",
                                    headers={"Content-Disposition": f'attachment; filename="Era-Android-{meta["name"]}.apk"'})
        cfg = await asyncio.to_thread(config.load)
        async with limited:
            try:
                path, stream, name, grant, digest = await asyncio.to_thread(deliveries.open_transfer, cfg["brain"], ident,
                                                             incoming=incoming, device=request[DEVICE_KEY])
            except (OSError, ValueError):
                raise core.Problem("Файл перемещён, изменён или недоступен в этом профиле.") from None
            key, secret = request[DEVICE_KEY], request.cookies[COOKIE]

            def allowed():
                if access.check(secret) != ("ok", key):
                    return False
                if grant:
                    from . import shares
                    try:
                        shares.authorize(grant, key)
                    except ValueError:
                        return False
                return "X-Era-Gallery" not in request.headers or access.live

            return await _send_file(request, path, stream, filename=name, allowed=allowed, digest=digest)

    async def task(request):
        return web.json_response(await asyncio.to_thread(core.detail, request.match_info["jid"]))

    async def project_list(request):
        return web.json_response(dict(projects=await asyncio.to_thread(projects.recent)))

    async def project(request):
        value = await asyncio.to_thread(projects.detail, request.match_info["rid"])
        return web.json_response(value)

    async def project_action(request):
        if request.content_type != "application/json":
            raise core.Problem("Проверь команду проекта.")
        async with asyncio.timeout(25):
            payload, _ = await _read(request)
        # A large acceptance copy must not stall stop/revoke on another connection.
        value = await asyncio.to_thread(projects.perform, access, request.cookies[COOKIE], payload)
        return web.json_response(value)

    async def project_receipt(request):
        result = await asyncio.to_thread(projects.receipt, request[DEVICE_KEY],
                                         request.match_info["operation"])
        return web.json_response(dict(receipt=result))

    async def project_file(request):
        ident = request.match_info["item"]
        rid = "run_" + ident[:16]
        secret, key = request.cookies[COOKIE], request[DEVICE_KEY]

        def allowed():
            if access.check(secret) != ("ok", key):
                return False
            try:
                projects._bound(jobs.store(), rid)
                return True
            except (ValueError, OSError, sqlite3.Error):
                return False

        small = request.query.get("small") == "1"
        if small and request.query.get("view") != "media":
            raise core.Problem("Для сохранения доступен оригинал.")

        def open_project():
            path, stream = projects.open_file(rid, ident)
            if not small:
                return path, stream
            with stream:
                return preview_store.open(ident, path, stream, allowed)

        async with limited:
            path, stream = await asyncio.to_thread(open_project)
            try:
                if not await asyncio.to_thread(allowed):
                    raise core.Problem("Телефон больше не подключён.")
                return await _send_file(request, path, stream, allowed=allowed)
            finally:
                stream.close()

    async def file(request):
        path = await asyncio.to_thread(core.download, request.match_info["jid"], request.match_info["item"])
        return await _send_file(request, path)

    async def studio(request):
        return web.json_response({"forge": await asyncio.to_thread(gallery.overview)})

    async def monitor(request):
        return web.json_response(await asyncio.to_thread(metrics.snapshot, request[ROUTE].adapter))

    async def check_tools(request):
        from era import capabilities

        if not access.live:
            raise core.Problem("Разреши команды в окне телефона на ПК.")
        if (request.content_type != "application/json" or request.content_length > 32
                or await request.json() != {}):
            raise core.Problem("Обнови страницу.")
        version = access.version
        result = await asyncio.to_thread(capabilities.report, nodes=True)
        state, key = await asyncio.to_thread(access.check, request.cookies.get(COOKIE, ""))
        if state != "ok" or key != request[DEVICE_KEY] or not access.live or access.version != version:
            return failure("Доступ завершён.", 401)
        return web.json_response(result)

    async def display(request):
        key = request[DEVICE_KEY]
        if not access.live:
            raise core.Problem("Разреши команды в окне телефона на ПК.")
        if request.method == "GET":
            image, frame = await asyncio.to_thread(access.display.frame, key)
            return web.Response(body=image, content_type="image/jpeg", headers={"X-Frame":frame})
        if request.content_type != "application/json" or request.content_length > 2048:
            raise core.Problem("Проверь запрос.")
        body = await request.json()
        if not isinstance(body, dict):
            raise core.Problem("Проверь команду.")
        if body.get("action") == "snapshot":
            from . import shares
            if time.monotonic() - last_capture.get(key, -10) < 2:
                raise core.Problem("Подожди две секунды перед следующим снимком.")
            last_capture[key] = time.monotonic()
            if config.load()["brain"].get("backend") == "api":
                raise core.Problem("Снимки доступны в локальном профиле Эры.")
            try:
                async with limited:
                    item = await asyncio.to_thread(shares.desktop_snapshot, key)
                return web.json_response({"file": item})
            except ValueError as exc:
                raise core.Problem(str(exc)) from None
            except Exception:
                raise core.Problem("Снимок недоступен. Проверь, что ПК разблокирован.") from None
        if body.get("action") == "automatic":
            try:
                await asyncio.to_thread(access.auto_captures, key, body.get("enabled"))
            except ValueError as exc:
                raise core.Problem(str(exc)) from None
            return web.json_response({"ok": True})
        if body.get("action") == "ask":
            return web.json_response(access.display.ask(key))
        if body.get("action") == "end" and access.display.key == key:
            access.display.clear()
        else:
            await asyncio.to_thread(access.display.pointer, key, body)
        return web.json_response(access.display.status(key))

    async def picture(request):
        mode = request.match_info["mode"]
        async with limited if mode == "thumb" else large:
            path = await asyncio.to_thread(gallery.picture, request.match_info["item"])
            if mode == "original":
                return await _send_file(request, path)
            data = await asyncio.to_thread(thumbnail, path, path.stat().st_mtime_ns, mode == "preview")
            return web.Response(body=data, content_type="image/jpeg")

    for path in FILES:
        app.router.add_get(path, assets)
    app.router.add_get("/api/session", session)
    app.router.add_post("/api/pair", pair)
    app.router.add_post("/api/logout", logout)
    app.router.add_get("/api/state", snapshot)
    app.router.add_get("/api/history", earlier)
    app.router.add_get("/api/results", recent)
    app.router.add_get("/api/update", update, allow_head=False)
    app.router.add_get("/api/{kind:deliveries|inputs}/{item}", delivery)
    app.router.add_get("/api/metrics", monitor)
    app.router.add_post("/api/capabilities", check_tools)
    app.router.add_get("/api/display", display, allow_head=False)
    app.router.add_post("/api/display", display)
    recordings.register(app)
    LiveRelay(routes, access).register(app)

    async def supervise(app):
        next_cleanup = 0
        while True:
            await asyncio.sleep(1)
            try:
                if recordings.active and not recordings._can_run(recordings.active["key"]):
                    recordings.stop()
                if recordings.lectures.active and not recordings._can_run(recordings.lectures.active["key"]):
                    recordings.lectures.stop()
                if access.display.key and not recordings._can_run(access.display.key):
                    access.display.clear()
            except sqlite3.Error:
                recordings.stop()
                recordings.lectures.stop()
                access.display.clear()
            if time.monotonic() >= next_cleanup:
                await asyncio.to_thread(recordings.expire_voice)
                next_cleanup = time.monotonic() + 3600
            if int(time.monotonic()) % 60 == 0:
                await asyncio.to_thread(preview_store.expire)

    async def lifetime(app):
        supervisor = asyncio.create_task(supervise(app))
        try:
            yield
        finally:
            supervisor.cancel()
            await asyncio.gather(supervisor,return_exceptions=True)
            access.display.clear()
            await asyncio.to_thread(preview_store.close)

    app.cleanup_ctx.append(lifetime)
    app.router.add_post("/api/action", act)
    app.router.add_get("/api/projects", project_list)
    app.router.add_post("/api/project-action", project_action)
    app.router.add_get("/api/project-receipts/{operation}", project_receipt)
    app.router.add_get("/api/projects/{rid}", project)
    app.router.add_get("/api/tasks/{jid}", task)
    app.router.add_get("/api/files/{jid}/{item}", file, allow_head=False)
    app.router.add_get("/api/studio", studio)
    app.router.add_get("/api/photos/{item:[0-9A-Za-z_-]+}/{mode:thumb|preview|original}", picture, allow_head=False)
    return app


async def serve(routes, access, closed, ready):
    runner = web.AppRunner(create_app(routes, access), access_log=None, shutdown_timeout=3)
    await runner.setup()
    try:
        await routes.start(runner)
        ready.set()
        while not closed.is_set():
            await asyncio.to_thread(access.heartbeat)
            await routes.tick(runner)
            await asyncio.sleep(1)
    finally:
        access.suspend()
        await routes.close()
        await runner.cleanup()
