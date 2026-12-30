"""Versioned local archives. Recovery always goes into a new directory."""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import shutil
import sqlite3
import tempfile
import threading
import time
import uuid
import zipfile
from contextlib import closing
from pathlib import Path, PurePosixPath, PureWindowsPath

from era import config, jobs
from era.job_results import linked, excluded, root

LOCK=threading.Lock()
LIMIT=8*1024**3
MAX_FILES=30000
BLOCK=1024**2
FORMAT="era-recovery-1"


def vault():
    return Path(config.DATA_DIR)/"backups"


def walk(path, *, project=False):
    if not path.is_dir() or linked(path):
        return
    def fail(exc):
        raise exc
    for here,dirs,files in os.walk(path,onerror=fail):
        base=Path(here)
        dirs[:]=sorted(d for d in dirs if not excluded(d) and not linked(base/d)
                       and (base/d).resolve()!=vault().resolve())
        for name in sorted(files):
            source=base/name
            if (linked(source) or not source.is_file() or name.startswith(".") or
                    name.endswith(("-shm","-wal","-journal",".lock",".tmp",".pyc"))):
                continue
            if excluded(name) and (project or source.suffix.lower() not in {".db",".sqlite3",".sqlite"}):
                continue
            yield source


def inputs(code,memory,job):
    base=Path(config.BASE)
    state=Path(config.STATE_DIR)
    if not job:
        for name in ("agent.sqlite3","project-books.sqlite3","workmode.json"):
            file=state/name
            if file.is_file() and not linked(file):
                yield file,"data/state/"+name
        for p in walk(state/"results"):
            yield p,"data/state/"+p.relative_to(state).as_posix()
    if code:
        for name in ("era","modes","assets","plugins"):
            for p in walk(base/name,project=True):
                yield p,"code/"+p.relative_to(base).as_posix()
        for name in ("README.md","pyproject.toml","uv.lock","start_era.bat","START-HERE.md","AGENTS.md"):
            if (base/name).is_file() and not linked(base/name):
                yield base/name,"code/"+name
    if memory:
        home=Path(config.MEMORY_DIR)
        for p in walk(home):
            yield p,"data/memory/"+p.relative_to(home).as_posix()
    if job:
        project=root(job)
        if (project==Path(config.workdir()).resolve() or project==Path.home().resolve()
                or project==project.parent):
            raise ValueError("Для копии проекта требуется отдельная папка задачи")
        for p in walk(project,project=True):
            yield p,"project/"+p.relative_to(project).as_posix()


def legal(name):
    dest=PurePosixPath(name)
    if (dest.is_absolute() or ":" in name or "\\" in name or ".." in dest.parts or
        dest.as_posix()!=name or len(dest.parts)<2 or dest.parts[0] not in {"code","project","data"} or
        any(p.rstrip(" .")!=p or PureWindowsPath(p).is_reserved() for p in dest.parts)):
        raise ValueError("Недопустимый путь в архиве")
    return dest


def sqlite_copy(path,target):
    until=time.monotonic()+120
    def progress(status,remaining,total):
        if time.monotonic()>until:
            raise TimeoutError("Не удалось получить снимок SQLite за две минуты")
    with closing(sqlite3.connect(path.resolve().as_uri()+"?mode=ro",uri=True)) as src:
        with closing(sqlite3.connect(target)) as dst:
            src.backup(dst,pages=256,progress=progress,sleep=.1)
    return target


def pipe(source,target,max_bytes):
    digest=hashlib.sha256()
    size=0
    while part:=source.read(BLOCK):
        size+=len(part)
        if size>max_bytes:
            raise ValueError("Превышен допустимый размер")
        digest.update(part)
        target.write(part)
    return {"size":size,"sha256":digest.hexdigest()}


