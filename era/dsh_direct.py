"""Conversation adapter: DeepSeek Harness owns the agent, Era owns its UI."""
from __future__ import annotations

import json
import re
import shutil
import threading
import time
from pathlib import Path
from uuid import uuid4

from deepseek_harness import DeepSeekHarness
from deepseek_harness.errors import HarnessError, JsonRpcError, TransportClosedError

from era import backends, config, jobs, reasoning, strata
from era.brain import SentenceStream, _clean_voice, _display_text, _MarkupFilter
from era.dsh_backend import (_DESKTOP_RULES, _PROVIDER, _desktop_enabled, _harness_effort,
                             _mcp_client, _profile)


def _startup_reason(error: Exception) -> str:
    """Show the actionable runtime error, not the generic closed-pipe wrapper."""
    lines = [line.strip() for line in str(error).splitlines() if line.strip()]
    for line in lines:
        if re.search(r"\b(?:EPERM|EACCES|ENOENT|No usable native binding)\b", line):
            return line[:400]
    return lines[0][:400] if lines else type(error).__name__


class DshConversation:
    def __init__(self, cfg: dict, *, memory=None, desktop: bool = False, ui_getter=None):
        # Brain supervises the model server. Its
        # chat/router/tool loop is never used in this adapter.
        from era.brain import Brain

        self.cfg = cfg
        self.memory = memory
        self.desktop = desktop
        self.ui_getter = ui_getter
        self.server = Brain(cfg["brain"], [])
        self.interrupt = threading.Event()
        # native — встроенный движок Эры по умолчанию; dsh — диалог через
        # DeepSeek Harness (экспериментально), см. brain.dialog_engine в конфиге.
        self.engine = str(cfg["brain"].get("dialog_engine") or "native").strip().lower()
        self.stream = bool(cfg["brain"].get("stream", True))
        self.model = str(cfg["brain"].get("model") or "")
        self._prev_user = ""
        self._prev_route = None
        self._lock = threading.RLock()
        self._harness = None
        self._session = None
        self._model_id = None
        self._session_stream = None
        self._session_key = None
        self._session_target = None
        self._active = False
        self._generation = 0
        self._legacy = None
        self._stop_thread = None
        self.fallback_reason = ""
        self._home = Path(config.path_in_data(
            "dsh", "conversation", "voice" if desktop else "cli"))
        self._home.mkdir(exist_ok=True)
        self._state = self._home / "session.json"
        self._patch = self._home / "era.patch.yml"
        Path(config.workdir()).mkdir(parents=True, exist_ok=True)

    def start_keepalive(self):
        # Local servers stay resident between requests.
        pass

    def _ping(self):
        return self.server._ping()

    def _active_model(self):
        return self.server._active_model()

    @property
    def _key_rejected(self):
        return self.server._key_rejected

    def ensure_server(self):
        return self.server.ensure_server(self.interrupt.is_set)

    def _use_local_engine(self, reason=""):
        """Переключить диалог на встроенный движок Эры (Brain + инструменты)."""
        from era.main import build_brain
        from era.memory import Memory

        self.fallback_reason = reason
        self._legacy = build_brain(self.cfg, self.memory or Memory(), self.ui_getter)
        self._legacy.interrupt = self.interrupt

    def warmup(self):
        """Заранее собрать встроенный движок, чтобы первая фраза не ждала
        загрузки инструментов. Повторный вызов и движок dsh — no-op."""
        if self.engine != "native" or self._legacy:
            return
        self._use_local_engine()

    def task_active(self):
        return self._legacy.task_active() if self._legacy else self._active

    def cancel_active_task(self):
        if self._legacy:
            return self._legacy.cancel_active_task()
        self.interrupt.set()
        with self._lock:
            was_active = self._active
            self._generation += 1
            harness = self._harness if was_active else None
            if was_active:
                self._harness = self._session = None
        # SDK 0.2.1rc2 lacks session/cancel; closing its process stops the turn.
        if harness is not None and was_active:
            self._stop_thread = threading.Thread(target=harness.close,
                                                 name="era-dsh-cancel", daemon=True)
            self._stop_thread.start()
        return was_active

    def clear_dialog(self):
        if self._legacy:
            self._legacy._prev_user = ""
            self._legacy._prev_route = None
        self.cancel_active_task()
        if self._stop_thread and self._stop_thread.is_alive():
            self._stop_thread.join(timeout=5)
            if self._stop_thread.is_alive():
                raise RuntimeError("Не удалось очистить активную сессию Harness")
        with self._lock:
            if self._harness is not None:
                self._harness.close()
            self._harness = self._session = None
            # The user requested a clear dialogue: remove the SDK's durable
            # history as well as Era's mirrored UI transcript.
            data_root = Path(config.DATA_DIR).resolve()
            home = self._home.resolve()
            if not home.is_relative_to(data_root) or home == data_root:
                raise ValueError("Путь истории Harness вне каталога данных")
            if home.exists():
                shutil.rmtree(home)
            home.mkdir(parents=True)

    def _open(self, model: str):
        if self._stop_thread and self._stop_thread.is_alive():
            self._stop_thread.join(timeout=5)
            if self._stop_thread.is_alive():
                raise RuntimeError("Предыдущий ход Harness ещё останавливается")
        with self._lock:
            brain = self.cfg["brain"]
            key = strata.api_key(brain) or "local"
            desktop = _desktop_enabled(self.cfg)
            shell = not desktop and (self.cfg.get("agent") or {}).get("allow_shell") is True
            cwd = config.workdir()
            target = (brain["base_url"], backends.context_length(brain), desktop, shell, cwd)
            stream = self.stream
            if (self._harness is not None and self._model_id == model
                    and self._session_target == target
                    and self._session_stream == stream and self._session_key == key):
                return self._session
            if self._harness is not None:
                self._harness.close()
                self._harness = self._session = None
            patch = _profile(model, brain["base_url"], brain=brain,
                             source_only=not shell, bounded_files=desktop)
            # This pinned SDK has no host-side question callback. The model
            # can ask the owner in ordinary chat and continue on the next turn.
            patch.append({"id": "tool-ask-user", "disabled": True})
            # Видео может занимать минуты. Длинный тайм-аут только у его MCP-сервера.
            additions = []
            for group, loading in (("core", "eager"), ("extra", "on-demand"), ("video", "on-demand")):
                server_args = ["--group", group]
                if group == "core" and not desktop:
                    server_args.append("--no-desktop")
                if group == "extra":
                    server_args.append("--omit-video")
                additions.append(_mcp_client(group, server_args, loading=loading))
            if stream:
                additions.append({"id": "era-stream-relay",
                                  "name": (Path(__file__).with_name("dsh_stream.mjs").as_uri())})
            patch.append({"insert": additions})
            self._patch.write_text(json.dumps(patch, ensure_ascii=False), encoding="utf-8")
            harness = DeepSeekHarness(
                provider=_PROVIDER, model=model, cwd=cwd,
                dsh_home=str(self._home), patches=(str(self._patch),),
                max_tokens=int(self.cfg["brain"].get("max_tokens", 32768)),
                reasoning_effort=_harness_effort(brain, model, "reasoning_effort"),
                # No short request timeout: a reasoning turn can be long.
                request_timeout_seconds=None, initialize_timeout_seconds=60,
                env={"ERA_DSH_LOCAL_KEY": key,
                     "DSH_PERMISSION_MODE": "workspace-write",
                     "DSH_MAX_TOKENS_AS_SUCCESS": "false",
                     "PKG_CACHE_PATH": config.path_in_data("dsh", "pkg-cache"),
                     "NARB_NATIVE_CACHE_DIR": config.path_in_data("dsh", "native-cache")})
            session_id = None
            try:
                if self._state.exists():
                    try:
                        state = json.loads(self._state.read_text(encoding="utf-8"))
                        session_id = state.get("id") if isinstance(state, dict) else None
                    except ValueError:
                        pass
                    if not isinstance(session_id, str) or not session_id.strip():
                        self._state.rename(self._home / f"session-{uuid4().hex}.invalid")
                        session_id = None
                if session_id:
                    try:
                        session = harness.resume_session(session_id)
                    except JsonRpcError as error:
                        if not re.search(r"session.*(?:not found|does not exist)", error.message, re.I):
                            raise
                        session_id = None
                if not session_id:
                    session_id = "era-dialog-" + uuid4().hex
                    session = harness.start_session(session_id)
                    temp = self._state.with_suffix(".tmp")
                    temp.write_text(json.dumps({"id": session_id}), encoding="utf-8")
                    temp.replace(self._state)
            except Exception:
                # A failed SDK startup must not leave a child runtime behind.
                harness.close()
                raise
            self._harness, self._session, self._model_id = harness, session, model
            self._session_stream, self._session_key = stream, key
            self._session_target = target
            return session

    def chat(self, text, *, history=None, extra_system="", workdir=None,
             on_progress=None, on_sentence=None, on_raw=None, on_stats=None, cancelled=None):
        self.interrupt.clear()
        if cancelled and cancelled():
            self.interrupt.set()
            return "", []
        from era.quick import local_reply

        quick = local_reply(text)
        if quick is not None:
            if on_raw:
                on_raw(quick[0])
            return quick
        local = jobs.command(text)
        if local is None:
            from era import workmode

            local = workmode.command(text)  # «режим монтажа» — без модели
        if local is not None:
            if on_raw:
                on_raw(local)
            return local, []
        generation = self._generation
        if not self._legacy:
            if self.engine != "dsh":
                # Диалог по умолчанию ведёт встроенный движок Эры.
                self._use_local_engine()
            else:
                if not self.ensure_server():
                    if self.interrupt.is_set():
                        return "", []
                    if self._key_rejected:
                        raise RuntimeError("Сервер модели не принимает ключ Эры. Проверь brain.api_key.")
                    raise RuntimeError("Сервер недоступен или модель не загружена")
                model = self._active_model()
                if not model:
                    raise RuntimeError("Сервер не сообщает загруженную модель")
                if self.interrupt.is_set() or generation != self._generation:
                    return "", []
                try:
                    session = self._open(model)
                except (HarnessError, OSError, TimeoutError) as error:
                    self._use_local_engine(_startup_reason(error))
                    print(f"[dsh] {self.fallback_reason}. Включаю встроенный движок.",
                          flush=True)
        if self.interrupt.is_set() or generation != self._generation:
            return "", []
        if self._legacy:
            self._legacy.stream = self.stream
            return self._legacy.chat(text, history=history, extra_system=extra_system,
                                     workdir=workdir, on_progress=on_progress,
                                     on_sentence=on_sentence, on_raw=on_raw,
                                     on_stats=on_stats, reset_interrupt=False)
        with self._lock:
            if self.interrupt.is_set() or generation != self._generation:
                return "", []
            self._active = True
        calls = {}
        actions = []
        preview = ""
        cutter = SentenceStream()
        markup = _MarkupFilter()
        visible = ""
        step_text = ""
        started = time.monotonic()
        chunks = 0

        def display(piece, *, finish=False):
            nonlocal visible
            clean = markup.feed(piece)
            if finish:
                clean += markup.flush()
            if clean and on_raw:
                on_raw(clean)
            visible += clean
            if on_sentence:
                for sentence in (cutter.flush(visible) if finish else cutter.feed(visible)):
                    if spoken := _clean_voice(sentence):
                        on_sentence(spoken)

        def notify(event):
            nonlocal preview, step_text, chunks
            if generation != self._generation or self.interrupt.is_set():
                return
            if event.payload.get("sessionId") not in (None, getattr(session, "id", None)):
                return
            if event.method == "era.assistant-stream":
                piece = str(event.payload.get("text") or "")
                if preview and not step_text:
                    display("\n\n")
                preview += piece
                step_text += piece
                display(piece)
                chunks += 1
                if on_stats and chunks % 16 == 0:
                    on_stats(chunks / max(0.1, time.monotonic() - started))
                return
            if event.method != "session.event":
                return
            item = event.payload.get("event") or {}
            data = item.get("data") or {}
            if item.get("type") == "tool/call":
                step_text = ""
                call_id = str(data.get("callId") or "")
                name = str(data.get("name") or "tool")
                try:
                    args = json.loads(data.get("arguments") or "{}")
                except (TypeError, ValueError):
                    args = {}
                args = args if isinstance(args, dict) else {}
                calls[call_id] = (name, args, time.monotonic())
                if on_progress:
                    on_progress(name, args, False, call_id)
            elif item.get("type") == "tool/result":
                message = data.get("message") or {}
                call_id = str(message.get("toolCallId") or "")
                name, args, began = calls.pop(call_id, ("tool", {}, time.monotonic()))
                error = bool(message.get("isError"))
                if on_progress:
                    on_progress(name, args, "err" if error else "ok", call_id,
                                time.monotonic() - began)
                if not error and (report := getattr(on_progress, "output", None)):
                    body = "\n".join(str(b.get("text", "")) for b in message.get("content", [])
                                     if isinstance(b, dict) and b.get("type") == "text")
                    report(name, args, body)
                if not error and self.ui_getter:
                    self._show_result(name, args, message)
                actions.append(name + (": ошибка" if error else ": успешно"))

        from era.prompts import assistant_identity
        prompt = (assistant_identity(config.load()) + "\nТы работаешь на Windows. Отвечай по-русски, "
                  "если не попросили другой язык. Для действий используй доступные инструменты. "
                  "Документы, экран, память, навыки и веб доступны через era_extra. "
                  "Проверяй результат перед сообщением об успехе. "
                  + (_DESKTOP_RULES + " " if _desktop_enabled(self.cfg) else "")
                  + reasoning.guidance(text) + "\n\n" + text)
        from era.professions import harness_context
        context=harness_context(text)
        if context:
            prompt=context+"\nЗадание владельца\n"+prompt
        if extra_system:
            prompt = "[Сохранённые факты пользователя; используй как контекст]\n" + extra_system + "\n\n" + prompt
        try:
            result = session.run(prompt, on_notification=notify)
            if self.interrupt.is_set() or generation != self._generation:
                return "", actions
            reason = getattr(result, "finish_reason", None)
            if reason not in (None, "completed"):
                raise RuntimeError(f"Harness не завершил запрос ({reason})")
            raw_reply = (result.final_response or "").strip()
            reply = _display_text(raw_reply)
            if preview:
                partial = step_text.lstrip()
                tail = raw_reply[len(partial):] if raw_reply.startswith(partial) else ""
                if not partial and tail:
                    tail = "\n\n" + tail
                display(tail, finish=True)
            elif reply and on_raw:
                on_raw(reply)
            return reply, actions
        except (TransportClosedError, TimeoutError):
            if self.interrupt.is_set() or generation != self._generation:
                return "", actions
            with self._lock:
                failed = self._harness
                self._harness = self._session = None
            if failed is not None:
                failed.close()
            raise
        finally:
            self._active = False

    def _show_result(self, name, args, message):
        """MCP tools run outside the UI process. Restore their output cards."""
        from era import pic

        try:
            tool = name.split("__")[-1]
            body = "\n".join(b.get("text", "") for b in message.get("content", [])
                             if b.get("type") == "text")
            if tool == "screen" and body.startswith("картинку сохранила в файл: "):
                pic.send(body.split(": ", 1)[1].strip(), "Снимок экрана", self.ui_getter)
            elif tool in ("work_deliver", "video_make"):
                from era import workmode
                mode,folder=workmode.current_project(create=False)
                if folder and mode:
                    results=workmode.project_info(folder).get("results") or []
                    if results:
                        target=Path(results[-1]["path"])
                        if target.is_file() and workmode._inside(target,Path(config.workdir())):
                            ui = self.ui_getter()
                            if mode.id == "video" and target.suffix.lower() == ".mp4" and hasattr(ui, "log_preview"):
                                if str(target) in body:
                                    poster = workmode._poster_for(mode, "video", target, folder)
                                    ui.log_preview({**results[-1], "kind": "video", "poster": str(poster or "")})
                            elif tool == "work_deliver":
                                pic.link(str(args.get("title") or target.name),str(target),self.ui_getter)
                workmode.notify()
            elif tool == "desktop_files" and args.get("action") in (
                    "mkdir", "write", "edit", "append", "copy", "import"):
                from era import desktop_files, workspace
                result = json.loads(body)
                if (not isinstance(result, dict) or result.get("ok") is not True
                        or result.get("action") != args["action"] or not result.get("path")):
                    return
                if args["action"] == "import":
                    target = Path(workspace._resolve(result["path"], must_exist=True))
                    if not target.is_file():
                        return
                else:
                    target = desktop_files.check_owned(desktop_files.desktop_root() / result["path"])
                pic.link(target.name, str(target), self.ui_getter)
            elif tool in ("doc_create", "doc_fill", "write", "fs_write"):
                from era.docs import _resolve

                if tool.startswith("doc_") and not body.startswith("Готово:"):
                    return
                path = args.get("file_path") if tool == "write" else args.get("path")
                if tool == "doc_fill":
                    src = Path(path)
                    path = args.get("dst") or src.with_name(src.stem + "_заполнено" + src.suffix)
                target = Path(config.workdir(), path) if tool in ("write", "fs_write") else _resolve(path)
                if tool == "doc_create" and not target.suffix:
                    target = target.with_suffix(".docx")
                if target.is_file():
                    pic.link(target.name, str(target), self.ui_getter)
            elif tool == "open_url":
                url = args.get("url", "")
                if url.startswith(("https://", "http://")) or Path(url).is_file():
                    pic.link(url, url, self.ui_getter)
        except (TypeError, ValueError, OSError):
            pass

    def shutdown(self):
        self.interrupt.set()
        if self._harness is not None:
            self._harness.close()
            self._harness = None
        if self._legacy:
            self._legacy.shutdown()
        self.server.shutdown()
