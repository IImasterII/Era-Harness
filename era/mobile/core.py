"""Shared desktop configuration, dialogue, queue and verified deliveries."""
from __future__ import annotations

import io
import json
import re
import secrets
import sqlite3
import time
from contextlib import closing
from itertools import islice
from pathlib import Path

import psutil
from PIL import Image

from era import backends, config, job_activity, job_results, jobqueue, jobs, voice_profiles
from era.memory import conversation_memory
from . import bridge, models, download_policy

INPUTS = {".txt", ".md", ".csv", ".tsv", ".json", ".jpg", ".jpeg", ".png", ".webp", ".pdf",
          ".docx", ".xlsx", ".pptx"}
READABLE = INPUTS | {".html", ".htm", ".srt", ".vtt", ".gif", ".avif", ".bmp", ".mp4", ".mov",
                     ".webm", ".mp3", ".wav", ".m4a", ".aac", ".flac", ".ogg", ".opus"}
IMAGE = {".jpeg": "JPEG", ".jpg": "JPEG", ".png": "PNG", ".webp": "WEBP"}
UPLOAD = 12 * 1024 * 1024


class Problem(ValueError):
    """Safe to display to the owner."""


def clean(value, length=4096):
    text = str(value or "")[:length]
    text = re.sub(r"(?i)\b(?:Bearer\s+|nvapi-|sk-|gh[pousr]_|github_pat_)[a-z0-9._-]{10,}", "•••", text)
    text = re.sub(r"(?i)\b(?:api[_-]?key|password|token|секрет|пароль)\s*[:=]\s*\S+", "•••", text)
    return re.sub(r"(?i)[a-z]:[\\/]Users[\\/][^\\/\r\n]+", "~", text)


_MARKER = "\n[прикреплённые файлы: "


def _short_paths(text, files, request):
    """Shorten only known attachments in the phone's copy of a normal answer."""
    if (not files or not ("\\" in text or "/" in text)
            or re.search(r"\b(?:пут[ьи]|адрес|расположен\w*|где|команд\w*|код)\b", request, re.I)):
        return text
    try:
        root = re.escape(Path(config.workdir()).as_posix()).replace("/", r"[\\/]")
    except (ValueError, OSError):
        return text
    names = "|".join(re.escape(row["name"]) for row in files[:30] if row.get("name"))
    if not names:
        return text
    path = re.compile(rf"(?<![\w\\/]){root}[\\/](?:phone-(?:input|edits)[\\/][0-9a-f]{{16}}[\\/])?"
                      rf"(?=(?:{names})(?![\w\\/-]|\.\w))", re.I)
    blocks = text.split("```")
    blocks[::2] = [path.sub("", block) for block in blocks[::2]]
    return "```".join(blocks)


def _message(brain, turn, cursor, *, device=None):
    from . import deliveries
    user = str(turn.get("user") or "")
    answer = str(turn.get("era") or "")
    data = turn.get("mobile")
    if not isinstance(data, dict):
        try:
            data = deliveries.legacy(brain, user, answer, turn.get("acts") or [])
        except (OSError, ValueError, sqlite3.Error, TypeError):
            data = {}
    if "target" in data and data["target"] != jobs.api_target({"brain": brain}):
        return None
    result = dict(id=data.get("id") or cursor, cursor=cursor,
                  user=clean(user.rsplit(_MARKER, 1)[0], 32000),
                  time=str(turn.get("ts") or "")[:5], day=cursor[:10])
    if data.get("unfinished") is True:
        result["unfinished"] = True
    for key in ("files", "inputs"):
        entries = data.get(key) or []
        try:
            result[key] = deliveries.visible(brain, entries, incoming=key == "inputs", device=device) if entries else []
        except (OSError, ValueError, TypeError, sqlite3.Error):
            result[key] = []
        if data.get(key + "Unavailable") or len(entries) != len(result[key]):
            result[key + "Unavailable"] = True
    result["reply"] = clean(_short_paths(answer[:1_000_000], result["files"] + result["inputs"],
                                        result["user"]), 1_000_000)
    if re.fullmatch(r"[0-9a-f]{32}", str(data.get("requestId") or "")):
        result["requestId"] = str(data["requestId"])
    if re.fullmatch(r"job_[0-9a-zA-Z_-]{1,65}", str(data.get("job") or "")):
        result["job"] = data["job"]
    if isinstance(data.get("jobs"), list):
        result["jobs"] = [jid for jid in data["jobs"][:24] if isinstance(jid, str)
                          and re.fullmatch(r"job_[0-9a-zA-Z_-]{1,65}", jid)]
    if result.get("job") and turn.get("acts") == ["job:completed"]:
        result["completedJob"] = True
        result["user"] = result["user"].removeprefix("[уведомление о завершении фоновой задачи] ").strip()
    return result