def create(code=False,memory=False,job_id=""):
    job=jobs.store().get(job_id) if job_id else None
    if job and (job["status"] not in jobs._TERMINAL or job.get("parent_id") or job["kind"]=="render"):
        raise ValueError("Выбери законченную самостоятельную задачу")
    if not LOCK.acquire(blocking=False):
        raise ValueError("Уже создаётся копия")
    try:
        dest=vault()
        dest.mkdir(parents=True,exist_ok=True)
        if linked(dest):
            raise ValueError("Папка архивов не должна быть ссылкой")
        stamp=time.strftime("%Y%m%d-%H%M%S")+"-"+uuid.uuid4().hex[:8]
        output=dest/("era-"+("project" if job else "state")+"-"+stamp+".zip")
        rows={}
        total=0
        with tempfile.TemporaryDirectory(dir=dest,prefix=".building-") as tmp:
            archive=Path(tmp)/"copy.zip"
            with zipfile.ZipFile(archive,"x",compression=zipfile.ZIP_DEFLATED,compresslevel=3) as z:
                for source,name in inputs(code,memory,job):
                    legal(name)
                    if len(rows)>=MAX_FILES:
                        raise ValueError("Больше 30 000 файлов. Раздели проект.")
                    isdb=source.suffix.casefold() in (".sqlite",".sqlite3",".db")
                    if isdb:
                        source=sqlite_copy(source,Path(tmp)/f"{len(rows)}.db")
                    before=source.stat()
                    if total+before.st_size>LIMIT:
                        raise ValueError("Объём файлов превышает 8 ГБ")
                    with source.open("rb") as stream,z.open(name,"w",force_zip64=True) as out:
                        result=pipe(stream,out,LIMIT-total)
                    if (result["size"]!=before.st_size or before.st_mtime_ns!=source.stat().st_mtime_ns):
                        raise ValueError("Файл изменился во время копирования: "+name)
                    total+=result["size"]
                    rows[name]=result
                if not rows:
                    raise ValueError("В выбранных разделах нет файлов для копии")
                z.writestr("manifest.json",json.dumps(dict(format=FORMAT,created=time.time(),
                          job=job_id,code=code,memory=memory,files=rows),ensure_ascii=False))
            archive.replace(output)
        return dict(path=str(output),count=len(rows),size=output.stat().st_size)
    finally:
        LOCK.release()


def archives():
    return [dict(name=p.name,size=p.stat().st_size,at=p.stat().st_mtime)
            for p in sorted(vault().glob("era-*.zip"),key=lambda x:x.stat().st_mtime,reverse=True)
            if p.is_file() and not linked(p)][:100]


def recover(name):
    """No extractall, no overwriting user files, never run restored code."""
    if not re.fullmatch(r"era-(?:state|project)-\d{8}-\d{6}-[a-f0-9]{8}\.zip",name):
        raise ValueError("Неверное имя резервной копии")
    archive=vault()/name
    if linked(vault()) or linked(archive):
        raise ValueError("Недопустимая ссылка")
    home=Path(config.DATA_DIR)/"recovered"
    home.mkdir(parents=True,exist_ok=True)
    if linked(home):
        raise ValueError("Недопустимая папка восстановления")
    output=home/(archive.stem+"-"+uuid.uuid4().hex[:8])
    with tempfile.TemporaryDirectory(dir=home,prefix=".unpack-") as tmp,zipfile.ZipFile(archive) as z:
        if len(z.infolist())>MAX_FILES+1 or z.getinfo("manifest.json").file_size>32*BLOCK:
            raise ValueError("Превышен предел размера описи")
        manifest=json.loads(z.read("manifest.json"))
        if manifest.get("format")!=FORMAT:
            raise ValueError("Неизвестный формат")
        rows=manifest["files"]
        if not rows or len(z.infolist())!=len(rows)+1 or set(z.namelist())!=set(rows)|{"manifest.json"}:
            raise ValueError("Состав архива не совпадает с описью")
        total=sum(z.getinfo(key).file_size for key in rows)
        if total>LIMIT or total>shutil.disk_usage(home).free:
            raise ValueError("Недостаточно места или архив больше 8 ГБ")
        stage=Path(tmp)/"restored"
        for key,expected in rows.items():
            dest=stage.joinpath(*legal(key).parts)
            dest.parent.mkdir(parents=True,exist_ok=True)
            with z.open(key) as src,dest.open("xb") as target:
                if pipe(src,target,z.getinfo(key).file_size)!=expected:
                    raise ValueError("Содержимое повреждено: "+key)
        stage.rename(output)
    return dict(path=str(output),count=len(rows))


def main():
    parser=argparse.ArgumentParser(description=__doc__)
    sub=parser.add_subparsers(dest="action",required=True)
    sub.add_parser("list")
    backup=sub.add_parser("create")
    backup.add_argument("--code",action="store_true")
    backup.add_argument("--memory",action="store_true")
    backup.add_argument("--job",default="")
    sub.add_parser("recover").add_argument("name")
    args=parser.parse_args()
    if args.action=="list":
        result=archives()
    elif args.action=="create":
        result=create(args.code,args.memory,args.job)
    else:
        result=recover(args.name)
    print(json.dumps(result,ensure_ascii=False,indent=2))


if __name__=="__main__":
    main()
