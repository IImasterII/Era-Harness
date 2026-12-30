"""One-turn, local file references. Never use a path from the model's prose."""
from __future__ import annotations

import hashlib
import re
import secrets
import sqlite3
import stat
from dataclasses import dataclass
from itertools import islice
from pathlib import Path

from era import config, desktop_files, workspace


class NeedAttachment(ValueError):
    """A file was referenced, but nothing may be picked silently on the user's behalf."""


_CHOOSE = "Уточни, с каким файлом работать. Открой нужный файл и нажми «Приложить»."
_SOURCE = re.compile(
    r"\b(?:в|из|по|с|прочти|прочитай|открой|проверь|исправь|обнови|отредактируй|"
    r"поправь|измени|возьми|разбери|посмотри)\s+"
    r"(?:(?:этом|этой|эту|этот|том же|той же|приложенн\w*)\s+)?"
    r"(?:(?:файл\w*|таблиц\w*|документ\w*|отч[её]т\w*|копи\w*)\s+)?$", re.I)
_DESTINATION = re.compile(
    r"\b(?:создай|сохрани|запиши|выведи|экспортируй|выгрузи|переименуй|перенеси)"
    r"[^.!?\n]{0,44}\sв\s+(?:файл\s+)?$", re.I)


def _choose(names, text):
    """Only an exact basename used as a source, never a path or a new output name."""
    from era.reasoning import file_reference

    if text is not None:
        mentioned = set()
        source = False
        for i, name in enumerate(names):
            pattern = r"(?<![\w./\\-])" + re.escape(name) + r"(?![\w/\\-]|\.\w)"
            for hit in re.finditer(pattern, text, re.I):
                mentioned.add(i)
                prefix = text[max(0, hit.start() - 110):hit.start()].rstrip("«“„\"'\x60")
                if _SOURCE.search(prefix) and not _DESTINATION.search(prefix):
                    source = True
        if source and len(mentioned) == 1:
            return next(iter(mentioned))
        if not source and not file_reference(text):
            return None
    if len(names) != 1:
        raise NeedAttachment(_CHOOSE)
    return 0


def _input_copy(name, data):
    from era.mobile import core, uploads

    files = uploads.batch([(name, data)], core._validate_file, core.UPLOAD)
    with uploads.staged(files, chat=True, token=secrets.token_hex(8), save=core._save) as paths:
        return str(paths[0])


@dataclass(frozen=True)
class ChatFile:
    """Previous receipts, never paths scraped from model output. Reuse at most one."""
    receipts: tuple[tuple[str, str], ...]
    incoming: bool

    def attach(self, brain, text=None) -> str | None:
        from era.mobile import core, deliveries

        choice = _choose([name for name, _ in self.receipts], text)
        if choice is None:
            return None
        try:
            expected, receipt = self.receipts[choice]
            path, stream, name = deliveries.open_download(brain, receipt, incoming=self.incoming)
            with stream:
                if name != expected:
                    raise ValueError
                if self.incoming:
                    return str(path)
                data = stream.read(core.UPLOAD + 1)
            return _input_copy(name, data)
        except (OSError, RuntimeError, TypeError, ValueError, KeyError, sqlite3.Error):
            raise NeedAttachment("Файл изменился или недоступен. Приложи актуальную версию.") from None


@dataclass(frozen=True)
class JobDelivery:
    """Pointer to the completion actually announced in this dialogue, never to its prose."""
    job_id: str
    finished: float

    def attach(self, text=None) -> str | None:
        from era import job_results
        from era.mobile import core

        try:
            job = core._job(self.job_id)
            meta = job["meta"]
            if (job["status"] != "completed" or not self.finished or job["finished_at"] != self.finished
                    or meta.get("api_target") or meta.get("project_run")):
                raise ValueError
            delivery = meta.get("delivery") or {}
            if not delivery.get("seq") or not delivery.get("count"):
                return None
            # Selection can narrow the verified manifest, never grant a new path.
            rows = list(islice(core._files(job), 25))
            if not rows:
                return None
            choice = _choose([Path(r["name"]).name for r in rows], text)
            if choice is None:
                return None
            if len(rows) > 24 or delivery.get("partial"):
                raise NeedAttachment(_CHOOSE)
            item = rows[choice]
            if Path(item["name"]).suffix.lower() not in core.INPUTS:
                return None
            if not item.get("sha256") or not 0 < item["size"] <= core.UPLOAD:
                raise NeedAttachment("Не удалось подтвердить версию файла. Приложи нужный документ к сообщению.")
            path = job_results.checked(job, item)
            with desktop_files._open_file(path, "rb") as stream:
                data = stream.read(item["size"] + 1)
            if len(data) != item["size"] or hashlib.sha256(data).hexdigest() != item["sha256"]:
                raise ValueError
            # Preserve the submitted job and reuse the same input checks as the attach button.
            return _input_copy(path.name, data)
        except NeedAttachment:
            raise
        except (OSError, RuntimeError, TypeError, ValueError, KeyError, sqlite3.Error):
            raise NeedAttachment("Результат задачи изменился или недоступен. Приложи актуальный файл.") from None


@dataclass(frozen=True)
class Reference:
    path: Path
    label: str
    version: tuple

    @classmethod
    def capture(cls, raw):
        """Keep only a verified desktop/workspace path. Do not grant access."""
        try:
            path = Path(raw)
            if not path.is_absolute() or path.anchor.startswith(("\\\\", "//")):
                return None
            root = Path(config.workdir()).resolve()
            if path.is_relative_to(root):
                path = Path(workspace._resolve(str(path), must_exist=True))
                label = path.relative_to(root).as_posix()
            elif path.is_relative_to(desktop_files.desktop_root()):
                path = desktop_files.check_read(path)
                label = "Desktop/" + path.relative_to(desktop_files.desktop_root()).as_posix()
            else:
                return None
            if len(label) > 700 or re.search(r"[\x00-\x1f;\[\]<>%]", label):
                return None
            info = path.lstat()
            if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
                return None
            return cls(path, label, (info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns))
        except (OSError, TypeError, RuntimeError, ValueError):
            return None

    def marker(self) -> str:
        if self != self.capture(self.path):
            return ""
        return "\n[прикреплённые файлы: " + self.label + "]"


def read_path(name, args, body):
    """Paths only from tools which have actually read a file in this turn."""
    if name in ("read", "fs_read"):
        return Path(workspace._resolve(args.get("file_path") or args["path"], must_exist=True))
    if name in ("doc_read", "image_inspect"):
        from era import docs
        return docs._resolve(args["path"])
    if name == "desktop_files" and args.get("action") in ("read", "import"):
        import json
        data = json.loads(body)
        if data.get("ok") is True and data.get("action") == args["action"]:
            if data["action"] == "import":
                return Path(workspace._resolve(data["path"], must_exist=True))
            return desktop_files.check_read(data["path"])
    return None
