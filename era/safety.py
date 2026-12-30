"""Журнал действий Эры: ходы с инструментами и рискованные шаги — в data/actions.jsonl."""
from __future__ import annotations

import json
import time
from pathlib import Path

from era import config


def _audit_path() -> str:
    return config.path_in_data(
        config.load().get("safety", {}).get("audit_log", "actions.jsonl"))


def log_turn(text: str, reply: str, actions: list[str] | None = None) -> None:
    entry = {
        "ts": time.strftime("%Y-%m-%d %H:%M:%S"),
        "text": text,
        "actions": actions or [],
        "reply": reply[:500],
    }
    with open(_audit_path(), "a", encoding="utf-8") as f:
        f.write(json.dumps(entry, ensure_ascii=False) + "\n")


def log_action(tool: str, detail: str) -> None:
    """Аудит ДО исполнения рискованного действия."""
    entry = {
        "ts": time.strftime("%Y-%m-%d %H:%M:%S"),
        "action": tool,
        "detail": detail[:300],
    }
    with open(_audit_path(), "a", encoding="utf-8") as f:
        f.write(json.dumps(entry, ensure_ascii=False) + "\n")


def log_args(name: str, args):
    """Return a display copy. Never mask the values sent to the actual tool."""
    if name == "phone_send":
        return {"attachment": True}
    if name == "list_files" and isinstance(args, dict):
        return {"filtered": bool(args.get("pattern")), "recursive": args.get("recursive") is True,
                "page": bool(args.get("offset"))}
    if name in {"desktop_files", "browser"} and isinstance(args, dict):
        return {"action": args.get("action")}
    if name == "ui_batch" and isinstance(args, dict) and isinstance(args.get("steps"), list):
        args = dict(args, steps=[dict(step, text=f"<скрыто, {len(step['text'])} символов>")
                    if isinstance(step, dict) and isinstance(step.get("text"), str)
                    and step.get("op") == "type" else step for step in args.get("steps", [])])
    if name == "ui_type" and isinstance(args, dict):
        shown = dict(args)
        typed = shown.get("text")
        if isinstance(typed, str) and typed:
            shown["text"] = f"<скрыто, {len(typed)} символов>"
        args = shown
    return args


def log_result(name: str, result: str) -> str:
    """Keep action status without copying a window's contents into debug logs."""
    raw = str(result or "")
    if name == "phone_send":
        return "<ошибка передачи>" if raw.startswith("ошибка") else "<вложение на телефон>"
    if name == "list_files":
        return "<поиск файлов>" if not raw.startswith("ошибка") else "<ошибка поиска файлов>"
    if name == "desktop_files":
        try:
            state = json.loads(raw)
            if isinstance(state, dict):
                return json.dumps({k: state[k] for k in ("ok", "action", "bytes", "code", "matches", "partial")
                                   if k in state})
        except ValueError:
            pass
        return "<рабочий стол>"
    if name not in {"browser", "ui_read", "screen", "ui_type", "ui_click", "ui_wait",
                    "ui_key", "ui_scroll", "ui_batch", "ui_files", "ui_drag", "desktop_checkpoint"}:
        return raw
    try:
        state = json.loads(raw)
    except ValueError:
        return "<экран>"
    if not isinstance(state, dict):
        return "<экран>"
    keys = ("ок", "статус", "подтверждено", "выполнено", "выполнено_шагов",
            "до_выполнения", "повтор_заблокирован", "условие_выполнено", "строк", "символов")
    return json.dumps({key: state[key] for key in keys if key in state}, ensure_ascii=False)


def log_tool(name: str, args, result: str, dur: float, error: bool = False) -> None:
    """Подробный журнал вызовов без введённых значений и содержимого окна."""
    entry = {
        "ts": time.strftime("%Y-%m-%d %H:%M:%S"),
        "tool": name,
        "args": str(log_args(name, args))[:400],
        "result": log_result(name, result)[:400],
        "sec": round(dur, 1),
        "error": error,
    }
    try:
        p = Path(config.path_in_data("logs", "tools.jsonl"))
        p.parent.mkdir(parents=True, exist_ok=True)
        with open(p, "a", encoding="utf-8") as f:
            f.write(json.dumps(entry, ensure_ascii=False) + "\n")
    except Exception:  # noqa: BLE001 — логирование не должно ломать ход
        pass
