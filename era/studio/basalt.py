"""Временная передача видеокарты от локального Basalt студии.

В Basalt 0.11 POST /pause закрывает приём новых запросов даже при HTTP 200
с unload=busy. Поэтому отмена ожидания тоже требует POST /wake. Он может
сам загрузить единственную модель. Если снял только паузу, нужен /v1/load.
"""
from __future__ import annotations

import time

import httpx

from era import backends, basalt as server, runtime
from era.studio import StudioBusy

_RETRY_S = 0.5


def _request(cfg: dict, path: str, *, body=None, timeout=5.0, transport=None) -> dict | None:
    if (not backends.is_basalt(cfg) or cfg.get("base_url") != server.URL + "/v1"
            or not server.owns(cfg)):
        return None
    key = cfg.get("api_key")
    headers = {"Authorization": f"Bearer {key}"} if key and path != "/health" else {}
    try:
        with httpx.Client(trust_env=False, timeout=timeout, transport=transport,
                          base_url=server.URL, headers=headers) as client:
            resp = client.get(path) if body is None else client.post(path, json=body)
            if resp.status_code == 409 and body is not None:
                return {"status": "busy"}
            if resp.status_code != 200:
                return None
            data = resp.json()
    except (httpx.HTTPError, ValueError):
        return None
    return data if isinstance(data, dict) else None


def status(cfg: dict, *, transport=None) -> dict | None:
    """Состояние сервера, без отправки ключа и без изменения модели."""
    data = _request(cfg, "/health", transport=transport)
    return data if data and data.get("service") == "basalt" else None


def _matches(cfg: dict, info: dict | None) -> bool:
    return bool(info and info.get("service") == "basalt"
                and info.get("model") == cfg.get("model")
                and isinstance(info.get("loaded"), bool))


def pause(cfg: dict, *, deadline: float, transport=None) -> bool | None:
    """True — вернуть модель в finally, None — сервер не трогали."""
    # /wake не сработает во время генерации. Сначала дождёмся текущего
    # запроса, пока барьер GPU не пускает новые запросы Эры.
    while True:
        runtime.checkpoint()
        left = deadline - time.monotonic()
        if left <= 0:
            raise StudioBusy("Basalt не успел закончить запрос и освободить видеокарту.")
        info = _request(cfg, "/v1/status", timeout=min(5.0, left), transport=transport)
        if not _matches(cfg, info) or info.get("paused") or info.get("external_sleep"):
            return None
        activity = info.get("activity") or {}
        if not isinstance(activity, dict):
            return None
        if not (info.get("loading") or activity.get("in_flight")):
            break
        runtime.sleep(min(left, _RETRY_S))

    # /wake на одиночном сервере вызывает ensure_loaded. Не открываем эту
    # пару операций, если модель уже была выгружена или спала.
    if not info["loaded"] or info.get("asleep"):
        return None
    runtime.checkpoint()
    attempted = False
    try:
        while True:
            left = deadline - time.monotonic()
            if left <= 0:
                raise StudioBusy("Basalt не успел освободить видеокарту.")
            attempted = True
            result = _request(cfg, "/pause", body={"unload": True},
                              timeout=min(60.0, left), transport=transport)
            if not result or result.get("status") != "paused":
                raise StudioBusy("Basalt не подтвердил приостановку запросов.")
            if result.get("unload") in ("unloaded", "not loaded"):
                return True
            if result.get("unload") != "busy":
                raise StudioBusy("Basalt не подтвердил выгрузку модели.")
            runtime.sleep(min(_RETRY_S, left))
    except BaseException:
        # Включая отмену и потерю HTTP-ответа после успешной выгрузки.
        if attempted and not restore(cfg, transport=transport):
            print("[studio] Не удалось снять паузу Basalt. Выберите модель заново.", flush=True)
        raise


def restore(cfg: dict, *, reload: bool = True, transport=None) -> bool:
    """Восстановление должно закончиться даже при отмене задачи студии."""
    if not reload:
        return True
    deadline = time.monotonic() + 30.0
    failures = 0
    awake = False
    while True:
        # При потере ответа /wake уже мог снять паузу, а /v1/load — вернуть
        # модель. Перед повтором смотрим фактическое состояние.
        info = status(cfg, transport=transport)
        if info is None:
            if failures >= 2 or not server.owns(cfg):
                return False
            failures += 1
        elif not _matches(cfg, info):
            return False
        elif info.get("paused"):
            if awake:
                return False  # после подтверждённого /wake это уже чужая пауза
            result = _request(cfg, "/wake", body={}, timeout=180.0, transport=transport)
            if result and result.get("status") == "awake":
                awake = True
                continue
            if result and result.get("status") != "busy":
                return False
            if not result:
                failures += 1
        elif info["loaded"] and not info.get("loading"):
            return True
        elif not info.get("loading"):
            awake = True
            result = _request(cfg, "/v1/load", body={"model": cfg["model"]},
                              timeout=180.0, transport=transport)
            if result and result.get("status") != "busy":
                return _matches(cfg, result) and result["loaded"]
            if result is None:
                state = status(cfg, transport=transport)
                return _matches(cfg, state) and state["loaded"] and not state.get("paused")
        if failures > 2 or time.monotonic() >= deadline:
            return False
        time.sleep(_RETRY_S)
