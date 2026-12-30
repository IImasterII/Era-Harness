"""Authenticated, local audio storage and a cancellable single CPU worker."""
from __future__ import annotations

import asyncio
import hashlib
import json
import math
import os
from pathlib import Path
import re
import secrets
import shutil
import subprocess
import sys
import time

from aiohttp import web

from era import config, job_results, lecture_notes
from . import bridge, host, lecture_jobs
from .access import DEVICE_KEY
from .core import Problem

MAX_FILE = 160 * 1024**2
AUDIO = {"audio/mp4": "m4a", "audio/x-m4a": "m4a", "audio/wav": "wav", "audio/x-wav": "wav",
         "audio/mpeg": "mp3", "audio/webm": "webm", "audio/ogg": "ogg", "audio/flac": "flac"}
ID = re.compile("[a-f0-9]{32}")


def _read(path, fallback=None):
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (FileNotFoundError, ValueError):
        return fallback


def _put(path, data):
    tmp = path.with_suffix(".part")
    tmp.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")
    # On Windows a concurrent catalogue read can briefly prevent atomic replacement.
    # Retry only the rename, never truncate the original or restart the worker.
    for delay in (0.005, 0.015, 0.035, None):
        try:
            tmp.replace(path)
            return
        except PermissionError as exc:
            if delay is None or getattr(exc, "winerror", None) not in (5, 32, 33):
                raise
            time.sleep(delay)


def _clock(seconds, srt=False):
    t = max(0, int(float(seconds)*1000 + 0.5))
    return f"{t//3600000:02}:{t//60000%60:02}:{t//1000%60:02}" + (f",{t%1000:03}" if srt else "")


def transcript(result, labels, srt=False):
    rows = []
    for i, entry in enumerate(result.get("segments", []), 1):
        who = int(entry.get("speaker") or 0)
        prefix = labels.get(str(who), f"Голос {who}") + " · " if who else ""
        text = prefix + " ".join(str(entry["text"]).split())
        if srt:
            rows.append(f"{i}\n{_clock(entry['start'], True)} --> {_clock(entry['end'], True)}\n{text}\n")
        else:
            rows.append(f"[{_clock(entry['start'])}] {text}")
    return "\n".join(rows) if rows else result.get("text", "")


def _inspect(path, suffix=None):
    """Only local audio containers, no external playlist/URL protocols."""
    import av

    from .audio_engine import _container
    with path.open("rb") as stream:
        fmt = _container(stream.read(16))
        if suffix and fmt != {"m4a":"mov","webm":"matroska"}.get(suffix,suffix):
            raise Problem("Проверь формат файла.")
    with path.open("rb") as stream, av.open(stream, format=fmt, options={"protocol_whitelist":"pipe",
            "enable_drefs":"0","use_absolute_path":"0"}) as media:
        if len(media.streams.audio) != 1 or media.streams.video:
            raise Problem("Выбери аудиозапись без видео.")
        codec = media.streams.audio[0].codec_context
        if not 1 <= codec.channels <= 8 or not 8000 <= codec.sample_rate <= 192000:
            raise Problem("Не поддерживается формат записи.")
        return float(media.duration or 0)/av.time_base


def _sha(path):
    with path.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


