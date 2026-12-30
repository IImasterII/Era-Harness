"""Tools shared by native work modes and Era's local MCP bridge."""
from __future__ import annotations

from contextvars import ContextVar
import importlib
import json
import math
import os
import re
import threading
import time
import uuid
from pathlib import Path

from era import config, runtime, workmode

MODES=("researcher","developer","engineer","designer","analyst","documents","audio","operator")
PROJECT_MODES = (*MODES, "video")
_CHAT_MODES = PROJECT_MODES
VIDEO_TOOLS = ("video_gen", "studio_batch", "video_sources", "video_check", "video_make", "video_lock",
               "audio_check", "audio_mix")
_STAGE=ContextVar("role_stage_job",default=None)
_LOCKS={key:threading.RLock() for key in PROJECT_MODES}
S={"type":"string"}
N={"type":"number"}
I={"type":"integer"}
B={"type":"boolean"}
O={"type":"object"}
def many(item):
    return {"type":"array","items":item}
def choice(*values):
    return dict(S,enum=list(values))
def desc(text):
    return dict(S,description=text)
def obj(**props):
    return dict(O,properties=props)


def number(value,lo=-1e12,hi=1e12):
    result=float(value)
    if not math.isfinite(result) or not lo<=result<=hi:
        raise ValueError(f"Допустимый диапазон {lo} … {hi}")
    return result


def filename(name):
    value=re.sub(r'[<>:"/\\|?*\x00-\x1f]',"-",str(name)).strip(". ")[:80].strip(". ")
    return value or "result"


def resolve(raw,project,directory=False):
    if not raw:
        raise ValueError("Укажи путь внутри рабочей папки Эры")
    root=Path(config.workdir()).resolve()
    for prefix in (project/"sources",project,project/"out",root):
        path=(prefix/str(raw)).resolve()
        if path.is_relative_to(root) and (path.is_dir() if directory else path.is_file()):
            return path
    raise ValueError(f"Нет доступа к материалу {raw}. Используй sources проекта или рабочую папку.")


def save(path,data):
    temp=path.with_name(uuid.uuid4().hex+".tmp")
    try:
        temp.write_text(json.dumps(data,ensure_ascii=False,indent=2,allow_nan=False),encoding="utf-8")
        temp.replace(path)
    finally:
        temp.unlink(missing_ok=True)


class Work:
    def __init__(self,project,job=None,*,mode_id=None):
        self.job=job
        self.project=project
        self.mode_id=mode_id
        self._out=None

    def state(self,name):
        path=(self.project/name).resolve()
        if not path.is_relative_to(self.project):
            raise ValueError("Недопустимый путь проекта")
        return path

    def progress(self, text):
        """Short labels only for this stage. A late callback cannot reopen a stopped job."""
        runtime.checkpoint()
        if self.job:
            from era import jobs
            store = jobs.store()
            with store._lock, jobs._db(store.path) as db:
                changed = db.execute("""UPDATE jobs SET updated_at=?, progress=?
                    WHERE id=? AND status='running' AND cancel_requested=0""",
                    (jobs._now(), str(text)[:160], self.job["id"])).rowcount
            if not changed:
                raise runtime.Cancelled("Этап больше не выполняется.")

    def source(self,name,folder=False):
        if not folder and isinstance(name,str) and name.startswith("@series/"):
            if self.job:
                raise ValueError("Для этапа бери закреплённый путь @media/ из BRIEF.json.")
            from era import project_series
            return project_series.resolve(self.project,name)
        if self.job and not folder:
            from era import run_media
            if path := run_media.source(name, self.job):
                return path
        result=resolve(name,self.project,folder)
        if self.job and not result.is_relative_to(self.project):
            raise ValueError("Используй только переданные в этап материалы")
        return result

    def out(self,name):
        if self._out is None:
            base=self.state("out")
            self._out=base/(time.strftime("%Y%m%d-%H%M%S")+"-"+uuid.uuid4().hex[:6])
            self._out.mkdir(parents=True)
        return self._out/filename(name)

    def result(self,main,**values):
        if not main.is_file() or not main.stat().st_size:
            raise ValueError("Пустой результат")
        if self.job:
            from era import jobs,project_runs
            relative=main.relative_to(self.project).as_posix()
            if self.mode_id=="video":
                # A generated take, preview or score is not necessarily the final edit.
                paths=values.pop("files",None) or [main]
                return {"path":relative,"files":[Path(p).relative_to(self.project).as_posix() for p in paths],
                        "next":"Передай готовый набор через stage_publish с путями внутри out/.",**values}
            project_runs.publish(jobs.store(),self.job,[relative],"Основной результат · "+main.name)
            return {"path":relative,"files":[f.relative_to(self.project).as_posix() for f in self._out.iterdir() if f.is_file()],
                    "next":"Основной файл зарегистрирован. Вызови stage_publish со ВСЕМИ выбранными файлами и итогом.",**values}
        return {"path":str(main),"files":[f.name for f in self._out.iterdir() if f.is_file()],
                "next":"Покажи основной файл через work_deliver с этим path",**values}


