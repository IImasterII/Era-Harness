"""Evidence for a conditional *non-write*, separate from a successful write.

Verify which records were read and that the destination was left alone. The
interpretation of a contract or other document still belongs to the model.
"""
from __future__ import annotations

import os
import re
from pathlib import Path

from . import task_card

_CONDITION = re.compile(r"\b(?:если|только при|лишь при|при наличии|при отсутствии|в случае)\b", re.I)
_NO_WRITE = re.compile(
    r"\b(?:не\s+(?:(?:был[аои]?|буду|будет|стал[аи]?|следует|нужно|могу|пришлось)\s+){0,2}"
    r"(?:созда\w*|запис\w*|сохран\w*|формир\w*|меня\w*|трога\w*|выпис\w*|"
    r"заполн\w*|дела\w*|внос\w*)|"
    r"(?:без|отказ\w* от)\s+(?:записи|сохранения|создания)|"
    r"(?:запись|сохранение|действие|создание)\s+пропущ\w*)\b", re.I)
_ABSENCE = re.compile(
    r"\b(?:нет|только|лишь|отсутств\w*|без|не хватает|требуется|нужен|нужна|нужны|"
    r"не\s+(?:обнаруж\w*|наш\w*|содерж\w*|получ\w*|подтверж\w*|найден\w*|"
    r"представл\w*|выполн\w*|соблюд\w*|подпис\w*|встрет\w*))\b", re.I)
# Do not let a negated sentence or a question excuse a positive mutation claim elsewhere.
_CLAIM = re.compile(
    r"(?<!не )(?<!не был )(?<!не была )(?<!не было )\b(?:"
    r"создал[аи]?|создан[аоы]?|записал[аи]?|записан[аоы]?|сохранил[аи]?|сохран[её]н[аоы]?|"
    r"выписал[аи]?|выписан[аоы]?|изменил[аи]?|измен[её]н[аоы]?|обновил[аи]?|обновл[её]н[аоы]?|"
    r"отправил[аи]?|отправлен[аоы]?|загрузил[аи]?|загружен[аоы]?|перезаписал[аи]?|"
    r"удалил[аи]?|удал[её]н[аоы]?|вн[её]с(?:ли|ла)?|заполнил[аи]?|"
    r"файл\s+готов|всё\s+готово|готово|сделано|выполнено|сохраню|создам|запишу)\b", re.I)
_FOLDER = re.compile(r"\b(?:в|из)\s+(?:папк[еи]|каталог[еа])\s+"
                     r"(?:[«\"\x60]([^»\"\x60]{1,150})[»\"\x60]|([\w.\\/-]+))", re.I)
_RELEVANT = {".txt", ".md", ".pdf", ".doc", ".docx", ".xls", ".xlsx", ".xlsm", ".csv",
             ".tsv", ".json", ".yaml", ".ini", ".rtf", ".odt", ".jpeg", ".jpg", ".png"}


def requested(text):
    return bool(_CONDITION.search(text))


def claim(text):
    # A direct quotation of a record about a pending signature is an observation.
    # Only suppress that specific passive state, never a claim about the output.
    prose = re.sub(r"(?i)\bотправлено\s+на\s+(?:подпись|подписание)\b", "", text)
    return bool(_CLAIM.search(prose))


def _criterion(card):
    if card:
        return next((c for c in card.criteria if isinstance(c.get("condition"), dict)), None)


def _version(root, key):
    if key is None:
        return None
    try:
        base = Path(root).resolve(strict=True)
        path = base / key
        if path.resolve() != path or not path.is_relative_to(base):
            return None
        if not os.path.lexists(path):
            return "absent"
        return task_card._digest(root, key)
    except (ValueError, OSError, RuntimeError):
        return None


def begin(card, root):
    criterion = _criterion(card)
    if not criterion:
        return False
    state = criterion["condition"]
    if "before" not in state:
        state["before"] = _version(root, task_card._key(criterion["target"], root))
        state["reads"] = {}
    return True


