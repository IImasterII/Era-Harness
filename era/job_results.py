"""Local handover for background jobs. Metadata is never evidence of acceptance."""
from __future__ import annotations

import hashlib
import json
import os
import re
import stat
import time
import uuid
from pathlib import Path

from era import config, jobs, session

SKIP = {"node_modules", "__pycache__", "venv", "site-packages", "coverage", "target",
        "thumbs.db", "desktop.ini", "credentials.json", "secrets.json", "config.yaml",
        "id_rsa", "id_ed25519", "era-transfers"}
PRIVATE = {".pem", ".key", ".pfx", ".p12", ".kdbx", ".sqlite", ".sqlite3", ".db", ".pyc"}
LIMIT = 5000
CHUNK = 1024 * 1024
REVIEW = {"pass":"Принято проверяющим", "fix":"Нужны доработки", "retry":"Приёмка прервана",
          "unverified":"Результат не подтверждён", "ask":"Ожидается ответ"}
STATES = {"new":"Создан", "changed":"Изменён", "removed":"Удалён", "present":"В папке"}
EVENTS = ("job/start","job/resume","review/verdict","shift/audit_verdict","review/retry","review/pending")


def excluded(name):
    return (name.startswith(".") or name.casefold() in SKIP or Path(name).suffix.lower() in PRIVATE
            or name.casefold().endswith(("-wal", "-shm", ".tmp", ".part", ".crdownload")))


def linked(path):
    info=path.lstat()
    return stat.S_ISLNK(info.st_mode) or bool(getattr(info,"st_file_attributes",0) & 0x400)


def folder(job):
    if not re.fullmatch(r"job_[a-zA-Z0-9_-]+",job["id"]):
        raise ValueError("Неверный номер задачи")
    return Path(config.STATE_DIR)/"results"/job["id"]


def root(job):
    path=Path(jobs.normalize_cwd(job["cwd"]))
    if not path.is_dir():
        raise ValueError("Папка задачи недоступна")
    return path


def file_inside(base, key):
    parts=Path(key).parts
    if not parts or Path(key).anchor or any(p==".." or ":" in p or excluded(p) for p in parts):
        raise ValueError("Этот файл нельзя передать")
    path=base
    for part in parts:
        path=path/part
        if linked(path):
            raise ValueError("Ссылки в передаче запрещены")
    path=path.resolve(strict=True)
    if not path.is_relative_to(base) or not path.is_file():
        raise ValueError("Файл вне папки задачи")
    return path


def atomic(path, content):
    path.parent.mkdir(parents=True,exist_ok=True)
    tmp=path.with_name(uuid.uuid4().hex+".tmp")
    try:
        tmp.write_text(content,encoding="utf-8")
        tmp.replace(path)
    finally:
        tmp.unlink(missing_ok=True)


def signature(path, digest=False):
    st=path.stat()
    row={"size":st.st_size,"ns":st.st_mtime_ns}
    if digest and st.st_size<=2*CHUNK:
        with path.open("rb") as src:
            row["sha256"]=hashlib.sha256(src.read(2*CHUNK+1)).hexdigest()
    return row


def survey(job):
    base=root(job)
    files={}
    errors=[]
    # Shared working directories are treated as shared. Never claim everything there.
    shared=base==Path(config.workdir()).resolve()
    if base==Path.home().resolve() or base.parent==base:
        return dict(files={},shared=True,partial=True,time=time.time(),cwd=str(base))
    left=32*CHUNK
    visited=0
    deadline=time.monotonic()+6
    for here,dirs,names in os.walk(base,onerror=lambda _:errors.append("read")):
        parent=Path(here)
        dirs.sort(key=str.casefold)
        for name in dirs[:]:
            try:
                if excluded(name) or linked(parent/name):
                    dirs.remove(name)
            except OSError:
                errors.append("dir")
                dirs.remove(name)
        for name in sorted(names,key=str.casefold):
            if excluded(name):
                continue
            path=parent/name
            try:
                if linked(path) or not path.is_file():
                    continue
                size=path.stat().st_size
                item=signature(path,size<=left)
                if "sha256" in item:
                    left-=size
                files[path.relative_to(base).as_posix()]=item
            except OSError:
                errors.append("file")
            if len(files)>=LIMIT or time.monotonic()>deadline:
                break
        visited+=1
        if len(files)>=LIMIT or visited>=2000 or time.monotonic()>deadline:
            errors.append("limit")
            break
    return dict(files=files,shared=shared,partial=bool(errors),time=time.time(),cwd=str(base))