def history(brain, limit=16, before="", *, device=None):
    """Page the shared log backwards using stable date and byte offsets, even during appends."""
    turns = []
    folder = conversation_memory(brain).dialogs_dir
    if before and not re.fullmatch(r"\d{4}-\d{2}-\d{2}:\d{1,16}", before):
        raise Problem("Обнови историю.")
    for path in sorted(folder.glob("????-??-??.jsonl"), reverse=True):
        if before and path.stem > before[:10]:
            continue
        try:
            if (not re.fullmatch(r"\d{4}-\d{2}-\d{2}", path.stem)
                    or job_results.linked(path) or path.stat().st_nlink != 1):
                continue
            end = path.stat().st_size
            if path.stem == before[:10]:
                end = min(end, int(before[11:]))
            if not end:
                continue
            with path.open("rb") as stream:
                stream.seek(max(0, end - 4 * 1024 * 1024))
                if stream.tell():
                    stream.readline()
                lines = stream.read(max(0, end - stream.tell())).splitlines(keepends=True)
        except OSError:
            continue
        for raw in reversed(lines):
            end -= len(raw)
            try:
                turn = json.loads(raw)
                if not isinstance(turn, dict):
                    continue
                item = _message(brain, turn, f"{path.stem}:{end}", device=device)
            except (ValueError, TypeError, RecursionError):
                continue
            if item is not None:
                turns.append(item)
            if len(turns) >= limit:
                return turns[::-1]
    return turns[::-1]


def earlier(before, device=None):
    cfg = config.load()
    items = history(cfg["brain"], before=before, device=device)
    _link_jobs(items, None)
    return {"target": jobs.api_target(cfg), "history": items}


def _launch_desktop():
    """Fixed local entry point. Never accept shell text, executable paths or options."""
    import os
    import subprocess
    import sys

    python = Path(sys.executable).with_name("python.exe")
    if os.name != "nt" or not python.is_file() or not (Path(config.BASE) / "era" / "main.py").is_file():
        raise Problem("Не удалось найти настольную Эру. Проверь установку на ПК.")
    subprocess.Popen([str(python), "-B", "-m", "era.main", "--voice"],
                     cwd=config.BASE, env={**os.environ, "ERA_PHONE_START": "1"},
                     stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                     creationflags=subprocess.CREATE_NO_WINDOW)


def _palette(ui):
    """Expose only the four validated UI colours, never arbitrary config or CSS."""
    value = ui.get("palette")
    if isinstance(value, str) and len(value) < 1024:
        try:
            value = json.loads(value)
        except (ValueError, RecursionError):
            value = None
    presets = ("ice", "copper", "emerald")
    keys = ("background", "surface", "text", "accent")
    if isinstance(value, dict) and value.get("preset") in (*presets, "custom"):
        colors = value.get("colors")
        if isinstance(colors, dict) and all(isinstance(colors.get(k), str)
                                           and re.fullmatch(r"#[a-fA-F0-9]{6}", colors[k]) for k in keys):
            return {"preset": value["preset"], "colors": {k: colors[k].lower() for k in keys}}
    return {"preset": ui.get("theme") if ui.get("theme") in presets else "ice"}


