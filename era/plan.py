"""План задачи: чек-лист, который агент ведёт во время долгой работы.

План хранится в строке jobs.plan_json и дублируется событием plan в журнал
сессии. Он нужен и модели (не потерять шаг), и пользователю (прогресс 3/8).
"""
from __future__ import annotations

from era import jobs


def _normalize(items) -> list[dict]:
    out = []
    for item in items or []:
        if isinstance(item, str):
            out.append({"text": item.strip(), "check": "", "status": "pending"})
        elif isinstance(item, dict):
            out.append({"text": str(item.get("text") or "").strip(),
                        "check": str(item.get("check") or "").strip(),
                        "status": "pending"})
    return [x for x in out if x["text"]]


def format_plan(items: list[dict]) -> str:
    if not items:
        return "план пуст"
    marks = {"pending": "☐", "in_progress": "▶", "done": "✓", "failed": "✗"}
    lines = [f"{i}. {marks.get(x.get('status'), '☐')} {x.get('text', '')}"
             + (f" — проверка: {x['check']}" if x.get("check") else "")
             for i, x in enumerate(items, 1)]
    done = sum(1 for x in items if x.get("status") == "done")
    return f"план {done}/{len(items)}:\n" + "\n".join(lines)


def _get(job_id: str) -> list[dict]:
    return jobs.store().get(job_id).get("plan") or []


def _save(job_id: str, items: list[dict]) -> None:
    jobs.store().set_plan(job_id, items)
    try:
        from era.session import store as session_store

        sess = session_store().open(jobs.store().get(job_id)["session_id"])
        sess.plan(items)
    except Exception:  # noqa: BLE001 — журнал не важнее плана
        pass
    done = sum(1 for x in items if x.get("status") == "done")
    jobs.store().set_progress(job_id, f"план {done}/{len(items)}")


def plan_tool(job_id: str):
    from era.brain import Tool

    def run(args: dict) -> str:
        action = str(args.get("action") or "list").strip().lower()
        items = _get(job_id)
        if action == "set":
            if items:
                return ("ошибка: план уже существует; его этапы нельзя стереть "
                        "перепланированием. Для новых или уточняющих этапов "
                        "используй plan(add).\n" + format_plan(items))
            proposed = _normalize(args.get("items") or [])
            if not 3 <= len(proposed) <= 8:
                return "ошибка: план долгой задачи должен содержать 3–8 этапов"
            if any(not x.get("check") for x in proposed):
                return "ошибка: у каждого этапа должна быть конкретная проверка check"
            items = proposed
            _save(job_id, items)
            return format_plan(items)
        if action == "add":
            if not items:
                return "ошибка: сначала составь основной план через plan(set)"
            rows = args.get("items")
            if rows and (args.get("text") or args.get("check")):
                return "ошибка: выбери items или отдельные поля text и check"
            rows = rows or [args]
            if (not isinstance(rows, list) or not 1 <= len(rows) <= 8 or
                    not all(isinstance(row, dict) and all(
                        isinstance(row.get(k), str) and row[k].strip() for k in ("text", "check"))
                        for row in rows)):
                return "ошибка: план не менялся. Нужны text и check либо до восьми таких пунктов в items"
            more = _normalize(rows)
            if items[-len(more):] == more:
                return format_plan(items)
            items.extend(more)
            _save(job_id, items)
            return format_plan(items)
        if action in ("start", "done", "fail"):
            try:
                idx = int(args.get("index") or 0) - 1
            except (TypeError, ValueError):
                idx = -1
            if not 0 <= idx < len(items):
                return f"ошибка: нет пункта №{args.get('index')}; план:\n{format_plan(items)}"
            next_idx = next((i for i, x in enumerate(items)
                             if x.get("status") != "done"), len(items))
            if action in ("start", "done") and idx != next_idx:
                return (f"ошибка: этапы выполняются по порядку; следующий №{next_idx + 1}. "
                        + format_plan(items))
            evidence = str(args.get("evidence") or "").strip()
            if action == "done" and not evidence:
                return "ошибка: укажи evidence — что проверено и каким результатом"
            status = {"start": "in_progress", "done": "done", "fail": "failed"}[action]
            if status == "in_progress":
                for x in items:
                    if x.get("status") == "in_progress":
                        x["status"] = "pending"
            items[idx]["status"] = status
            if action == "done":
                items[idx]["evidence"] = evidence[:1000]
            _save(job_id, items)
            return format_plan(items)
        return format_plan(items)

    return Tool(
        "plan",
        "План долгой задачи. Сначала set: 3–8 этапов с конкретным результатом "
        "и проверкой каждого. Действия: set (items — список объектов text/check), add (такой же items или text/check), "
        "start/done/fail (index с 1), list. set только для первого плана; "
        "при перепланировании добавляй пункты через add, не стирая прежние. "
        "Для done обязательно evidence: "
        "какую проверку выполнил и что она показала. Этапы закрывай по порядку. "
        "Веди план с самого начала и отмечай "
        "пункты по мере выполнения — это защищает от потери шагов.",
        {"type": "object",
         "properties": {
             "action": {"type": "string",
                        "enum": ["set", "add", "start", "done", "fail", "list"]},
             "items": {"type": "array", "items": {"type": "object",
                       "properties": {"text": {"type": "string"},
                                      "check": {"type": "string"}},
                       "required": ["text", "check"]}},
             "text": {"type": "string"},
             "check": {"type": "string"},
             "index": {"type": "integer"},
             "evidence": {"type": "string"}},
         "required": ["action"]},
        run,
        # план — read-modify-write: параллельные вызовы в одном батче
        # затирали друг друга (done + start теряли один из статусов)
        exclusive=True)
