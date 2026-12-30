"""Immutable-by-convention handoff copies, selected imports and project delivery.

The trusted manifest stays in SQLite. Every transfer rechecks the digest, including
after application restart. Browsing a folder is never proof that a file is intact.
"""
from __future__ import annotations

import hashlib
import json
import re
import tempfile
import time
import uuid
from pathlib import Path
from contextlib import contextmanager

from era import job_results, workmode


def safe_folder(parent, child, *, create=False):
    if Path(child).name!=child or not child or child in (".","..") or ":" in child:
        raise ValueError("Недопустимый каталог")
    path=parent/child
    if create:
        path.mkdir(exist_ok=True)
    if not path.is_dir() or job_results.linked(path) or path.resolve().parent!=parent.resolve():
        raise ValueError("Каталог недоступен или заменён ссылкой: "+child)
    return path


def archive_root(run):
    from era.project_runs import directory
    base=directory(run["id"])
    if str(base)!=run["body"]["root"] or not base.is_dir():
        raise ValueError("Папка запуска перемещена")
    return base


def packet_root(store,run,packet):
    from era.project_runs import stage_folder
    if "snapshot" not in packet:
        # Backwards compatibility for accepted jobs created before snapshots.
        return stage_folder(store.get(packet["job"]))
    name=packet["snapshot"]
    if not re.fullmatch(r"[0-9]{2}-[0-9a-f]{16}",name):
        raise ValueError("Повреждён идентификатор принятого пакета")
    return safe_folder(safe_folder(archive_root(run),"accepted"),name)


@contextmanager
def staged_packet(store,run,packet):
    """Stage outside the lock and publish only on a successful epoch check."""
    from era.project_runs import copy_packet,stage_folder
    base=safe_folder(archive_root(run),"accepted",create=True)
    tag=f"{run['position']+1:02}-{uuid.uuid4().hex[:16]}"
    snapshot=dict(packet,snapshot=tag)
    with tempfile.TemporaryDirectory(dir=base,prefix=".record-") as tmp:
        stage=Path(tmp)/"packet"
        stage.mkdir()
        copy_packet(stage_folder(store.get(packet["job"])),stage,packet["files"])
        manifest=dict(run=run["id"],step=run["position"]+1,rev=run["body"]["rev"],packet=snapshot)
        (stage/"manifest.json").write_text(json.dumps(manifest,ensure_ascii=False,indent=2),encoding="utf-8")
        yield snapshot,lambda:stage.rename(base/tag)


def references(run):
    for i,packet in enumerate(run["body"]["accepted"],1):
        for j,entry in enumerate(packet["files"],1):
            yield f"{i}.{j}",i,packet,entry


def catalog(run):
    from era import run_media
    return [dict(id=ref,step=i,role=packet["role"],name=entry["file"],bytes=entry["size"],
                 **({"path":"@media/"+ref} if entry.get("media") else {}))
            for ref,i,packet,entry in references(run)]+run_media.catalog(run)


def attachments(run,ids):
    from era.project_runs import BATCH,FILE_LIMIT
    if not isinstance(ids,list) or not ids or not all(isinstance(s,str) for s in ids):
        raise ValueError("Укажи ids из каталога")
    requested=list(dict.fromkeys(ids))
    source={ref:(i,packet,entry) for ref,i,packet,entry in references(run)}
    if len(requested)>BATCH or any(key not in source for key in requested):
        raise ValueError("Укажи до 32 действующих номеров из каталога")
    if sum(source[key][2]["size"] for key in requested if not source[key][2].get("media"))>FILE_LIMIT:
        raise ValueError("За один раз можно перенести до 256 МиБ обычных файлов")
    return {key:source[key] for key in requested}


def import_groups(run,ids):
    """Keep related files together so relative paths survive a single request."""
    groups={}
    for key,(step,packet,entry) in attachments(run,ids).items():
        if entry.get("media"):
            raise ValueError("Материал доступен только по ссылке из каталога")
        groups.setdefault(step,[]).append((key,packet,entry))
    for step,items in groups.items():
        items.sort(key=lambda item:item[0])
        signature=json.dumps([(key,entry["sha256"]) for key,_,entry in items])
        token=hashlib.sha256(signature.encode()).hexdigest()[:16]
        yield f"history-{step:02}-{token}",items