def profile(cfg):
    ui = cfg.get("ui") or {}
    brain = cfg["brain"]
    target = jobs.api_target(cfg)
    remote = bool(target)
    label = backends.PROFILES.get(brain.get("backend"), {}).get("title") or "Профиль ПК"
    if remote:
        label = clean(brain.get("model") or "Внешняя модель", 96)
    return dict(assistant=voice_profiles.assistant_name(cfg), model=label, remote=remote, target=target,
                style="quasar" if ui.get("style") == "quasar" else "era",
                palette=_palette(ui) if ui.get("style") == "quasar" else None,
                motion=ui.get("motion", True) is not False, owner=clean(ui.get("display_name"), 40))


def _ledger(ident=None):
    path = Path(config.STATE_DIR) / "agent.sqlite3"
    if not path.is_file():
        return [], False
    with closing(sqlite3.connect(path.as_uri() + "?mode=ro", uri=True, timeout=1)) as conn:
        conn.row_factory = sqlite3.Row
        if ident:
            rows = conn.execute("SELECT * FROM jobs WHERE parent_id IS NULL AND id=?", (ident,))
        else:
            # Hidden API profiles and a long backlog must not crowd out the question
            # that is holding up the current profile.
            rows = conn.execute("""SELECT * FROM jobs WHERE parent_id IS NULL AND
                CASE WHEN json_valid(meta) THEN COALESCE(json_extract(meta,'$.api_target'),'') END=?
                ORDER BY CASE WHEN status='waiting_user' AND cancel_requested=0 THEN 0
                WHEN status='running' OR (status='queued' AND pid IS NOT NULL) THEN 1
                WHEN status='queued' THEN 2 ELSE 3 END, updated_at DESC LIMIT 60""", (jobs.api_target(),))
        return [jobs.JobStore._row(row) for row in rows], jobqueue.paused(conn)


def _job(ident):
    if re.fullmatch(r"job_[0-9a-zA-Z_-]{1,65}", ident):
        rows, _ = _ledger(ident)
        if rows and rows[0]["meta"].get("api_target", "") == jobs.api_target():
            return rows[0]
    raise Problem("Задача не найдена.")


def _files(row):
    if row["meta"].get("project_run"):
        return  # Only the versioned publication endpoint may serve a project file.
    seq = (row["meta"].get("delivery") or {}).get("seq")
    if not seq or row["status"] not in jobs._TERMINAL:
        return
    path = job_results.folder(row) / f"run-{int(seq)}.json"
    if not path.is_file() or job_results.linked(path):
        return
    for item in job_results.record(row)["rows"]:
        name = Path(item["name"])
        if (item["state"] in {"new", "changed"} and download_policy.available(name)
                and not name.anchor and ".." not in name.parts
                and not any(job_results.excluded(s) for s in Path(item["name"]).parts)):
            yield item


def _file_entries(row, limit):
    return [dict(id=job_results.identity(item), name=item["name"], size=item["size"])
            for item in islice(_files(row), limit)]


def _link_jobs(items, rows):
    """Resolve host-issued links only. Use the job download gate for every byte."""
    by_id = {r["id"]: r for r in rows or ()}
    attached = set()
    for item in reversed(items):
        jid = item.get("job")
        if not jid or jid in attached or item.get("jobs"):
            continue
        try:
            row = _job(jid) if rows is None else by_id.get(jid)
            if not row or row["meta"].get("project_run"):
                continue
            attached.add(jid)
            if row["status"] == "completed":
                if files := _file_entries(row, 3):
                    item["jobFiles"] = files
            elif not item.get("completedJob"):
                info = card(row)
                item["jobState"] = info["label"]
        except (ValueError, KeyError, OSError, TypeError, sqlite3.Error):
            continue  # the task itself stays reachable if its delivery is unavailable


def download(jid, item_id):
    row = _job(jid)
    for item in _files(row):
        if job_results.identity(item) == item_id:
            path = job_results.checked(row, item)
            if path.stat().st_nlink == 1:
                return path
    raise Problem("Файл недоступен или изменён после сдачи.")


