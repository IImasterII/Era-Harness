"""Фоновый исполнитель задачи: `python -m era.worker <job_id>`.

Один процесс — одна задача. Никакого 8-минутного потолка: пока задача
running, worker живёт и пишет каждый шаг в журнал сессии. Голосовой процесс
может перезапуститься — задача продолжит работать, а после падения её можно
поднять с последнего шага.
"""
from __future__ import annotations

import argparse
import os
import signal
import sys
import threading
import traceback

from era import config, jobs, runtime, session


from era.prompts import WORKER_BLOCK


_LABELS = {
    "ui_batch": "выполняю последовательность", "ui_files": "работаю с файлами",
    "ui_drag": "перемещаю элемент", "ui_read": "читаю область экрана",
    "ui_click": "нажимаю", "ui_type": "заполняю поле", "ui_wait": "жду результат",
    "fs_write": "пишу файл", "fs_edit": "правлю файл", "fs_read": "читаю файл",
    "fs_list": "смотрю файлы", "fs_glob": "ищу файлы", "fs_grep": "ищу по коду",
    "bash": "выполняю команду", "plan": "обновляю план",
    "web_search": "ищу в сети", "research": "исследую", "read_page": "читаю страницу",
    "read_pages": "читаю страницы", "doc_read": "читаю документ",
    "doc_create": "создаю документ", "list_files": "смотрю файлы",
    "subagent": "делегирую подзадачу", "skills": "ищу навык",
}


def _human(tool: str) -> str:
    return _LABELS.get(tool, tool.replace("_", " "))