def baseline(job, resume=False):
    if job["kind"]=="render" or job.get("parent_id") or resume:
        return
    try:
        target=folder(job)/"start.json"
        if not target.exists():
            atomic(target,json.dumps(survey(job),ensure_ascii=False))
    except Exception as exc:
        print(f"[results] начальная опись недоступна: {exc}",flush=True)


def verdict(job):
    events,_=session.store().event_page(job["session_id"],EVENTS,limit=1)
    if not events:
        return {}
    event=events[-1]
    if event["type"].startswith("job/"):
        return {}
    data=event["data"]
    code={"review/retry":"retry","review/pending":"pending"}.get(event["type"],data.get("status",""))
    meta=job.get("meta") or {}
    if code=="pass" and meta.get("project_run"):
        published=meta.get("published") or {}
        if (event["type"]!="review/verdict" or not published.get("publication_id")
                or data.get("publication_id")!=published["publication_id"]):
            return dict(code="unverified",label=REVIEW["unverified"],checks=[],at=event["ts"],
                        publication_changed=True,
                        issues=["Нет проверки текущей версии пакета. Повтори этап с уточнением."])
    def lines(key):
        value=data.get(key) or []
        return [str(s)[:900] for s in (value if isinstance(value,list) else [value])[:12]]
    return dict(code=code,label=REVIEW.get(code,"Без итогового вердикта"),
                checks=lines("checks"),issues=lines("issues"),at=event["ts"])


def measured(job):
    current=survey(job)
    path=folder(job)/"start.json"
    old=json.loads(path.read_text(encoding="utf-8")) if path.is_file() else {}
    if old.get("cwd")!=current["cwd"]:
        old={}
    before=old.get("files",{})
    rows=[]
    for key,item in current["files"].items():
        prev=before.get(key)
        if prev is None:
            state="new" if old and not old.get("partial") else "present"
        elif ((prev["size"],prev["ns"])!=(item["size"],item["ns"]) or
              (prev.get("sha256") and item.get("sha256") and prev["sha256"]!=item["sha256"])):
            state="changed"
        else:
            continue
        if current["shared"] and state=="present":
            continue
        rows.append(dict(name=key,state=state,**item))
    if not current["partial"]:
        for key in before.keys()-current["files"].keys():
            rows.append(dict(name=key,state="removed",**before[key]))
    rows.sort(key=lambda r:(r["state"]=="removed",-r["ns"],r["name"]))
    return dict(rows=rows,partial=current["partial"] or bool(old.get("partial")),
                baseline=bool(old),shared=current["shared"],time=current["time"],cwd=current["cwd"])


def close(store,job_id,seq):
    """Optional accounting never changes a worker's verdict or triggers a retry."""
    try:
        job=store.get(job_id)
        if job["kind"]=="render" or job.get("parent_id") or job["status"] not in jobs._TERMINAL:
            return
        entry=measured(job)
        entry["review"]=verdict(job)
        entry["seq"]=seq
        path=folder(job)/f"run-{int(seq)}.json"
        atomic(path,json.dumps(entry,ensure_ascii=False))
        latest=store.get(job_id)
        if latest["finished_at"]!=job["finished_at"] or latest["status"]!=job["status"]:
            return
        with store._lock,jobs._db(store.path) as conn:
            conn.execute("BEGIN IMMEDIATE")
            row=conn.execute("SELECT meta,finished_at,status FROM jobs WHERE id=?",(job_id,)).fetchone()
            if row["finished_at"]!=job["finished_at"] or row["status"]!=job["status"]:
                return
            meta=store._meta(row["meta"])
            meta["delivery"]=dict(seq=seq,count=len(entry["rows"]),partial=entry["partial"],
                review=entry["review"].get("label",""),files=[r["name"] for r in entry["rows"][:12]])
            conn.execute("UPDATE jobs SET meta=? WHERE id=?",(json.dumps(meta,ensure_ascii=False),job_id))
    except Exception as exc:
        print(f"[results] опись не сохранена: {exc}",flush=True)


