"""Independent grouped sums and comparison with a two-column export.

All field meanings and filters come from the caller. No formula evaluation.
Do not trust column order, row order, floating point conversion or file existence.
"""
from __future__ import annotations

import csv
import hashlib
import json
import re
from decimal import Decimal, InvalidOperation, localcontext
from pathlib import Path

from . import runtime
from .studio import assets


def versioned_summary(request):
    return bool(re.search(r"\.(?:csv|tsv)\b", request, re.I)
                and re.search(r"\b(?:версии?|верси[яюе]й?|редакци\w*)\b", request, re.I)
                and re.search(r"\b(?:сгрупп\w*|по кажд\w*|разбивк\w*|в разрезе)\b", request, re.I)
                and re.search(r"\b(?:расход\w*|трат\w*|итого|сумм\w*|посчита\w*)\b", request, re.I))


def _number(value, row):
    value = str(value).strip().replace("\u00a0", " ").replace("\u202f", " ")
    if " " in value and not re.fullmatch(r"[-+]?\d{1,3}(?: \d{3})+(?:[.,]\d+)?", value):
        raise ValueError(f"Неясный разделитель разрядов, строка {row}")
    raw = value.replace(" ", "").replace(",", ".")
    if not re.fullmatch(r"[-+]?\d{1,24}(?:\.\d{1,12})?", raw):
        raise ValueError(f"Нужно число без единиц измерения, строка {row}")
    try:
        return Decimal(raw)
    except InvalidOperation:
        raise ValueError(f"Недопустимое число, строка {row}") from None


def _key(value):
    return str(value if value is not None else "").strip()


def _text(amount):
    value = format(amount, "f")
    return (value.rstrip("0").rstrip(".") if "." in value else value) if amount else "0"


def _signature(lines):
    normalized = sorted((group, _text(value)) for group, value in lines)
    return hashlib.sha256(json.dumps(normalized, ensure_ascii=False).encode()).hexdigest()


def _field(names, key):
    matched = [j for j, name in enumerate(names) if name.casefold() == str(key).strip().casefold()]
    if len(matched) != 1:
        raise ValueError(f"Неизвестное или неоднозначное поле «{key}»")
    return matched[0]


def compute(names, rows, args):
    group = _field(names, args["group"])
    amount = _field(names, args["amount"])
    if amount == group:
        raise ValueError("Для группировки и суммы нужны разные поля")
    key_name, revision = args.get("key"), args.get("revision")
    if bool(key_name) != bool(revision):
        raise ValueError("Поля key и revision указываются вместе")
    checks = args.get("where") or []
    if not isinstance(checks, list) or len(checks) > 16:
        raise ValueError("where — список условий отбора по полям")
    filters = []
    for clause in checks:
        if not isinstance(clause, dict) or not isinstance(clause.get("values"), list) or not clause["values"]:
            raise ValueError("Каждое условие where требует field и непустой список values")
        filters.append((_field(names, clause["field"]), {_key(v).casefold() for v in clause["values"]}))
    sign = None
    if args.get("direction"):
        sign = _field(names, args["direction"])
        plus = {_key(v).casefold() for v in args.get("plus") or []}
        minus = {_key(v).casefold() for v in args.get("minus") or []}
        if not plus or not minus or plus & minus or "" in (plus | minus):
            raise ValueError("Перечисли непересекающиеся категории plus и minus для direction")
    elif args.get("plus") or args.get("minus"):
        raise ValueError("Списки знаков требуют поля direction")
    start = int(args.get("header", 1)) + 1
    entries = []
    for i, row in enumerate(rows, start):
        if not i % 512:
            runtime.checkpoint()
        if any(_key(v) for v in row):
            entries.append((i, row))
    if not entries:
        raise ValueError("Не нашёл исходных записей")
    latest = {}
    if revision:
        ident = _field(names, key_name)
        rev = _field(names, revision)
        if ident == rev:
            raise ValueError("Идентификатор и версия должны быть разными полями")
        ambiguous = set()
        for i, row in entries:
            key = _key(row[ident])
            if not key:
                raise ValueError(f"Пустой идентификатор, строка {i}")
            version = _number(row[rev], i)
            old = latest.get(key)
            if not old or old[0] < version:
                latest[key] = (version, i, row)
                ambiguous.discard(key)
            elif old[0] == version and row != old[2]:
                ambiguous.add(key)
        if ambiguous:
            raise ValueError("Есть разные строки с одной максимальной версией. Требуется уточнение.")
    batch = [(i, r) for _, i, r in latest.values()] if revision else entries
    totals = {}
    retained = 0
    with localcontext() as context:
        context.prec = 50
        for i, row in batch:
            if not i % 512:
                runtime.checkpoint()
            if not all(_key(row[j]).casefold() in allowed for j, allowed in filters):
                continue
            label = _key(row[group])
            if not label or len(label) > 256:
                raise ValueError(f"Пропущено или слишком длинно имя группы, строка {i}")
            number = _number(row[amount], i)
            if sign is not None:
                kind = _key(row[sign]).casefold()
                if kind not in plus | minus:
                    raise ValueError(f"Укажи знак для категории «{kind}», строка {i}")
                if number < 0:
                    raise ValueError("Найдена отрицательная сумма и отдельное поле знака. Уточни правило.")
                if kind in minus:
                    number = -number
            totals[label] = totals.get(label, Decimal()) + number
            retained += 1
            if len(totals) > 500:
                raise ValueError("Больше 500 групп, сузь отбор")
        if not totals:
            raise ValueError("После отбора нет строк. Проверь поля и значения.")
        total = sum(totals.values(), Decimal())
        ordered = sorted(totals.items(), key=lambda item: (-item[1], item[0]))
        return dict(rows=len(entries), superseded=len(entries) - len(batch),
                    filtered=len(batch) - retained, retained=retained, group_count=len(totals),
                    groups=[[key, _text(num)] for key, num in ordered[:100]], total=_text(total),
                    truncated=len(ordered) > 100, signature=_signature(totals.items()))