def retrieve(store,job,args):
    from era import jobs,run_media
    from era.project_runs import BATCH,copy_packet,fetch,fingerprint,stage_folder,dumps
    run=fetch(store,job["meta"]["project_run"]["run"])
    if run["state"]!="working" or run["jid"]!=job["id"] or store.get(job["id"])["status"]!="running":
        raise ValueError("Этап уже не выполняется")
    if not args.get("ids"):
        files=catalog(run)
        offset=max(0,int(args.get("offset",0)))
        return dict(files=files[offset:offset+25],total=len(files),
                    next=offset+25 if len(files)>offset+25 else None)
    cwd=stage_folder(job)
    base=safe_folder(cwd,"sources")
    result={}
    recorded={}
    ids=args["ids"]
    if not isinstance(ids,list) or len(ids)>BATCH or not all(isinstance(s,str) for s in ids):
        raise ValueError("Передай не более 32 номеров из каталога")
    media=dict(run_media.refs(run))
    ordinary=[key for key in ids if key not in media]
    groups=list(import_groups(run,ordinary)) if ordinary else []
    for ident in dict.fromkeys(ids):
        if ident in media:
            run_media.resolve(store,job,ident)
            result[ident]="@media/"+ident
    for name,items in groups:
        dest=base/name
        if not dest.exists():
            with tempfile.TemporaryDirectory(dir=base,prefix=".import-") as tmp:
                stage=Path(tmp)/"files"
                copy_packet(packet_root(store,run,items[0][1]),stage,[entry for _,_,entry in items])
                try:
                    stage.rename(dest)
                except OSError:
                    if not dest.is_dir():
                        raise
        for key,_,entry in items:
            path=job_results.file_inside(safe_folder(base,name),entry["file"])
            if fingerprint(path,entry["size"])!=(entry["size"],entry["sha256"]):
                raise ValueError("Рабочая копия изменена, повторная запись запрещена: "+str(path))
            result[key]=path.relative_to(cwd).as_posix()
        recorded[name]=[key for key,_,_ in items]
    with store._lock,jobs._db(store.path) as db:
        db.execute("BEGIN IMMEDIATE")
        row=db.execute("""SELECT j.meta FROM jobs j JOIN project_runs r ON r.jid=j.id
            WHERE r.id=? AND j.id=? AND j.status='running' AND j.cancel_requested=0 AND r.state='working'""",
            (run["id"],job["id"])).fetchone()
        if not row:
            raise ValueError("Этап уже закрыт")
        meta=store._meta(row["meta"])
        meta.setdefault("stage_imports",{}).update(recorded)
        db.execute("UPDATE jobs SET meta=? WHERE id=?",(dumps(meta),job["id"]))
    return dict(imported=result)


def verify_inputs(store,run,job):
    """Verify the stage's sources and brief before resume, review and acceptance."""
    from era import run_media
    from era.project_runs import stage_folder,fingerprint
    cwd=stage_folder(job)
    if not (cwd/"BRIEF.json").is_file() or job_results.linked(cwd/"BRIEF.json"):
        raise ValueError("Задание недоступно. Нужна новая попытка.")
    safe_folder(cwd,"out")
    inputs=safe_folder(cwd,"sources")
    run_media.check_inputs(store,run,job)
    body=run["body"]
    groups=[("initial",body["sources"])]
    if body["accepted"]:
        groups.append(("previous",body["accepted"][-1]["files"]))
    if body["attempts"] and body["attempts"][-1]["step"]==run["position"] and body["attempts"][-1].get("reuse"):
        previous=store.get(body["attempts"][-1]["job"])
        groups.append(("revision",previous["meta"].get("published",{}).get("files",[])))
    for name,ids in job["meta"].get("stage_imports",{}).items():
        batch=list(import_groups(run,ids))
        if len(batch)!=1 or name!=batch[0][0]:
            raise ValueError("Список импортированных файлов повреждён")
        groups.append((name,[entry for _,_,entry in batch[0][1]]))
    for group,items in groups:
        for item in items:
            if item.get("media"):
                continue
            source=job_results.file_inside(safe_folder(inputs,group),item["file"])
            if fingerprint(source,item["size"])!=(item["size"],item["sha256"]):
                raise ValueError("Изменены входные данные. Нужна новая попытка: "+item["file"])
    info=job["meta"]["project_run"]
    if info.get("brief_sha256") and hashlib.sha256((cwd/"BRIEF.json").read_bytes()).hexdigest()!=info["brief_sha256"]:
        raise ValueError("Изменён BRIEF.json. Нужна новая попытка.")
    return cwd


def deliver(store,run,project,key,payload):
    """Owner selects files in acceptance order. Register one primary project version."""
    from era.project_runs import copy_packet,current_plan
    from era import project_space
    selected=attachments(run,payload.get("ids"))
    primary=payload.get("primary")
    if primary not in selected:
        raise ValueError("Выбери основной файл для карточки результата")
    base=safe_folder(project,"out",create=True)
    files=[]
    paths={}
    batch=time.strftime("%Y%m%d-%H%M%S")+"-"+uuid.uuid4().hex[:6]
    with tempfile.TemporaryDirectory(dir=base,prefix=".deliver-") as tmp:
        stage=Path(tmp)/"export"
        stage.mkdir()
        for ref,(i,packet,entry) in selected.items():
            group=f"{i:02}-{packet['role']}"
            copy_packet(packet_root(store,run,packet),stage/group,[entry])
            rel=Path(group)/entry["file"]
            paths[ref]=rel
            files.append(dict(id=ref,stage=i,name=rel.as_posix(),sha256=entry["sha256"],
                              size=entry["size"],job=packet["job"]))
        with workmode._STATE_LOCK:
            active,_,info=project_space.current({"key":key})
            book,_,_=current_plan(key,info)
            if book!=run["book"] or safe_folder(active,"out")!=base:
                raise ValueError("Активный проект изменился. Открой его заново.")
            folder=base/batch
            stage.rename(folder)
            dest=folder/paths[primary]
            stat=dest.stat()
            brief=f"Запуск {run['id']} · {len(files)} файл(ов) · основная версия {primary}"
            version=workmode.add_result(project,dict(path=str(dest),title=dest.name,summary=brief,
                 facts=[f["name"] for f in files[:12]],size=stat.st_size,mtime=stat.st_mtime_ns,
                 run=run["id"],batch=batch,primary=primary,artifacts=files,
                 sha256=selected[primary][2]["sha256"]))
    return dict(version=version,folder=str(folder),path=str(dest),files=files)