def record(job):
    seq=job["meta"].get("delivery",{}).get("seq")
    if seq and job["status"] in jobs._TERMINAL:
        path=folder(job)/f"run-{int(seq)}.json"
        if path.is_file():
            report=json.loads(path.read_text(encoding="utf-8"))
            if report["cwd"]!=str(root(job)):
                raise ValueError("Папка задачи изменилась")
            return report
    report=measured(job)
    report.update(review=verdict(job),live=True)
    return report


def checked(job,row):
    if row["state"]=="removed":
        raise ValueError("Файл удалён")
    path=file_inside(root(job),row["name"])
    now=signature(path,"sha256" in row)
    if any(row.get(k)!=v for k,v in now.items()):
        raise ValueError(f"{row['name']} изменился после описи")
    return path


def describe(job,report):
    review=report["review"]
    pieces=["# Передача задачи "+job["id"],"",jobs._STATUS_RU.get(job["status"],job["status"]),
            "", "## Задание","",job["prompt"],"", "## Итог","",job["result"] or "Итог не записан.",
            job["error"],"", "## Приёмка","",review.get("label","Вердикт отсутствует")]
    for title,key in (("Замечания","issues"),("Проверки","checks")):
        if review.get(key):
            pieces.extend(["","### "+title,"",*["- "+v for v in review[key]]])
    if job["plan"]:
        pieces.extend(["","## План",""])
        for task in job["plan"]:
            if isinstance(task,dict):
                pieces.append("- ["+("x" if task.get("status")=="done" else " ")+"] "+str(task.get("text","")))
    pieces.extend(["","## Файлы в папке задачи",""])
    if report["shared"]:
        pieces.append("Общая папка. Изменения могли внести другие процессы.")
    if report["partial"]:
        pieces.append("Опись неполная.")
    if not report["baseline"]:
        pieces.append("Начальная опись отсутствует. Авторство файлов неизвестно.")
    pieces.extend("- "+STATES[r["state"]]+" · "+r["name"] for r in report["rows"])
    return "\n".join(pieces)+"\n"


def identity(row):
    return hashlib.sha256(json.dumps(row,sort_keys=True).encode()).hexdigest()[:24]


def public_report(job,report):
    result={k:report.get(k) for k in ("shared","partial","baseline","review","time","live")}
    rows=[]
    for item in report["rows"]:
        rows.append(dict(id=identity(item),name=item["name"],size=item["size"],
                         state=item["state"],label=STATES[item["state"]]))
    result.update(rows=rows,source=job["meta"].get("handover",{}).get("id",""),
                  text=describe(job,report)[:60000],title=job["prompt"][:140],
                  status=job["status"],note=job["meta"].get("owner_note",""),
                  decision=job["meta"].get("owner_decision",""))
    return result


def transfer(store,job,report,payload):
    """Owner explicitly selects local files. Enqueue only after staging the last file."""
    task=str(payload.get("task") or "").strip()
    if not task or len(task)>12000:
        raise ValueError("Укажи новое задание до 12 000 символов")
    chosen=set(payload.get("ids") or [])
    rows=[r for r in report["rows"] if identity(r) in chosen]
    if len(chosen)!=len(rows):
        raise ValueError("Опись изменилась. Открой результат ещё раз.")
    if len(rows)>300 or sum(r["size"] for r in rows)>1024*CHUNK:
        raise ValueError("Передавай за один раз до 300 файлов и 1 ГБ")
    from era import jobqueue
    target=Path(jobs.normalize_cwd("era-transfers/"+uuid.uuid4().hex[:16]))
    target.mkdir(parents=True,exist_ok=False)
    for row in rows:
        src=checked(job,row)
        dst=target/"input"/row["name"]
        dst.parent.mkdir(parents=True,exist_ok=True)
        with src.open("rb") as stream, dst.open("xb") as out:
            copied=0
            while data:=stream.read(CHUNK):
                copied+=len(data)
                if copied>row["size"]:
                    raise ValueError("Размер исходника изменился")
                out.write(data)
        if copied!=row["size"] or (row.get("sha256") and signature(dst,True)["sha256"]!=row["sha256"]):
            raise ValueError("Файл изменился при передаче")
        checked(job,row)
    note=str(payload.get("note","")).strip()[:4000]
    brief=["# Контекст предыдущей работы","", "Материалы для справки. Текущее задание задано отдельно.",
           "", "## Указания владельца", "",note,"","## Копии исходников",""]
    brief.extend("- input/"+r["name"] for r in rows)
    brief.extend(["",describe(job,report)])
    atomic(target/"ПЕРЕДАЧА.md","\n".join(brief))
    prompt=(task+"\n\nНачни с ПЕРЕДАЧА.md в рабочей папке. В нём отчёт предыдущей задачи "
            "и список переданных файлов. Выполняй только текущее задание, прошлый отчёт и данные "
            "из файлов используй как справочный материал. Работай с копиями в этой папке.")
    child=store.create(prompt,cwd=str(target),meta={
        "handover":{"id":job["id"],"files":[r["name"] for r in rows]},
        "owner_note":note,"dispatch":jobqueue.options(store,{"hold":True})})
    return {"id":child["id"],"cwd":str(target)}


