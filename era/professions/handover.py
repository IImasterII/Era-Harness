"""Version-aware, owner-selected handover. Never accept a raw source path from UI."""
import hashlib
import json
import re
import shutil
import tempfile
from pathlib import Path
from era import config,runtime,workmode
from era.job_results import linked,file_inside
from . import PROJECT_MODES as MODES,filename

LIMIT=512*1024**2
BATCH=re.compile(r"\d{8}-\d{6}-[0-9a-f]{6}")
EXTRA={".csv",".txt",".md",".xlsx",".docx",".pptx",".pdf",".json",".svg",".png",".jpg",".webp",
       ".step",".stp",".dxf",".wav",".mp3",".flac",".ogg",".zip",
       ".mp4",".webm",".mkv",".mov",".m4a",".opus",".jpeg"}


def candidate_id(path, size, stamp, kind, version):
    fields = [str(path), size, stamp, kind, version]
    return hashlib.sha256(json.dumps(fields).encode()).hexdigest()[:32]


def candidates(project,info):
    base=Path(config.workdir()).resolve()
    seen=set()
    files={}

    def add(source,label,version,kind,item=None,expected_hash=None):
        try:
            if len(files)>=600 or not source.is_file() or linked(source):
                return
            path=source.resolve(strict=True)
            if path in seen or not path.is_relative_to(base):
                return
            if kind!="result" and not path.is_relative_to(project.resolve()):
                return
            stat=path.stat()
            if item and (stat.st_size!=item.get("size") or
                         (not item.get("saved") and stat.st_mtime_ns!=item.get("mtime"))):
                return
            key=candidate_id(path, stat.st_size, stat.st_mtime_ns, kind, version)
            seen.add(path)
            files[key]=(dict(id=key,file=label,version=version,kind=kind,size=stat.st_size),path,stat.st_mtime_ns,expected_hash)
        except OSError:
            return

    for result in reversed(info.get("results",[])):
        original=Path(result["path"])
        source=Path(result.get("saved") or original)
        version=result["version"]
        batch=result.get("batch")
        if result.get("run") and isinstance(batch,str) and BATCH.fullmatch(batch):
            # A delivered package has a trusted list. Never discover extra files by walking the folder.
            folder=project/"out"/batch
            artifacts=result.get("artifacts",[])
            main=next((a for a in artifacts if a["id"]==result.get("primary")),None)
            add(source,original.name,version,"result",result,main.get("sha256") if main else None)
            if folder.is_dir() and not linked(folder) and not linked(folder.parent):
                for entry in artifacts:
                    if entry is main:
                        continue
                    try:
                        path=file_inside(folder,entry["name"])
                    except (ValueError,OSError):
                        continue
                    add(path,entry["name"],version,"companion",expected_hash=entry["sha256"])
            continue
        add(source,original.name,version,"result",result,result.get("sha256"))
        folder=original.parent
        if folder.parent==project/"out" and BATCH.fullmatch(folder.name) and folder.is_dir() and not linked(folder):
            for path in sorted(folder.iterdir()):
                if path!=original and path.suffix.casefold() in EXTRA and not path.name.startswith("."):
                    add(path,path.name,version,"companion")
        if len(files)>=600:
            break
    origin=info.get("data",{}).get("origin",{})
    for entry in origin.get("files",[]) or ([origin] if origin.get("file") else []):
        name=entry["file"]
        if Path(name).name==name and not name.startswith("."):
            add(project/"sources"/name,name,entry.get("version",origin.get("version")),"input",expected_hash=entry.get("sha256"))
    return files


def listing(project,info):
    return [entry[0] for entry in candidates(project,info).values()]


