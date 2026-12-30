"""Expose Era's desktop capabilities to DeepSeek Harness over local MCP stdio.

Keep stdout exclusively for JSON-RPC. The agent runtime starts this process and
owns its lifetime; no port, credential, or second model loop is required.
"""
from __future__ import annotations

import importlib.util
import argparse
import json
import sys
import threading
from contextlib import contextmanager, redirect_stdout
from pathlib import Path

from era import config, desktop_files
from era.brain import _guard_deny, _tool_result


_CORE = {"now", "calc", "windows_action", "run_app", "list_apps",
         "set_volume", "set_mute", "media_key", "open_url", "desktop_files",
         "fs_list", "fs_read", "fs_glob", "fs_grep", "fs_write", "fs_edit", "fs_append", "fs_copy_lines"}


def _file_tools(cwd: str, *, read_only: bool = False, no_desktop: bool = False) -> list:
    from era.workspace import workspace_tools
    tools = workspace_tools(cwd, read_only=read_only, allow_shell=False)
    if not read_only and not no_desktop and desktop_files.enabled():
        tools.append(desktop_files.desktop_tool(cwd=cwd))
    return tools


def available_tools(group: str = "all", *, omit_video: bool = False,
                    cwd: str | None = None, read_only: bool = False, no_desktop: bool = False,
                    task: bool = False) -> dict:
    if group == "files":
        from era.jobs import normalize_cwd
        if not cwd:
            raise ValueError("Для фоновой задачи нужна рабочая папка")
        # Only the host supplies cwd. The model cannot change the root in a call.
        root = normalize_cwd(cwd)
        tools = _file_tools(root, read_only=read_only, no_desktop=no_desktop)
        if task and not read_only:
            from era.docs import task_tools
            tools.extend(task_tools(root))
        return {t.name: t for t in tools}

    from era import professions, workmode

    if group == "video":
        mode = workmode.REGISTRY.get("video")
        return {t.name: t for t in workmode.mode_tools_of(mode)
                if t.name in professions.VIDEO_TOOLS} if mode else {}

    from era.docs import docs_tools
    from era.jobs import job_tools
    from era.memory import Memory, memory_tools
    from era.mouse import mouse_tools
    from era.quick import quick_tools
    from era.screen import screen_tools
    from era.skills import skill_tool
    from era.web import web_tools

    builtins = (quick_tools() + web_tools() + docs_tools() + screen_tools()
                + mouse_tools() + job_tools() + memory_tools(Memory()) + [skill_tool()])
    if group in ("core", "all") and not no_desktop and desktop_files.enabled():
        builtins.extend(_file_tools(config.workdir()))
    if group!="core":
        from era import project_space
        builtins.extend([*workmode.common_tools(),project_space.tool()])
        for name in professions.MODES:
            mode=workmode.REGISTRY.get(name)
            if mode:
                builtins.extend(workmode.mode_tools_of(mode))
        if not omit_video:
            builtins.extend(available_tools("video").values())
    tools = {tool.name: tool for tool in builtins}
    for path in sorted((Path(config.BASE) / "plugins").glob("*.py")):
        try:
            spec = importlib.util.spec_from_file_location(f"era_mcp_{path.stem}", path)
            module = importlib.util.module_from_spec(spec)
            assert spec and spec.loader
            spec.loader.exec_module(module)
            for tool in module.tools():
                if tool.name in tools:
                    raise ValueError(f"инструмент {tool.name} уже существует")
                tools[tool.name] = tool
        except Exception as error:
            print(f"[era-mcp] {path.name}: {error}", file=sys.stderr, flush=True)
    if group == "core":
        return {name: tool for name, tool in tools.items() if name in _CORE}
    if group == "extra":
        return {name: tool for name, tool in tools.items() if name not in _CORE}
    return tools


def dispatch(request: dict, tools: dict, *, stage=False) -> dict | None:
    method = request.get("method")
    ident = request.get("id")
    if ident is None:  # notifications/initialized and cancellation notifications
        return None
    params = request.get("params") or {}
    if method == "initialize":
        return {"protocolVersion": params.get("protocolVersion", "2025-03-26"),
                "capabilities": {"tools": {"listChanged": False}},
                "serverInfo": {"name": "era-local", "version": "1.0.0"}}
    if method == "ping":
        return {}
    if method == "tools/list":
        return {"tools": [{"name": t.name, "description": t.description,
                           "inputSchema": t.parameters} for t in tools.values()]}
    if method in ("resources/list", "resources/templates/list", "prompts/list"):
        return {"resources" if method == "resources/list" else
                "resourceTemplates" if method == "resources/templates/list" else "prompts": []}
    if method == "tools/call":
        name = params.get("name")
        tool = tools.get(name)
        if tool is None:
            raise ValueError(f"неизвестный инструмент: {name}")
        arguments = params.get("arguments") or {}
        if not isinstance(arguments, dict):
            raise ValueError("arguments должен быть объектом")
        # Legacy tools print diagnostics; a stray line on stdout breaks stdio MCP.
        with redirect_stdout(sys.stderr):
            try:
                denied = _guard_deny(name, arguments)
                if not stage and name.startswith("video_"):
                    from era import professions, workmode
                    if name in professions.VIDEO_TOOLS and workmode.state()["active"] != "video":
                        denied = "Сначала включи режим монтажа через work_mode action=switch id=video."
                outcome = _tool_result(f"ошибка: {denied}" if denied else tool.fn(arguments))
            except Exception as error:
                outcome = _tool_result(f"ошибка: {type(error).__name__}: {error}")
        if not stage and not outcome.error:
            from era import workmode
            workmode.observe_tool(name)
        return {"content": [{"type": "text", "text": outcome.text}],
                "isError": outcome.error}
    raise NotImplementedError(method)