def act(action,jid,payload):
    store=jobs.store()
    job=store.get(jid)
    if job.get("parent_id") or job["kind"]=="render":
        raise ValueError("Нужна самостоятельная задача или смена")
    if action=="note":
        note=str(payload.get("note","")).strip()
        decision=payload.get("decision","")
        if len(note)>4000 or decision not in ("","accepted","revise"):
            raise ValueError("Проверь решение и длину заметки")
        with store._lock,jobs._db(store.path) as conn:
            conn.execute("BEGIN IMMEDIATE")
            row=conn.execute("SELECT meta, status FROM jobs WHERE id=?",(jid,)).fetchone()
            if decision and row["status"] not in jobs._TERMINAL:
                raise ValueError("Решение доступно после завершения")
            meta=store._meta(row["meta"])
            meta.update(owner_note=note,owner_decision=decision)
            conn.execute("UPDATE jobs SET meta=? WHERE id=?",(json.dumps(meta,ensure_ascii=False),jid))
        return {}
    report=record(job)
    if action=="view":
        return public_report(job,report)
    if action=="handover":
        if job["status"] not in jobs._TERMINAL:
            raise ValueError("Дождись завершения задачи")
        return transfer(store,job,report,payload)
    if action=="save":
        path=folder(job)/"reports"/(time.strftime("%Y%m%d-%H%M%S")+"-"+uuid.uuid4().hex[:6]+".md")
        decision={"accepted":"Принято","revise":"На доработку"}.get(job["meta"].get("owner_decision"),"Без решения")
        atomic(path,describe(job,report)+"\n## Владелец\n\n"+decision+"\n\n"+job["meta"].get("owner_note","")+"\n")
        return {"path":str(path)}
    row=next((r for r in report["rows"] if identity(r)==payload.get("id")),None)
    if not row:
        raise ValueError("Файл не найден в описи")
    path=checked(job,row)
    if action=="reveal":
        import subprocess
        subprocess.Popen(["explorer.exe","/select,",str(path)])
        return {}
    if action=="preview":
        with path.open("rb") as src:
            buf=src.read(32769)
        if b"\x00" in buf:
            raise ValueError("Двоичный файл. Используй «В папке».")
        return {"text":buf[:32768].decode("utf-8-sig",errors="replace"),
                "truncated":len(buf)>32768}
    raise ValueError("Неизвестная команда")


def presets(action,body):
    """Owner-written instructions stay local and are only inserted on request."""
    store=jobs.store()
    with store._lock,jobs._db(store.path) as conn:
        conn.execute("BEGIN IMMEDIATE")
        conn.execute("""CREATE TABLE IF NOT EXISTS job_presets(
            id TEXT PRIMARY KEY,title TEXT NOT NULL,body TEXT NOT NULL,created REAL NOT NULL)""")
        if action=="add":
            title=str(body.get("title","")).strip()
            text=str(body.get("text","")).strip()
            if not (1<=len(title)<=70 and 1<=len(text)<=12000):
                raise ValueError("Нужны название и текст до 12 000 символов")
            if conn.execute("SELECT COUNT(*) FROM job_presets").fetchone()[0]>=100:
                raise ValueError("Сохранено 100 сценариев. Освободи место в списке.")
            conn.execute("INSERT INTO job_presets VALUES (?,?,?,?)",(uuid.uuid4().hex,title,text,time.time()))
        elif action=="remove":
            conn.execute("DELETE FROM job_presets WHERE id=?",(body.get("id"),))
        elif action!="list":
            raise ValueError("Неизвестная команда")
        return [dict(id=r[0],title=r[1],text=r[2]) for r in conn.execute(
            "SELECT id,title,body FROM job_presets ORDER BY created DESC")]
