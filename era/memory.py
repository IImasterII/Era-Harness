"""Память Эры: факты, диалоги, последние ходы для контекста."""
from __future__ import annotations

import json
from pathlib import Path
import threading
import time

from era.reasoning import excerpt


def conversation_memory(brain: dict, *, cli=False, generation=0):
    """История локальных моделей и каждого API-подключения хранится раздельно."""
    from era import config, model_api

    target = model_api.target_id(brain)
    if target:
        directory = config.path_in_data("memory", "api", target, "cli" if cli else "dialogs")
    else:
        directory = config.path_in_data("memory", "cli") if cli else None
    memory = Memory(dialogs_dir=directory)
    memory._dialog_generation = generation
    return memory


class Memory:
    def __init__(self, facts_limit: int = 12, *, dialogs_dir=None) -> None:
        from era import config

        self.facts_path = config.path_in_data("memory", "facts.jsonl")
        self.dialogs_dir = Path(dialogs_dir or config.DIALOGS_DIR)
        self.facts_limit = facts_limit
        self._dialogs_lock = threading.RLock()
        self._dialog_generation = 0

    # ---------- факты ----------
    def _read_facts(self) -> list[dict]:
        if not __import__("os").path.exists(self.facts_path):
            return []
        out = []
        # errors="replace": один битый байт в файле не должен ронять КАЖДЫЙ ход
        # (digest() зовётся на каждом ходе — UnicodeDecodeError убивал Эру до
        # починки файла)
        with open(self.facts_path, encoding="utf-8", errors="replace") as f:
            for line in f:
                line = line.strip()
                if line:
                    try:
                        entry = json.loads(line)
                        if isinstance(entry, dict) and isinstance(entry.get("fact"), str):
                            if not isinstance(entry.get("tags"), list):
                                entry["tags"] = []
                            out.append(entry)
                    except ValueError:
                        continue
        return out

    def remember(self, fact, tags: list[str] | None = None) -> str:
        fact = str(fact or "").strip()
        entry = {"ts": time.strftime("%Y-%m-%d %H:%M"), "fact": fact, "tags": tags or []}
        with open(self.facts_path, "a", encoding="utf-8") as f:
            f.write(json.dumps(entry, ensure_ascii=False) + "\n")
        return f"запомнила: {fact}"

    def recall(self, query: str = "") -> str:
        facts = self._read_facts()
        if not facts:
            return "память пуста"
        q = query.lower().strip()
        if q:
            # гибрид: сначала точные совпадения подстрокой (в хронологии),
            # сверху докидываем семантически близкие (если включены эмбеддинги).
            # str(): факт мог сохраниться не строкой — не AttributeError на каждый recall
            sub = [f for f in facts
                   if q in str(f.get("fact", "")).lower()
                   or any(q in str(t).lower() for t in f.get("tags", []))]
            rest = [f for f in facts if f not in sub]
            from era import embeddings

            idx = embeddings.rank(query, [str(f.get("fact", "")) for f in rest],
                                  top=8)
            facts = sub + [rest[i] for i in idx if i < len(rest)]
        if not facts:
            return "по запросу ничего не нашла"
        return "\n".join(f.get("fact", "") for f in facts[-15:])

    def forget(self, query: str) -> str:
        import os

        q = query.lower().strip()
        if len(q) < 2:
            return "уточни, что забыть: такой короткий запрос удалит слишком много"
        facts = self._read_facts()
        kept = [f for f in facts if q not in f.get("fact", "").lower()]
        removed = len(facts) - len(kept)
        if not removed:
            return "ничего похожего не нашла"
        tmp = self.facts_path + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            for entry in kept:
                f.write(json.dumps(entry, ensure_ascii=False) + "\n")
        os.replace(tmp, self.facts_path)
        return f"удалила {removed} фактов"

    def digest(self) -> str:
        """Дайджест фактов для системного промпта (коротко: по 200 симв. на факт)."""
        facts = self._read_facts()[-self.facts_limit:]
        if not facts:
            return ""
        return "Что ты знаешь о пользователе:\n" + "\n".join(
            f"- {str(f.get('fact', ''))[:200]}" for f in facts
        )

    # ---------- диалоги ----------
    def last_reply(self) -> str:
        """Последний полный ответ текущего диалога, без лимита контекста модели и журнала действий."""
        with self._dialogs_lock:
            for path in sorted(self.dialogs_dir.glob("*.jsonl"), reverse=True):
                latest = ""
                try:
                    with path.open(encoding="utf-8-sig", errors="replace") as stream:
                        for line in stream:
                            try:
                                item = json.loads(line)
                            except ValueError:
                                continue
                            if not isinstance(item, dict):
                                continue
                            reply = item.get("era")
                            if isinstance(reply, str) and reply.strip():
                                latest = reply
                except FileNotFoundError:
                    continue
                if latest:
                    return latest
        return ""

    def log_turn(self, text: str, reply: str, actions: list | None = None,
                 *, generation: int | None = None, mobile: dict | None = None) -> None:
        self.dialogs_dir.mkdir(parents=True, exist_ok=True)
        path = self.dialogs_dir / (time.strftime("%Y-%m-%d") + ".jsonl")
        entry = {"ts": time.strftime("%H:%M:%S"), "user": text, "era": reply,
                 "acts": [str(a) for a in (actions or [])][:8]}
        if mobile:
            entry["mobile"] = mobile
        with self._dialogs_lock:
            if generation is not None and generation != self._dialog_generation:
                return
            with open(path, "a", encoding="utf-8") as f:
                f.write(json.dumps(entry, ensure_ascii=False) + "\n")

    def clear_dialog_history(self) -> int:
        """Remove only saved conversation turns, preserving learned facts."""
        removed = 0
        with self._dialogs_lock:
            self._dialog_generation += 1
            for path in self.dialogs_dir.glob("*.jsonl"):
                path.unlink()
                removed += 1
        return removed

    # реплики-«дампы состояния»: сбой среды, отражённый в истории,
    # учит модель твердить «не получилось/не могу» ещё долго после починки
    # (проверено тестами: 9B-модели слепо копируют эти паттерны)
    _BAD_ANYWHERE = ("сломалос", "сломан", "не открыта ни одна модель", "пустой ответ",
                     "задача остановлена", "посмотри консоль", "не вижу мозга",
                     "не сошёлся", "не расслышала")
    # отказы: реплика НАЧИНАЕТСЯ с них и коротка. Длинный осмысленный ответ
    # («Не могу поверить, как всё здорово получилось, расскажу по порядку…»)
    # исторически вылетал из контекста из-за подстроки «не могу» — теперь нет
    _BAD_START = ("не получилось", "не могу", "не вышло", "к сожалению",
                  "увы", "честно скажу", "честно:", "попробуй ещё раз")
    _HIST_CHARS = 280  # длинные реплики в истории учат многословию
    _REFUSAL_MAX = 100  # настоящий отказ короток; длинное «не могу…» — уже ответ

    @classmethod
    def _healthy(cls, user: str, reply: str) -> bool:
        r = (reply or "").lower().strip()
        if not (user or "").strip() or not r:
            return False
        if any(b in r for b in cls._BAD_ANYWHERE):
            return False
        if len(r) <= cls._REFUSAL_MAX and r.startswith(cls._BAD_START):
            return False
        return True

    def recent_history(self, limit: int = 10) -> list[dict]:
        """Последние ходы диалогов как история для мозга (сегодня + вчера:
        утренний разговор вечером всё ещё контекст).

        В историю попадают только здоровые реплики: короткие и без отчётов
        о сбоях — иначе модель копирует многословие и «всё сломано».
        """
        paths = sorted(self.dialogs_dir.glob("*.jsonl"))[-2:]
        if not paths:
            return []
        turns: list[dict] = []
        for path in paths:
            # errors="replace": битый байт в диалоге не должен убивать все ходы
            try:
                stream = path.open(encoding="utf-8", errors="replace")
            except FileNotFoundError:
                continue  # диалог очищен в другом потоке
            with stream as f:
                for line in f:
                    line = line.strip()
                    if not line:
                        continue
                    try:
                        e = json.loads(line)
                    except ValueError:
                        continue
                    if not isinstance(e, dict):
                        continue
                    user, reply = str(e.get("user", "")), str(e.get("era", ""))
                    if not self._healthy(user, reply):
                        continue
                    acts = ([str(a) for a in e["acts"] if a][:4]
                            if isinstance(e.get("acts"), list) else [])
                    # что реально было сделано в том ходе — модель видит прогресс
                    # задачи и связывает «там/это» с прошлым ходом
                    if acts:
                        # метка «[сделала: …]» модель цитировала вслух как свою
                        # речь — нейтральная системная форма меньше провоцирует
                        reply = (reply[:self._HIST_CHARS]
                                 + " [СИСТЕМА: вызывала " + ", ".join(acts) + "]")
                    # user тоже кэпим: вставка из панели иначе переоплачивается
                    # токенами в каждом ходе два дня
                    request, marker, paths = user.rpartition("\n[прикреплённые файлы:")
                    if marker and paths.endswith("]") and len(paths) <= 2000:
                        user = excerpt(request, self._HIST_CHARS + 120) + marker + paths
                    else:
                        user = excerpt(user, self._HIST_CHARS + 120)
                    turns.append({"role": "user", "content": user})
                    turns.append({"role": "assistant",
                                  "content": reply[:self._HIST_CHARS + 90]})
        return turns[-limit * 2:]


def memory_tools(memory: Memory):
    from era.brain import Tool

    return [
        Tool("remember", "Запомнить факт о пользователе надолго.",
             {"type": "object",
              "properties": {"fact": {"type": "string"},
                             "tags": {"type": "array", "items": {"type": "string"}}},
              "required": ["fact"]},
             lambda a: memory.remember(a["fact"], a.get("tags"))),
        Tool("recall", "Вспомнить сохранённые факты по запросу.",
             {"type": "object", "properties": {"query": {"type": "string"}}},
             lambda a: memory.recall(a.get("query", ""))),
        Tool("forget", "Удалить факты по подстроке.",
             {"type": "object", "properties": {"query": {"type": "string"}},
              "required": ["query"]},
             lambda a: memory.forget(a["query"])),
    ]
