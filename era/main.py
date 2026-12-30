"""Точка входа Эры.

  uv run era "фраза"            — один ход: текст → мозг (→ инструменты) → ответ
  uv run era "фраза" --say      — то же с озвучкой ответа
  uv run era --voice            — голосовой цикл (этап 5)
"""
from __future__ import annotations

import argparse
import sys


def _plugin_tools() -> tuple[list, dict[str, list[str]]]:
    """Плагины из папки plugins/: каждый .py с функцией tools() -> list[Tool].

    Так Эра расширяется без правки ядра — по принципу MCP-плагинов.
    Модуль может объявить ROUTES = ("screen", "docs") — тогда его инструменты
    попадают в эти доменные паки маршрутизатора, а не только в общий набор.
    Возвращает (инструменты, {маршрут: [имена инструментов]}).
    """
    import importlib.util
    from pathlib import Path

    from era import config

    out: list = []
    routes: dict[str, list[str]] = {}
    pdir = Path(config.BASE) / "plugins"
    if not pdir.is_dir():
        return out, routes
    for f in sorted(pdir.glob("*.py")):
        try:
            spec = importlib.util.spec_from_file_location(f"era_plugin_{f.stem}", f)
            mod = importlib.util.module_from_spec(spec)
            spec.loader.exec_module(mod)
            added = list(mod.tools())
            out.extend(added)
            for r in getattr(mod, "ROUTES", ()) or ():
                r = str(r).lower()
                if r in ("chat", "think", "quick", "web", "youtube", "screen",
                         "docs", "memory", "agent"):
                    routes.setdefault(r, []).extend(t.name for t in added)
            print(f"[plugins] {f.name}: {len(added)} инстр. ({', '.join(t.name for t in added)})",
                  flush=True)
        except Exception as e:  # noqa: BLE001 — битый плагин не роняет Эру
            print(f"[plugins] {f.name} не загрузился: {e}", flush=True)
    return out, routes