@contextmanager
def _stage_call(job_id):
    """Propagate durable stop requests to Comfy and FFmpeg in the MCP process."""
    from era import jobs, runtime
    store = jobs.store()
    stop, finished = threading.Event(), threading.Event()
    if store.cancelled(job_id) or store.get(job_id)["status"] != "running":
        raise runtime.Cancelled("Задача уже остановлена.")

    def watch():
        import sqlite3
        while not finished.wait(.3):
            try:
                if store.cancelled(job_id) or store.get(job_id)["status"] != "running":
                    stop.set()
                    return
            except sqlite3.OperationalError:
                continue
            except KeyError:
                stop.set()
                return

    watcher = threading.Thread(target=watch, daemon=True, name="era-stage-stop")
    watcher.start()
    try:
        with runtime.executing(runtime.Execution(stop)):
            yield
    finally:
        finished.set()
        watcher.join(timeout=1)


def main() -> None:
    protocol_out = sys.stdout
    # This process belongs to the protocol. Redirect even asynchronous prints
    # from legacy modules; only explicit replies may use the saved pipe.
    sys.stdout = sys.stderr
    parser = argparse.ArgumentParser()
    parser.add_argument("--group", choices=("core", "extra", "video", "all", "files"), default="all")
    parser.add_argument("--cwd", help="Рабочая папка фонового задания")
    parser.add_argument("--read-only", action="store_true")
    parser.add_argument("--no-desktop", action="store_true")
    parser.add_argument("--task", action="store_true", help="Документы и расчёты обычного поручения")
    parser.add_argument("--public-job", help="ID локальной задачи с внутренним браузером")
    parser.add_argument("--omit-video", action="store_true",
                        help="Инструменты видео обслуживает отдельный процесс с длинным тайм-аутом")
    parser.add_argument("--stage",help="ID фонового этапа, только профильные инструменты")
    args = parser.parse_args()
    with redirect_stdout(sys.stderr):
        if args.stage:
            from era import jobs,project_runs
            tools={t.name:t for t in project_runs.stage_tools(jobs.store().get(args.stage))}
        else:
            tools = available_tools(args.group, omit_video=args.omit_video, cwd=args.cwd,
                                    read_only=args.read_only, no_desktop=args.no_desktop, task=args.task)
        if args.public_job:
            from era import job_web, jobs, session
            job = jobs.store().get(args.public_job)
            if (args.stage or args.group != "files" or not args.task or not args.no_desktop
                    or args.read_only or job["status"] != "running"
                    or jobs.normalize_cwd(job["cwd"]) != jobs.normalize_cwd(args.cwd)
                    or not job_web.requested(job, config.load())):
                raise ValueError("Браузер недоступен этому поручению.")
            journal = session.store().open(job["session_id"])
            tools.update((t.name, t) for t in job_web.tools(job, journal))
    for line in sys.stdin:
        request = None
        try:
            request = json.loads(line)
            if not isinstance(request, dict):
                raise ValueError("ожидался JSON-RPC объект")
            if (args.stage or args.public_job) and request.get("method") == "tools/call":
                with _stage_call(args.stage or args.public_job):
                    result = dispatch(request, tools, stage=True)
            else:
                result = dispatch(request, tools, stage=bool(args.stage or args.group == "files"))
            if result is None:
                continue
            reply = {"jsonrpc": "2.0", "id": request["id"], "result": result}
        except Exception as error:
            print(f"[era-mcp] {type(error).__name__}: {error}", file=sys.stderr, flush=True)
            if not isinstance(request, dict) or "id" not in request:
                continue
            reply = {"jsonrpc": "2.0", "id": request["id"], "error": {
                "code": -32601 if isinstance(error, NotImplementedError) else -32603,
                "message": str(error)}}
        protocol_out.write(json.dumps(reply, ensure_ascii=False) + "\n")
        protocol_out.flush()


if __name__ == "__main__":
    main()
