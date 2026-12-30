"""Наблюдатель за фоновыми задачами: прогресс и итог — голосом.

Голосовой ход запускает job и сразу заканчивается. Этот поток следит за
реестром и озвучивает прогресс/результат, когда Эра свободна (IDLE), чтобы
не перебивать текущий ответ и не отбирать микрофон.
"""
from __future__ import annotations

import threading
import time

from era import jobs


class JobWatcher:
    def __init__(self, voice, poll_s: float = 4.0) -> None:
        self.voice = voice
        self.poll_s = poll_s
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None
        self._seen: dict[str, tuple] = {}
        self._last_progress: dict[str, float] = {}

    def start(self) -> None:
        # старые завершённые задачи не пересказываем после рестарта
        try:
            for job in jobs.store().list(limit=50, roots_only=True):
                if job["status"] in ("completed", "incomplete", "failed",
                                     "cancelled", "interrupted"):
                    self._seen[job["id"]] = self._key(job)
        except Exception:  # noqa: BLE001
            pass
        self._thread = threading.Thread(target=self._loop, daemon=True,
                                        name="era-jobwatch")
        self._thread.start()

    def stop(self) -> None:
        self._stop.set()

    @staticmethod
    def _key(job: dict) -> tuple:
        return (job.get("status"), job.get("progress"), job.get("finished_at"),
                job.get("result"), job.get("error"))

    def _idle(self) -> bool:
        try:
            if self.voice.state().value not in ("idle", "listening", "paused"):
                return False
            if self.voice.self_talking.is_set() or self.voice._streaming_reply:
                return False
            if self.voice.turns.busy() or self.voice.turns.pending() is not None:
                return False
            # В режиме always_listen состояние IDLE почти не встречается.
            # Тишина во время прослушивания тоже подходит для уведомления,
            # но начатую пользователем фразу перебивать нельзя.
            last_voice = getattr(self.voice.recorder, "last_voice_at", 0.0)
            return time.monotonic() - last_voice >= 1.5
        except Exception:  # noqa: BLE001
            return False

    def _say(self, text: str, detail: str = "", status: str = "ok") -> None:
        text = (text or "").strip()
        if not text:
            return
        try:
            # карточка в ленте: итог фоновой задачи виден и через минуту,
            # а не только миганием подсказки в заголовке
            cid = f"job-{time.monotonic()}"
            self.voice.ui.log_tool(text[:80], icon="clock",
                                   detail=detail[:400], cid=cid)
            self.voice.ui.tool_done(cid=cid, status=status)
        except Exception:  # noqa: BLE001
            pass
        try:
            # текст уже в карточке — speak без второго пузыря в ленте
            self.voice.pool.submit(self.voice.speak, text, show=False)
        except Exception:  # noqa: BLE001
            pass

    @staticmethod
    def _completion_text(result: str) -> str:
        from era.speech_reply import brief_reply

        return brief_reply(result, {}, use_model=False) or "Результат готов."

    def _loop(self) -> None:
        while not self._stop.wait(self.poll_s):
            try:
                self._tick()
            except Exception:  # noqa: BLE001 — наблюдатель не имеет права падать
                pass

    def _deliver(self, job, memory, result: str) -> bool:
        """Commit the visible result and what 'this file' means in the same idle turn."""
        from era import safety
        from era.file_context import JobDelivery

        voice = self.voice
        lock = getattr(voice, "_dialog_lock", None)
        if lock is not None and not lock.acquire(blocking=False):
            return False
        try:
            if not self._idle() or memory is not getattr(voice, "memory", None):
                return False
            generation = getattr(voice, "_dialog_generation", None)
            meta = job.get("meta") or {}
            target = meta.get("api_target", "")
            if target != jobs.api_target(getattr(voice, "cfg", None)):
                return False
            prompt = str(job.get("prompt") or "")
            voice._file_focus = None
            voice._read_target = None
            memory.log_turn("[уведомление о завершении фоновой задачи] " + prompt,
                            result, ["job:completed"], generation=generation,
                            mobile={"job": job["id"], "target": target})
            if generation is not None and generation == voice._dialog_generation:
                voice._read_target = memory, generation, result
                if (not target and job.get("kind") == "agent" and not job.get("parent_id")
                        and not meta.get("project_run") and job.get("finished_at")):
                    ref = JobDelivery(job["id"], job["finished_at"])
                    voice._file_focus = memory, generation, voice._file_profile(), ref
            safety.log_turn("[фоновая задача] " + prompt, result, ["job:completed"])
        except Exception:  # noqa: BLE001 — сбой журнала не отменяет уведомление
            pass
        finally:
            if lock is not None:
                lock.release()
        return True

    def _tick(self) -> None:
        store = jobs.store()
        store.recover_stale()
        store.recover_shifts()
        from . import jobqueue
        if hasattr(store, "path"):
            from era import project_runs
            project_runs.poll(store)
            jobqueue.tick(store)
        memory = getattr(self.voice, "memory", None)
        target = jobs.api_target(getattr(self.voice, "cfg", None))
        rows = store.list(limit=30, roots_only=True, target=target)
        # A delegated worker may also need the owner's answer. It must not
        # remain invisible merely because the parent is still working.
        waiting_children = [j for j in store.list(limit=30,
                             status="waiting_user", target=target) if j.get("parent_id")]
        rows.extend(waiting_children)
        for job in reversed(rows):  # старшие — первыми
            if memory is not getattr(self.voice, "memory", None):
                break  # the desktop changed conversations while this page was being read
            jid = job["id"]
            key = self._key(job)
            if self._seen.get(jid) == key:
                continue
            status = job["status"]
            if status == "running":
                progress = str(job.get("progress") or "").strip()
                if progress:
                    now = time.monotonic()
                    if now - self._last_progress.get(jid, 0.0) >= 20.0 and self._idle():
                        self._last_progress[jid] = now
                        from era.job_activity import progress_label
                        self.voice.ui.log_hint(progress_label(progress))
                self._seen[jid] = key
                continue
            if status == "queued":
                self._seen[jid] = key
                continue
            # терминальный статус: озвучиваем один раз, только когда свободны
            if not self._idle():
                continue
            if status == "completed":
                result = str(job.get("result") or "").strip()
                if not self._deliver(job, memory, result):
                    continue
            self._seen[jid] = key
            if status == "completed":
                self._say(self._completion_text(result), detail=result)
            elif status == "cancelled":
                self._say("Задача остановлена.")
            elif status == "waiting_user":
                self._say("Нужен твой ответ для задачи. " +
                          str(job.get("result") or "")[:500] +
                          " Ответь в панели фоновых задач.")
            elif status == "incomplete":
                hint = (" Открой карточку и выбери «Продолжить без срока»." if jobs.shift_expired(job)
                        else " Продолжение доступно в панели задач.")
                self._say("Задача пока не завершена. " +
                          str(job.get("error") or "")[:300] +
                          hint)
            elif status == "interrupted":
                self._say("Задача прервана. " + str(job.get("error") or "")[:300])
            else:
                err = str(job.get("error") or "").strip()
                self._say("Задача не получилась." + ((" " + err[:300]) if err else ""),
                          status="err")
