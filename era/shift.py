"""Durable time bounds and follow-up checks for a background mission."""
from __future__ import annotations

import hashlib
import os
import stat
import threading
import time
import traceback
from dataclasses import dataclass, field
from pathlib import Path
from time import time_ns

from era import config, dsh_backend, jobs, strata, verifier
from era.dsh_backend import Outcome


_FOCUSES = (
    "Выбери требование пользователя и сверь его с конечным артефактом.",
    "Проверь другой аспект: пограничный случай, пропуск или противоречие.",
    "Сверь полноту результата и соответствие исходным данным.",
    "Оцени визуальное качество результата: соразмерность шрифтов и элементов, "
    "читаемость, ничего ли не обрезано — как выглядело бы в руках владельца.",
    "Проверь воспроизводимость и пригодность результата для использования.",
)
_EXPANDS = (
    "Доведи продукт до готовности к использованию: README с инструкцией "
    "запуска и сценарий владельца от начала до конца.",
    "Укрепи качество: обработка ошибок, граничные случаи, состояние без данных.",
    "Добавь из бэклога следующее улучшение, которое заметит пользователь.",
    "Добавь проверку ключевых функций: тесты или автоматическую проверку, "
    "и покажи, что они проходят.",
)
_POLISH = (
    "Финальный отрезок смены: доводим продукт до ума. Пройди по продукту глазами "
    "владельца и закрой дыры: несостыковки кода и документации, незакрытые пункты "
    "плана и бэклога, проваленные или пропущенные проверки, обрывы сценариев. "
    "Принятое не переделывай без необходимости."
)
# Дайджест смены в рабочей папке: по нему следующий этап и следующий процесс
# продолжают смену, а не начинают её заново. Обычный Markdown — его видно в папке
# продукта и читает владелец.
_HANDOFF_FILE = "СМЕНА.md"
_CACHE_DIRS = {"__pycache__", "node_modules", "venv", ".git", ".venv", ".pytest_cache",
               ".mypy_cache", ".ruff_cache", ".tmp_dl"}
# Служебное содержимое не входит в отпечаток: база задач, логи, кэши и установки
# меняются на каждом ходу смены. Без этого этапа семиминутной смены считала бы
# «изменения в папке» там, где агент ничего не менял, и жевала байты базы.
_SKIP_DIRS = _CACHE_DIRS | {"data", "logs", ".deps", ".tmp", "tmp", "build", "dist", ".cache"}
# Стоимость отпечатка ограничена: большие файлы хешируются по границам, обход
# останавливается на лимите записей. Семь часов смены не должны превратить
# сверку папки в вторую смену по времени.
_HASH_CAP = 4 << 20
_EDGE_BYTES = 1 << 20
_MAX_ENTRIES = 20000


def _dur(seconds: float) -> str:
    seconds = max(0, int(seconds))
    hours, rest = divmod(seconds, 3600)
    return (f"{hours} ч " if hours else "") + f"{rest // 60} мин"


