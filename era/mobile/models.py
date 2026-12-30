"""Phone selection is a request to the running desktop, never a second model host."""
from __future__ import annotations

import sqlite3
import time
from contextlib import closing
from pathlib import Path
from urllib.parse import urlsplit

import psutil

from era import backends, config, strata


def _flash_option(raw):
    """Check the underlying local launch profile without exposing it to a handset."""
    try:
        address = urlsplit(str(raw.get("base_url", "")))
        if (address.scheme not in ("http", "https") or address.username is not None
                or address.password is not None or address.query or address.fragment
                or not backends.local_strata(dict(raw, backend="flashnext"))
                or backends.PROFILES["flashnext"]["model"] not in str(raw.get("model", "")).lower()):
            return None
        if not raw.get("strata_config"):
            return {} if raw.get("strata_preset") and strata.cli() else None
        path = Path(raw["strata_config"])
        server = Path(raw.get("strata_server") or path.parent / "serve/server.py")
        if not server.is_file() or not Path(raw.get("strata_python") or "").is_file():
            return None
        data = strata._read(str(path))
        if not data:
            return None
        files = {Path(arg) for arg in data.get("args", []) if isinstance(arg, str)
                 and arg.lower().endswith(".gguf") and Path(arg).is_absolute()}
        if any(f.drive.startswith("\\") or not f.is_file() for f in files):
            return None
        size = sum(f.stat().st_size for f in files)
        if size > psutil.virtual_memory().total:
            return {"note": f"Файлы модели занимают {size / 2**30:.0f} ГиБ. ПК может замедлиться."}
        return {}
    except (OSError, ValueError, TypeError, KeyError):
        # A missing optional profile must not disable the remaining choices.
        return None


def choices() -> list[dict]:
    """Only fixed local profiles. In particular 'flashnext' can be a custom URL."""
    raw = config.configured_brain()
    names = ["qwen4"]
    if all(path.is_file() for path in backends.chonk_files()):
        names.append("mistral")
    flash = _flash_option(raw)
    if flash is not None:
        names.append("flashnext")
    if backends.basalt.installed(raw):
        names.extend(backends.basalt.CONTEXTS)
    rows = []
    for name in names:
        profile = backends.PROFILES[name]
        row = dict(id=name, title=profile["title"], engine=profile["engine"], vision=profile["vision"])
        if name == "flashnext":
            row.update(flash)
        if name == "mistral":
            row["note"] = "Контекст 128K"
        rows.append(row)
    return rows


def working() -> bool:
    """Check other workers, including jobs outside the phone's visible history."""
    from era import jobqueue

    path = Path(config.STATE_DIR) / "agent.sqlite3"
    if not path.is_file():
        return False
    with closing(sqlite3.connect(path.as_uri()+"?mode=ro", uri=True, timeout=.4)) as conn:
        conn.row_factory = sqlite3.Row
        return bool(conn.execute("SELECT 1 FROM jobs WHERE status='running' OR "
                                 "(status='queued' AND pid IS NOT NULL) LIMIT 1").fetchone()
                    or jobqueue.next_id(conn))


def reason(desktop: dict) -> str:
    if not desktop.get("models"):
        return "Открой обновлённую Эру на ПК."
    if desktop["models"].get("phase") == "loading":
        return "Подожди, пока загрузится модель."
    if desktop.get("in_call"):
        return "Заверши разговор, чтобы сменить модель."
    # "listening" is the idle state when the PC microphone is always on.
    if desktop.get("busy") or desktop.get("state") in ("speaking", "thinking"):
        return "Дождись окончания ответа или останови его."
    return ""


def validate(desktop: dict, request: dict) -> str:
    """Run on both sides of the short-lived command queue."""
    if problem := reason(desktop):
        raise ValueError(problem)
    state = desktop["models"]
    if (not state.get("version") or request.get("modelVersion") != state["version"]
            or state.get("id") != backends.active()):
        raise ValueError("Выбор модели уже изменился. Обнови экран.")
    name = request.get("backend")
    if not isinstance(name, str) or not any(name == row["id"] for row in choices()):
        raise ValueError("Этой локальной модели нет в списке ПК.")
    if working():
        raise ValueError("На ПК выполняется фоновая задача. Дождись её завершения.")
    return name


def issue(error) -> str:
    """Do not send exceptions, model paths, log lines or provider details to the phone."""
    text = str(error).casefold()
    if any(word in text for word in ("оперативной памяти", "свободно", "out of memory", "гиб")):
        return "На ПК не хватает памяти. Закрой тяжёлые программы или выбери другую модель."
    if any(word in text for word in ("порт", "владени", "освобод", "не удалось остановить", "отдельный basalt")):
        return "Сервер занят. Проверь запущенные модели на ПК."
    if "другую модель" in text or "вместо " in text:
        return "Сервер запустил другую модель. Проверь профиль на ПК."
    return "Модель не загрузилась. Повтори попытку или выбери другую."


def snapshot(owner) -> dict | None:
    selection = getattr(owner, "_model_selection", None)
    if not isinstance(selection, dict):
        return None
    state = dict(selection)
    started = state.pop("started", None)
    if backends.busy():
        state["phase"] = "loading"
    elif error := backends.error():
        state.update(phase="failed", message=issue(error))
    if state.get("phase") == "ready" and state.get("id") != owner.cfg["brain"]["backend"]:
        state.update(phase="failed", message="Профиль изменился. Выбери модель повторно.")
    if state.get("phase") == "loading" and started is not None:
        state["elapsed"] = max(0, int((time.monotonic() - started) // 5) * 5)
    return state
