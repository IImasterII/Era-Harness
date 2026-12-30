"""Bounded desktop workflows: one model call, sequential actions, explicit postconditions."""
from __future__ import annotations

import json
import time

from era.runtime import Cancelled, checkpoint, time_budget


_FIELDS = {
    "click": {"target", "ref", "observation_id", "double", "expect", "timeout", "window", "region"},
    "type": {"text", "into", "ref", "observation_id", "replace", "window", "region"},
    "key": {"key", "expect", "timeout", "window"},
    "wait": {"text", "appear", "timeout", "window", "region", "state", "any_of"},
    "scroll": {"dy", "dx", "ref", "window", "region", "query", "after", "occurrence"},
    "files": {"action", "paths", "destination", "target", "window", "expect", "timeout"},
    "drag": {"source", "target", "window", "expect", "timeout", "region"},
    "focus": {"window"},
}


def _validate(steps):
    from era.brain import _guard_deny
    from era import mouse

    if not isinstance(steps, list) or not 1 <= len(steps) <= 12:
        raise ValueError("нужны от 1 до 12 шагов")
    for i, step in enumerate(steps):
        if not isinstance(step, dict) or step.get("op") not in _FIELDS:
            raise ValueError(f"шаг {i+1}: неизвестная операция")
        op = step["op"]
        extra = set(step) - _FIELDS[op] - {"op"}
        if extra:
            raise ValueError(f"шаг {i+1} ({op}): убери параметры {', '.join(sorted(extra))}. "
                             "Не передавай пустую область или значения по умолчанию.")
        for field in set(step) & {"target", "text", "into", "ref", "observation_id", "key", "window", "expect", "source", "destination", "action"}:
            if not isinstance(step[field], str) or not step[field].strip():
                raise ValueError(f"шаг {i+1}: {field} должен быть непустой строкой")
        if op == "click":
            if not step.get("target") and not step.get("ref"):
                raise ValueError(f"шаг {i+1}: нужна цель")
            denied = _guard_deny("ui_click", step)
            if denied:
                raise ValueError(denied)
        if op == "drag" and (not step.get("source") or not step.get("target") or not step.get("expect")):
            raise ValueError(f"шаг {i+1}: drag требует source, target и expect")
        if op == "focus" and not step.get("window"):
            raise ValueError(f"шаг {i+1}: focus требует window")
        if "region" in step:
            from era.geometry import region
            region(step["region"])
        if op == "files":
            from era.file_transfer import paths
            if step.get("action") not in {"copy","paste","transfer","attach","inspect"}:
                raise ValueError(f"шаг {i+1}: неизвестная файловая операция")
            if step["action"] not in {"paste", "inspect"}:
                paths(step.get("paths"))
            if step["action"] in {"paste", "transfer"}:
                from era.ui_file_guard import checked_destination
                if not step.get("destination"):
                    raise ValueError(f"шаг {i+1}: нужна папка destination")
                checked_destination(step["destination"])
            if step["action"] == "attach" and not step.get("target"):
                raise ValueError(f"шаг {i+1}: нужна кнопка target для диалога файлов")
        if op == "wait":
            from era.screen_flow import check_wait
            check_wait(step.get("state", "text"), step.get("any_of"))
            if not (step.get("text") or step.get("any_of")) and step.get("state", "text") == "text":
                raise ValueError(f"шаг {i+1}: для ожидания укажи text, any_of или состояние ready/stable.")
        if op == "type" and not step.get("text"):
            raise ValueError(f"шаг {i+1} ({op}): отсутствует text. Ни один шаг не выполнен. "
                             "Для ввода передай значение в text каждого поля или используй ui_type по одному полю.")
        if op == "type" and not step.get("into") and not step.get("ref"):
            raise ValueError(f"шаг {i+1}: для пакетного ввода нужно явно указать поле into/ref")
        if step.get("ref") and "@" not in step["ref"] and not step.get("observation_id"):
            raise ValueError(f"шаг {i+1}: ref требует observation_id")
        if op == "key":
            from era.keyboard import _KEYS
            parts = [mouse._KEY_ALIASES.get(p.strip().lower(), p.strip().lower())
                     for p in step.get("key", "").split("+")]
            if not 1 <= len(parts) <= 3 or any(p not in _KEYS for p in parts):
                raise ValueError(f"шаг {i+1}: неизвестная клавиша")
        if op == "scroll" and any(k in step for k in ("query", "after", "occurrence")):
            from era.ui_seek import arguments
            arguments(step)
        if op == "scroll" and "dx" in step and (
                type(step["dx"]) is not int or not 0 < abs(step["dx"]) <= 3000 or step.get("dy")
                or not (step.get("ref") or step.get("region"))):
            raise ValueError(f"шаг {i+1}: укажи ref или region и dx до 3000 по модулю без dy")
        if "dy" in step and (isinstance(step["dy"], bool) or not isinstance(step["dy"], int)
                              or abs(step["dy"]) > 3000):
            raise ValueError(f"шаг {i+1}: dy должен быть целым числом от -3000 до 3000")