def card(row, full=False):
    q = jobqueue.state(row)
    status = row["status"]
    held = bool(q and q.get("hold"))
    prompt = row["prompt"]
    if row["meta"].get("phone_inputs"):
        prompt = prompt.rsplit(_MARKER, 1)[0]
    info = dict(id=row["id"], title=clean(prompt, 12000 if full else 160), status=status,
                label="Отложена" if held else jobs._STATUS_RU.get(status, status).capitalize(),
                time=row["updated_at"], progress=clean(job_activity.progress_label(row["progress"] or ""),
                                                       5000 if full else 160),
                held=held, queued=bool(q), phone=bool(row["meta"].get("phone")),
                cancel=bool(row["cancel_requested"]), project=bool(row["meta"].get("project_run")))
    if full and row["meta"].get("phone_inputs"):
        info["inputs"] = [{"name": clean(f["name"], 128), "size": f["size"]}
                          for f in row["meta"]["phone_inputs"]]
    if info["project"]:
        info["run"] = row["meta"]["project_run"].get("run")
        info["title"] = clean(row["prompt"].splitlines()[0], 150)
        if full:
            info.update(reply="", error="", files=[])
        return info
    if full:
        if status == "running" and row.get("session_id"):
            try:
                info["checkpoint"] = job_activity.latest_check(row["session_id"])
            except (KeyError, ValueError, sqlite3.Error, OSError):
                pass  # Activity can be busy while the operation itself is progressing.
        plan = row.get("plan")
        if isinstance(plan, list) and plan:
            info["plan"] = [dict(text=clean(step["text"], 260), done=step.get("status") == "done")
                            for step in plan[:50] if isinstance(step, dict)
                            and isinstance(step.get("text"), str) and step["text"].strip()]
        if version := jobqueue.continuation(row):
            info["resumeVersion"] = version
        if status == "waiting_user":
            info["scheduled"] = bool(row["meta"].get("dispatch"))
            info["questionVersion"] = jobs.question_version(row["id"], row["updated_at"], row["meta"])
        info.update(reply=clean(row["result"], 1_000_000), error=clean(row["error"], 3000), files=[])
        try:
            info["files"] = _file_entries(row, 100)
        except (KeyError, ValueError, OSError):
            info["filesError"] = True
    return info


def detail(ident):
    return card(_job(ident), True)


def check_submission(key, operation):
    """Read an acknowledgement after a lost response. Never replay the command."""
    if not isinstance(operation, str) or not re.fullmatch("[0-9a-f]{32}", operation):
        return None
    with bridge.db() as conn:
        row = conn.execute("SELECT result FROM receipts WHERE device=? AND id=?",
                           (key, operation)).fetchone()
    if not row:
        return dict(id=operation, status="missing")
    if not row[0]:
        return dict(id=operation, status="processing")
    try:
        result = json.loads(row[0])
    except ValueError:
        return dict(id=operation, status="processing")
    if not isinstance(result, dict):
        return dict(id=operation, status="processing")
    ack = dict(id=operation, status="accepted")
    # Return routing metadata only. Receipts can also belong to other operations.
    if re.fullmatch(r"job_[0-9a-zA-Z_-]{1,65}", str(result.get("job", ""))):
        ack["job"] = result["job"]
    if re.fullmatch("[0-9a-f]{32}", str(result.get("afterId", ""))):
        ack["afterId"] = result["afterId"]
    if result.get("stopping") is True:
        ack["stopping"] = True
    return ack


