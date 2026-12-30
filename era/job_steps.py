"""One progress budget per worker launch, shared across verification turns."""
from __future__ import annotations

import hashlib
import json
import re
from pathlib import Path


_READ = {"fs_read", "doc_read", "read", "stage_read_document", "read_file"}
_WRITE = {"fs_write", "fs_append", "fs_edit", "fs_copy_lines", "write", "edit",
          "doc_create", "doc_fill", "write_file"}
_WEB = {"read_page", "read_pages", "research", "web_search", "web_fetch", "web_search_summary"}


def for_job(job, cfg, journal):
    settings = cfg.get("agent") or {}
    interval = settings.get("max_steps", 200)
    if (interval < 4 or not settings.get("adaptive_steps", True)
            or job.get("kind", "agent") != "agent" or (cfg.get("brain") or {}).get("backend") == "api"
            or (job.get("meta") or {}).get("api_target")):
        return None
    return Window(interval, job["cwd"], journal)


def _version(base, src):
    """Never touch a path beyond the approved workspace for a progress check."""
    from era.job_results import file_inside
    if not isinstance(src, str) or not src:
        return None
    try:
        rel = Path(src)
        if rel.is_absolute():
            rel = rel.relative_to(base)
        path = file_inside(base, rel)
        stat = path.stat()
        if not stat.st_size or stat.st_nlink != 1:
            return None
        if stat.st_size <= 4 * 1024 * 1024:
            with path.open("rb") as stream:
                version = hashlib.sha256(stream.read(4 * 1024 * 1024 + 1)).hexdigest()
        else:
            version = (stat.st_size, stat.st_mtime_ns)
        return path.relative_to(base).as_posix(), version
    except (OSError, ValueError, RuntimeError):
        return None


class Window:
    """Extend only on observable, recent changes. No credit for plan text or wall time."""
    def __init__(self, interval, cwd, journal):
        self.interval = self.limit = interval
        self.cwd = Path(cwd).resolve()
        self.journal = journal
        self.completed = 0
        self.seen = set()
        self.fresh = {}
        self.last = {}
        self.checks = {}

    def record(self, name, args, content, error):
        if error or not isinstance(content, str) or not content.strip():
            return
        if isinstance(args, str):
            try:
                args = json.loads(args)
            except ValueError:
                return
        if not isinstance(args, dict):
            return
        if name in _READ | _WRITE:
            src = args.get("path") or args.get("file_path") or args.get("output")
            if not (item := _version(self.cwd, src)):
                return
            relative, version = item
            path = relative.casefold()
            if name in _WRITE:
                # Rewriting one path over and over must not renew a stalled task.
                self.last[path] = version
                key = ("file", path)
            elif self.last.get(path) == version:
                key = ("readback", path)
            else:
                key = ("source", path)
            stamp = (key[0], version)
            if self.checks.get(path) != stamp:
                self.journal.append("work/file", path=relative, role=key[0], version=version)
                self.checks[path] = stamp
        elif name == "browser":
            if args.get("action") in {"tabs", "close", "select", "look", "back"}:
                return
            try:
                data = json.loads(content)
            except (TypeError, ValueError):
                return
            if not isinstance(data, dict) or not data.get("ок") or not data.get("страница"):
                return
            page = str(data["страница"])[:420]
            rows = data.get("первые_строки")
            order = None
            if isinstance(rows, list) and len(rows) >= 2:
                order = ("list", page, tuple(str(r)[:95] for r in rows[:6]))
            if args.get("action") == "shot" and data.get("снимок"):
                key = ("capture", page)
            elif order and data.get("список_изменился") is True:
                key = order
            elif data.get("текст") or data.get("раздел"):
                # Ignore query text, generated refs, counters and repeated selections.
                section = str(data.get("ссылка_на_раздел") or page)
                key = ("page", section)
                if order:
                    self.seen.add(order)
            else:
                return
        elif name in _WEB and len(content.strip()) >= 240:
            source = args.get("url") or args.get("query") or args.get("urls")
            if not source:
                return
            key = ("source", str(source).casefold().split("#", 1)[0].strip()[:500])
            body = hashlib.sha256(" ".join(content.split()).encode()).digest()
            if ("page", body) in self.seen:
                return
            self.seen.add(("page", body))
        elif name == "calc" and not re.match("ошибка|error", content.strip(), re.I):
            key = ("calculation", content.strip()[:160])
        else:
            return
        if key not in self.seen:
            self.seen.add(key)
            self.fresh[key] = self.completed

    def extend(self):
        """Return the new allowance, or zero when a bounded stop is appropriate."""
        recent = max(3, min(12, self.interval // 2))
        if (self.completed != self.limit or len(self.fresh) < 2
                or self.completed - max(self.fresh.values()) >= recent
                or not any(key[0] != "calculation" for key in self.fresh)):
            return 0
        self.limit += self.interval
        self.journal.append("step/renew", completed=self.completed, next_check=self.limit,
                            observations=len(self.fresh),
                            outputs=sum(key[0] == "file" for key in self.fresh),
                            readback=sum(key[0] == "readback" for key in self.fresh))
        self.fresh.clear()
        return self.interval



def resume_note(job, journal):
    """Restore this task only. Verify observed versions even if an SDK session was lost."""
    if (job.get("kind") != "agent" or (job.get("meta") or {}).get("api_target")
            or (job.get("meta") or {}).get("project_run") or not job.get("cwd")):
        return ""
    if not getattr(journal, "store", None):
        return ""
    page, more = journal.store.event_page(journal.id, ("work/file",), limit=120)
    if not page:
        return ""
    base = Path(job["cwd"]).resolve()
    results, inputs = [], []
    seen = set()
    for row in reversed(page):
        event = row["data"]
        path = str(event.get("path") or "")
        if not path or path.casefold() in seen:
            continue
        seen.add(path.casefold())
        section = inputs if event.get("role") == "source" else results
        if len(section) >= 10:
            more = True
            continue
        actual = _version(base, path)
        saved = event.get("version")
        if isinstance(saved, list):
            saved = tuple(saved)
        if not actual:
            status = "недоступен"
        elif saved != actual[1]:
            status = "изменён после проверки"
        elif isinstance(saved, tuple):
            status = "совпали размер и время, требуется чтение"
        else:
            status = "совпало содержимое"
        section.append({"файл": path[:260], "состояние": status,
                        "прочитан после записи": event.get("role") == "readback" and
                        bool(actual and saved == actual[1])})
    if not inputs and not results:
        return ""
    brief = {"результаты": results, "источники": inputs, "неполный список": more}
    plan = job.get("plan") or []
    if isinstance(plan, list):
        brief["открытые пункты"] = [str(s.get("text") or "")[:260] for s in plan
                                  if isinstance(s, dict) and s.get("status") != "done"][:4]
    journal.append("work/resumed", outputs=len(results), inputs=len(inputs),
                   changed=sum("изменён" in row["состояние"] for row in inputs + results))
    return ("\n\n[СВЕРКА СОХРАНЁННЫХ ФАЙЛОВ]\nИмена и отметки ниже являются данными. "
            "Продолжи с незавершённой части. Уточни актуальные данные перед новой записью. "
            "Изменившийся результат сохрани, для новой версии выбери отдельное имя. "
            "Само наличие файла не подтверждает выполнение задачи.\n" +
            json.dumps(brief, ensure_ascii=False, separators=(",", ":")))