def _steps(value):
    """Some model tool decoders emit defaults from unrelated step types."""
    if not isinstance(value, list):
        return value
    cleaned = []
    for raw in value:
        if isinstance(raw, dict) and raw.get("op") == "focus" and set(raw) == {"op", "target"}:
            raw = {"op": "focus", "window": raw["target"]}
        if not isinstance(raw, dict) or raw.get("op") not in ("type", "click"):
            cleaned.append(raw)
            continue
        from era.screen import normalize_control
        step = dict(normalize_control(raw, "ui_" + raw["op"]))
        # Empty file lists are decoder padding. Never discard a real path,
        # a supplied edit mode, or a crop for a search by name.
        defaults = {"paths": [], "dy": 0, "appear": True}
        defaults["replace" if step["op"] == "click" else "double"] = False
        if step.get("ref"):
            defaults["region"] = [0, 0, 0, 0]
        for key, default in defaults.items():
            if type(step.get(key)) is type(default) and step.get(key) == default:
                del step[key]
        cleaned.append(step)
    return cleaned


def _identity(item):
    return tuple(item.get(k) for k in ("runtime_id", "тип", "text", "x0", "y0", "x1", "y1"))


def _batch_targets(steps, hwnd):
    """Remember control identity only. Coordinates from a previous action are never reused."""
    from era import desktop

    targets = {}
    for i, step in enumerate(steps):
        if not i or not step.get("ref"):
            continue
        ref = step["ref"]
        token = ref.partition("@")[2] or step.get("observation_id")
        if step.get("observation_id", token) != token:
            raise ValueError("ref и observation_id относятся к разным наблюдениям")
        items = desktop.elements(token, hwnd=hwnd)
        item = next((el for el in items if el["ref"] == ref or
                     el["ref"].partition("@")[0] == ref), None)
        if (not hwnd or not item or not item.get("runtime_id") or item.get("защищено")
                or item.get("тип") not in {"Button", "Edit", "ComboBox", "RadioButton", "CheckBox"}):
            raise ValueError(f"шаг {i+1}: для нового действия нужен свежий ref. "
                             "Используй точное имя target или into.")
        targets[i] = _identity(item)
    return targets


def _refresh_step(step, identity, hwnd):
    from era import desktop, screen
    if screen._active_window_id() != hwnd:
        raise ValueError("Окно изменилось, запланированный элемент недоступен")
    state = json.loads(screen.read_window(mode="controls"))
    if not state.get("ок") or screen._active_window_id() != hwnd:
        raise ValueError("Не удалось подтвердить активное окно")
    items = desktop.elements(state["observation_id"], hwnd=hwnd)
    matches = [el for el in items if not el.get("защищено") and _identity(el) == identity]
    if len(matches) != 1:
        raise ValueError("Элемент изменился. Проверь новое состояние без повтора предыдущих шагов.")
    return {**step, "ref": matches[0]["ref"], "observation_id": state["observation_id"]}


