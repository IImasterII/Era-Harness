"""Collect output receipts from successful desktop tools for a single conversation turn."""
from __future__ import annotations

import hashlib
import json
import re
import secrets
import sqlite3
import time
from pathlib import Path

from era import model_api, runtime

_STUDIO = {"image_gen", "image_edit", "video_gen", "video_lock", "music_gen", "song_gen",
           "sfx_gen", "voice_over", "audio_transcribe", "video_make"}


class Turn:
    def __init__(self, brain, text, request_id=None):
        self.brain = dict(brain)
        self.ident = secrets.token_hex(16)
        self.request_id = request_id if isinstance(request_id, str) and re.fullmatch(
            r"[0-9a-f]{32}", request_id) else None
        self.target = model_api.target_id(brain)
        self.user = text
        self.partial = ""
        self.tool = ""
        self.started = time.monotonic()
        self.steps = 0
        self._running = {}
        self.paths = {}
        self._staged = set()
        self._desktop = {}
        self.delivered = {}
        self._reads = {}
        self._links = None
        self._incoming = None
        self.unfinished = False
        self.voice_key = None
        self.device = None
        self.shared = {}
        self._private = set()
        self.moments = set()
        self.automatic_ids = set()

    def incomplete(self):
        self.unfinished = True

    def bind(self, attachments, *, received=False):
        """Pin received versions before a chat tool can edit a working copy."""
        from era import reasoning, runtime
        from era.file_context import NeedAttachment
        from . import core, deliveries
        self._links = runtime.turn_jobs.get()
        if self._links and not self.target:
            from . import shares
            self._links.delivery = self
            if self._links.mobile or shares.wants_file(self.user) or shares.wants_capture(self.user):
                self.device = shares.recipient(self.request_id, self.voice_key, self.user, self._links.mobile)
        if self._links and (self._links.mobile or received) and attachments:
            self._incoming = deliveries.publish(self.brain, attachments, incoming=True)
            self._links.inputs = (self.brain, tuple(self._incoming), len(attachments), True)
            if not self.target and reasoning.direct_edit(self.user, attachments):
                try:
                    copies = core.edit_copies(self._links.inputs)
                except (OSError, ValueError, RuntimeError):
                    raise NeedAttachment("Не удалось подготовить рабочую копию. Прикрепи файл ещё раз.") from None
                pinned = deliveries.publish(self.brain, copies)
                if len(pinned) != len(copies):
                    raise NeedAttachment("Не удалось подтвердить рабочую копию. Проверь имя и формат файла.")
                self._links.inputs = (self.brain, tuple(pinned), len(copies), False)
                return copies
        return attachments

    def _ids(self):
        data = {"id": self.ident}
        if self.unfinished:
            data["unfinished"] = True
        if self.request_id is not None:
            data["requestId"] = self.request_id
        if self._links and (ids := self._links.ids(include_references=True)):
            data["job"] = ids[0]
            if len(ids) > 1:
                data["jobs"] = ids[:24]
        return data

    def progress(self, call_id, label, done):
        if done is False:
            self._running[call_id] = label
        elif self._running.pop(call_id, None) and done in ("ok", True):
            self.steps += 1
        self.tool = next(reversed(self._running.values()), "")

    def attach(self, path, kind):
        from . import shares
        path = Path(path)
        if path in self.shared:
            return self.shared[path]
        if len(self.shared) >= 24:
            raise ValueError("В одном ответе можно передать до 24 отдельных вложений.")
        item = shares.issue(self.brain, self.device, path, kind)
        # The server reads a snapshot from its heartbeat thread.
        self.shared = {**self.shared, path: item}
        return item

    def bind_outputs(self, names):
        """Pin a specifically requested new result to its intended recipient."""
        from . import shares
        if not names or not self.paths or self.delivered:
            return
        paths = self._results()
        for name in names:
            matches = [p for p in paths if p.name.casefold() == name.casefold()]
            self._private.update(matches)
            if not self.device or len(matches) != 1 or matches[0] in self.shared:
                continue
            try:
                if shares.named_path(self.user, name, paths) == matches[0]:
                    self.attach(matches[0], "file")
            except (OSError, RuntimeError, ValueError, sqlite3.Error):
                runtime.checkpoint()

    def snapshot(self):
        # Only paired-chat receipts, never raw PC paths or tool arguments.
        from .core import clean
        names = [clean(Path(item["name"]).name, 180) for item in self._incoming or () if item.get("name")]
        return {**self._ids(), "target": self.target, "user": clean(self.user, 12000),
                **({"inputNames": names} if names else {}),
                **({"files": [v["id"] for v in self.shared.values()]} if self.shared else {}),
                "reply": clean(self.partial, 32000), "tool": self.tool, "steps": self.steps,
                "elapsed": int(time.monotonic() - self.started)}

    def output(self, name, args, body):
        try:
            self._collect(name.split("__")[-1], args, body)
        except (AttributeError, KeyError, OSError, TypeError, ValueError, RuntimeError):
            # A bad tool receipt must never turn successful work into a failed conversation.
            pass

    def _collect(self, name, args, body):
        if not isinstance(body, str) or body.lstrip().lower().startswith(("ошибка", "пропущено:")):
            return
        if not self.target and name in {"fs_read", "read", "doc_read", "image_inspect", "desktop_files"}:
            from era.file_context import Reference, read_path
            if (path := read_path(name, args, body)) is not None:
                self._reads[path] = Reference.capture(path)
                return
        if name == "work_deliver":
            match = re.match(r"Версия (\d+) готова к проверке: ([^\r\n]+)", body)
            if match:
                self.delivered[Path(match[2])] = int(match[1])
        elif name in {"fs_write", "fs_edit", "fs_append", "fs_copy_lines", "write", "edit"}:
            from era import workspace
            raw = args.get("file_path") or args["path"]
            path = Path(workspace._resolve(raw, must_exist=True))
            self.paths[path] = None
            self._staged.discard(path)
        elif name == "desktop_files":
            from era import desktop_files
            result = json.loads(body)
            if (result.get("ok") is True and result.get("action") == args.get("action")
                    and args.get("action") in {"write", "edit", "append", "copy"}):
                path = desktop_files.check_owned(desktop_files.desktop_root() / result["path"])
                self.paths[path] = None
                self._desktop[path] = result.get("sha256")
                if args["action"] == "copy" and args.get("source"):
                    from era import workspace
                    source = Path(workspace._resolve(args["source"], must_exist=True))
                    if source in self.paths and source != path and source.name.casefold() == path.name.casefold():
                        # Only collapse a known working copy and its verified destination.
                        # Two independent documents can legitimately share a name.
                        self._staged.add(source)
        elif name in {"doc_create", "doc_fill"} and body.startswith("Готово:"):
            from era import docs
            src = Path(args["path"])
            if name == "doc_fill":
                src = Path(args.get("dst") or src.with_name(src.stem + "_заполнено" + src.suffix))
            elif not src.suffix:
                src = src.with_suffix(".docx")
            path = docs._resolve(str(src), destination=True)
            self.paths[path] = None
            self._staged.discard(path)
        elif name == "studio_batch":
            result = json.loads(body)
            if result.get("preview_only") is False and result.get("pending") == 0:
                for item in (result.get("items") or [])[:12]:
                    path = Path(item["path"])
                    if path.is_absolute():
                        self.paths[path] = None
        elif name in _STUDIO:
            result = json.loads(body)
            path = Path(result["path"])
            if path.is_absolute():
                self.paths[path] = None
                for entry in (result.get("files") or [])[:12]:
                    extra = path.parent / entry
                    if extra.parent == path.parent:
                        self.paths[extra] = None

    def _same_copy(self, path):
        """Only hide an independently written duplicate of a verified Desktop output."""
        if path in self._desktop:
            return False
        matches = [(other, digest) for other, digest in self._desktop.items()
                   if digest and path.name.casefold() == other.name.casefold()]
        if not matches:
            return False
        from era import desktop_files, workspace
        try:
            if (Path(workspace._resolve(str(path), must_exist=True)) != path
                    or path.stat().st_size > 8 * 1024 * 1024):
                return False
            with path.open("rb") as stream:
                version = hashlib.file_digest(stream, "sha256").hexdigest()
            return any(version == digest and desktop_files.confirmed(other, digest)
                       for other, digest in matches)
        except (ValueError, OSError, RuntimeError):
            return False

    def _results(self):
        """A named output takes precedence over scratch files written to check it."""
        if self.delivered:
            return self.delivered
        request = self.user
        paths = self.paths
        if self._desktop and len(paths) > 1 and not re.search(
                r"\b(?:оба|обе|все (?:версии|копии|файлы)|включая черновик\w*)\b", request, re.I):
            paths = {p: None for p in paths if p not in self._staged and not self._same_copy(p)}
        if len(paths) < 2:
            return paths
        from era import task_card

        target = task_card.output_name(request, task_card.output_match(request))
        cited = {p: None for p in paths if re.search(
            r"(?<![\w.-])" + re.escape(p.name) + r"(?![\w-]|\.\w)", request, re.I)}
        if target and any(p.name.casefold() == Path(target).name.casefold() for p in cited):
            # Preserve additional named files. Do not infer a single-file contract
            # when the user has explicitly asked for other formats or all files.
            if not re.search(r"\b(?:все|оба|обе|остальные|кажд\w*|ещ[её]|также|отдельн\w*)\b|"
                             r"\b(?:и|плюс)\s+(?:файл\w*|таблиц\w*|картинк\w*|отч[её]т\w*|"
                             r"копи\w*|документ\w*|архив\w*|pdf|docx?|xlsx?|csv|tsv|txt|md|png|jpg)\b",
                             request, re.I):
                return cited
        return paths

    def reference(self, metadata=None):
        """One unambiguous result wins over intermediates and source material."""
        if self.target or self.unfinished:
            return None
        paths = self._results()
        if metadata and (self._incoming or (self._links and self._links.mobile and len(paths) > 1)):
            from era import config
            from era.file_context import ChatFile
            from .core import INPUTS, UPLOAD

            incoming = not paths
            items = metadata.get("inputs" if incoming else "files") or []
            sources = self._reads if incoming else paths
            if items and len(sources) == len(items):
                root = Path(config.workdir())
                base = root / "phone-input" if incoming else root
                if (all(src.is_relative_to(base) and src.suffix.lower() in INPUTS for src in sources)
                        and all(0 < item["size"] <= UPLOAD for item in items)
                        and sorted(src.name for src in sources) == sorted(item["name"] for item in items)):
                    return ChatFile(tuple((item["name"], item["id"]) for item in items), incoming)
        if len(paths) == 1:
            from era.file_context import Reference
            return Reference.capture(next(iter(paths)))
        if not paths and len(self._reads) == 1:
            return next(iter(self._reads.values()))
        return None

    def metadata(self, inputs):
        from . import deliveries, shares
        if self._links and not self.target and shares.wants_file(self.user, self._links.mobile):
            self.bind_outputs(shares.requested_names(self.user))
        data = self._ids()
        # An explicit delivery supersedes intermediates, drafts and inspection files.
        for key, paths in (("files", self._results()), ("inputs", inputs)):
            if paths:
                try:
                    if key == "inputs" and self._incoming is not None:
                        data[key] = self._incoming
                        if len(paths) != len(self._incoming):
                            data["inputsUnavailable"] = True
                    elif paths is self.delivered:
                        data[key] = deliveries.publish_versions(self.brain, paths)
                    else:
                        originals = [p for p in paths if key == "inputs" or (
                            Path(p) not in self.shared and Path(p) not in self._private)]
                        limit = 24 if key == "inputs" else 24 - len(self.shared)
                        data[key] = deliveries.publish(self.brain, originals[:limit], incoming=key == "inputs")
                        if len(data[key]) < len(originals) or (
                                key == "files" and self._private.difference(self.shared)):
                            data[key + "Unavailable"] = True
                except Exception:
                    data[key] = []
                if not data[key] and not (key == "files" and self.shared):
                    data[key + "Unavailable"] = True
        if self.shared:
            data["files"] = [*self.shared.values(), *data.get("files", [])]
        if data.get("files") and self.device and not self.unfinished:
            deliveries.mark_images(data["files"], self.device)
        return data
