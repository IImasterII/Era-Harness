"""Журнал речевого тракта: data/logs/voice.log.

Сюда пишут латентности синтеза, недогрузы буфера плеера, отпечаток —
то, что раньше уходило только в консоль и терялось. Ротация простая:
файл больше 2 МБ — очищается при следующей записи.
"""
from __future__ import annotations

import time
import json
import threading

from era import config
_lock = threading.Lock()


def log(msg: str) -> None:
    try:
        from pathlib import Path

        p = Path(config.path_in_data("logs", "voice.log"))
        p.parent.mkdir(parents=True, exist_ok=True)
        with _lock:
            if p.exists() and p.stat().st_size > 2_000_000:
                p.replace(p.with_suffix(".previous.log"))
            with open(p, "a", encoding="utf-8") as f:
                f.write(time.strftime("%Y-%m-%d %H:%M:%S ") + msg + "\n")
    except Exception:  # noqa: BLE001 — журнал не должен ронять речь
        pass


def event(name: str, **fields) -> None:
    log(json.dumps({"event": name, **fields}, ensure_ascii=False, default=str))