class Recordings:
    def __init__(self, access):
        self.access = access
        self.base = Path(config.DATA_DIR) / "phone-recordings"
        self.active = None
        self.process = None
        self.task = None
        self.lectures = lecture_jobs.Lectures(self._can_run)
        self.upload_lock = asyncio.Lock()
        self.closing = False

    def _folder(self, ident):
        if not isinstance(ident, str) or not ID.fullmatch(ident):
            raise Problem("Некорректный номер записи.")
        path = self.base / ident
        if path.resolve() != path or self.base.resolve() != self.base:
            raise Problem("Недоступная папка записей.")
        return path

    def _record(self, ident, key=None):
        path = self._folder(ident)
        obj = _read(path / "item.json")
        if not obj or obj.get("id")!=ident or (key is not None and obj.get("kind")=="tts" and
                (not key or obj.get("device")!=key)):
            raise Problem("Запись не найдена.")
        return path, obj

    def _can_run(self, key):
        if not self.access.live:
            return False
        with bridge.db() as conn:
            return bool(conn.execute("SELECT 1 FROM devices WHERE key=? AND until>?", (key,time.time())).fetchone())

    async def upload(self, request):
        kind, ident = request.match_info["kind"], request.match_info["id"]
        path = self._folder(ident)
        suffix = AUDIO.get(request.content_type)
        if not suffix or kind not in {"lecture", "dictate"} or not request.content_length:
            raise Problem("Нужен аудиофайл M4A, WAV, MP3, OGG, FLAC или WebM.")
        limit = MAX_FILE if kind == "lecture" else 24*1024**2
        if not 64 <= request.content_length <= limit:
            raise Problem(f"Предел размера {limit//1024**2} МБ.")
        if self.upload_lock.locked():
            raise Problem("Уже идёт передача записи.")
        async with self.upload_lock:
            self.base.mkdir(parents=True, exist_ok=True)
            if shutil.disk_usage(self.base).free < request.content_length + 1024**3:
                raise Problem("Освободи место на диске ПК.")
            path.mkdir(exist_ok=True)
            meta = _read(path/"item.json")
            if meta:
                if meta.get("kind") != kind or meta["bytes"] != request.content_length:
                    raise Problem("Номер записи уже занят.")
                if meta.get("file") != "source."+suffix:
                    raise Problem("Другой формат записи с этим номером.")
            temp = path / "upload.part"
            hasher = hashlib.sha256()
            try:
                async with asyncio.timeout(900):
                    with temp.open("wb") as output:
                        async for chunk in request.content.iter_chunked(256 * 1024):
                            if output.tell() + len(chunk) > limit:
                                raise Problem("Файл слишком большой.")
                            hasher.update(chunk)
                            await asyncio.to_thread(output.write, chunk)
                        output.flush()
                        os.fsync(output.fileno())
                if temp.stat().st_size != request.content_length:
                    raise Problem("Загрузка прервалась.")
                try:
                    seconds = await asyncio.to_thread(_inspect, temp, suffix)
                except Exception:
                    raise Problem("Не удалось прочитать аудио. Оригинал оставлен на телефоне.") from None
                duration = (10800 if kind == "lecture" else 180) + (2 if suffix == "m4a" else 0)
                if not math.isfinite(seconds) or seconds < 0 or seconds > duration:
                    raise Problem("Допустимая длительность лекции 3 часа, диктовки 3 минуты.")
                if self.access.check(request.cookies.get("__Host-era")) != ("ok",request[DEVICE_KEY]):
                    raise Problem("Сеанс завершён.")
                file = "source." + suffix
                digest = hasher.hexdigest()
                if meta:
                    if meta.get("sha256") != digest:
                        raise Problem("Запись с таким номером отличается. Сохрани копию на телефоне.")
                    if (path/file).is_file() and await asyncio.to_thread(_sha, path/file) == digest:
                        return web.json_response({"id":ident})
                temp.replace(path / file)
                if await asyncio.to_thread(_sha, path/file) != digest:
                    raise Problem("Не удалось подтвердить сохранение файла на ПК.")
                _put(path/"item.json", meta or dict(id=ident, created=time.time(), kind=kind, file=file, sha256=digest,
                     seconds=seconds, bytes=request.content_length, title="", labels={}, status="saved"))
            finally:
                temp.unlink(missing_ok=True)
        return web.json_response({"id":ident})

    def info(self, ident, full=False, *, key=None, known="", transcript=""):
        path, item = self._record(ident,key)
        item.pop("device",None)
        active=self.active
        if item["status"] == "running":
            if not active or active["id"] != ident:
                item.update(status="stopped",error="Обработка прервана. Запусти повторно.")
            else:
                item["progress"] = _read(path/"percent.json", 0)
                item["canCancel"]=bool(key and active.get("key")==key)
        running=self.lectures.running(path,key) if item["kind"]=="lecture" else None
        if running:
            item["notes"]=running
        if full:
            speech=path/"transcript.json"
            item["textVersion"]=lecture_jobs.revision([ident,lecture_jobs.stamp(speech)])
            item["revision"]=lecture_jobs.revision([item,lecture_jobs.stamp(path/"notes.json")])
            if known==item["revision"]:
                return {"id":ident,"unchanged":True}
            if item.get("ready") and item["kind"]!="tts":
                raw=None
                if item["textVersion"]!=transcript:
                    raw=speech.read_bytes()
                    item["result"]=json.loads(raw)
                if not running and item["kind"]=="lecture" and (path/"notes.json").is_file():
                    item["notes"]=lecture_jobs.saved(path,item,key,raw)
        return item

    def catalog(self):
        items = []
        if self.base.is_dir():
            for p in self.base.iterdir():
                if ID.fullmatch(p.name) and (p/"item.json").is_file():
                    try:
                        item = self.info(p.name)
                    except (Problem, OSError):
                        continue
                    if item["kind"] != "tts":
                        items.append(item)
        return sorted(items, key=lambda x:x["created"], reverse=True)

    def expire_voice(self):
        """Expire only our transient synthesized speech. Never remove user recordings."""
        cutoff = time.time() - 12 * 3600
        try:
            entries = list(self.base.iterdir())
        except OSError:
            return
        for entry in entries:
            try:
                path, item = self._record(entry.name)
                if (not isinstance(item, dict) or item.get("kind") != "tts"
                        or item.get("id") != entry.name or item.get("file")
                        or float(item["created"]) >= cutoff
                        or entry.name == (self.active or {}).get("id")):
                    continue
                for name in ("voice.wav", "working.wav", "percent.json", "answer.json",
                             "problem.json", "request.json", "item.json"):
                    (path/name).unlink(missing_ok=True)
                path.rmdir()
            except (OSError, Problem, ValueError, TypeError, KeyError, RuntimeError):
                continue

    def stop(self):
        if self.active:
            self.active["cancelled"] = True
        if self.process and self.process.returncode is None:
            try:
                self.process.terminate()
            except ProcessLookupError:
                pass

    async def _execute(self, path, item, cmd):
        try:
            env = {**os.environ, "HF_HUB_OFFLINE":"1", "TRANSFORMERS_OFFLINE":"1",
                   "CUDA_VISIBLE_DEVICES":"-1","PYTHONUTF8":"1", "PYTHONIOENCODING":"utf-8"}
            exe = Path(sys.executable)
            if exe.name.lower() == "pythonw.exe":
                exe = exe.with_name("python.exe")
            if self.closing or not self._can_run(cmd["key"]) or cmd.get("cancelled"):
                item.update(status="stopped")
                return
            self.process = await host.spawn(
                str(exe), "-B", "-m", "era.mobile.audio_worker", str(path), env=env, cwd=config.BASE,
                stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                creationflags=(subprocess.CREATE_NO_WINDOW | subprocess.BELOW_NORMAL_PRIORITY_CLASS
                               if os.name == "nt" else 0))
            if cmd.get("cancelled"):
                self.stop()
            code = await self.process.wait()
            if cmd.get("cancelled") or not self._can_run(cmd["key"]):
                item.update(status="stopped")
                return
            answer = _read(path/"answer.json")
            if code or not answer:
                item.update(status="failed", error=_read(path/"problem.json") or
                            "Не удалось обработать звук. Проверь локальные модели на ПК.")
                return
            if item["kind"] != "tts":
                (path/"answer.json").replace(path/"transcript.json")
                item["labels"] = {}
                (path/"notes.json").unlink(missing_ok=True)
            item.update(status="ready", ready=True, seconds=answer.get("seconds") or item.get("seconds",0),
                        speakers=answer.get("speakers",0), warning=answer.get("warning",""))
        except Exception:
            item.update(status="failed",error="Сбой локальной обработки звука.")
        finally:
            self.active = self.process = None
            (path/"request.json").unlink(missing_ok=True)
            _put(path/"item.json",item)

    async def action(self, request):
        if request.content_type != "application/json" or request.content_length > 96000:
            raise Problem("Проверь запрос.")
        data = await request.json()
        if not isinstance(data, dict):
            raise Problem("Проверь запрос.")
        key = request[DEVICE_KEY]
        action = data.get("action")
        ident = data.get("id")
        if action=="cancel_notes":
            self.lectures.cancel(ident,key,data.get("token"))
            return web.json_response({"id":ident})
        if action == "cancel":
            if self.active and self.active["id"] == ident and self.active["key"] == key:
                self.stop()
                return web.json_response({"id":ident})
            raise Problem("Обработка уже завершилась.")
        if not self._can_run(key) or self.closing:
            raise Problem("Для обработки звука разреши команды в окне телефона на ПК.")
        if action=="notes":
            path,item=self._record(ident,key)
            if item["kind"]!="lecture" or not item.get("ready") or (
                    self.active and self.active["id"]==ident):
                raise Problem("Сначала дождись расшифровки лекции.")
            view=self.info(ident,True,key=key,transcript=data.get("textVersion"))
            if data.get("textVersion")!=view.get("textVersion"):
                raise Problem("Расшифровка изменилась. Обнови запись.")
            if (view.get("notes") or {}).get("status")=="ready":
                return web.json_response({"id":ident})
            self.lectures.start(path,key)
            return web.json_response({"id":ident})
        if action == "rename":
            path, item = self._record(ident,key)
            if item["kind"]=="tts":
                raise Problem("Выбери запись.")
            if self.active and self.active["id"] == ident:
                raise Problem("Дождись завершения обработки.")
            if "title" in data:
                item["title"] = " ".join(str(data["title"]).split())[:120]
            if "speaker" in data:
                speaker = str(data["speaker"])
                if not re.fullmatch("[1-9][0-9]?",speaker):
                    raise Problem("Выбери голос.")
                label = " ".join(str(data.get("name") or "").split())[:48]
                if label:
                    item["labels"][speaker] = label
                else:
                    item["labels"].pop(speaker,None)
            _put(path/"item.json",item)
            return web.json_response({"id":ident})
        if self.active:
            raise Problem("Сейчас ПК обрабатывает другую запись. Дождись завершения.")
        if action == "tts":
            text = str(data.get("text") or "").strip()
            if not 1 <= len(text) <= 8000:
                raise Problem("Для озвучки выбери от 1 до 8000 знаков.")
            ident = secrets.token_hex(16)
            path = self._folder(ident)
            path.mkdir(parents=True)
            item = dict(id=ident, created=time.time(), kind="tts", status="running",device=key)
            job = dict(kind="tts",text=text)
        elif action == "transcribe":
            path, item = self._record(ident,key)
            if self.lectures.busy(ident):
                raise Problem("Дождись конспекта или останови его перед повторной расшифровкой.")
            if item["kind"] not in {"lecture","dictate"}:
                raise Problem("Выбери запись.")
            job = dict(kind=item["kind"],file=item["file"],
                       speakers=item["kind"] == "lecture" and data.get("speakers") is True)
        else:
            raise Problem("Неизвестное действие.")
        for file in ("percent.json","answer.json","problem.json"):
            (path/file).unlink(missing_ok=True)
        _put(path/"request.json", job)
        item.update(status="running",error="")
        _put(path/"item.json",item)
        self.active = dict(id=ident,key=key)
        self.task = asyncio.create_task(self._execute(path,item,self.active))
        return web.json_response({"id":ident})

    async def index(self, request):
        return web.json_response({"items":await asyncio.to_thread(self.catalog),
                                  "busy": self.active and (self.active["id"] if
                                          self.active["key"]==request[DEVICE_KEY] else True)})

    def notes_file(self, token, key):
        item=self.info(token[:32],True,key=key)
        notes=item.get("notes") or {}
        if notes.get("status")!="ready" or not secrets.compare_digest(notes["file"],token):
            raise Problem("Конспект изменился. Обнови запись.")
        content=lecture_notes.export(notes,item,item["result"]["segments"],_clock)
        return web.Response(body=content.encode("utf-8-sig"),content_type="text/plain",charset="utf-8",
                            headers={"Content-Disposition":f'attachment; filename="Era-notes-{token[:8]}.txt"'})

    async def get(self, request):
        from .server import _send_file
        ident, part = request.match_info["id"],request.match_info["part"]
        if part == "info":
            return web.json_response(self.info(ident,True,key=request[DEVICE_KEY],
                                     known=request.query.get("known"),transcript=request.query.get("textVersion")))
        path, item = self._record(ident,request[DEVICE_KEY])
        if part in ("text","srt") and item.get("ready") and item["kind"] != "tts":
            content = transcript(_read(path/"transcript.json"),item["labels"],part=="srt")
            name = "Era-" + ident[:8] + (".txt" if part == "text" else ".srt")
            return web.Response(body=content.encode("utf-8-sig"),content_type="text/plain",charset="utf-8",
                                headers={"Content-Disposition":f'attachment; filename="{name}"'})
        key=request[DEVICE_KEY]
        secret=request.cookies.get("__Host-era")
        def allowed():
            return self.access.check(secret)==("ok",key)
        if part == "voice" and item["kind"] == "tts" and item.get("ready"):
            return await _send_file(request,job_results.file_inside(path,"voice.wav"),
                                    audio={"Content-Type":"audio/wav"},allowed=allowed)
        if part not in ("original","play") or "file" not in item:
            raise Problem("Файл пока недоступен.")
        sound = job_results.file_inside(path,item["file"])
        headers = {"Content-Type":next(k for k,v in AUDIO.items() if sound.suffix=="."+v)}
        if part == "original":
            headers["Content-Disposition"]=f'attachment; filename="Era-{ident[:8]}{sound.suffix}"'
        return await _send_file(request,sound,audio=headers,allowed=allowed)

    async def cleanup(self, app):
        self.closing = True
        self.stop()
        self.lectures.stop()
        if self.task:
            await self.task
        if self.lectures.task:
            await self.lectures.task

    def register(self, app):
        app.router.add_get("/api/audio", self.index)
        app.router.add_post("/api/audio/upload/{kind}/{id}", self.upload)
        app.router.add_post("/api/audio/action", self.action)
        app.router.add_get("/api/audio/{id}/{part}", self.get)
        app.on_shutdown.append(self.cleanup)