def build_brain(cfg: dict, memory=None, ui_getter=None, *, job_id: str | None = None,
                cwd: str | None = None, preset: str | None = None,
                depth: int = 0, include_gui: bool = True,
                include_jobs: bool = True):
    from era import config
    from era.brain import Brain
    from era.desktop_files import desktop_tool
    from era.docs import docs_tools
    from era.jobs import job_tools
    from era.mouse import mouse_tools
    from era.plan import plan_tool
    from era.quick import quick_tools
    from era.screen import screen_tools
    from era.skills import skill_tool
    from era.web import web_tools
    from era.workspace import workspace_tools

    plugin_tools, plugin_routes = _plugin_tools() if include_gui else ([], {})
    tools = []
    if include_gui:
        tools += quick_tools(ui_getter) + screen_tools(ui_getter) + mouse_tools()
    else:
        # The same calculation checks run in a conversation and in a worker.
        # Neither arithmetic nor reading the clock requires GUI control.
        tools += [t for t in quick_tools() if t.name in {"calc", "now"}]
    tools += (web_tools(ui_getter) + docs_tools(ui_getter, cwd=cwd)
              + workspace_tools(root=cwd or config.workdir(),
                                read_only=(preset in ("explore", "reviewer")),
                                allow_shell=(preset not in ("explore", "reviewer")
                                             and cfg.get("agent", {}).get("allow_shell") is True
                                             and cfg.get("safety", {}).get("desktop_files", True) is False))
              + plugin_tools)
    if (preset not in ("reviewer", "explore") and cfg["brain"].get("backend") != "api"
            and (cfg.get("safety") or {}).get("desktop_files", True) is True):
        tools.append(desktop_tool(cwd=cwd, ui_getter=ui_getter))
    if job_id is not None:
        from era.jobs import store as job_store

        try:
            depth = int(job_store().get(job_id).get("depth") or depth)
        except Exception:  # noqa: BLE001
            pass
        tools.append(plan_tool(job_id))
    if include_jobs:
        tools += job_tools(parent_job_id=job_id, depth=depth, cfg=cfg,
                           subagent_only=job_id is not None)
    elif job_id is not None:
        # исполнителю не нужен job_start, но нужен subagent для делегирования
        tools += job_tools(parent_job_id=job_id, depth=depth, subagent_only=True, cfg=cfg)
    if preset == "reviewer":
        readable = {"fs_list", "fs_read", "fs_glob", "fs_grep", "list_files",
                    "doc_read", "doc_fields", "web_search", "research",
                    "read_page", "read_pages", "youtube_search", "plan", "ask_user", "calc", "now"}
        tools = [t for t in tools if t.name in readable]
    api = cfg["brain"].get("backend") == "api"
    if memory is not None and not api:
        from era.memory import memory_tools

        tools += [t for t in memory_tools(memory)
                  if preset != "reviewer" or t.name == "recall"]
    brain = Brain(cfg["brain"], tools=tools)
    if cfg.get("_implicit_max_tool_calls") and brain.max_tool_calls == 8:
        brain.auto_tool_limit = True
    if not api:
        brain.tools["skills"] = skill_tool()
    # маршрутизатор фраз: домен → свой набор инструментов и короткий промпт
    from era.router import ROUTES as ROUTE_DEFS
    from era.router import Route, Router

    for rname, names in plugin_routes.items():  # плагины в доменные паки
        r = ROUTE_DEFS[rname]
        ROUTE_DEFS[rname] = Route(r.name, tuple(dict.fromkeys(r.tools + tuple(names))),
                                  r.prompt, r.max_steps)
    rcfg = cfg.get("router") or {}
    if rcfg.get("enabled", True):
        brain.router = Router(rcfg, post=brain._post_chat)
    if job_id is None and not preset:
        # режимы работы (вкладка «Работа»): липкие маршруты, инструменты и
        # методики режима; исполнителю фоновой задачи они не нужны
        from era import workmode

        workmode.install(brain, ui_getter=ui_getter)
    # эмбеддинги для памяти/навыков грузим в фоне — первая фраза не ждёт модель
    from era import embeddings

    if include_gui:
        embeddings.warmup_background()
    return brain


def run_turn(text: str, say: bool, on_progress=print) -> str:
    from era import config, safety
    from era.dsh_direct import DshConversation
    from era.memory import conversation_memory

    cfg = config.load()
    memory = conversation_memory(cfg["brain"], cli=True)
    brain = DshConversation(cfg, memory=memory)
    try:
        extra = "" if cfg["brain"].get("backend") == "api" else memory.digest()
        reply, actions = brain.chat(text, workdir=config.workdir(), extra_system=extra,
                                    history=memory.recent_history(limit=6))
        if reply:
            memory.log_turn(text, reply, actions)
        safety.log_turn(text, reply, actions)
        if say and reply:
            from era.audio_io import Player
            from era.brain import _clean_voice
            from era.tts import TTS

            player = Player(speed=cfg["tts"].get("playback_speed", 1.0))
            try:
                player.play_file(TTS.from_config(cfg["tts"]).say(_clean_voice(reply)))
            finally:
                player.close()
        return reply
    finally:
        brain.shutdown()


def cli_mode(text: str, say: bool) -> int:
    print("Думаю...")
    try:
        reply = run_turn(text, say)
    except (OSError, RuntimeError, ValueError) as error:
        print(f"Эра: {error}", file=sys.stderr)
        return 1
    if reply:
        from era import config
        from era.voice_profiles import assistant_name
        print(f"{assistant_name(config.load())}: {reply}")
    return 0 if reply else 1


