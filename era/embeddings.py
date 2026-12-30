"""Локальные эмбеддинги для памяти и навыков (CPU, флаг memory.embeddings).

Модель intfloat/multilingual-e5-small (~470 МБ) крутится на CPU и не трогает
GPU-модель LM Studio — политика «одна загруженная модель» не нарушается.
Если модель не скачалась (сеть/диск) — вызовы тихо возвращают пустой результат,
и поиск остаётся текстовым, как прежде.
"""
from __future__ import annotations

import threading

import numpy as np

_MODEL_NAME = "intfloat/multilingual-e5-small"
_MODEL = None
_LOAD_LOCK = threading.Lock()
_STATE = {"tried": False, "ok": False, "error": ""}


def enabled() -> bool:
    """Флаг memory.embeddings из config.yaml (выкл по умолчанию)."""
    try:
        from era import config

        return bool(config.load().get("memory", {}).get("embeddings"))
    except Exception:  # noqa: BLE001 — битый конфиг не должен ломать поиск
        return False


def _load() -> bool:
    global _MODEL
    with _LOAD_LOCK:
        if _STATE["ok"]:
            return True
        if _STATE["tried"] and not _STATE["ok"]:
            return False  # уже пробовали и не вышло: не долбим сеть каждый ход
        _STATE["tried"] = True
        try:
            from sentence_transformers import SentenceTransformer

            m = SentenceTransformer(_MODEL_NAME, device="cpu",
                                    local_files_only=True)
            m.encode(["проверка"], normalize_embeddings=True)
            _MODEL = m
            _STATE.update(ok=True, error="")
            return True
        except Exception as e:  # noqa: BLE001 — семантика опциональна
            _STATE["error"] = f"{type(e).__name__}: {e}"[:200]
            return False


def warmup_background() -> None:
    """Предзагрузка в фоне: первая фраза не ждёт загрузки модели."""
    if not enabled():
        return
    threading.Thread(target=_load, daemon=True, name="era-embed").start()


def ready() -> bool:
    return _STATE["ok"] or (enabled() and _load())


def loaded() -> bool:
    """Готов ли локальный энкодер прямо сейчас, без запуска и ожидания загрузки."""
    return _STATE["ok"]


def status() -> str:
    if _STATE["ok"]:
        return "готова"
    if _STATE["error"]:
        return f"недоступна ({_STATE['error'][:120]})"
    return "не загружалась"


def embed(texts: list[str], kind: str = "passage") -> list[np.ndarray] | None:
    """Нормированные векторы текстов (kind: query|passage — у e5 свои префиксы).
    None — модель недоступна: вызывающий использует текстовый поиск."""
    if not texts or not ready():
        return None
    try:
        pref = "query: " if kind == "query" else "passage: "
        vecs = _MODEL.encode([pref + str(t)[:1500] for t in texts],
                             normalize_embeddings=True, show_progress_bar=False)
        return [np.asarray(v, dtype=np.float32) for v in vecs]
    except Exception:  # noqa: BLE001
        return None


def rank(query: str, items: list[str], top: int) -> list[int]:
    """Индексы top-N элементов по косинусу с запросом (векторы нормированы —
    косинус = скалярное произведение). [] — модель недоступна или нечего ранжировать."""
    if len(items) < 2 or not ready():
        return []
    q = embed([query], kind="query")
    if q is None:
        return []
    v = embed(items)
    if v is None:
        return []
    q0 = q[0]
    scored = sorted(range(len(items)), key=lambda i: -float(np.dot(q0, v[i])))
    return scored[:max(0, int(top))]
