"""Small, path-free provenance hints for the owner. Never a legal clearance.

Only fixed identifiers leave the local receipt. No sidecar-supplied URLs, claims,
instructions or filenames can appear in an approval notice.
"""
from __future__ import annotations

import json
from contextlib import contextmanager
from contextvars import ContextVar
from pathlib import Path

from . import job_results

CATALOG = {
    "h3": ("MiniMax H3", "Лицензия ограничивает показ готовых видео в ЕС, Великобритании, США "
           "и Южной Корее. Перед мировым выпуском проверь отдельное разрешение.",
           "https://huggingface.co/MiniMaxAI/MiniMax-H3/blob/main/LICENSE"),
    "ideogram46": ("Ideogram 4.6", "Для малого бизнеса действует исключение при годовой выручке "
                   "ниже 1 млн долларов. Проверь условия раздела 2 и права на образцы.",
                   "https://ideogram.ai/legal/ideogram-4-6-non-commercial-model-agreement/"),
    "stable3": ("Stable Audio 3", "Для коммерческого применения модели проверь регистрацию, "
                "порог выручки и условия использования.",
                "https://stability.ai/community-license-agreement"),
    "ace15": ("ACE-Step 1.5", "Для модели указана MIT. Права на аудио, слова и исходники проверь отдельно.",
              "https://huggingface.co/ACE-Music/Ace-Step1.5"),
    "other": ("Другие материалы", "Происхождение части материалов не подтверждено. Проверь права на исходники.", ""),
}
_LABELS = {"minimax-h3-community": "h3", "ideogram-4.6-non-commercial": "ideogram46"}
_MODELS = {"MiniMax H3": "h3", "Эра · статичный фон": "h3", "ACE-Step 1.5": "ace15",
           "Stable Audio 3 small": "stable3", "Ideogram 4.6 dev": "ideogram46"}
_pinned = ContextVar("era_pinned_media_terms", default=None)


@contextmanager
def pinned(inputs):
    token = _pinned.set(inputs)
    try:
        yield
    finally:
        _pinned.reset(token)


def combine(*groups):
    keys = set()
    for group in groups:
        if isinstance(group, (tuple, set, list)):
            for item in group:
                keys.add(item if isinstance(item, str) and item in CATALOG else "other")
    return [k for k in CATALOG if k in keys]


def markers(data):
    if not isinstance(data, dict):
        return ["other"]
    model = data.get("model")
    terms = data.get("license")
    ident = terms.get("id") if isinstance(terms, dict) else None
    base = [_MODELS[model]] if isinstance(model, str) and model in _MODELS else []
    if isinstance(ident, str) and ident in _LABELS:
        base.append(_LABELS[ident])
    return combine(base, data.get("origins")) or ["other"]


def read(path, sha256):
    """Read a receipt only for a source whose bytes the caller already measured."""
    from . import run_media
    path = Path(path)
    if bound := (_pinned.get() or {}).get((path, sha256)):
        return combine(bound)
    if technical := run_media.technical(path):
        if technical.get("sha256") == sha256:
            return markers(technical)
    side = path.with_suffix(".gen.json")
    try:
        if (not side.is_file() or job_results.linked(side) or side.stat().st_nlink != 1
                or side.stat().st_size > 1024**2):
            return ["other"]
        value = json.loads(side.read_text("utf-8"))
        if (isinstance(value, dict) and value.get("sha256") == sha256
                and value.get("bytes", path.stat().st_size) == path.stat().st_size):
            return markers(value)
    except (ValueError, OSError, RecursionError):
        pass
    return ["other"]


def from_edit(edit):
    ignore = set()
    if edit.get("mix"):
        ignore.add(str(edit["timeline"].get("soundtrack") or ""))
    groups = []
    for ref, item in edit.get("sources", {}).items():
        if "@media/"+ref in ignore or Path(item["file"]).suffix.casefold() in (".srt", ".vtt", ".json"):
            continue
        groups.append(markers(item.get("take")))
    return combine(*groups)


def notes(keys):
    return [dict(name=CATALOG[k][0], text=CATALOG[k][1], url=CATALOG[k][2]) for k in combine(keys)]


def messages(keys):
    return [f"{n['name']} · {n['text']}" for n in notes(keys)]
