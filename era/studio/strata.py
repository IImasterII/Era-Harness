"""Ручки сервера Strata для управления видеопамятью: статус, выгрузка,
загрузка модели и запрос памяти через эластику.

Эра трогает только официальные ручки сервера; настройки запуска Strata не
меняются. Адрес и ключ — те же, что у модельного API (era.strata): ключ
подставляется в момент запроса (после перезапуска Strata он мог смениться).
Тело — JSON, без заголовка Origin (чужой Origin сервер отклоняет); у каждого
вызова свой таймаут — зависшая ручка не должна держать очередь на карту.
"""
from __future__ import annotations

import httpx

# быстрые ручки отвечают мгновенно; unload/load двигают модель, /v1/vram —
# целиком пересобирает сегмент эксперт-кэша (сервер сам сдаётся через 120 с —
# клиент должен пережить его молчание). Загрузка большой модели читает её с
# диска и заняла 42 с на живой пробе — потолок с запасом.
_FAST_TIMEOUT_S = 10.0
_UNLOAD_TIMEOUT_S = 60.0
_LOAD_TIMEOUT_S = 180.0
_VRAM_TIMEOUT_S = 130.0
_UNLOAD_MARGIN_S = 30.0   # поверх ?wait=: сервер ещё пишет ответ после ожидания


def base_url(cfg: dict) -> str:
    """Корень ручек: тот же хост и порт, что у brain.base_url, но без /v1."""
    from urllib.parse import urlsplit

    from era import strata as era_strata

    parts = urlsplit(str(cfg.get("base_url") or ""))
    host = parts.hostname or "127.0.0.1"
    return f"{parts.scheme or 'http'}://{host}:{era_strata.port(cfg)}"


def _call(cfg: dict, method: str, path: str, *, payload: dict | None = None,
          timeout_s: float = _FAST_TIMEOUT_S, transport=None) -> httpx.Response | None:
    """Один вызов ручки. None — сервер не ответил (сеть, таймаут).
    httpx сам ставит Content-Type: application/json и сам не шлёт Origin."""
    from era import strata as era_strata

    from era import backends

    if cfg.get("backend") == "api" or backends.is_basalt(cfg):
        return None
    kwargs: dict = {"timeout": timeout_s}
    if method.upper() in ("POST", "PUT"):
        kwargs["json"] = payload if payload is not None else {}  # тело всегда JSON
    try:
        with era_strata.client(cfg, transport=transport) as http:
            return http.request(method, base_url(cfg) + path, **kwargs)
    except httpx.HTTPError:
        return None


def _json(cfg: dict, method: str, path: str, *, payload: dict | None = None,
          timeout_s: float = _FAST_TIMEOUT_S, transport=None) -> dict | None:
    resp = _call(cfg, method, path, payload=payload, timeout_s=timeout_s,
                 transport=transport)
    if resp is None or resp.status_code != 200:
        return None
    try:
        data = resp.json()
    except ValueError:
        return None
    return data if isinstance(data, dict) else None


# ---------- статус ----------

def health(cfg: dict, *, transport=None) -> dict | None:
    """GET /health — без авторизации: {"status":"ok","loaded":…,"service":"strata"}.
    None — не ответил."""
    data = _json(cfg, "GET", "/health", transport=transport)
    return data


def status(cfg: dict, *, transport=None) -> dict | None:
    """Загружена ли модель, умеет ли движок эластику — и Strata ли это вообще.

    /v1/status (с ключом) даёт loaded и elastic; /health — резервный путь без
    ключа. Признак «это Strata» — поле service: чужому серверу (LM Studio)
    ручки памяти не отправляем, управлять памятью он всё равно не умеет.
    None — нет ответа или сервер не Strata."""
    data = _json(cfg, "GET", "/v1/status", transport=transport)
    if isinstance(data, dict) and data.get("service") == "strata":
        # признак эластики живёт в vram.elastic; верхний уровень бывает null
        vram = data.get("vram")
        nested = vram.get("elastic") if isinstance(vram, dict) else None
        top = data.get("elastic")
        flag = nested if isinstance(nested, bool) else (top if isinstance(top, bool) else None)
        return {"loaded": bool(data.get("loaded")),
                "elastic": bool(flag) if flag is not None else None,
                "strata": True}
    h = health(cfg, transport=transport)
    if isinstance(h, dict) and h.get("service") == "strata":
        loaded = h.get("loaded")
        return {"loaded": bool(loaded) if isinstance(loaded, bool) else None,
                "elastic": None,  # /health про эластику не рассказывает
                "strata": True}
    return None


# --- ----- модель и память ----------

def unload(cfg: dict, *, wait_s: int | None = None, transport=None) -> int | None:
    """POST /v1/unload — выгрузить модель с карты (разговор сохранится и
    восстановится при загрузке). wait_s — сервер сам ждёт конца текущего
    запроса (до 300 с) вместо мгновенного 409 «model_busy». HTTP-код;
    None — не ответил. 409 — не дождался сам: вызывающий повторит."""
    timeout = _UNLOAD_TIMEOUT_S if not wait_s else float(wait_s) + _UNLOAD_MARGIN_S
    params = f"?wait={int(wait_s)}" if wait_s else ""
    resp = _call(cfg, "POST", "/v1/unload" + params,
                 timeout_s=timeout, transport=transport)
    return None if resp is None else resp.status_code


def load(cfg: dict, *, transport=None) -> int | None:
    """POST /v1/load — вернуть модель на карту. HTTP-код; None — не ответил."""
    resp = _call(cfg, "POST", "/v1/load", timeout_s=_LOAD_TIMEOUT_S,
                 transport=transport)
    return None if resp is None else resp.status_code


def shrink(cfg: dict, reserve_mib: int, *, transport=None) -> int | None:
    """POST /v1/vram {"reserve_mib": N} — попросить у движка отдать память из
    эксперт-кэша (движок должен быть запущен с --vram-elastic). Возвращает
    vram_free_mib — сколько стало свободно; None — не ответил, не 200 или
    status ≠ "ok". Частичный успех — тоже 200 с "ok": сверять с reserve —
    забота вызывающего."""
    resp = _call(cfg, "POST", "/v1/vram",
                 payload={"reserve_mib": max(0, int(reserve_mib))},  # строго целое ≥ 0
                 timeout_s=_VRAM_TIMEOUT_S, transport=transport)
    if resp is None or resp.status_code != 200:
        return None
    try:
        data = resp.json()
    except ValueError:
        return None
    if not isinstance(data, dict) or data.get("status") != "ok":
        return None
    value = data.get("vram_free_mib")
    return int(value) if isinstance(value, (int, float)) else None


def release(cfg: dict, *, transport=None) -> bool:
    """POST /v1/vram {"reserve_mib": null} — вернуть зарезервированную память
    модели (она снова соберёт эксперт-кэш)."""
    resp = _call(cfg, "POST", "/v1/vram", payload={"reserve_mib": None},
                 timeout_s=_VRAM_TIMEOUT_S, transport=transport)
    return resp is not None and 200 <= resp.status_code < 300