def build_parser() -> argparse.ArgumentParser:
    """Разбор командной строки Эры. Вынесен из main, чтобы тесты сверяли
    документацию (README, ДОКУМЕНТАЦИЯ) с тем, что действительно понимает CLI."""
    parser = argparse.ArgumentParser(prog="era", description="Эра Harness — голосовой помощник")
    parser.add_argument("text", nargs="*", help="фраза для мозга (CLI-режим)")
    parser.add_argument("--say", action="store_true", help="озвучить ответ")
    parser.add_argument("--voice", action="store_true", help="голосовой цикл")
    job_mode = parser.add_mutually_exclusive_group()
    job_mode.add_argument("--job", action="store_true", help="запустить фоновую задачу")
    job_mode.add_argument("--shift", action="store_true", help="запустить автономную смену")
    job_mode.add_argument("--job-status", metavar="ID", help="состояние задачи")
    job_mode.add_argument("--job-resume", metavar="ID", help="продолжить задачу")
    job_mode.add_argument("--job-resume-unlimited", metavar="ID", help="продолжить смену после истечения срока")
    job_mode.add_argument("--job-cancel", metavar="ID", help="остановить задачу")
    job_mode.add_argument("--job-answer", metavar="ID", help="ответить на вопрос агента")
    parser.add_argument("--cwd", help="рабочая папка новой задачи внутри workspace")
    parser.add_argument("--min-hours", help="минимум проверенной работы для --shift в часах")
    parser.add_argument("--max-hours", help="предел длительности для --shift в часах")
    parser.add_argument("--min-minutes", type=int, help=argparse.SUPPRESS)
    parser.add_argument("--max-minutes", type=int, help=argparse.SUPPRESS)
    parser.add_argument("--enroll-owner", nargs="*", metavar="WAV",
                        help="записать голос владельца: без файлов — с микрофона (3 фразы), "
                             "с файлами — из готовых wav")
    return parser


def main() -> int:
    if sys.argv[1:2] == ["improve"]:
        from era.improve import main as improve_main

        return improve_main(sys.argv[2:])
    parser = build_parser()
    args = parser.parse_args()
    hour_limits = args.min_hours is not None or args.max_hours is not None
    minute_limits = args.min_minutes is not None or args.max_minutes is not None
    if (hour_limits or minute_limits) and not args.shift:
        parser.error("параметры длительности требуют --shift")
    if hour_limits and minute_limits:
        parser.error("укажи оба ограничения в одной единице времени")

    if (args.job or args.shift or args.job_status or args.job_resume or args.job_resume_unlimited
            or args.job_cancel or args.job_answer):
        from era import jobs

        store = jobs.store()
        text = " ".join(args.text).strip()
        try:
            if args.job or args.shift:
                if not text:
                    parser.error("для запуска укажи текст задачи")
                if args.shift and not minute_limits:
                    job = jobs.launch_shift_hours(text, args.min_hours if args.min_hours is not None else "0",
                                                  args.max_hours,
                                                  cwd=args.cwd)
                elif args.shift:
                    limits = {key: getattr(args, key) for key in ("min_minutes", "max_minutes")
                              if getattr(args, key) is not None}
                    job = jobs.launch_shift(text, cwd=args.cwd, **limits)
                else:
                    job = jobs.launch(text, cwd=args.cwd)
                print(job["id"])
                print(job["cwd"])
            elif args.job_status:
                store.recover_stale()
                store.recover_shifts()
                print(jobs.status_text(store.get(args.job_status)))
            elif args.job_resume:
                print(f"Процесс {store.resume(args.job_resume)}")
            elif args.job_resume_unlimited:
                print(f"Процесс {store.resume(args.job_resume_unlimited, without_deadline=True)}")
            elif args.job_answer:
                print(f"Процесс {store.answer(args.job_answer, text)}")
            else:
                print("Остановка запрошена." if store.request_cancel(args.job_cancel)
                      else "Задача уже завершена.")
        except (KeyError, OSError, ValueError) as exc:
            print(f"Ошибка задачи: {exc}", file=sys.stderr)
            return 1
        return 0

    if args.enroll_owner is not None:
        from era.enroll import enroll_owner_cli

        return enroll_owner_cli(args.enroll_owner)
    if args.voice:
        from era.voice import voice_loop

        return voice_loop()
    if not args.text:
        parser.print_help()
        return 2
    return cli_mode(" ".join(args.text), args.say)


if __name__ == "__main__":
    sys.exit(main())
