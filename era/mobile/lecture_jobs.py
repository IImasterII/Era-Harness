"""One cancellable summary per PC. The CPU channel for speech stays independent."""
from __future__ import annotations

import asyncio
import hashlib
import json
import os
from pathlib import Path
import secrets
import subprocess
import sys
import time

from era import config, lecture_notes
from . import host
from .core import Problem


# The Android client already downloads authenticated deliveries with opaque IDs.
# 62 and 63 are reserved for project files and signed APKs respectively.
DELIVERY_LENGTH = 61


def stamp(path):
    try:
        meta=path.stat()
        return [meta.st_size,meta.st_mtime_ns]
    except FileNotFoundError:
        return None


def revision(data):
    return hashlib.sha256(json.dumps(data,sort_keys=True).encode()).hexdigest()


def _read(path):
    try:
        value=json.loads(path.read_bytes())
        return value if isinstance(value,dict) else {}
    except (FileNotFoundError,ValueError):
        return {}


def _validated(path,answer,raw=None):
    if raw is None:
        raw=(path/"transcript.json").read_bytes()
    if answer.get("transcript")!=hashlib.sha256(raw).hexdigest():
        raise lecture_notes.NotesError("Расшифровка изменилась. Подготовь конспект заново.")
    chapters=lecture_notes.checked(answer.get("chapters"),json.loads(raw))
    return dict(model=answer["model"],chapters=chapters)


def saved(path, item, key, raw):
    data=_read(path/"notes.json")
    if not data:
        return None
    if data.get("error"):
        return dict(status=data.get("status","failed"),error=data["error"])
    try:
        notes=_validated(path,data,raw)
    except (KeyError,TypeError,ValueError):
        return dict(status="failed",error="Конспект утратил связь с записью. Подготовь его заново.")
    token=revision([key,item["title"],item["labels"],data["transcript"],notes])
    return dict(status="ready",file=item["id"]+token[:DELIVERY_LENGTH-32],**notes)


class Lectures:
    def __init__(self, can_run):
        self.can_run=can_run
        self.active=None
        self.process=None
        self.task=None

    def busy(self,ident):
        return bool(self.active and self.active["id"]==ident)

    def running(self,path,key):
        command=self.active
        if not command or command["id"]!=path.name:
            return None
        state=_read(path/"notes-progress.json")
        position=state.get("progress",0) if state.get("id")==command["token"] else 0
        return dict(status="running",progress=position,
                    stop=command["token"] if key==command["key"] else "")

    def start(self,path,key):
        if self.active:
            if self.busy(path.name) and self.active["key"]==key:
                return
            raise Problem("На ПК уже готовится конспект. Дождись окончания.")
        command=dict(id=path.name,key=key,token=secrets.token_hex(16),cancelled=False)
        self.active=command
        self.task=asyncio.create_task(self._run(path,command))

    def stop(self):
        if self.active:
            self.active["cancelled"]=True
        if self.process and self.process.returncode is None:
            try:
                self.process.terminate()
            except ProcessLookupError:
                pass

    def cancel(self,ident,key,token):
        if not self.busy(ident) or self.active["key"]!=key or self.active["token"]!=token:
            raise Problem("Конспект уже готов или обрабатывается другой запрос.")
        self.stop()

    async def _run(self,path,command):
        from .recordings import _put
        result=dict(status="failed",error="Конспект не готов. Повтори обработку.")
        try:
            exe=Path(sys.executable)
            if exe.name.lower()=="pythonw.exe":
                exe=exe.with_name("python.exe")
            if command["cancelled"] or not self.can_run(command["key"]):
                command["cancelled"]=True
                return
            self.process=await host.spawn(
                str(exe),"-B","-m","era.mobile.lecture_worker",str(path),command["token"],
                cwd=config.BASE,stdin=subprocess.DEVNULL,stdout=subprocess.DEVNULL,stderr=subprocess.DEVNULL,
                creationflags=subprocess.CREATE_NO_WINDOW if os.name=="nt" else 0)
            if command["cancelled"]:
                self.stop()
            try:
                code=await asyncio.wait_for(self.process.wait(),3600)
            except TimeoutError:
                self.stop()
                await self.process.wait()
                return
            answer=_read(path/"notes-answer.json")
            if code or answer.get("id")!=command["token"]:
                return
            if answer.get("error"):
                result["error"]=answer["error"]
                return
            validated=await asyncio.to_thread(_validated,path,answer)
            if not self.can_run(command["key"]):
                command["cancelled"]=True
                return
            result=dict(status="ready",created=time.time(),transcript=answer["transcript"],**validated)
        except (OSError,RuntimeError,KeyError,TypeError,ValueError):
            pass
        finally:
            self.active=self.process=None
            if command["cancelled"]:
                result=dict(status="stopped",error="Подготовка конспекта остановлена.")
            _put(path/"notes.json",result)
            for name in ("notes-answer.json","notes-progress.json"):
                (path/name).unlink(missing_ok=True)