def observe(card, root, name, args, body, error):
    criterion = _criterion(card)
    if not criterion:
        return False
    state = criterion["condition"]
    if (not error and name in {"fs_list", "list_files", "fs_glob"} and not state.get("attempted")
            and len(card.inputs) == 1 and re.search(r"\bрабоч\w+ папк\w*\b", card.request, re.I)
            and _NO_WRITE.search(card.request) and not state.get("reads")):
        key = task_card._key(card.inputs[0], root)
        raw = str(args.get("path") or "").strip().strip('"')
        folder = Path(root) / (raw or ".")
        workspace = (name != "list_files" or args.get("scope") == "workspace"
                     or args.get("scope") is None and bool(raw))
        if (key and len(key.parts) == 1 and not key.name.startswith(".")
                and key != task_card._key(criterion["target"], root)
                and workspace and folder == Path(root) and "Проверена часть папок" not in body):
            state["lookup"] = key.name
            return True
    if name in task_card.WRITE_TOOLS or name in {"job_start", "bash", "ui_batch", "ui_key",
                                                  "ui_click", "run_publish", "desktop_files"}:
        if name == "desktop_files" and args.get("action") in ("read", "list"):
            return False
        state["attempted"] = True
        if criterion["status"] == "skipped":
            criterion["status"] = "pending"
        return True
    if (error or name not in ("fs_read", "doc_read", "image_inspect")
            or args.get("start_line") is not None or "…(обрезано на " in body):
        return False
    key = task_card._key(str(args.get("path") or ""), root)
    if key is None or key == task_card._key(criterion["target"], root):
        return False
    current = _version(root, key)
    if current and current != "absent":
        state.pop("lookup", None)
        state.setdefault("reads", {})[str(key)] = current
        return True
    return False


def valid(criterion, root):
    state = criterion["condition"]
    if state.get("attempted") or not state.get("before"):
        return False
    if _version(root, task_card._key(criterion["target"], root)) != state["before"]:
        return False
    if not state.get("reads"):
        return bool(state.get("lookup") and _absent(root, state["lookup"]))
    checked = {task_card._key(k, root): v for k, v in state["reads"].items()}
    if not all(digest and _version(root, path) == digest for path, digest in checked.items()):
        return False
    if folder := state.get("folder"):
        try:
            base = Path(root).resolve(strict=True)
            key = task_card._key(folder, root)
            if not key or (base / key).resolve() != base / key:
                return False
            inputs = {p.relative_to(base) for p in (base / key).iterdir()
                      if p.suffix.lower() in _RELEVANT and p.is_file()}
            if not inputs or not inputs.issubset(checked):
                return False
        except (OSError, ValueError, RuntimeError):
            return False
    return True


def _absent(root, filename):
    """Never treat a failed, truncated or unrelated listing as proof of absence."""
    from era.file_listing import listing
    try:
        key = task_card._key(filename, root)
        if not key or len(key.parts) != 1 or _version(root, key) != "absent":
            return False
        page = listing(Path(root), dict(pattern=key.name, recursive=True), desktop=False)
        return not page["matches"] and not page.get("partial")
    except (OSError, RuntimeError, ValueError):
        return False


def missing_input(card, root):
    """Describe an independently checked blocker instead of a generic failed-write message."""
    criterion = _criterion(card)
    if not criterion or not (name := criterion["condition"].get("lookup")):
        return ""
    if not valid(criterion, root):
        return ""
    return f"В рабочей папке не удалось найти «{name}». Прикрепи файл или уточни путь."


def skip(card, root, reply):
    """Accept an explanation with real read evidence and no claim of a write."""
    criterion = _criterion(card)
    if not criterion or claim(reply) or not _ABSENCE.search(reply):
        return False
    if not _NO_WRITE.search(reply) and not re.search(
            r"\b(?:не найден\w*|отсутств\w*|не хватает|только|нет)\b", reply, re.I):
        return False
    if any(c["type"] == "read" and c["status"] != "done" for c in card.criteria):
        return False
    if folder := _FOLDER.search(card.request):
        criterion["condition"]["folder"] = (folder[1] or folder[2]).rstrip(".")
    if not valid(criterion, root):
        return False
    criterion["status"] = "skipped"
    return True