def _file_digest(path: Path, size: int) -> bytes:
    """Крупные файлы сверяем по размеру и трём ограниченным фрагментам."""
    with path.open("rb") as file:
        if size <= _HASH_CAP:
            return hashlib.file_digest(file, "sha256").digest()
        digest = hashlib.sha256(str(size).encode())
        for offset in (0, (size - _EDGE_BYTES) // 2, size - _EDGE_BYTES):
            file.seek(offset)
            digest.update(file.read(_EDGE_BYTES))
        return digest.digest()


def _artifact_fingerprint(cwd: str, cache: dict | None = None) -> str:
    """Reuse only stable file hashes, allowing for coarse filesystem clocks."""
    root = Path(cwd)
    digest = hashlib.sha256()
    cache = {} if cache is None else cache
    current = {}
    scanned = 0
    stable_before = time_ns() - 2_000_000_000

    def local_stat(path: Path, is_type):
        try:
            info = path.lstat()
        except OSError:
            return None
        attributes = getattr(info, "st_file_attributes", 0)
        if is_type(info.st_mode) and not (attributes & stat.FILE_ATTRIBUTE_REPARSE_POINT):
            return info
        return None

    for directory, dirs, files in os.walk(root):
        folder = Path(directory)
        dirs[:] = sorted(name for name in dirs if name not in _SKIP_DIRS
                         and local_stat(folder / name, stat.S_ISDIR))
        for name in sorted(files):
            path = folder / name
            if path.suffix.lower() in {".tmp", ".log", ".pyc"}:
                continue
            info = local_stat(path, stat.S_ISREG)
            if not info:
                continue
            relative = str(path.relative_to(root))
            identity = (info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns)
            prior = cache.get(relative)
            if prior is not None and prior[0] == identity:
                file_hash = prior[1]
            else:
                try:
                    file_hash = _file_digest(path, int(info.st_size))
                except OSError:
                    continue
            # Fast, same-length edits can share the previous write timestamp.
            # Never cache a digest computed within that timestamp's window.
            if info.st_mtime_ns < stable_before:
                current[relative] = (identity, file_hash)
            digest.update(relative.encode("utf-8", errors="surrogatepass") + b"\0" + file_hash)
            scanned += 1
            if scanned >= _MAX_ENTRIES:
                digest.update(b"entry-limit")
                cache.clear()
                cache.update(current)
                return digest.hexdigest()
    cache.clear()
    cache.update(current)
    return digest.hexdigest()


@dataclass
class Checkpoint:
    seconds: float = 0
    primary: str = ""
    defect: str = ""
    defect_keys: set[str] = field(default_factory=set)
    probes: int = 0
    notes: list[str] = field(default_factory=list)
    receipts: set[str] = field(default_factory=set)
    pending_seconds: float = 0
    slices: int = 0
    stalled_slices: int = 0
    stalled_audits: int = 0
    review_signature: tuple[str, ...] = ()
    repeated_review: int = 0
    todo_signature: str = ""
    repeated_todo: int = 0
    fingerprints: set[str] = field(default_factory=set)
    stage_receipts: set[str] = field(default_factory=set)
    handoff: str = ""
    expansions: list[str] = field(default_factory=list)
    next_build: bool = True

    def apply(self, kind: str, data: dict) -> None:
        if kind == "shift/primary":
            self.primary = data["reply"]
            self.defect = ""
            self.seconds += data["seconds"]
            self.pending_seconds = 0
            self.stalled_slices = 0
            self.stalled_audits = 0
            self.review_signature = ()
            self.repeated_review = 0
            self.todo_signature = ""
            self.repeated_todo = 0
            self.handoff = ""
        elif kind == "shift/expand":
            self.seconds += data["seconds"]
            self.pending_seconds = 0
            self.review_signature = ()
            self.repeated_review = 0
            self.handoff = ""
            self.expansions.append(data["reply"])
            self.fingerprints.add(data["after"])
            self.next_build = False
            if data.get("productive"):
                # пустая доработка не должна маскировать топтание проверок
                self.stalled_slices = 0
                self.stalled_audits = 0
                self.todo_signature = ""
                self.repeated_todo = 0
        elif kind == "shift/audit":
            self.probes += 1
            self.seconds += data["seconds"]
            self.receipts.update(data["receipts"])
            self.notes.append(data["reply"])
            self.stalled_audits = 0
            self.next_build = True
            if data["defect"]:
                self.defect = data["reply"]
                self.defect_keys.add(self.defect_key(data["reply"]))
        elif kind == "shift/no_progress":
            self.probes += 1
            self.stalled_audits += 1
            self.next_build = True
        elif kind == "shift/slice":
            self.slices += 1
            self.pending_seconds += data["seconds"]
            self.fingerprints.update((data["before"], data["after"]))
            receipts = data.get("receipts", [])
            self.stage_receipts.update(receipts)
            self.stalled_slices = 0 if data["changed"] or receipts else self.stalled_slices + 1
            self.handoff = data["handoff"]
            signature = tuple(data.get("review_signature", ()))
            if signature:
                self.repeated_review = self.repeated_review + 1 if signature == self.review_signature else 1
                self.review_signature = signature
            todo = str(data.get("todo_signature") or "")
            if todo:
                # предупреждение «раздели пункт» — на любом повторе; стопом
                # служат только доказанные топтания (артефакты/замечания)
                self.repeated_todo = (self.repeated_todo + 1
                                      if todo == self.todo_signature else 1)
                self.todo_signature = todo

    @staticmethod
    def defect_key(reply: str) -> str:
        return " ".join(reply.casefold().split())[:240]


class Shift:
    def __init__(self, job: dict, journal, jstore, cancelled: threading.Event):
        self.job, self.journal, self.jstore, self.cancelled = job, journal, jstore, cancelled
        self.minimum = 60 * job["meta"]["min_minutes"]
        self.deadline = jobs.shift_deadline(job)
        # Полная смена: минимум — обязательная планка, а не финиш. С ненулевым
        # минимумом и заданным пределом смена работает весь лимит (последний
        # отрезок — закрытие дыр); минимум 0 или работа без срока завершаются
        # при первой успешной приёмке, как раньше.
        self.full_time = bool(self.minimum > 0 and self.deadline != float("inf"))
        self.polish_minutes = (int((config.load().get("agent") or {}).get(
            "polish_minutes", 60)) if self.full_time else 0)
        self._finish_lock = threading.Lock()
        self._published = False
        self._artifact_cache: dict = {}

    def _polishing(self) -> bool:
        """Финальный отрезок смены: оставшееся время уходит на закрытие дыр."""
        return bool(self.full_time and self.polish_minutes > 0 and
                    time.time() >= self.deadline - 60 * self.polish_minutes)

    def expired(self) -> bool:
        return time.time() >= self.deadline

    def checkpoint(self) -> Checkpoint:
        state = Checkpoint()
        for event in self.journal.events():
            state.apply(event["type"], event["data"])
        return state

    def record(self, state: Checkpoint, kind: str, **data) -> None:
        self.journal.append(kind, **data)
        state.apply(kind, data)

    def report(self, state: Checkpoint, reason: str = "") -> Outcome:
        # Полная смена, отработавшая весь лимит, — завершённая работа: зачёт
        # против минимума показываем честно, но не переводим в «не завершена».
        # Требуем реальных этапов (срезы или доработки): сбой до старта этапов
        # не превращается в «завершено» только потому, что время истекло.
        achieved = bool(state.primary and not state.defect and
                        (state.seconds >= self.minimum or
                         (self.full_time and self.expired() and
                          bool(state.slices or state.expansions))))
        status = "completed" if achieved and not reason else "incomplete"
        hours, rest = divmod(int(state.seconds), 3600)
        minutes, seconds = divmod(rest, 60)
        elapsed = (f"{hours} ч " if hours else "") + f"{minutes} мин {seconds} с"
        started = float(self.job.get("started_at") or 0)
        total = f"Засчитано работы {elapsed}. Минимум {jobs.shift_hours(self.minimum // 60)}."
        wall = max(0.0, time.time() - started)
        if wall > state.seconds + 60:
            total += f" Фактически в работе {_dur(wall)}."
        if self.deadline != float("inf"):
            total += (f" Осталось {_dur(self.deadline - time.time())} из предела "
                      f"{jobs.shift_hours(int((self.deadline - started) / 60))}.")
        primary = "До обнаружения дефекта:\n" + state.primary if state.defect and state.primary else state.primary
        parts = [total, primary]
        if state.slices and not achieved:
            parts.append(f"В папке задачи сохранены промежуточные результаты. "
                         f"Сохранённых этапов: {state.slices}.")
            if state.handoff:
                parts.append(state.handoff)
        if state.notes:
            parts.append("Дополнительные проверки:\n" + "\n\n".join(state.notes[-4:]))
        if state.expansions:
            parts.append("Доработки:\n" + "\n\n".join(state.expansions[-3:]))
        if state.defect:
            parts.append("Открытый дефект: " + state.defect)
        if entries := self.ledger()[0]:
            rollup = self.ledger()[1]
            parts.append("Этапы смены по реестру:\n" + jobs.shift_ledger_text(entries[-14:], rollup)
                         + f"\nЗачтено по реестру {jobs.dur_text(jobs.ledger_charged(entries, rollup))}"
                           f" из {jobs.dur_text(jobs.ledger_worked(entries, rollup))} зафиксированной работы.")
        if defects := self.defects():
            parts.append("Дефекты и их судьба:\n" + "\n".join(
                f"· {item.get('text', '')[:200]} — {item.get('fate', '?')} (этап {item.get('stage', '?')})"
                for item in defects[-8:]))
        if items := self._open_items():
            parts.append("Незакрытые пункты плана: "
                         + "; ".join(item["text"][:120] for item in items[:5]))
        if hints := verifier.launch_hints(self.job["cwd"]):
            parts.append("Как запустить и проверить: " + "; ".join(hints))
        self._write_handoff(state, reason)
        parts.append(f"Дайджест смены для продолжения: {_HANDOFF_FILE} в рабочей папке задачи.")
        return Outcome(status, "\n\n".join(part for part in parts if part), reason)

    def at_deadline(self) -> Outcome:
        state = self.checkpoint()
        result = self.report(state)
        if result.status == "completed":
            return result
        return self.report(state, "Истекло время смены до выполнения всех условий.")

    def cancelled_outcome(self) -> Outcome:
        report = self.report(self.checkpoint())
        return Outcome("cancelled", "Смена остановлена пользователем.\n\n" + report.reply)

    def _save_slice(self, state: Checkpoint, before: str, start: float, seq: int,
                    *, interrupted: bool = False) -> None:
        after = _artifact_fingerprint(self.job["cwd"], self._artifact_cache)
        changed = after != before and after not in state.fingerprints
        plan = self.jstore.get(self.job["id"])["plan"]
        pending = [item["text"] for item in plan if item["status"] != "done"]
        events = self.journal.store.events(self.journal.id, after_seq=seq)
        results = [item["data"] for item in events if item["type"] == "dsh/tool_result"]
        receipts = set()
        for item in results:
            signature = dsh_backend.observation_id(item["name"], item["content"], item["error"])
            if signature and signature not in state.stage_receipts:
                receipts.add(signature)
        if interrupted and not changed and not receipts:
            return
        issue = next((item for item in reversed(events) if item["type"] == "review/verdict"
                      and item["data"]["status"] == "fix"), None)
        failure = next((item for item in reversed(results) if item["error"]), None)
        parts = ["Открытые этапы: " + "; ".join(pending[:3]) if pending else ""]
        if issue:
            parts.append("Замечания приёмки: " + "; ".join(issue["data"]["issues"]))
        elif plan and not pending:
            parts.append("Все пункты плана закрыты. Если журнал уже подтверждает результат, "
                         "передай итог на приёмку без повтора проверок.")
        if failure:
            parts.append("Последний сбой инструмента: " + failure["content"][-550:])
        if not changed and not receipts and pending:
            parts.append("Новых артефактов или наблюдений нет. Выбери другой способ проверки или работы.")
        review_signature = []
        if issue:
            review_signature = sorted(" ".join(text.casefold().split()) for text in
                                      issue["data"]["issues"] + issue["data"]["checks"])
        todo_signature = " ".join(pending[0].casefold().split())[:120] if pending else ""
        if todo_signature and state.repeated_todo >= 2:
            parts.append(f"Пункт «{todo_signature[:80]}» не закрыт уже "
                         f"{state.repeated_todo + 1}-й этап. Если он крупный — раздели "
                         "на меньшие и закрывай по одному с доказательством; "
                         "топтание без результатов остановит смену.")
        self.record(state, "shift/slice", before=before, after=after, changed=changed,
                    receipts=sorted(receipts), review_signature=review_signature,
                    todo_signature=todo_signature,
                    handoff="\n".join(part for part in parts if part)[:1800],
                    seconds=time.monotonic() - start if not interrupted and (changed or receipts) else 0)

    def retry_outcome(self, state: Checkpoint, reason: str) -> Outcome:
        return Outcome("interrupted", self.report(state).reply, reason)

    def _deadline_ending(self) -> bool:
        """Остаток меньше полного этапа с запасом на приёмку: дальше этапы режет
        сам предел, и честный финал — отчёт по пределу, а не стоп за топтание."""
        if self.deadline == float("inf"):
            return False
        acfg = config.load().get("agent") or {}
        reserve = 60.0 * max(0.0, float(acfg.get("accept_reserve_minutes", 8)))
        floor = 60.0 * max(1.0, float(acfg.get("stage_min_minutes", 8)))
        return self.deadline - time.time() < reserve + floor

    def _stall_outcome(self, state: Checkpoint) -> Outcome | None:
        if self._deadline_ending():
            return None
        if state.repeated_review >= 3:
            return self.report(state, "Приёмка повторила те же замечания после исправлений.")
        if state.stalled_slices >= 2:
            return self.report(state, "Два этапа подряд завершились без новых артефактов "
                               "или наблюдений.")
        return None

    def _meta(self) -> dict:
        """meta задачи из хранилища; у тестовых хранилищ accessor'а может не быть."""
        getter = getattr(self.jstore, "get_meta", None)
        if not getter:
            return dict(self.job.get("meta") or {})
        try:
            return dict(getter(self.job["id"]) or {})
        except Exception:
            return dict(self.job.get("meta") or {})

    def ledger(self) -> tuple[list[dict], dict]:
        """Реестр этапов смены: хвост записей и свёртка старых — база зачёта и отчёта."""
        meta = self._meta()
        return list(meta.get("shift_ledger") or []), dict(meta.get("shift_ledger_rollup") or {})

    def _ledger(self, state: Checkpoint, kind: str, seconds: float, *, charged: bool,
                why: str = "") -> None:
        """Этап попадает в реестр: видно, из чего сложен засчитанный объём и что не засчитано."""
        plan = ""
        try:
            plan = "; ".join(item["text"] for item in self.jstore.get(self.job["id"])["plan"]
                             if item.get("status") != "done")[:170]
        except Exception:
            pass
        try:
            jobs.append_shift_ledger(self.job["id"], {
                "i": len(self.ledger()[0]) + 1, "kind": kind,
                "s": int(max(0.0, seconds)), "charged": bool(charged),
                "plan": plan, "why": why[:170], "t": int(time.time())})
        except Exception:
            pass

    def defects(self) -> list[dict]:
        """Найденные за смену дефекты с их судьбой."""
        return list(self._meta().get("shift_defects") or [])

    def _defect_ledger(self, *, found: str = "", resolved: str = "") -> list[dict]:
        """Судьба дефектов: найден → исправлен и принят; повторная находка → возобновлён."""
        items = self.defects()
        for text, fate in ((found, "найден"), (resolved, "исправлен и принят приёмкой")):
            if not text:
                continue
            key = Checkpoint.defect_key(text)
            hit = next((item for item in items if item.get("key") == key), None)
            if hit:
                hit["fate"] = fate
                hit["t"] = int(time.time())
            elif found:
                items.append({"key": key, "text": text[:280], "fate": fate,
                              "stage": len(self.ledger()[0]) + 1, "t": int(time.time())})
        items = items[-40:]
        setter = getattr(self.jstore, "set_meta", None)
        if setter:
            try:
                setter(self.job["id"], "shift_defects", items)
            except Exception:
                pass
        return items

    def _open_items(self) -> list[dict]:
        try:
            plan = self.jstore.get(self.job["id"])["plan"]
        except Exception:
            return []
        return [item for item in plan if item.get("status") != "done"]

    def _hot_files(self) -> tuple[str, ...]:
        """Файлы, которые агент правил последними: независимая проверка идёт по ним."""
        seen: list[str] = []
        for event in reversed(self.journal.events()):
            if event["type"] != "dsh/tool_result":
                continue
            data = event["data"]
            if data.get("name") not in {"write", "edit", "str_replace_editor"} or data.get("error"):
                continue
            hit = verifier._TOOL_PATH.match(str(data.get("content") or ""))
            if not hit:
                continue
            rel = (hit.group(1) or hit.group(2) or "").strip()
            if rel and rel not in seen:
                seen.append(rel)
            if len(seen) >= 6:
                break
        return tuple(seen)

    def _audit_focus(self, state: Checkpoint) -> str:
        """Задание проверки по фактическому плану и журналу, а не по кругу заготовленных тем."""
        parts: list[str] = []
        items = self._open_items()
        if items:
            item = items[0]
            parts.append(
                f"Открытый пункт плана «{item['text'][:160]}»"
                + (f" с проверкой «{item['check'][:160]}»" if item.get("check") else "")
                + ". Сверь его состояние с фактическим содержимым файлов, тестов и запуска, "
                  "а не с заявлениями исполнителя.")
        if hot := self._hot_files():
            parts.append("Свежеизменённые файлы: " + ", ".join(hot)
                         + ". Проверь именно их и их связь с остальным продуктом.")
        if state.expansions:
            parts.append("Проверь свежую доработку и её влияние на исходную задачу: "
                         + state.expansions[-1][:240])
        entries, rollup = self.ledger()
        open_defects = [item for item in self.defects() if "исправлен" not in item.get("fate", "")]
        stats = (f"В реестре {len(entries)} этапов, засчитано "
                 f"{jobs.dur_text(jobs.ledger_charged(entries, rollup))}"
                 + (f", открытых дефектов {len(open_defects)}: "
                    + "; ".join(item.get("text", "")[:90] for item in open_defects[:2])
                    if open_defects else ", открытых дефектов нет"))
        self.journal.append("audit/focus", focus=" ".join(parts)[:500], stats=stats[:300])
        return " ".join(parts + [_FOCUSES[state.probes % len(_FOCUSES)], stats])

    def _handoff_text(self, state: Checkpoint, reason: str = "") -> str:
        """Дайджест смены для следующего этапа и следующего процесса: ~4000 знаков."""
        entries, rollup = self.ledger()
        lines = [f"СМЕНА · автодайджест, обновлён {time.strftime('%Y-%m-%d %H:%M')}",
                 f"Зачтено {jobs.dur_text(state.seconds)} из минимума {jobs.dur_text(self.minimum)}; "
                 f"этапов в реестре {len(entries)}, доработок {len(state.expansions)}, "
                 f"проверок {state.probes}."]
        if state.primary:
            lines.append("Принятый результат:\n" + state.primary[-1200:])
        if items := self._open_items():
            lines.append("Открытые пункты плана: "
                         + "; ".join(item["text"][:120] for item in items[:4]))
        if open_defects := [item for item in self.defects()
                            if "исправлен" not in item.get("fate", "")]:
            lines.append("Открытые дефекты: "
                         + "; ".join(item.get("text", "")[:150] for item in open_defects[:3]))
        if entries:
            lines.append("Последние этапы:\n" + jobs.shift_ledger_text(entries[-6:], rollup))
        if hints := verifier.launch_hints(self.job["cwd"]):
            lines.append("Как запустить и проверить: " + "; ".join(hints))
        if state.handoff:
            lines.append("Прошлый этап: " + state.handoff[-600:])
        if reason:
            lines.append("Смена остановилась: " + reason[:300])
        return "\n".join(lines)[:4000]

    def _write_handoff(self, state: Checkpoint, reason: str = "") -> None:
        """СМЕНА.md — мост между этапами и между перезапусками смены."""
        try:
            text = self._handoff_text(state, reason)
        except Exception:
            return
        try:
            with open(os.path.join(self.job["cwd"], _HANDOFF_FILE), "w", encoding="utf-8") as file:
                file.write(text)
        except (OSError, AttributeError, TypeError):
            # дайджест — вспомогательная запись: сбой записи не должен ронять смену
            return
        self.journal.append("shift/handoff", chars=len(text), file=_HANDOFF_FILE)

    def _saved_handoff(self) -> str:
        """Дайджест предыдущего процесса: смена продолжает себя, а не начинается заново."""
        try:
            with open(os.path.join(self.job["cwd"], _HANDOFF_FILE), encoding="utf-8") as file:
                return file.read()[:2400]
        except (OSError, AttributeError, TypeError):
            return ""

    def _stage_minutes(self, cfg: dict, state: Checkpoint) -> tuple[float, str]:
        """Длительность этапа под остаток смены и остаток минимума, а не всегда «30 минут».

        Первые этапы длинные: большой объём принимается целиком. Последние короткие —
        им нужен запас на приёмку, и незачем рисковать огромным этапом, когда до
        минимума осталось добрать десять минут. Средний принятый этап служит мерой:
        если последние срезы длиннее принятых, объём этапа завышен.
        """
        acfg = cfg.get("agent") or {}
        full = 60.0 * max(1.0, float(acfg.get("stage_minutes", 30)))
        floor = 60.0 * max(1.0, float(acfg.get("stage_min_minutes", 8)))
        reserve = 60.0 * max(0.0, float(acfg.get("accept_reserve_minutes", 8)))
        budget, why = full, []
        if self.deadline != float("inf"):
            left = self.deadline - time.time()
            if left - reserve < budget:
                budget = left - reserve
                why.append(f"до конца смены {_dur(left)}, запас {_dur(reserve)} на приёмку")
        deficit = max(0.0, self.minimum - state.seconds)
        if deficit and budget > deficit * 1.35:
            budget = deficit * 1.35
            why.append(f"нужно добрать засчитанного объёма {_dur(deficit)}")
        if budget < floor:
            # короткий этап лучше большого простаивания: граница в 90 секунд
            budget = max(90.0, min(floor, budget))
            why.append("короткий этап под остаток времени")
        return budget, "; ".join(why)

    def _budget_text(self, state: Checkpoint, stage_s: float | None = None,
                     why: str = "") -> str:
        """Сколько проработано и сколько осталось — модель планирует под время."""
        started = float(self.job.get("started_at") or 0)
        elapsed = max(0.0, time.time() - started)
        charged = jobs.shift_hours(max(0, int(state.seconds)) // 60)
        if self.deadline == float("inf"):
            tail = f"Предел времени не задан; смена в работе {_dur(elapsed)}."
        else:
            tail = (f"Прошло {_dur(elapsed)} из предела "
                    f"{jobs.shift_hours(int((self.deadline - started) / 60))}; "
                    f"осталось {_dur(self.deadline - time.time())}.")
        out = (f"⏱ Смена: засчитано подтверждённой работы {charged} "
               f"из минимума {jobs.shift_hours(self.minimum // 60)}. {tail} "
               "Планируй объём следующего этапа под оставшееся время."
               + ("" if not self.full_time else
                  (" Финальный отрезок смены: закрывай дыры, несостыковки и "
                   "недоделанные места, доводи продукт до ума."
                   if self._polishing() else
                   " Минимум — планка, не финиш: смена работает весь лимит, "
                   "ставь новые задачи из бэклога и дорабатывай продукт.")))
        if stage_s:
            out += ("\nСледующий этап рассчитан на " + _dur(stage_s)
                    + (" (" + why + ")" if why else "")
                    + ": закрой за него ОДИН пункт плана вместе с его проверкой и докажи "
                      "её запуском. Тесты продукта и командный интерфейс запусти САМА и "
                      "приведи в итоге команду, число пройденных тестов и код возврата: "
                      "приёмка прогоняет тесты этой папки локально, а заявление «тесты "
                      "проходят» без прогона — дефект.")
        return out

    def _resume_state(self) -> tuple[bool, str]:
        left = ("" if self.deadline == float("inf")
                else f" · до предела {_dur(self.deadline - time.time())}")
        self.jstore.set_progress(self.job["id"],
                                 "Смена · продолжаю с сохранённого этапа" + left)
        pending = str(self.jstore.get(self.job["id"])["meta"].get("pending_answer") or "")
        return True, pending

    def run(self, cfg: dict, model: str, *, resume: bool, answer: str) -> Outcome:
        state = self.checkpoint()
        if not state.handoff:
            # Смена после перезапуска продолжает свой дайджест, а не стартует с нуля.
            state.handoff = self._saved_handoff()
        while not self.expired() and not self.cancelled.is_set():
            start = time.monotonic()
            stage_s, stage_why = self._stage_minutes(cfg, state)
            stage_deadline = min(self.deadline, time.time() + stage_s)
            budget = self._budget_text(state, stage_s, stage_why)
            self.journal.append("shift/stage_plan", minutes=round(stage_s / 60, 1),
                                why=stage_why[:200], charged=int(state.seconds),
                                deficit=int(max(0.0, self.minimum - state.seconds)))
            if not state.primary or state.defect:
                before = _artifact_fingerprint(self.job["cwd"], self._artifact_cache)
                seq = self.journal.seq()
                try:
                    result = dsh_backend.run_job(
                        self.job, cfg, model, self.journal, self.jstore,
                        resume=resume, answer=answer, cancelled=self.cancelled,
                        deadline=self.deadline, feedback=state.defect, handoff=state.handoff,
                        time_budget=budget,
                        stage_deadline=stage_deadline,
                    )
                except Exception as exc:  # noqa: BLE001
                    # Сбой, который run_job не замапил (например JsonRpcError от
                    # runtime), — прерванный этап, а не failed: смена подхватится сама.
                    traceback.print_exc()
                    result = Outcome("retry", reason=f"{type(exc).__name__}: {exc}")
                if self.expired() or self.cancelled.is_set():
                    break
                if result.status == "retry":
                    self._save_slice(state, before, start, seq, interrupted=True)
                    self._ledger(state, "прерванный этап", time.monotonic() - start,
                                 charged=False, why=result.reason)
                    return self.retry_outcome(state, result.reason)
                if result.status in {"step_limit", "checkpoint"}:
                    self._save_slice(state, before, start, seq)
                    self._ledger(state, "срез этапа", time.monotonic() - start, charged=False,
                                 why="граница этапа: работа уйдёт в следующий принятый этап")
                    if stop := self._stall_outcome(state):
                        return stop
                    resume, answer = self._resume_state()
                    continue
                if result.status != "completed":
                    if result.status == "incomplete":
                        report = self.report(state, result.reason or "Результат не подтверждён.")
                        reply = report.reply + ("\n\n" + result.reply if result.reply else "")
                        return Outcome(report.status, reply, report.reason)
                    return result
                gained = state.pending_seconds + time.monotonic() - start
                resolved = state.defect
                self.record(state, "shift/primary", reply=result.reply[:10000], seconds=gained)
                self._ledger(state, "принятый этап", gained, charged=True,
                             why="исправлено по замечаниям приёмки" if resolved
                             else "приёмка приняла этап")
                self._defect_ledger(resolved=resolved)
                self._write_handoff(state)
                resume, answer = True, ""
                continue
            if state.seconds >= self.minimum and not self.full_time:
                return self.report(state)
            if state.next_build:
                before = _artifact_fingerprint(self.job["cwd"], self._artifact_cache)
                seq = self.journal.seq()
                self.jstore.set_progress(self.job["id"],
                                         f"Смена · доработка {len(state.expansions) + 1}")
                try:
                    result = dsh_backend.run_job(
                        self.job, cfg, model, self.journal, self.jstore,
                        resume=resume, answer=answer, cancelled=self.cancelled,
                        deadline=self.deadline, feedback=state.defect, handoff=state.handoff,
                        expand=(_POLISH if self._polishing() else
                                _EXPANDS[len(state.expansions) % len(_EXPANDS)]),
                        time_budget=budget,
                        stage_deadline=stage_deadline,
                    )
                except Exception as exc:  # noqa: BLE001 — тот же путь, что и сбой этапа
                    traceback.print_exc()
                    result = Outcome("retry", reason=f"{type(exc).__name__}: {exc}")
                if self.expired() or self.cancelled.is_set():
                    break
                if result.status == "retry":
                    self._save_slice(state, before, start, seq, interrupted=True)
                    self._ledger(state, "прерванная доработка", time.monotonic() - start,
                                 charged=False, why=result.reason)
                    return self.retry_outcome(state, result.reason)
                if result.status == "completed":
                    after = _artifact_fingerprint(self.job["cwd"], self._artifact_cache)
                    changed = after != before and after not in state.fingerprints
                    gained = state.pending_seconds + time.monotonic() - start
                    resolved = state.defect
                    self.record(state, "shift/expand", reply=result.reply[:10000],
                                seconds=gained, after=after, productive=changed)
                    self._ledger(state, "доработка", gained, charged=True,
                                 why="принята, артефакты обновлены" if changed
                                 else "принята без изменения артефактов")
                    self._defect_ledger(resolved=resolved)
                    self._write_handoff(state)
                    resume, answer = True, ""
                    continue
                if result.status in {"step_limit", "checkpoint", "incomplete"}:
                    # незасчитанная доработка не завершает смену — только топтание
                    self._save_slice(state, before, start, seq)
                    self._ledger(state, "срез доработки", time.monotonic() - start,
                                 charged=False,
                                 why=result.reason or "граница этапа: работа не подтверждена")
                    if stop := self._stall_outcome(state):
                        return stop
                    resume, answer = self._resume_state()
                    continue
                return result
            self.jstore.set_progress(self.job["id"],
                                     f"Смена · дополнительная проверка {state.probes + 1}")
            focus = self._audit_focus(state)
            try:
                result, receipts = dsh_backend.audit_job(
                    self.job, cfg, model, self.journal, self.jstore,
                    cancelled=self.cancelled, deadline=self.deadline,
                    focus=focus,
                    previous=state.notes, known=state.receipts,
                    time_budget=self._budget_text(state),
                )
            except Exception as exc:  # noqa: BLE001 — тот же путь, что и сбой этапа
                traceback.print_exc()
                result, receipts = Outcome("retry", reason=f"{type(exc).__name__}: {exc}"), []
            if self.expired() or self.cancelled.is_set():
                break
            if result.status == "retry":
                return self.retry_outcome(state, result.reason)
            if receipts:
                repeated_defect = (result.status == "defect" and
                                   state.defect_key(result.reply[:1200]) in state.defect_keys)
                gained = 0 if repeated_defect else time.monotonic() - start
                self.record(state, "shift/audit", reply=result.reply[:1200], receipts=receipts,
                            defect=result.status == "defect", seconds=gained)
                self._ledger(state, "проверка", gained, charged=bool(gained),
                             why="повтор того же дефекта — не засчитано" if repeated_defect
                             else ("находка дефекта" if result.status == "defect"
                                   else "новые подтверждения"))
                if result.status == "defect":
                    self._defect_ledger(found=result.reply[:1200])
                    self._write_handoff(state)
                if repeated_defect:
                    return self.report(state, "Независимая проверка снова обнаружила тот же дефект.")
            else:
                self.record(state, "shift/no_progress", reason=result.reason)
                self._ledger(state, "проверка без находок", time.monotonic() - start,
                             charged=False,
                             why=result.reason or "проверка не дала новых наблюдений")
                if (state.stalled_audits >= 2 and not self._deadline_ending()
                        and not self.expired() and not self.cancelled.is_set()):
                    reason = ("Два разных направления проверки не дали новых подтверждённых "
                              "сведений. Минимум времени не набран.")
                    if result.reason:
                        reason += " Последняя проверка: " + result.reason
                    return self.report(state, reason)
        if self.cancelled.is_set():
            return self.cancelled_outcome()
        return self.at_deadline()

    def publish(self, outcome: Outcome) -> bool:
        with self._finish_lock:
            if self._published:
                return False
            jid = self.job["id"]
            if outcome.status != "cancelled" and self.cancelled.is_set():
                outcome = self.cancelled_outcome()
            if outcome.status == "waiting_user":
                if self.jstore.ask(jid, outcome.reply, unless_cancelled=True):
                    self._published = True
                    self.journal.append("job/waiting_user", question=outcome.reply)
                    return True
                outcome = self.cancelled_outcome()
            if not self.jstore.finish(jid, outcome.status, result=outcome.reply, error=outcome.reason,
                                      unless_cancelled=outcome.status != "cancelled"):
                outcome = self.cancelled_outcome()
                self.jstore.finish(jid, outcome.status, result=outcome.reply)
            self._published = True
            self.journal.append("job/end", status=outcome.status,
                                result=outcome.reply[:4000], error=outcome.reason)
            return True

    def enforce_deadline(self, stop: threading.Event, shared_server: tuple[str, ...] | None = None) -> None:
        while not self.expired() and not self.cancelled.is_set():
            if self.jstore.cancelled(self.job["id"]):
                self.cancelled.set()
                break
            if stop.wait(min(1.0, max(0.0, self.deadline - time.time()))):
                return
        # The turn watchdog normally stops Harness. Cut off a stuck model or tool
        # if it cannot unwind promptly, after saving the last verified checkpoint.
        if stop.wait(6):
            return
        try:
            outcome = self.cancelled_outcome() if self.cancelled.is_set() else self.at_deadline()
            if not self.publish(outcome):
                return
        except Exception:
            traceback.print_exc()
        try:
            jobs._terminate_tree(os.getpid(), shared_server=shared_server)
        finally:
            os._exit(0)

    def execute(self, cfg: dict, brain, stop: threading.Event, *, resume: bool,
                answer: str) -> int:
        # Общий сервер модели должен пережить завершение смены.
        shared_server = strata.shared_processes(cfg["brain"]) or None
        watcher = threading.Thread(target=self.enforce_deadline, args=(stop, shared_server), daemon=True)
        watcher.start()
        try:
            def stopping() -> bool:
                return self.expired() or self.cancelled.is_set()

            if stopping():
                self.publish(self.at_deadline() if self.expired() else Outcome("cancelled"))
                return 0
            if not brain.ensure_server(stopping) or not (model := brain._active_model()):
                if stopping():
                    self.publish(self.at_deadline() if self.expired() else Outcome("cancelled"))
                    return 0
                self.publish(self.retry_outcome(self.checkpoint(), "Сервер не отвечает или модель не загружена"))
                return 0
            outcome = self.run(cfg, model, resume=resume, answer=answer)
            self.publish(self.at_deadline() if self.expired() else outcome)
            return 0
        except Exception as exc:
            traceback.print_exc()
            if self.cancelled.is_set():
                self.publish(self.cancelled_outcome())
                return 0
            if self.expired():
                self.publish(self.at_deadline())
                return 0
            # Неожиданный сбой вне этапа — тот же путь, что и сбой связи с
            # моделью: interrupted подхватывается автоматически, а две попытки
            # на одном этапе не дают циклу стать бесконечным.
            try:
                outcome = self.retry_outcome(self.checkpoint(), f"{type(exc).__name__}: {exc}")
            except Exception:  # noqa: BLE001 — даже отчёт не собрался: последний рубеж
                traceback.print_exc()
                outcome = Outcome("failed", "", f"{type(exc).__name__}: {exc}")
            self.publish(outcome)
            return 0 if outcome.status == "interrupted" else 1
