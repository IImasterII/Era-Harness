"""Use Era's local tools if the SDK cannot initialise its Windows profile."""
from __future__ import annotations

from types import SimpleNamespace

from era import desktop_files, jobs
from era.brain import Brain, TurnBlocked
from era.plan import plan_tool
from era.workspace import workspace_tools


_NAMES = {"fs_read": "read", "fs_list": "list_files", "fs_glob": "glob",
          "fs_grep": "grep", "fs_write": "write", "fs_copy_lines": "write", "fs_edit": "edit", "fs_append": "edit"}


class _Journal:
    """Keep normal Era history and forward evidence to the same job verifier."""

    def __init__(self, journal, notify, session_id):
        self.journal = journal
        self.notify = notify
        self.session_id = session_id
        self.paths = {}

    def __getattr__(self, name):
        return getattr(self.journal, name)

    def event(self, kind, **data):
        self.notify(SimpleNamespace(method="session.event", payload={
            "sessionId": self.session_id, "event": {"type": kind, "data": data}}))

    def append(self, kind, **data):
        if kind == "step":
            self.event("step/start")
        return self.journal.append(kind, **data)

    def progress(self, name, args, done, cid="", dur=0):
        if done is False:
            if name in {"fs_read", "fs_write", "fs_edit", "fs_append", "fs_copy_lines"} and args.get("path"):
                self.paths[cid] = str(args["path"])
            self.event("tool/call", name=_NAMES.get(name, name), arguments=args, callId=cid)

    def tool_result(self, call_id, name, content, error=False, *, sha256=""):
        # The model needs its original tool reply for the next turn. The panel
        # displays only the corresponding event emitted by JobEvents.
        self.journal.append("tool/result", call_id=call_id, name=name,
                            content=content, error=error, native_mirror=True,
                            **({"sha256": sha256} if sha256 and not error else {}))
        if path := self.paths.pop(call_id, None):
            content = f"<path>{path}</path>\n{content}"
        self.event("tool/result", message={"toolCallId": call_id, "isError": error,
                   "content": [{"type": "text", "text": content}]})


class NativeJob:
    def __init__(self, job, cfg, journal, *, audit=False):
        from era.dsh_backend import _allow_shell, _desktop_job, _ordinary_job

        self.job = job
        self.cwd = jobs.normalize_cwd(job["cwd"])
        self.audit = audit
        self.journal = journal
        readonly = audit or (job.get("meta") or {}).get("preset") in ("explore", "reviewer")
        self.desktop = _desktop_job(job, cfg, audit=audit)
        shell = _allow_shell(job, cfg, audit=audit)
        tools = workspace_tools(self.cwd, read_only=readonly, allow_shell=shell)
        if self.desktop:
            tools.append(desktop_files.desktop_tool(cwd=self.cwd))
        if not audit:
            if _ordinary_job(job):
                from era.docs import task_tools
                tools.extend(task_tools(self.cwd))
                from era import job_web
                if job_web.requested(job, cfg):
                    tools.extend(job_web.tools(job, journal))
            else:
                from era.quick import quick_tools
                tools.extend(t for t in quick_tools() if t.name == "calc")
            tools.append(plan_tool(job["id"]))
            if job.get("meta", {}).get("project_run"):
                from era.project_runs import stage_tools
                tools.extend(stage_tools(job))
            if job["kind"] == "shift" and cfg["agent"].get("shift_research", True):
                from era.web import web_tools

                tools.extend(t for t in web_tools()
                             if t.name in {"web_search", "read_page", "read_pages", "research"})
        self.brain = Brain(cfg["brain"], tools)

    def start_session(self, session_id):
        self.session_id = session_id
        if self.audit:
            # The reviewer gets neither the builder's messages nor its tools.
            self.journal = self.journal.store.create("Проверка " + self.job["id"])
        return self

    def resume_session(self, session_id):
        self.journal.repair_unanswered()
        return self.start_session(session_id)

    def run(self, text, on_notification):
        from era.dsh_backend import RunStopped, _DESKTOP_RULES

        log = _Journal(self.journal, on_notification, self.session_id)
        if self.audit:
            rules = "Только проверяй файлы чтением. Ничего не изменяй."
        else:
            rules = ("Веди todo через plan, 3–8 пунктов с check. После проверки закрывай "
                     "пункты через plan(done, evidence). Если нужен ответ, заверши строкой "
                     "«НУЖЕН ОТВЕТ: вопрос». Рабочая папка задачи: " + self.cwd
                     + ("\n" + _DESKTOP_RULES if self.desktop else "\nРаботай только в этой папке.")
                     + "\nИсходная задача владельца:\n" + self.job["prompt"][:12000])
        # A follow-up may repeat an earlier request verbatim. It still belongs
        # at the end of the session after the latest tool observations.
        self.journal.user(text)
        try:
            reply, _ = self.brain.chat(text, workdir=self.cwd, session=log,
                                       extra_system=rules, on_progress=log.progress)
        except TurnBlocked as error:
            raise RunStopped(str(error)) from error
        return SimpleNamespace(final_response=reply, finish_reason="completed")

    def close(self):
        self.brain.shutdown()