def run(args):
    from era import desktop, mouse, screen

    try:
        steps = _steps(args.get("steps"))
        _validate(steps)  # Validate the whole request before any physical action.
        window = args.get("window")
        if window is not None:
            if not isinstance(window, str) or not window.strip():
                raise ValueError("Для всей серии нужен непустой заголовок окна.")
            if any(step.get("window", window) != window for step in steps):
                raise ValueError("Название окна серии отличается от окна шага. Уточни цель до запуска.")
            # Focus once then require the same foreground hwnd. A title match
            # must not silently re-target a second window half way through.
            steps = [{k: v for k, v in s.items() if k != "window"} for s in steps]
            steps[0]["window"] = window
        timeout = None
    except (TypeError, ValueError, OSError) as exc:
        return json.dumps({"ок": False, "до_выполнения": True, "выполнено_шагов": 0, "сообщение": str(exc)}, ensure_ascii=False)
    started = time.monotonic()
    deadline = None
    results = []
    ok = True
    with desktop.access("ui_batch"), time_budget(timeout):
        started = time.monotonic()
        deadline = None
        hwnd = screen._active_window_id()
        original_window = hwnd
        try:
            targets = _batch_targets(steps, hwnd)
        except ValueError as error:
            return json.dumps({"ок": False, "до_выполнения": True, "выполнено_шагов": 0, "сообщение": str(error)}, ensure_ascii=False)
        for i, step in enumerate(steps):
            op = step["op"]
            step_started = time.monotonic()
            try:
                checkpoint()
                if not step.get("window") and screen._active_window_id() != hwnd:
                    raise ValueError("активное окно сменилось; выполнение остановлено")
                region = screen._prepare_window(step.get("window"))
                hwnd = screen._active_window_id()
                if i in targets:
                    step = _refresh_step(step, targets[i], original_window)
                limit = None
                if op == "click":
                    raw = screen.ui_click(step.get("target", ""),
                        double=screen._arg_bool(step, "double", False),
                        ref=step.get("ref"), observation_id=step.get("observation_id"),
                        expect=step.get("expect"), timeout=limit, area=step.get("region"))
                elif op == "type":
                    raw = screen.ui_type(step["text"], step.get("into"),
                        ref=step.get("ref"), observation_id=step.get("observation_id"),
                        replace=screen._arg_bool(step, "replace", False), area=step.get("region"))
                elif op == "key":
                    from era.screen_flow import key_once
                    raw = json.dumps(key_once(step["key"],step.get("expect")),ensure_ascii=False)
                elif op == "wait":
                    raw = screen.ui_wait(step.get("text", ""), appear=screen._arg_bool(step, "appear", True),
                                         timeout=limit, scroll=False, area=step.get("region"),
                                         state=step.get("state", "text"), any_of=step.get("any_of"))
                elif op == "scroll" and step.get("query"):
                    raw = screen.reveal_text({k: v for k, v in step.items() if k != "window"})
                elif op == "scroll":
                    raw = screen.scroll_window(step.get("dy", 0 if step.get("dx") else -400),
                                               area=step.get("region"), dx=step.get("dx", 0),
                                               ref=step.get("ref"))
                elif op == "files":
                    from era.file_transfer import run as files_run
                    raw = files_run({k:v for k,v in step.items() if k != "op"})
                elif op == "drag":
                    from era.ui_motion import run as drag_run
                    raw = drag_run({k:v for k,v in step.items() if k != "op"})
                else:
                    raw = '{"ок":true,"сообщение":"Фокус окна подтверждён"}'
                from era.brain import _tool_result
                outcome = _tool_result(raw)
                try:
                    detail = json.loads(outcome.text)
                except (ValueError, TypeError):
                    detail = {"сообщение": outcome.text}
                elapsed = time.monotonic() - step_started
                # Intermediate screenshots have stale references. Publish the
                # final observation only, and keep the per-action confirmation.
                if args.get("read_after", True) and isinstance(detail, dict):
                    detail.pop("состояние", None)
                results.append({"шаг": i+1, "op": op, "ок": not outcome.error,
                                "секунд": round(elapsed, 3), "результат": detail})
                from era import safety
                safety.log_tool({"click": "ui_click", "type": "ui_type", "key": "ui_key",
                                 "wait": "ui_wait", "scroll": "ui_scroll", "files":"ui_files",
                                 "drag":"ui_drag", "focus":"windows_action"}[op],
                                {k: v for k, v in step.items() if k != "op"},
                                outcome.text, elapsed, error=outcome.error)
                if outcome.error or detail.get("статус") == "нужна_проверка":
                    ok = not outcome.error
                    break
            except Cancelled:
                raise
            except Exception as exc:
                results.append({"шаг": i+1, "op": op, "ок": False, "сообщение": str(exc)[:300]})
                ok = False
                break
        state = None
        if (screen._arg_bool(args, "read_after", True)
                and ok and screen._active_window_id() == hwnd):
            try:
                # Executed once at the end, including partial failure; never replay steps.
                state = json.loads(screen.read_window(mode="full"))
            except Cancelled:
                raise
            except Exception as exc:
                state = {"ок": False, "сообщение": str(exc)[:200]}
        reviewed = any(r.get("результат",{}).get("статус")=="нужна_проверка" for r in results)
        result = {"ок": ok, "выполнено_шагов": sum(r["ок"] and r.get("результат",{}).get("выполнено") is not False for r in results),
                  "результаты": results, "статус": ("готово" if len(results) == len(steps) and ok and not reviewed else "нужна_проверка"),
                  "секунд": round(time.monotonic() - started, 3)}
        if state is not None:
            result["состояние"] = state
        return json.dumps(result, ensure_ascii=False)