def snapshot(key, access):
    with bridge.db() as conn:
        desktop = bridge.fresh(conn, "desktop")
        starting = not desktop and bridge.starting(conn)
        after, waiting = bridge.follow_state(conn, key, desktop)
        recent = [dict(row) for row in conn.execute("SELECT id,kind,result,created FROM commands WHERE device=? "
                                                   "ORDER BY created DESC, rowid DESC LIMIT 8", (key,))]
    rows, paused = _ledger()
    cfg = config.load()
    model = desktop.get("models")
    if model:
        model["blocked"] = models.reason(desktop)
        if not model["blocked"] and models.working():
            model["blocked"] = "Дождись завершения фоновой задачи."
        if model["id"] != cfg["brain"]["backend"]:
            model.update(phase="loading", blocked="Обновляю профиль ПК…")
    current = jobs.api_target(cfg)
    rows = [row for row in rows if row["meta"].get("api_target", "") == current]
    activity = desktop.get("activity")
    selected=desktop.get("stopId","")
    if activity and activity.get("target") != jobs.api_target(cfg):
        selected=""
        activity = None
    if not selected or current or not access.live or not model or model["phase"] != "ready":
        after, waiting = "", None
    turns = history(cfg["brain"], device=key)
    if activity and activity.get("files"):
        from . import deliveries
        activity["files"] = deliveries.visible(cfg["brain"], activity["files"], device=key)
    _link_jobs(turns, rows)
    return dict(profile=profile(cfg), models=model, desktop=bool(desktop), starting=starting,
                talk=bool(desktop.get("talk")),
                activity=activity, inCall=bool(desktop.get("in_call")),
                busy=bool(desktop.get("busy")), stopId=selected,
                voice=desktop.get("state", ""), live=access.live, paused=paused,
                receipt=recent[0] if recent else None, recentCommands=recent, afterId=after, waiting=waiting,
                history=turns,
                jobs=[card(row) for row in rows], memory=psutil.virtual_memory().percent,
                free=round(psutil.disk_usage(config.BASE).free / 2**30))


def _validate_file(name, data):
    from . import uploads

    ext = Path(uploads.safe_name(name)).suffix.lower()
    if ext not in INPUTS or not isinstance(data, bytes) or not 0 < len(data) <= UPLOAD:
        raise Problem("Подойдут JPG, PNG, WebP, PDF, TXT, MD, CSV, TSV, JSON, DOCX, XLSX или PPTX до 12 МиБ.")
    if ext in IMAGE:
        try:
            with Image.open(io.BytesIO(data), formats=[IMAGE[ext]]) as pic:
                if pic.width * pic.height > 40_000_000:
                    raise Problem("Слишком большое фото. Уменьши его до 40 Мп.")
                if getattr(pic, "is_animated", False):
                    raise Problem("Выбери изображение без анимации.")
                pic.verify()
            with Image.open(io.BytesIO(data), formats=[IMAGE[ext]]) as pic:
                pic.load()
        except Problem:
            raise
        except (OSError, ValueError, SyntaxError, Image.DecompressionBombError):
            raise Problem("Не удалось прочитать фото.") from None
    elif ext == ".pdf":
        if not re.match(rb"%PDF-\d\.\d", data) or b"%%EOF" not in data[-4096:]:
            raise Problem("Выбери исправный PDF.")
    elif ext in uploads.OFFICE:
        uploads.office(data, ext)
    else:
        try:
            if b"\x00" in data:
                raise Problem("Нужен текст в UTF-8.")
            text = data.decode("utf-8-sig")
        except UnicodeDecodeError:
            raise Problem("Нужен текст в UTF-8.") from None
        if ext == ".json":
            def invalid_number(_):
                raise ValueError
            try:
                json.loads(text, parse_constant=invalid_number)
            except (ValueError, RecursionError):
                raise Problem("Проверь синтаксис JSON.") from None
    return ext


def _save(folder, name, data):
    import os
    from contextlib import suppress
    from era import desktop_files
    from . import uploads

    uploads.checked_dir(folder)
    if uploads.safe_name(name) != name:
        raise Problem("Проверь имя вложения.")
    path = folder / name
    with desktop_files._open_file(path, "x+b") as stream:
        info = os.fstat(stream.fileno())
        try:
            uploads.checked_dir(folder)
            if not os.path.samestat(info, path.lstat()) or job_results.linked(path):
                raise Problem("Не удалось безопасно записать файл.")
            stream.write(data)
            stream.flush()
            final = path.lstat()
            if (not os.path.samestat(info, final) or final.st_nlink != 1
                    or final.st_size != len(data) or job_results.linked(path)):
                raise Problem("Вложение изменилось во время передачи.")
        except BaseException:
            stream.close()
            with suppress(OSError, ValueError, RuntimeError):
                uploads.checked_dir(folder)
                if os.path.samestat(info, path.lstat()) and not job_results.linked(path):
                    path.unlink()
            raise
    return path