def read_export(path, expected, *, descending=False, total_required=False):
    if path.stat().st_size > 2 << 20:
        raise ValueError("Для сверки нужна двухколоночная сводка до 2 МиБ")
    with path.open(encoding="utf-8-sig", newline="") as stream:
        first = stream.readline()
        stream.seek(0)
        sep = "\t" if "\t" in first else ";" if ";" in first else ","
        reader = csv.reader(stream, delimiter=sep, strict=True)
        header = next(reader, ())
        if len(header) != 2 or any(not col.strip() for col in header):
            raise ValueError("В сводке нужны две колонки с заголовками")
        found, last = [], False
        for i, row in enumerate(reader, 2):
            if not row:
                continue
            if len(row) != 2 or not row[0].strip() or last:
                raise ValueError(f"Нарушена структура сводки, строка {i}")
            group = row[0].strip()
            value = _number(row[1], i)
            if len(found) == expected["group_count"] and group.casefold() in ("итого", "всего", "total"):
                if _text(value) != expected["total"]:
                    raise ValueError("Итоговая сумма расходится с расчётом по исходным строкам")
                last = True
            else:
                if descending and found and found[-1][1] < value:
                    raise ValueError("Группы в сводке идут не по убыванию суммы")
                found.append((group, value))
                if len(found) > 500:
                    raise ValueError("В сводке слишком много групп")
        if total_required and not last:
            raise ValueError("Нет итоговой строки")
        if len(found) != expected["group_count"] or _signature(found) != expected["signature"]:
            changes = {name for name, num in found if [name, _text(num)] not in expected.get("groups", [])}
            extra = " — " + ", ".join(sorted(changes)[:5]) if changes and not expected.get("truncated",True) else ""
            raise ValueError("Суммы по группам расходятся с исходными строками" + extra)


def reconcile(w, args):
    from .professions.analyst import read
    path = w.source(args["path"])
    if path.stat().st_size > 48 << 20:
        raise ValueError("Раздели исходник на части до 48 МиБ")
    digest = assets.digest(path)
    names, rows, _ = read(w, dict(args, path=str(path)))
    result = compute(names, rows, args)
    if digest != assets.digest(path):
        raise ValueError("Исходная таблица изменилась во время расчёта")
    result.update(source=str(path.relative_to(w.project) if w.job else path), source_sha256=digest)
    if args.get("output"):
        export = w.source(args["output"])
        if export == path or export.suffix.lower() not in (".csv", ".tsv"):
            raise ValueError("Для сверки нужен отдельный CSV или TSV")
        read_export(export, result, descending=args.get("descending") is True,
                    total_required=args.get("total_required") is True)
        result.update(checked=True, output_sha256=assets.digest(export))
    return result


def arm(card):
    """Only require the check for a narrow, explicitly versioned two-column request."""
    if not card or not versioned_summary(card.request):
        return
    if not re.search(r"\b(?:дв[ае]\s+(?:колонк|пол[яе]|столбц)|"
                     r"столбц[аы]\s+\w+\s+и\s+\w+|колонки\s+\w+\s+и\s+\w+)", card.request, re.I):
        return
    for c in card.criteria:
        if (c["type"] == "write" and not c.get("desktop_required")
                and str(c.get("target") or "").lower().endswith((".csv", ".tsv"))):
            c["reconcile"] = True
            c["text"] = f"сверить редакции data_reconcile и сохранить {c['target']}"
        elif c["type"] == "calc":
            c["text"] = "рассчитать через data_reconcile"


def bind(card, root, args, result):
    """Persist proof facts, not raw source rows, for a resumed task."""
    from .task_card import _key

    for c in card.criteria:
        if not c.get("reconcile"):
            continue
        try:
            record = json.loads(result)
            source = _key(record["source"], root)
            if not source or not (args.get("key") and args.get("revision")):
                continue
            if re.search(r"\b(?:статус\w*|после фильтраци\w*)\b", card.request, re.I) and not args.get("where"):
                continue
            if re.search(r"\bвозврат\w*\b.{0,25}\bвыч", card.request, re.I) and not args.get("minus"):
                continue
            c["table"] = {k: record[k] for k in ("signature", "total", "group_count", "source_sha256")}
            c["table"]["source"] = str(source)
            return True
        except (ValueError, KeyError, TypeError, AttributeError):
            return False
    return False


def issue(root, key, criterion, request):
    from .task_card import _key, _digest
    from .job_results import file_inside
    proof = criterion.get("table")
    if not proof:
        return "Сверь исходные строки через data_reconcile с учётом версий, фильтра и знаков"
    try:
        source = _key(proof["source"], root)
        if not source or _digest(root, source) != proof["source_sha256"]:
            return "Исходная таблица изменилась после расчёта"
        result = file_inside(Path(root).resolve(strict=True), key)
        read_export(result, proof, descending=bool(re.search(r"по убыванию", request, re.I)),
                    total_required=bool(re.search(r"строк\w*\s+[«\"\x60]?итого\b", request, re.I)))
    except (OSError, KeyError, csv.Error, UnicodeError):
        return "Не удалось сопоставить итог и исходную таблицу"
    except ValueError as exc:
        return str(exc)
    return ""
