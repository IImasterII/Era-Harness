"""Рабочие каталоги Эры не растут вечно.

Кэш TTS (~900 КБ на фразу), архив записей, журналы инструментов и спилл
команд за месяц разрастаются на сотни мегабайт. tidy() подрезает их до
разумных буферов: достаточно для диагностики (записи голоса, последние
журналы), мусора не копится. Вызывается фоновым потоком при старте
голосового цикла.
"""
from __future__ import annotations

import os
import time
from pathlib import Path


def _trim_dir(folder: Path, keep: int, pattern: str = "*") -> int:
    """Оставить в папке самые свежие `keep` файлов. Возвращает число удалённых."""
    try:
        files = [p for p in folder.glob(pattern) if p.is_file()]
    except OSError:
        return 0
    if len(files) <= keep:
        return 0
    files.sort(key=lambda p: p.stat().st_mtime, reverse=True)
    removed = 0
    for stale in files[keep:]:
        try:
            stale.unlink()
            removed += 1
        except OSError:
            pass
    return removed


def _trim_old(folder: Path, days: float, pattern: str = "*") -> int:
    """Удалить файлы старше `days`. Возвращает число удалённых."""
    cutoff = time.time() - days * 86400
    removed = 0
    try:
        files = list(folder.glob(pattern))
    except OSError:
        return 0
    for p in files:
        try:
            if p.is_file() and p.stat().st_mtime < cutoff:
                p.unlink()
                removed += 1
        except OSError:
            pass
    return removed


def _trim_log(path: Path, max_bytes: int, keep_lines: int) -> bool:
    """Подрезать журнал до последних строк, если перерос лимит."""
    try:
        if not path.is_file() or path.stat().st_size <= max_bytes:
            return False
        lines = path.read_text(encoding="utf-8",
                               errors="replace").splitlines(keepends=True)
        tmp = path.with_name(path.name + ".trim.tmp")
        tmp.write_text("".join(lines[-keep_lines:]), encoding="utf-8")
        os.replace(tmp, path)
        return True
    except OSError:
        return False


# (файл, лимит КБ, сколько строк держать при подрезке)
_LOGS = (("tools.jsonl", 2048, 3000),
         ("voice.log", 512, 2000),
         ("strata-start.log", 256, 800),
         ("actions.jsonl", 512, 2000))


def tidy() -> str:
    """Сжать рабочие каталоги. Возвращает отчёт одной строкой (для журнала)."""
    from era import config

    data = Path(config.DATA_DIR)
    cache = data / "cache"
    logs = data / "logs"
    parts: list[str] = []

    n = _trim_dir(cache / "tts", keep=15)          # ~1 МБ на фразу: 15 хватает
    if n:
        parts.append(f"кэш TTS −{n}")
    n = _trim_dir(cache / "phrases", keep=25)      # записи голоса для починки
    if n:
        parts.append(f"фразы −{n}")
    n = _trim_old(cache / "spill", days=7)         # выхлоп таймаутов команд
    if n:
        parts.append(f"спилл −{n}")
    browser = cache / "browser"
    if browser.is_dir():  # профили Chromium: только сами кэши, куки не трогаем
        for sub in browser.rglob("*"):
            if sub.is_dir() and sub.name.lower() in (
                    "cache", "cache_storage", "code cache", "gpucache",
                    "service worker"):
                m = _trim_old(sub, days=14, pattern="**/*")
                if m:
                    parts.append(f"браузер −{m}")
    n = _trim_old(cache, days=7, pattern="era_backup_*.zip")
    if n:
        parts.append(f"старые бэкапы −{n}")

    for name, kb, keep in _LOGS:
        if _trim_log(logs / name, kb * 1024, keep):
            parts.append(f"{name} подрезан")
    n = _trim_dir(logs / "jobs", keep=20, pattern="*.log")
    if n:
        parts.append(f"журналы задач −{n}")
    for _stale in (logs / "ui-smoke").glob("err*.log"):  # мусор смоук-тестов
        try:
            _stale.unlink()
        except OSError:
            pass
    n = _trim_old(logs / "turns", days=14, pattern="*.jsonl")
    if n:
        parts.append(f"старые ходы −{n}")

    return "; ".join(parts) or "чисто"


def tidy_background() -> None:
    """tidy() в фоновом потоке: старт панели не ждёт уборки."""
    import threading

    def work() -> None:
        try:
            report = tidy()
            if report != "чисто":
                print(f"[tidy] {report}", flush=True)
                from era.tlog import log as _tlog

                _tlog(f"tidy: {report}")
        except Exception as e:  # noqa: BLE001 — уборка не роняет запуск
            print(f"[tidy] не вышло: {e}", flush=True)

    threading.Thread(target=work, daemon=True, name="era-tidy").start()