def _create_task(store, prompt, files, options, originals=()):
    """Commit a job only after its working copies are complete and verified."""
    from . import uploads

    meta = dict(options.get("meta") or {}, phone=True)
    root = Path(config.workdir())
    folder = Path(jobs.normalize_cwd(options["cwd"])) if files and options.get("cwd") else None
    if folder and (folder == root or folder.is_relative_to(root / "phone-input")):
        folder = None
    with uploads.staged(files, chat=False, token=secrets.token_hex(8), save=_save, parent=folder) as paths:
        if paths:
            cwd = folder or paths[0].parent.parent
            options = dict(options, cwd=str(cwd))
            names = [p.relative_to(cwd).as_posix() for p in paths]
            meta["phone_inputs"] = [dict(name=name, path=path, size=len(data))
                                    for (name, data), path in zip(files, names)]
            if originals:
                tail = _MARKER + "; ".join(map(str, originals)) + "]"
                prompt = "" if prompt == tail.strip() else prompt.removesuffix(tail).strip()
                for old, new in zip(originals, names):
                    prompt = prompt.replace(str(old), new).replace(old.as_posix(), new)
            if not prompt:
                raise Problem("Напиши, что сделать с вложением.")
            prompt += _MARKER + "; ".join(names) + "]"
        return store.create(prompt, **dict(options, meta=meta))


def _pinned_files(inputs):
    """Only host-issued receipts from the current turn may become task inputs."""
    from . import deliveries, uploads

    brain, receipts, count, incoming = inputs
    if not receipts or len(receipts) != count or count > uploads.MAX_FILES:
        raise Problem("Не удалось подтвердить все вложения. Прикрепи их к задаче ещё раз.")
    if jobs.api_target({"brain": brain}) != jobs.api_target():
        raise Problem("Модель изменилась. Проверь получателя перед передачей вложений.")
    originals, files = [], []
    try:
        for item in receipts:
            path, stream = deliveries.open_verified(brain, item["id"], incoming=incoming)
            with stream:
                if not incoming and not path.is_relative_to(Path(config.workdir()) / "phone-edits"):
                    raise ValueError
                originals.append(path)
                files.append((path.name, stream.read(UPLOAD + 1)))
    except (ValueError, OSError, KeyError):
        raise Problem("Вложение недоступно или изменилось. Отправь актуальный файл.") from None
    return originals, uploads.batch(files, _validate_file, UPLOAD)


def edit_copies(inputs):
    """An editing turn gets its own writable files, separate from the original receipt."""
    from . import uploads

    _, files = _pinned_files(inputs)
    with uploads.staged(files, chat=True, editable=True, token=secrets.token_hex(8), save=_save) as paths:
        return [str(p) for p in paths]


def handoff(store, prompt, inputs, options):
    """Pass only the pinned attachments from this turn, never a model-supplied source path."""
    originals, files = _pinned_files(inputs)
    return _create_task(store, prompt, files, options, originals)


