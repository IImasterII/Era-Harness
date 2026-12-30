"""Lossless workspace text operations. A model selects lines, never retypes them."""
from __future__ import annotations

import hashlib
import json
import re
from pathlib import Path

from . import desktop_files, runtime

_LIMIT = 16 << 20


class Rejected(str):
    """Local validation rejected the request before publication was possible."""


_COPY_PATH = re.compile(r"(?<![\w.:/\\-])(?:[\w.-]+[/\\])*[\w.-]+\.(?:txt|md|tsv|csv|ini)\b", re.I)


def read(path):
    if path.stat().st_size > _LIMIT or not path.is_file() or path.is_symlink():
        raise ValueError("Для построчной операции нужен текстовый файл до 16 МиБ")
    with path.open("rb") as file:
        raw = file.read(_LIMIT + 1)
    if len(raw) > _LIMIT:
        raise ValueError("Файл вырос во время чтения")
    return raw


def lines(raw, *, first_line=1, last_line=None, reverse=False, heading="keep", utf8=False):
    codec = desktop_files.text_codec(raw)
    source = raw.decode(codec)
    bom = source.startswith("\ufeff")
    if bom:
        source = source[1:]
    if source.count("\n") + source.count("\r") > 500_000:
        raise ValueError("Слишком много строк для перестановки в памяти")
    rows = source.splitlines(keepends=True)
    end = len(rows) if last_line is None else last_line
    if type(first_line) is not int or type(end) is not int or not 1 <= first_line <= end <= len(rows):
        raise ValueError(f"Выбери существующие строки. В исходнике их {len(rows)}")
    rows = rows[first_line - 1:end]
    if heading == "drop":
        rows = rows[1:]
    elif heading == "strip":
        rows[0], changed = re.subn(r"^ {0,3}#{1,6}[ \t]+", "", rows[0], count=1)
        if not changed:
            raise ValueError("В начале диапазона нет заголовка Markdown")
    elif heading != "keep":
        raise ValueError("Неизвестная операция с заголовком")
    if not rows:
        raise ValueError("После выбора нет строк")
    if reverse:
        bodies = [row.rstrip("\r\n") for row in rows]
        rows = [body + item[len(plain):] for body, item, plain in zip(reversed(bodies), rows, bodies)]
    result = "".join(rows)
    if not utf8 and bom:
        result = "\ufeff" + result
    return result.encode("utf-8" if utf8 else codec)


def operation(root, args):
    from .workspace import _resolve
    src = Path(_resolve(args.get("source"), root, must_exist=True))
    dst = Path(_resolve(args.get("path"), root))
    if src == dst or not src.is_file():
        raise ValueError("Нужны исходный файл и отдельный путь копии")
    data = read(src)
    payload = lines(data, **{k: args[k] for k in
                            ("first_line", "last_line", "reverse", "heading", "utf8") if k in args})
    return src, dst, payload


def transform(root, args):
    from .workspace import _atomic_write
    try:
        src, dst, payload = operation(root, args)
    except (OSError, ValueError, TypeError) as error:
        return Rejected(f"ошибка: {error}")
    try:
        runtime.checkpoint()
        _atomic_write(dst, payload, root, create_only=True)
        return json.dumps(dict(ok=True, path=str(dst), source=src.name, bytes=len(payload),
                               sha256=hashlib.sha256(payload).hexdigest()), ensure_ascii=False)
    except ValueError as error:
        return Rejected(f"ошибка: {error}")
    except OSError as error:
        return f"ошибка: {error}"


def bind(card, root):
    """Recognize only an explicit, deterministic copy with a single named source."""
    if not card:
        return
    request = card.request
    if not re.search(r"как есть|без изменени|дословно|точно|побайтно", request, re.I):
        return
    if re.search(r"переведи|добавь|сократи|сокращая|исправь|отредактируй|замени|поправь|допиши", request, re.I):
        return
    from . import task_card
    criterion = next((c for c in card.criteria if c["type"] == "write" and c.get("target")
                      and "condition" not in c and not c.get("desktop_required")), None)
    if not criterion:
        return
    paths = list(dict.fromkeys(m.group(0) for m in _COPY_PATH.finditer(request)))
    if len(paths) != 2 or criterion["target"] != paths[1]:
        return
    if re.search(r"без (?:первой строки|заголовка)", request, re.I):
        mode = "drop"
    elif re.search(r"без (?:символов )?(?:разметки|знаков) заголовка", request, re.I):
        mode = "strip"
    elif re.search(r"(?:побайтно|дословн\w* копи\w*|копи\w+ без изменени)", request, re.I):
        mode = "keep"
    else:
        return
    try:
        from . import job_results
        key = task_card._key(paths[0], root)
        if not key:
            return
        src = job_results.file_inside(Path(root).resolve(strict=True), key)
        if not src.is_relative_to(Path(root).resolve()) or src.stat().st_nlink != 1:
            return
        data = read(src)
        if mode == "drop" and (data.startswith(b"\n") or data.startswith(b"\r")):
            return
        payload = lines(data, heading=mode, utf8=bool(re.search(r"utf-?8", request, re.I)))
        criterion["literal"] = dict(source=str(key), mode=mode, before=hashlib.sha256(data).hexdigest(),
                                    expected=hashlib.sha256(payload).hexdigest())
    except (ValueError, OSError, RuntimeError):
        return


def check_write(card, root, name, args):
    from . import task_card
    if not card or name not in {"fs_write", "fs_copy_lines", "fs_edit", "fs_append"}:
        return None
    for c in card.criteria:
        proof = c.get("literal")
        if not proof:
            continue
        target = task_card._destination(name, args, root)
        if target == Path(proof["source"]):
            return "Сохрани исходный файл без изменений."
        if target != task_card._key(c["target"], root):
            continue
        if name == "fs_write":
            payload = str(args.get("content") or "").encode()
        elif name == "fs_copy_lines":
            _, _, payload = operation(root, args)
        else:
            return "Для точного переноса нужен один проверенный вызов без промежуточных правок."
        if (hashlib.sha256(payload).hexdigest() != proof["expected"]
                or task_card._digest(root, Path(proof["source"])) != proof["before"]):
            return ("Запись отклонена до изменения файла. Текст расходится с исходником. "
                    "Перечитай источник или перенеси строки через fs_copy_lines с heading=" + proof["mode"])
    return None