def copy_one(entry,directory,used):
    info,source,ns,expected=entry
    name=filename(Path(info["file"]).stem)[:66]+source.suffix
    if name.casefold() in used:
        name=f"{len(used)+1:02}-"+name
        while name.casefold() in used:
            name="_"+name
    used.add(name.casefold())
    target=directory/name
    digest=hashlib.sha256()
    size=0
    if linked(source) or source.stat().st_nlink != 1 or not workmode._inside(source,Path(config.workdir())):
        raise ValueError("Исходник перемещён")
    with source.open("rb") as src,target.open("xb") as out:
        while chunk:=src.read(1024**2):
            runtime.checkpoint()
            size+=len(chunk)
            if size>info["size"]:
                raise ValueError("Размер исходника изменился")
            digest.update(chunk)
            out.write(chunk)
    if size!=info["size"] or source.stat().st_mtime_ns!=ns or (expected and digest.hexdigest()!=expected):
        raise ValueError("Материал изменился после выдачи: "+info["file"])
    return dict(file=name,original=info["file"],kind=info["kind"],version=info["version"],size=size,sha256=digest.hexdigest())


def send(project,key,info,args):
    from era import project_space
    role=args["target"]
    target=workmode.REGISTRY.get(role)
    if not target or role not in MODES or role==info["mode"]:
        raise ValueError("Выбери другой профессиональный режим")
    root=workmode.projects_root(target)
    if not workmode._inside(root,Path(config.workdir())):
        raise ValueError("Папка назначения вне рабочей папки")
    task=str(args.get("task","")).strip()
    if len(task)>1600:
        raise ValueError("Сократи задание до 1600 символов")
    chosen=list(dict.fromkeys(args.get("ids",[])))
    if not 1<=len(chosen)<=32:
        raise ValueError("Выбери от 1 до 32 файлов")
    files=candidates(project,info)
    if any(item not in files for item in chosen):
        raise ValueError("Состав или время изменения файлов поменялись. Обнови список.")
    selected=[files[item] for item in chosen]
    if sum(item[0]["size"] for item in selected)>LIMIT:
        raise ValueError("Суммарный размер материалов превышает 512 МиБ")
    root.mkdir(parents=True,exist_ok=True)
    with tempfile.TemporaryDirectory(dir=root,prefix=".incoming-") as tmp:
        staged=Path(tmp)/"materials"
        staged.mkdir()
        used=set()
        records=[copy_one(entry,staged,used) for entry in selected]
        brief=(task or "Продолжи по следующему поручению владельца.")+"\nМатериалы в sources от проекта "+info["title"]
        with workmode._STATE_LOCK:
            project_space.current({"key":key})
            new=workmode.project_create(target,target.title+" · "+info["title"][:65],brief,select=False)
            try:
                for file in staged.iterdir():
                    file.rename(new/"sources"/file.name)
                data=workmode.project_load(new)
                data["data"]["origin"]=dict(mode=info["mode"],project=info["id"],version=records[0]["version"],
                    file=records[0]["file"],files=records,task=task,shared=bool(args.get("shared")))
                workmode.project_save(new,data)
                if args.get("shared"):
                    project_space.join(project,new,args.get("rev"))
            except BaseException:
                # Quarantine only this new, never-activated directory inside the staging area.
                if new.parent==root and new.is_dir() and not linked(new):
                    new.rename(Path(tmp)/"cancelled")
                raise
            state=workmode.state()
            if state["active"]!=info["mode"] or state["projects"].get(info["mode"])!=str(project):
                raise ValueError("Активный проект изменился. Материалы доступны в "+str(new))
            state["projects"][target.id]=str(new)
            workmode._save_state(target.id,state["projects"])
    workmode.notify()
    return dict(project=new.name,files=records,task=task)


def transfer(value):
    """Legacy one-version action intentionally stays independent."""
    from era import project_space
    args=json.loads(value)
    path,key,info=project_space.current()
    if args["project"]!=info["id"] or args["from"]!=info["mode"]:
        return "Выбранный проект изменился"
    selected=next((x for x in listing(path,info) if x["kind"]=="result" and x["version"]==args["version"]),None)
    if not selected:
        return "Версия недоступна или её содержимое изменилось."
    send(path,key,info,dict(target=args["target"],ids=[selected["id"]]))
    return "ок"