def _run(key, payload, files, live):
    from . import uploads

    action = payload.get("action")
    text = payload.get("text", "")
    if not isinstance(text, str) or len(text) > 12000:
        raise Problem("Проверь длину сообщения. Предел — 12 000 знаков.")
    text = text.strip()
    if action in ("chat", "holdNew", "startNew", "answer") and not text:
        raise Problem("Напиши сообщение.")
    if action != "holdNew" and not live:
        raise Problem("На компьютере включён режим просмотра.")
    with bridge.db() as conn:
        desktop = bridge.fresh(conn, "desktop")
        if action in ("startNew", "release", "answer", "resume") and conn.execute(
                "SELECT 1 FROM commands WHERE kind='model' AND result IN ('','sending') AND created>?",
                (time.time() - 8,)).fetchone():
            raise Problem("ПК принимает выбор модели. Дождись загрузки перед запуском задачи.")
    if action == "openDesktop":
        if desktop:
            return {"message": "Настольная Эра уже открыта."}
        if text or files or payload.get("confirmed") is not True:
            raise Problem("Подтверди запуск настольной Эры.")
        with bridge.db(write=True) as conn:
            if bridge.fresh(conn, "desktop"):
                raise Problem("Ожидаю запуска Эры. Экран обновится автоматически.")
            if bridge.starting(conn):
                raise Problem("Эра уже запускается. Подожди полминуты, экран обновится автоматически.")
            _launch_desktop()
            bridge.signal(conn, "launch", {})
        return {"message": "Эра запускается на ПК. Микрофон и озвучка компьютера отключены."}
    if action not in ("holdNew", "cancel", "hold") and not desktop:
        raise Problem("Сначала открой Эру на компьютере.")
    if action == "model":
        if (text or files or payload.get("target", "") != jobs.api_target()
                or set(payload) - {"action", "id", "backend", "modelVersion", "target", "confirmed", "text"}):
            raise Problem("Проверь выбранный профиль на телефоне.")
        try:
            name = models.validate(desktop, payload)
            with bridge.db(write=True) as conn:
                bridge.submit(conn, key, payload["id"], "model",
                              dict(backend=name, modelVersion=payload["modelVersion"]))
        except ValueError as exc:
            raise Problem(str(exc)) from None
        return {"message": "Передаю выбор на ПК…", "backend": name}
    if action in ("chat", "holdNew", "startNew", "release", "answer", "resume"):
        target = jobs.api_target()
        if target != payload.get("target", ""):
            raise Problem("Профиль модели изменился. Обнови данные на телефоне.")
        if target and action != "holdNew" and payload.get("confirmed") is not True:
            raise Problem("Подтверди отправку внешней модели.")
        if action != "holdNew":
            selection = desktop.get("models") or {}
            if selection.get("phase") == "loading":
                raise Problem("Модель ещё загружается. Дождись её запуска.")
            if "modelVersion" in payload and payload["modelVersion"] != selection.get("version"):
                raise Problem("Модель на ПК изменилась. Проверь выбор и повтори запрос.")
    if action not in ("chat", "holdNew", "startNew") and files:
        raise Problem("К этой команде нельзя приложить файл.")
    if action in ("chat", "stop"):
        msg = {"text": text, "provider": target if action == "chat" else ""}
        if action == "chat" and selection.get("version"):
            msg["modelVersion"] = selection["version"]
        if action=="chat" and not files:
            from era import voice_control
            intent = voice_control.command(text)
            if intent in ("all", "background"):
                raise Problem("Для остановки фоновой работы выбери нужную задачу в очереди.")
            if (intent == "current" and desktop.get("busy")
                    or intent and desktop.get("state") == "speaking" and not desktop.get("busy")):
                action = "stop"
        if action == "chat" and "afterId" in payload:
            parent = payload["afterId"]
            if (target or not isinstance(parent, str) or not re.fullmatch("[0-9a-f]{32}", parent)
                    or not payload.get("modelVersion") or not desktop.get("afterId")):
                raise Problem("Прочитай последний ответ и отправь сообщение в диалог.")
            msg["afterId"] = parent
            action = "follow"
        if action == "stop":
            msg["stopId"] = payload.get("stopId")
            if payload.get("waitingOnly") is True:
                msg["waitingOnly"] = True
        with uploads.staged(files, chat=True, token=secrets.token_hex(8), save=_save) as paths:
            if paths:
                msg["attachments"] = [str(path) for path in paths]
            try:
                with bridge.db(write=True) as conn:
                    bridge.submit(conn, key, payload["id"], action, msg)
            except ValueError as exc:
                raise Problem(str(exc)) from None
        if action=="stop":
            return {"message":"Убираю уточнение…" if msg.get("waitingOnly") else "Передаю команду остановки…",
                    "stopping":True}
        if action == "follow":
            return {"message":"Передаю уточнение…", "afterId":msg["afterId"]}
        return {"message":"Передаю в диалог…"}
    if action in ("holdNew", "startNew"):
        store = jobs.store()
        dispatch = jobqueue.options(store, {"hold": True})
        meta = {"dispatch": dispatch, "phone": True, "api_target": target}
        row = _create_task(store, text, files, dict(meta=meta, cwd=None))
        if action == "startNew":
            try:
                jobqueue.change(store, row["id"], "release")
            except (OSError, ValueError, sqlite3.Error):
                return {"job": row["id"], "message": "Задача создана. Проверь её состояние в очереди ПК."}
        return {"job": row["id"], "message": "В очереди ПК" if action == "startNew" else "Отложена без запуска"}
    if action not in ("hold", "release", "cancel", "answer", "resume"):
        raise Problem("Неизвестное действие.")
    row = _job(str(payload.get("job") or ""))
    if row["meta"].get("project_run"):
        raise Problem("Открой проект в очереди и выбери действие для актуальной версии.")
    if action in ("release", "answer", "resume") and jobs.target_error(row["kind"], row["meta"], target):
        raise Problem("Сначала верни на ПК исходную модель этой задачи.")
    store = jobs.store()
    if action == "cancel":
        if row["status"] in jobs._TERMINAL or not store.request_cancel(row["id"]):
            raise Problem("Задача уже завершена.")
    elif action == "resume":
        if payload.get("continueConfirmed") is not True or text:
            raise Problem("Подтверди продолжение в карточке задачи.")
        try:
            jobqueue.resume_from_phone(store, row["id"], payload.get("resumeVersion"))
        except ValueError as exc:
            raise Problem(str(exc)) from None
        return {"message":"Продолжение поставлено в очередь на ПК."}
    elif action == "answer":
        version = payload.get("questionVersion")
        if not isinstance(version, str) or not version:
            raise Problem("Открой карточку задачи заново и проверь вопрос перед ответом.")
        scheduled = bool(row["meta"].get("dispatch"))
        if not scheduled and jobqueue.pause(store):
            raise Problem("Очередь на ПК приостановлена. Возобнови её перед ответом.")
        try:
            store.answer(row["id"], text, expected_question=version)
        except jobs.StaleQuestion as exc:
            raise Problem(str(exc)) from None
        if scheduled:
            return {"message": "Ответ сохранён. Задача ждёт в очереди." if jobqueue.pause(store)
                    else "Ответ передан. Задача вернулась в очередь."}
    else:
        jobqueue.change(store, row["id"], action)
    return {"message": "Команда принята"}


