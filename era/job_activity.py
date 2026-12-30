"""User-visible projection of a background job's journal."""
from __future__ import annotations

from era import jobs, session


_EVENT_TYPES = (
    "job/start", "job/resume", "job/end", "job/interrupted", "job/waiting_user",
    "step/renew", "work/resumed",
    "dsh/tool_call", "dsh/tool_result", "dsh/audit_result", "dsh/note",
    "plan", "assistant/message", "progress", "tool/result", "error",
    "review/pending", "review/verdict", "review/retry", "shift/slice",
    "shift/primary", "shift/expand", "shift/audit", "shift/audit_verdict", "shift/no_progress",
)
_TOOLS = {
    "pwsh": "PowerShell", "bash": "Командная строка", "read": "Чтение файла",
    "fs_read": "Чтение файла", "write": "Запись файла", "fs_write": "Запись файла",
    "edit": "Правка файла", "fs_edit": "Правка файла", "glob": "Поиск файлов",
    "grep": "Поиск по содержимому", "todo_write": "План", "ls": "Список файлов",
    "working_directory": "Рабочая папка", "web_search": "Поиск в интернете",
    "doc_read": "Чтение документа", "doc_create": "Создание документа",
    "doc_fill": "Заполнение документа", "list_files": "Поиск файлов",
    "fs_list": "Список файлов", "fs_glob": "Поиск файлов", "fs_grep": "Поиск по содержимому",
    "fs_append": "Дополнение файла", "fs_copy_lines": "Копирование строк",
    "calc": "Расчёт", "now": "Уточнение даты", "desktop_files": "Файлы компьютера",
    "research": "Сбор источников", "read_page": "Чтение страницы", "read_pages": "Чтение страниц",
    "job_start": "Постановка задачи", "job_status": "Проверка задачи", "plan": "План",
}
_LABELS = {
    "job/start": "Задача запущена", "job/resume": "Работа возобновлена",
    "job/interrupted": "Работа прервана", "job/waiting_user": "Вопрос пользователю",
    "review/pending": "Результат передан на приёмку", "review/retry": "Повтор приёмки после сбоя",
    "shift/primary": "Основной результат принят", "shift/expand": "Доработка принята",
    "shift/audit": "Дополнительная проверка",
    "shift/no_progress": "Проверка без новых наблюдений", "error": "Сбой",
}
_REVIEWS = {
    "pass": "принята", "fix": "нужны исправления", "ask": "нужен ответ",
    "retry": "временный сбой", "unverified": "результат не подтверждён",
}


def tool_label(name: str) -> str:
    return _TOOLS.get(name.split("__")[-1], name)


def progress_label(progress: str) -> str:
    if progress.startswith("Harness выполняет "):
        name = progress.removeprefix("Harness выполняет ")
        return "Выполняется · " + tool_label(name)
    name, separator, status = progress.partition(": ")
    if separator and status in {"готово", "сбой"} and tool_label(name) != name:
        return f"Последний результат · {tool_label(name)} · {status}"
    return progress


def _lines(items) -> str:
    return "\n".join(str(item) for item in items)


def _describe(event: dict) -> dict | None:
    kind, data = event["type"], event["data"]
    if not isinstance(data, dict):
        return None
    if kind == "tool/result" and data.get("native_mirror"):
        return None
    title, detail = _LABELS.get(kind, ""), ""
    tone = "neutral"
    if kind == "step/renew":
        title = "Работа продолжается"
        detail = (f"Выполнено шагов — {data.get('completed', 0)}. "
                  f"Новых результатов и проверок — {data.get('observations', 0)}. "
                  f"Следующая сверка на шаге {data.get('next_check', 0)}.")
    elif kind == "work/resumed":
        title = "Файлы сверены после паузы"
        detail = (f"Исходников — {data.get('inputs', 0)}, результатов — {data.get('outputs', 0)}. "
                  f"Изменилось после прошлой проверки — {data.get('changed', 0)}.")
        if data.get("changed"):
            tone = "warning"
    elif kind in {"tool/result", "dsh/tool_result", "dsh/audit_result", "dsh/tool_call"}:
        name = tool_label(str(data.get("name") or "Инструмент"))
        if kind == "dsh/tool_call":
            title, detail = f"Вызов · {name}", data.get("target", "")
        else:
            tone = "warning" if data.get("error") else "success"
            prefix = "Сбой" if data.get("error") else "Результат"
            title, detail = f"{prefix} · {name}", data.get("content", "")
    elif kind in {"assistant/message", "dsh/note"}:
        title, detail = "Комментарий агента", data.get("content", "")
        if not detail:
            return None
    elif kind == "progress":
        if data.get("done"):
            return None
        title = "Вызов · " + tool_label(str(data.get("tool") or "Инструмент"))
        detail = data.get("text", "")
    elif kind == "plan":
        title = "План обновлён"
        detail = _lines(f"{'✓' if item.get('status') == 'done' else '•'} {item.get('text', '')}"
                        for item in data.get("items", []) if isinstance(item, dict))
    elif kind in {"review/verdict", "shift/audit_verdict"}:
        status = data.get("status", "")
        stage = "Приёмка" if kind == "review/verdict" else "Дополнительная проверка"
        title = f"{stage} · {_REVIEWS.get(status, status)}"
        tone = "success" if status == "pass" else "warning"
        detail = _lines([*data.get("issues", []), *data.get("checks", [])])
    elif kind == "shift/slice":
        title = "Состояние этапа сохранено"
        detail = data.get("handoff", "")
    elif kind == "job/end":
        title = "Итог · " + jobs._STATUS_RU.get(data.get("status"), "завершение")
        detail = _lines(value for value in (data.get("error"), data.get("result")) if value)
    elif kind in {"shift/audit", "shift/primary", "shift/expand"}:
        tone = "warning" if data.get("defect") else "success"
        detail = data.get("reply", "")
    else:
        detail = (data.get("question") or data.get("message") or data.get("reason")
                  or _lines(data.get("issues", [])))
        if kind in {"error", "job/interrupted", "review/retry", "shift/no_progress"}:
            tone = "warning"
    return {"seq": event["seq"], "ts": event["ts"], "title": title,
            "detail": str(detail or "").strip()[:4500], "tone": tone}


def latest_check(session_id):
    """One recent checkpoint for a mobile detail view. Never export file paths or model notes."""
    rows, _ = session.store().event_page(session_id, ("step/renew", "work/resumed", "job/start", "job/resume"),
                                         limit=1)
    if not rows or rows[-1]["type"] not in {"step/renew", "work/resumed"}:
        return ""
    event = _describe(rows[-1])
    return event["detail"] if event else ""


def read(job_id: str, *, after: int | None = None, before: int | None = None) -> dict:
    job = jobs.store().get(job_id)
    store = session.store()
    page, more = store.event_page(job["session_id"], _EVENT_TYPES, after=after, before=before)
    metrics = store.job_metrics(job["session_id"])
    return {
        "job": {"id": job_id, "status": job["status"], "label": jobs._STATUS_RU[job["status"]],
                "progress": progress_label(job["progress"]), "prompt": job["prompt"], "plan": job["plan"],
                "error": job["error"], "limits": jobs.shift_limits(job),
                "min_minutes": job["meta"].get("min_minutes"), **metrics},
        "events": [entry for event in page if (entry := _describe(event)) is not None],
        "first": page[0]["seq"] if page else None,
        "last": page[-1]["seq"] if page else None,
        "more": more,
    }