_SHARED={}                     # инструменты нескольких режимов: одно имя — один объект
_SHARED_LOCK=threading.RLock()


def tool(mode,name,description,props,required,fn,timeout=100):
    """Инструмент режима. mode — идентификатор режима или кортеж режимов, когда
    инструмент общий (генерация студии): один объект регистрируется в каждом из
    них, а активный режим проверяется при вызове. В этапе запуска объект к
    кэшу не относится — он привязан к папке этапа."""
    single=isinstance(mode,str)
    modes=(mode,) if single else tuple(mode)
    stage=_STAGE.get()
    if not single and not stage and name in _SHARED:
        return _SHARED[name]        # иначе второй режим перезаписал бы первый в brain.tools
    lock=_LOCKS[mode] if single else _SHARED_LOCK
    def call(args):
        try:
            with lock:
                if stage:
                    from era import run_media
                    from era.project_runs import stage_folder
                    with run_media.access(stage):
                        runtime.checkpoint()
                        result=fn(Work(stage_folder(stage),stage,mode_id=stage["meta"]["project_run"]["role"]),args)
                    return json.dumps(result,ensure_ascii=False,allow_nan=False,default=str)
                active=workmode.active()
                if not active or active.id not in modes:
                    raise ValueError("Сначала work_mode action=switch id="+modes[0])
                current,project=workmode.current_project(create=True)
                if (not current or current.id != active.id or not project or
                    not project.resolve().is_relative_to(Path(config.workdir()).resolve())):
                    raise ValueError("Проект сменился или находится вне рабочей папки")
                result=fn(Work(project.resolve(), mode_id=current.id),args)
                return json.dumps(result,ensure_ascii=False,allow_nan=False,default=str)
        except runtime.Cancelled:
            raise
        except Exception as exc:
            return f"ошибка: {name} · {type(exc).__name__} · {str(exc)[:650]}"
    made=workmode._tool(name,description,props,required.split(),call,timeout_s=timeout)
    if not single and not stage:
        _SHARED[name]=made
    return made


def for_mode(mode):
    if mode == "video" and _STAGE.get() is not None:
        from era import stage_video
        return stage_video.tools()
    if mode not in MODES:
        return []
    return importlib.import_module("."+mode,__name__).tools()


def harness_context(text):
    state=workmode.state()
    active=workmode.REGISTRY.get(state["active"])
    if not active and state["auto"]:
        matched=workmode.REGISTRY.match(text)
        if matched and matched.id in _CHAT_MODES:
            active=workmode.activate(matched.id,reason="по задаче",automatic=True)
    if not active or active.id not in _CHAT_MODES:
        return ""
    workmode.remember_request(text)
    if active.id == "video":
        available = {t.name for t in workmode.mode_tools_of(active)}
        video = ", ".join(name for name in VIDEO_TOOLS if name in available)
        return (workmode.prompt_block(active, workmode._project_of(active)) +
                "\nВ этом диалоге через era_video доступны " + video +
                ". В video_make передавай готовые scenes. Для проекта, методик и показа "
                "результата используй work_project, work_skill и work_deliver через era_extra.\n")
    names=", ".join(t.name for t in for_mode(active.id))
    return (workmode.prompt_block(active,workmode._project_of(active))+
            "\nИнструменты через era_extra: "+names+
            ", work_mode, work_project, work_deliver. Для файлов и команд используй средства Harness. "
            "Соблюдай ограничения владельца, включая запрет на запуск проверок.\n")