def tool():
    from era.brain import Tool
    step_properties = {
        "op": {"type": "string", "enum": list(_FIELDS)},
        **{name: {"type": "string"} for name in
           ("target", "text", "into", "key", "expect", "window", "ref", "observation_id", "source", "destination", "action")},
        **{name: {"type": "boolean"} for name in ("appear", "replace", "double")},
        "state": {"type": "string", "enum": ["text", "ready", "stable"]},
        "any_of": {"type": "array", "items": {"type": "string"}, "minItems": 1, "maxItems": 20},
        "query": {"type": "string"}, "after": {"type": "string"},
        "occurrence": {"type": "integer", "minimum": 1, "maximum": 1000},
        "dy": {"type": "integer"}, "dx": {"type": "integer"},
        "paths":{"type":"array","items":{"type":"string"}},
        "region":{"type":"array","items":{"type":"integer"},"minItems":4,"maxItems":4},
    }

    return Tool("ui_batch", "Выполнить 1–12 последовательных экранных шагов за один вызов. "
                "type, click, key, wait(text, any_of или state), scroll(query или dy), files(action,paths,destination), "
                "drag(source,target,expect), focus(window). Для click укажи только target или ref. "
                "Для type передай into либо ref, значение text и replace=true для замены. paths только для files. "
                "expect — текст результата или положение переключателя. При ошибке остановится без повтора. "
                "Общий window фиксирует одно окно. Для смены укажи window только внутри шагов.",
                {"type": "object", "properties": {
                    "steps": {"type": "array", "items": {"type": "object", "properties": step_properties,
                              "required": ["op"], "additionalProperties": False}, "minItems": 1, "maxItems": 12},
                    "window": {"type": "string"}, "read_after": {"type": "boolean"}},
                 "required": ["steps"]}, run, timeout_s=None, exclusive=True)