def _heartbeat(job_id: str, stop: threading.Event, interrupt) -> None:
    """Notice persistent cancellation even inside a long model/tool request."""
    count = 0
    while not stop.wait(.5):
        try:
            store = jobs.store()
            if store.cancelled(job_id):
                interrupt()
                return
            count += 1
            if count == 20:
                store.touch(job_id)
                count = 0
        except Exception:  # noqa: BLE001
            pass


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="era-worker")
    parser.add_argument("job_id")
    parser.add_argument("--resume", action="store_true")
    args = parser.parse_args(argv)
    job_id = args.job_id

    jstore = jobs.store()
    try:
        # Windows venv Python can launch the actual interpreter as its child.
        if not jstore.mark_running(job_id, os.getpid(), os.getppid()):
            return 0
        job = jstore.get(job_id)
    except KeyError:
        print(f"[worker] задача не найдена: {job_id}", file=sys.stderr)
        return 2
    sess = session.store().open(job["session_id"])
    run_seq = sess.append("job/start" if not args.resume else "job/resume",
                          job_id=job_id, pid=os.getpid())
    prompt = str(job["prompt"])
    cfg = config.load()
    acfg = cfg.get("agent") or {}
    meta = job.get("meta") or {}
    # Между проверкой в JobStore.start и запуском процесса настройка могла смениться.
    target = jobs.api_target(cfg)
    if reason := jobs.target_error(job["kind"], meta, target):
        jstore.finish(job_id, "interrupted", error=reason, unless_cancelled=True)
        sess.append("job/end", status="interrupted", error=reason)
        return 0
    use_dsh = meta.get("backend", acfg.get("backend")) == "dsh"
    if not sess.has_user(prompt):
        sess.user(prompt)
    pending_answer = str(meta.get("pending_answer") or "")
    if pending_answer:
        sess.owner_answer(meta.get("pending_question") or {}, pending_answer)
        if not use_dsh:
            jstore.clear_answer(job_id)
    repaired = sess.repair_unanswered()
    if repaired:
        print(f"[worker] восстановлено результатов инструментов: {repaired}", flush=True)

    cwd = job.get("cwd") or config.workdir()
    preset = str(meta.get("preset") or "builder")

    from era.brain import TurnBlocked
    from era.main import build_brain
    from era.memory import Memory

    brain = None
    stop = threading.Event()
    cancelled = threading.Event()

    def on_signal(signum, frame):  # noqa: ARG001
        cancelled.set()
        if brain is not None:
            brain.interrupt.set()

    def interrupt():
        cancelled.set()
        if brain is not None:
            brain.cancel_active_task()

    def acknowledge():
        if brain is not None and hasattr(brain, "cancel_active_task"):
            brain.cancel_active_task()
            wait = getattr(brain, "wait_for_tools", None)
            if wait and not wait(110):
                # Keep the lease visible until the watcher confirms worker exit.
                return 0
        if jstore.finish(job_id, "cancelled", result="Остановлено по команде владельца"):
            sess.append("job/end", status="cancelled")
        return 0

    for sig in (getattr(signal, "SIGINT", None), getattr(signal, "SIGTERM", None)):
        if sig is not None:
            try:
                signal.signal(sig, on_signal)
            except (OSError, ValueError):
                pass

    reply, actions = "", []
    max_steps = int(acfg.get("max_steps", 200))
    if not use_dsh:
        from era.job_steps import for_job
        sess.step_window = for_job(job, cfg, sess)

    def remaining_steps() -> int:
        events = sess.store.events(sess.id, after_seq=run_seq)
        ceiling = sess.step_window.limit if sess.step_window else max_steps
        return ceiling - sum(event["type"] == "step" for event in events)

    try:
        hb = threading.Thread(target=_heartbeat, args=(job_id, stop, interrupt),
                              daemon=True, name=f"era-hb-{job_id[-6:]}")
        hb.start()
        from era import job_results
        job_results.baseline(job,args.resume)
        if jstore.cancelled(job_id):
            return acknowledge()
        if job["kind"] == "render":
            from era.video_export import execute
            with runtime.executing(runtime.Execution(cancelled)):
                reply = execute(jstore,job,sess)
            if jstore.get(job_id)["status"] == "completed":
                sess.append("job/end",status="completed",result=reply[:4000])
            else:
                return acknowledge()
            return 0
        if use_dsh:
            from era.brain import Brain
            from era.dsh_backend import run_job

            brain = Brain(cfg["brain"])
            if job["kind"] == "shift":
                from era.shift import Shift

                return Shift(job, sess, jstore, cancelled).execute(
                    cfg, brain, stop, resume=args.resume, answer=pending_answer)
            if not brain.ensure_server(cancelled.is_set) or not (model := brain._active_model()):
                raise RuntimeError("Сервер не отвечает или модель не загружена")
            if meta.get("project_run"):
                from era.project_runs import model_label
                jstore.set_meta(job_id, "stage_model", model_label(cfg["brain"], model))
            outcome = run_job(job, cfg, model, sess, jstore, resume=args.resume,
                              answer=pending_answer, cancelled=cancelled)
            if outcome.status == "waiting_user" and jstore.ask(
                    job_id, outcome.reply, unless_cancelled=True):
                sess.append("job/waiting_user", question=outcome.reply)
            elif outcome.status != "waiting_user" and jstore.finish(
                    job_id, outcome.status, result=outcome.reply,
                    error=outcome.reason, unless_cancelled=True):
                sess.append("job/end", status=outcome.status, result=outcome.reply[:4000],
                            error=outcome.reason)
            else:
                jstore.finish(job_id, "cancelled", result="остановлена пользователем")
                sess.append("job/end", status="cancelled")
            return 0

        # У этапов проекта отдельная приёмка опубликованного пакета. У обычной
        # задачи — одна карточка на исходную просьбу, независимо от --resume,
        # ответа на вопрос и текста служебных запросов на доработку.
        if not meta.get("project_run"):
            issues = sess.restore_job_card(prompt, cwd)
            if issues:
                # Не даём автоматическому повтору затереть чужую правку.
                sess.append("gate", missed=issues)
                raise TurnBlocked("Сохранённая версия не подтверждена. " + "; ".join(issues))

        stage = meta.get("project_run") or {}
        video_stage = stage.get("role") == "video"
        from era import job_web
        public_job = job_web.requested(job, cfg)
        memory = None if target or stage or public_job else Memory()
        brain = build_brain(
            cfg, memory, job_id=job_id, cwd=cwd, preset=preset,
            include_gui=False, include_jobs=False)
        if (target or job.get("kind", "agent") != "agent" or meta.get("project_run")
                or preset in ("explore", "reviewer")):
            getattr(brain, "tools", {}).pop("desktop_files", None)
        if public_job:
            # The browser cannot select desktop or shell tools after reading a page.
            allowed = {"fs_list", "fs_glob", "fs_read", "fs_grep", "fs_write", "fs_append",
                       "fs_copy_lines", "fs_edit", "doc_create", "doc_read", "doc_fields",
                       "plan", "ask_user", "calc", "now"}
            brain.tools = {name: t for name, t in brain.tools.items() if name in allowed}
            brain.tools.update((t.name, t) for t in job_web.tools(job, sess))
            brain.router = None
        if stage:
            from era.project_runs import stage_tools
            brain.router=None
            if video_stage or stage.get("source_urls") is not None:
                allowed = {"fs_list", "fs_glob", "fs_read", "fs_grep", "fs_write", "fs_append",
                           "fs_copy_lines", "fs_edit", "plan", "ask_user", "calc"}
                brain.tools = {name: t for name,t in brain.tools.items() if name in allowed}
            for tool in stage_tools(job):
                brain.tools[tool.name]=tool
        if not brain.ensure_server(cancelled.is_set):
            raise RuntimeError("модельный сервер не отвечает")
        if cancelled.is_set() or jstore.cancelled(job_id):
            return acknowledge()
        if stage and (active := getattr(brain, "_active_model", lambda: None)()):
            from era.project_runs import model_label
            jstore.set_meta(job_id, "stage_model", model_label(cfg["brain"], active))
        brain.start_keepalive()

        def on_progress(name: str, tool_args: dict, done, cid: str = "",
                        dur: float = 0.0) -> None:
            if jstore.cancelled(job_id):
                cancelled.set()
                brain.interrupt.set()
            label = _human(name)
            # done: False — старт; дальше статус "ok"/"err"/"skip" (True = ok)
            if done is False:
                text = label
            elif done == "err":
                text = f"{label}: сбой"
            elif done == "skip":
                text = f"{label}: не показан"
            else:
                text = f"{label}: готово"
            try:
                jstore.set_progress(job_id, f"шаг: {text}")
                sess.progress(name, done=done is not False, text=text)
            except Exception:  # noqa: BLE001 — прогресс не должен ронять задачу
                pass

        extra = memory.digest() if memory is not None else ""
        if video_stage:
            extra = ("Выполняешь один фоновый этап монтажа. Сначала зафиксируй проверяемый план через "
                     "plan с action=set. По ходу выполнения отмечай пункты done с evidence, "
                     "при необходимости добавляй новые через add. Проверь и сдай выбранные файлы "
                     "через stage_publish. Если не хватает существенных данных, вызови ask_user.")
        else:
            extra = (extra + "\n\n" if extra else "") + WORKER_BLOCK
        # cwd — уже корень проекта. Без этой явной границы модель повторяла
        # имя папки внутри неё (site-voice/site-voice/index.html).
        extra += (f"\n\n[РАБОЧАЯ ПАПКА ЗАДАЧИ]\n{'.' if target or stage or public_job else cwd}\n"
                  "Относительные пути считаются от неё. Не дублируй папку проекта. "
                  "Абсолютные пути вне этой папки запрещены.")
        # Передаём пути явно, чтобы модель не выдумывала имя профиля Windows.
        if not target and "desktop_files" in getattr(brain, "tools", {}):
            extra += ("\nЧерез desktop_files можно читать локальные файлы по абсолютному пути "
                      "или от рабочего стола. import создаёт новую копию исходника в папке задачи. "
                      "Для публикации на столе используй copy с путём назначения от рабочего стола. "
                      "Сохраняй исходники. Изменять можно только свои копии. Удалять нельзя.")
        else:
            extra += "\nУ задания нет доступа к рабочему столу."
        # Session compaction may summarize away an early user message. Keep the
        # owner's exact acceptance criteria in the persistent system message.
        extra += ("\n\n[ИСХОДНАЯ ЗАДАЧА ВЛАДЕЛЬЦА — СОХРАНЯЙ ВСЕ ТРЕБОВАНИЯ "
                  "ПРИ ПЕРЕПЛАНИРОВАНИИ]\n" + prompt[:12000])
        request = ("[ПРОДОЛЖЕНИЕ ЗАДАЧИ ПОСЛЕ ПАУЗЫ] " + prompt +
                   "\nПроверь план и фактическое состояние перед повтором действий. "
                   "Начни с первого незавершённого этапа."
                   if args.resume and not pending_answer else prompt)
        if public_job:
            extra += job_web.rules(job)
        if args.resume and not target and not stage:
            from era.job_steps import resume_note
            request += resume_note(job, sess)
        for attempt in range(3):
            reply, turn_actions = brain.chat(
                request, history=[], workdir=cwd, extra_system=extra,
                on_progress=on_progress,
                deadline_s=None,
                session=sess, max_steps=remaining_steps(),
            )
            actions.extend(turn_actions)
            current = jstore.get(job_id)
            if (current["status"] in ("waiting_user", "cancelled") or cancelled.is_set()
                    or reply == "Жду ответа на вопрос."):
                break
            plan_now = current.get("plan") or []
            if plan_now and all(x.get("status") == "done" for x in plan_now):
                break
            if attempt == 2:
                break
            next_item = next((item for item in plan_now if item.get("status") != "done"), None)
            checkpoint = (f"Следующий этап: {next_item.get('text', '')}\n"
                          f"Проверка: {next_item.get('check', '')}\n"
                          if next_item else "План ещё не записан.\n")
            request = ("[ПРОДОЛЖЕНИЕ ЗАДАЧИ] Работа ещё не завершена.\n"
                       + checkpoint +
                       "Проверь фактическое состояние и выполни следующий этап, "
                       "подтверди результат инструментами и отметь его через "
                       "plan(done, evidence). Не повторяй уже выполненное. "
                       "Если без моего ответа нельзя продолжать — ask_user.")
            sess.user(request)
        current = jstore.get(job_id)
        if current["status"] == "cancelled":
            sess.append("job/end", status="cancelled", result=current["result"])
            return 0
        if cancelled.is_set() or jstore.cancelled(job_id):
            return acknowledge()
        if current["status"] == "waiting_user" or reply == "Жду ответа на вопрос.":
            sess.append("job/waiting_user", question=current["result"])
            return 0
        if not (reply or "").strip():
            raise RuntimeError("пустой итоговый ответ")
        plan = current.get("plan") or []
        if not plan or any(item.get("status") != "done" for item in plan):
            remaining = [item.get("text", "") for item in plan
                         if item.get("status") != "done"]
            reason = ("план не составлен" if not plan else
                      "не завершены этапы: " + "; ".join(remaining[:5]))
            if not jstore.finish(job_id, "incomplete", result=reply, error=reason):
                return acknowledge()
            sess.append("job/end", status="incomplete", result=reply[:4000],
                        error=reason)
            return 0
        from era.verifier import Verdict, review_job

        verified = False
        review_reason = ""
        max_reviews = max(1, min(6, int(acfg.get("verify_rounds", 3))))
        for review_round in range(max_reviews):
            jstore.set_progress(job_id, "строгая проверка результата")
            context=""
            publication_id = None
            if meta.get("project_run"):
                from era.project_runs import review_publication
                try:
                    context, publication_id = review_publication(jstore.get(job_id))
                except Exception as exc:
                    verdict=Verdict("fix",(str(exc)[:550],))
            issues = sess.job_card.write_issues(cwd) if sess.job_card else []
            missing = ""
            if public_job:
                context, missing = job_web.evidence(job, sess)
                if missing:
                    verdict = Verdict("fix", (missing,))
            if issues:
                verdict = Verdict("unverified", tuple(issues))
            elif not missing and (not meta.get("project_run") or context):
                review_cfg = cfg
                if public_job or video_stage or preset in ("explore", "reviewer"):
                    review_cfg = dict(cfg, agent=dict(cfg.get("agent", {}), allow_shell=False))
                verdict = review_job(
                    prompt=prompt, plan=plan, reply=reply, cwd=cwd, cfg=review_cfg,
                    events=sess.events(), deadline_s=None, execution_context=context,
                    **({"media_review": (jstore.get(job_id), publication_id)}
                       if publication_id and video_stage else {}))
                # Пока проверяющий отвечал, файл могли заменить или удалить.
                if verdict.status == "pass" and public_job:
                    _, missing = job_web.evidence(job, sess)
                    if missing:
                        verdict = Verdict("fix", (missing,))
                if verdict.status == "pass" and sess.job_card:
                    issues = sess.job_card.write_issues(cwd)
                    if issues:
                        verdict = Verdict("unverified", tuple(issues))
            if issues:
                sess.append("task_card", **sess.job_card.to_event())
                sess.append("gate", missed=issues)
                reply = "Результат не подтверждён. " + "; ".join(issues)
            sess.append("review/verdict", status=verdict.status,
                        issues=list(verdict.issues), checks=list(verdict.checks),
                        question=verdict.question, publication_id=publication_id)
            if verdict.status == "pass":
                verified = True
                break
            if verdict.status == "ask":
                if jstore.ask(job_id, verdict.question, unless_cancelled=True):
                    sess.append("job/waiting_user", question=verdict.question)
                else:
                    sess.append("job/end", status="cancelled")
                return 0
            review_reason = verdict.summary()
            if verdict.status != "fix" or review_round == max_reviews - 1:
                break
            before_count = len(plan)
            request = (
                "[СТРОГАЯ ПРОВЕРКА НАШЛА НЕДОЧЁТЫ]\n"
                + "\n".join(f"{i + 1}. {issue}" for i, issue in enumerate(verdict.issues))
                + "\nИсправь подтверждённые проблемы. Добавь корректирующий этап "
                  "через plan(add, text, check), проверь результат инструментами "
                  "и отметь этап done с evidence. После исправления дай новый итог. "
                  "Если нужен мой выбор — ask_user.")
            sess.user(request)
            reply, turn_actions = brain.chat(
                request, history=[], workdir=cwd, extra_system=extra,
                on_progress=on_progress,
                deadline_s=None,
                session=sess, max_steps=remaining_steps())
            actions.extend(turn_actions)
            current = jstore.get(job_id)
            if current["status"] == "cancelled":
                sess.append("job/end", status="cancelled", result=current["result"])
                return 0
            if cancelled.is_set() or jstore.cancelled(job_id):
                return acknowledge()
            if current["status"] == "waiting_user" or reply == "Жду ответа на вопрос.":
                sess.append("job/waiting_user", question=current["result"])
                return 0
            plan = current.get("plan") or []
            if (not (reply or "").strip() or len(plan) <= before_count or not plan
                    or any(item.get("status") != "done" for item in plan)):
                review_reason = ("исправление не подтверждено новым завершённым "
                                 "этапом плана: " + review_reason)
                break
        if not verified:
            if not jstore.finish(job_id, "incomplete", result=reply,
                                 error=review_reason or "строгая проверка не пройдена"):
                return acknowledge()
            sess.append("job/end", status="incomplete", result=reply[:4000],
                        error=review_reason[:2000])
            return 0
        if not jstore.finish(job_id, "completed", result=reply):
            return acknowledge()
        sess.append("job/end", status="completed", result=reply[:4000])
        try:
            if memory is not None:
                memory.log_turn(prompt, reply, actions)
            from era import safety

            safety.log_turn(prompt, reply, actions)
        except Exception:  # noqa: BLE001
            pass
        return 0
    except TurnBlocked as exc:
        stopped = cancelled.is_set() or jstore.cancelled(job_id)
        if stopped or not jstore.finish(job_id, "incomplete", result=reply, error=str(exc)):
            return acknowledge()
        sess.append("job/end", status="incomplete", result=reply[:4000], error=str(exc))
        return 0
    except Exception as e:  # noqa: BLE001 — любой сбой фиксируем в задаче
        if cancelled.is_set() or jstore.cancelled(job_id):
            return acknowledge()
        tb = traceback.format_exc()
        print(tb, flush=True)
        try:
            if job["kind"] == "shift" and not cancelled.is_set():
                # Неожиданный сбой смены (журнал, хранилище, запуск мозга) —
                # прерванный этап: watcher подхватит её сам; лимит попыток на
                # одном этапе ограничивает цикл.
                jstore.finish(job_id, "interrupted", error=f"{type(e).__name__}: {e}")
                sess.append("job/end", status="interrupted", error=str(e)[:2000])
            else:
                jstore.finish(job_id, "failed", error=f"{type(e).__name__}: {e}")
                sess.error(f"{type(e).__name__}: {e}")
                sess.append("job/end", status="failed", error=str(e)[:2000])
        except Exception:  # noqa: BLE001
            pass
        return 1
    finally:
        stop.set()
        from era import job_results
        job_results.close(jstore,job_id,run_seq)
        if brain is not None:
            try:
                brain.shutdown()
            except Exception:  # noqa: BLE001
                pass


if __name__ == "__main__":
    sys.exit(main())