def perform(access, secret, payload, attachment=None):
    from . import uploads

    operation = payload.get("id")
    if not isinstance(operation, str) or not re.fullmatch(r"[0-9a-f]{32}", operation):
        raise Problem("Нет номера запроса.")
    with access.lock:
        state, key = access.check(secret)
        if state != "ok":
            raise Problem("Подключи телефон заново.")
        # Reserve before touching the main ledger, including across a lost HTTP response.
        with bridge.db(write=True) as conn:
            previous = conn.execute("SELECT result FROM receipts WHERE device=? AND id=?",
                                    (key, operation)).fetchone()
            if previous:
                if not previous[0]:
                    raise Problem("Запрос уже принят. Проверь историю и очередь.")
                return json.loads(previous[0])
            conn.execute("INSERT INTO receipts VALUES(?,?,?,?)", (key, operation, time.time(), ""))
        version = access.version
    try:
        # Decoding large files must not block the desktop's revoke or stop controls.
        files = uploads.batch(attachment, _validate_file, UPLOAD)
        with access.lock:
            if access.version != version or access.check(secret) != ("ok", key):
                raise Problem("Права доступа изменились. Проверь подключение телефона.")
            result = _run(key, payload, files, access.live)
    except (ValueError, OSError, sqlite3.Error) as exc:
        with bridge.db(write=True) as conn:
            conn.execute("DELETE FROM receipts WHERE device=? AND id=?", (key, operation))
        if isinstance(exc, Problem):
            raise
        raise Problem("Не удалось сохранить запрос на ПК. Проверь доступ и свободное место.") from None
    with bridge.db(write=True) as conn:
        conn.execute("UPDATE receipts SET result=? WHERE device=? AND id=?",
                     (json.dumps(result), key, operation))
    return result
