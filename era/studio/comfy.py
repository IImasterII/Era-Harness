"""Клиент ComfyUI для Эры: поднять сервер, выполнить воркфлоу, забрать файлы.

Использует httpx и настройки из конфигурации Эры. Сервер живёт в папке студии. Эра поднимает
его скриптом comfyui-start.cmd и останавливает ТОЛЬКО тот экземпляр, что подняла
сама: если сервер уже работал у владельца — после задачи только POST /free,
чтобы вернуть видеопамять языковой модели. Остановка откладывается на
keep_comfy_s (сервер тёплый стоит дёшево, ~340 МиБ ОЗУ после /free), таймер
сбрасывается при каждом использовании, а перед гашением смотрят в /queue:
если там чужая работа — переносится, не убивается.

Подстановка значений в воркфлоу — по заголовку узла («Промпт»,
«Размер кадра.width») без запросов /object_info: поля задаются явно, тип
значения сверяется с тем, что уже лежит в воркфлоу.
"""
from __future__ import annotations

import copy
import json
import os
import re
import subprocess
import threading
import time
import uuid
from collections.abc import Callable
from contextlib import contextmanager
from pathlib import Path

import httpx

import era.studio as _studio
from era.runtime import checkpoint

_DEFAULT_URL = "http://127.0.0.1:8188"

# Приоритет полей, когда по значению нельзя однозначно понять, куда его ставить
# (перенесено из comfy.py студии без изменений).
_PRIORITY = {
    "STRING": ["text", "prompt", "positive", "negative", "caption", "value",
               "filename_prefix", "unet_name", "ckpt_name", "clip_name",
               "vae_name", "model_name", "lora_name", "audio", "file", "name"],
    "INT": ["seed", "noise_seed", "steps", "width", "height", "length",
            "frames", "batch_size", "duration", "fps"],
    "FLOAT": ["denoise", "cfg", "guidance", "strength", "volume"],
    "BOOLEAN": [],
}

# Сервер, поднятый самой Эрой: True — после задач его можно гасить.
_started_by_us: bool = False
_stop_timer: threading.Timer | None = None


class ComfyError(RuntimeError):
    """Ошибка выполнения воркфлоу или общения с сервером ComfyUI."""


def base_url() -> str:
    """Адрес сервера из настроек студии (по умолчанию 127.0.0.1:8188)."""
    return str(_studio.settings().get("comfy_url") or _DEFAULT_URL).rstrip("/")


def _log_hint() -> str:
    return f"журнал сервера: {_studio.root() / 'tools' / 'logs' / 'comfyui.log'}"


def _client() -> httpx.Client:
    # Свежий клиент на каждый вызов: сервер локальный, рукопожатие копеечное,
    # зато тесты подменяют base_url без забот о пуле соединений.
    # trust_env=False: httpx на Windows берёт прокси из реестра, не видя списка
    # исключений, — при включённом системном прокси запросы к 127.0.0.1 уходили
    # в прокси и получали 503. Сервер студии всегда свой, прокси ему не нужен
    # (то же правило, что в era.strata.client для локального сервера модели).
    return httpx.Client(base_url=base_url(), trust_env=False)


def _request(http: httpx.Client, method: str, path: str, *,
             body: dict | None = None, timeout: float = 30.0) -> dict:
    """GET/POST к серверу. Возвращает разобранный JSON или бросает ComfyError."""
    try:
        resp = http.request(method, path, json=body, timeout=timeout)
    except httpx.HTTPError as err:
        raise ComfyError(f"сервер ComfyUI не отвечает ({err}); {_log_hint()}") from None
    if resp.status_code >= 400:
        detail = resp.text
        try:
            detail = json.dumps(json.loads(detail), ensure_ascii=False)
        except ValueError:
            pass
        raise ComfyError(f"сервер вернул ошибку HTTP {resp.status_code}: {detail}")
    if not resp.content:
        return {}  # /free отвечает 200 с пустым телом — успех по коду состояния
    try:
        return resp.json()
    except ValueError:
        raise ComfyError(f"сервер вернул не JSON: {resp.text[:200]}") from None


def is_running() -> bool:
    """Ответил ли сервер на GET /system_stats."""
    try:
        with _client() as http:
            _request(http, "GET", "/system_stats", timeout=4.0)
        return True
    except ComfyError:
        return False


# ------------------------------------------------------------- старт / стоп
def _run_hidden(cmd: list[str], *, timeout: float) -> None:
    """Запустить cmd-скрипт студии без окна и дождаться его завершения."""
    flags = subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0
    try:
        subprocess.run(cmd, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                       timeout=timeout, creationflags=flags, check=False)
    except subprocess.TimeoutExpired:
        raise ComfyError(f"скрипт {cmd} не завершился за {int(timeout)} с") from None
    except OSError as err:
        raise ComfyError(f"не удалось запустить {cmd}: {err}") from None


def start(wait_s: float = 240) -> None:
    """Запустить сервер скриптом студии (он сам ждёт готовности до 210 с).

    Запас времени нужен на первый запуск и загрузку весов.
    """
    cmd = _studio.root() / "workflows" / "comfyui-start.cmd"
    if not cmd.is_file():
        raise ComfyError(f"не найден скрипт запуска ComfyUI: {cmd}")
    _run_hidden([str(cmd)], timeout=wait_s)
    if not is_running():
        raise ComfyError(f"сервер ComfyUI не ответил за {int(wait_s)} с; {_log_hint()}")


def stop() -> None:
    """Остановить сервер скриптом студии, но только если Эра подняла его сама.

    comfyui-stop.cmd убивает лишь процесс, слушающий порт сервера, чужие
    процессы не трогает; наша оговорка сверху защищает сервер владельца.
    """
    global _started_by_us
    _cancel_stop_timer()
    if not _started_by_us:
        return  # сервер подняли не мы — никогда не останавливаем
    cmd = _studio.root() / "workflows" / "comfyui-stop.cmd"
    if not cmd.is_file():
        raise ComfyError(f"не найден скрипт остановки ComfyUI: {cmd}")
    _run_hidden([str(cmd)], timeout=30.0)
    _started_by_us = False


def _cancel_stop_timer() -> None:
    global _stop_timer
    if _stop_timer is not None:
        _stop_timer.cancel()
        _stop_timer = None


def _schedule_stop(*, retry: bool = False) -> None:
    """Отложить остановку поднятого нами сервера на keep_comfy_s.

    Каждое использование сервера (run/upload/free) перезапускает таймер заново.
    """
    global _stop_timer
    _cancel_stop_timer()
    if not _started_by_us:
        return
    keep = float(_studio.settings().get("keep_comfy_s") or 0)
    if retry:
        keep = max(10.0, keep)  # при keep=0 не входить в рекурсию на занятом сервере
    if keep <= 0:
        _stop_if_idle()
        return
    _stop_timer = threading.Timer(keep, _stop_if_idle)
    _stop_timer.daemon = True
    _stop_timer.start()


def _queue(http: httpx.Client) -> dict:
    queue = _request(http, "GET", "/queue", timeout=5.0)
    if not isinstance(queue, dict) or not all(isinstance(queue.get(k), list)
                                              for k in ("queue_running", "queue_pending")):
        raise ComfyError("сервер не сообщил состояние очереди ComfyUI")
    return queue


def _idle(http: httpx.Client) -> bool:
    queue = _queue(http)
    return not (queue["queue_running"] or queue["queue_pending"])


def _stop_if_idle() -> None:
    """Таймер остановки сработал: гасим сервер, если в /queue нет чужой работы."""
    global _stop_timer, _started_by_us
    _stop_timer = None
    if not _started_by_us:
        return
    if not is_running():
        _started_by_us = False
        return
    try:
        with _client() as http:
            idle = _idle(http)
    except ComfyError:
        idle = False  # если не видим очередь, нельзя гасить общий сервер
    if not idle:
        _schedule_stop(retry=True)
        return
    try:
        stop()
    except ComfyError as err:
        # сорвавшаяся остановка не должна ронять результат задачи — только журнал
        from era import tlog
        tlog.log(f"studio: не остановил ComfyUI: {err}")


def _touch() -> None:
    """Использование сервера откладывает его остановку на keep_comfy_s."""
    if _started_by_us and not getattr(_sessions, "active", False):
        _schedule_stop()


_sessions = threading.local()


@contextmanager
def session():
    """Рабочая сессия с сервером: поднимет его при нужде; на выходе free()
    и отложенный stop() — и только для сервера, поднятого самой Эрой."""
    global _started_by_us
    if getattr(_sessions, "active", False):
        yield
        return
    _cancel_stop_timer()
    if not is_running():
        start()
        _started_by_us = True
    _sessions.active = True
    try:
        yield
    finally:
        try:
            free()
        except ComfyError:
            pass  # сервер мог умереть вместе с задачей — не затираем её ошибку
        _sessions.active = False
        if _started_by_us:
            _schedule_stop()


def free() -> None:
    """Выгрузить модели и освободить память: видеопамять возвращается Эре."""
    _touch()
    with _client() as http:
        if not _idle(http):
            return  # не вытеснять модели других запущенных и ожидающих задач
        _request(http, "POST", "/free",
                 body={"unload_models": True, "free_memory": True}, timeout=30.0)


# ------------------------------------------------------- подстановка значений
def _resolve_node(wf: dict, key: str) -> tuple[dict, str | None]:
    """Найти узел по заголовку или номеру. Возвращает (узел, имя_поля|None)."""
    field = None
    k = key
    titles = {node.get("_meta", {}).get("title") for node in wf.values()}
    if k not in wf and k not in titles and "." in k:
        head, _, tail = k.rpartition(".")
        if head in wf or head in titles:
            k, field = head, tail
    if k in wf:
        return wf[k], field
    hits = [nid for nid, node in wf.items() if node.get("_meta", {}).get("title") == k]
    if not hits:
        raise ComfyError(f"в воркфлоу нет узла с номером или заголовком «{key}»")
    if len(hits) > 1:
        raise ComfyError(f"заголовок «{key}» у нескольких узлов ({', '.join(hits)}) — уточни номер узла")
    return wf[hits[0]], field


def _fields_of(node: dict) -> dict[str, str]:
    """Поля узла с типом по текущему значению — без запросов /object_info.

    Связи-списки («2», 0) пропускаются: простым значением их не заменить."""
    out: dict[str, str] = {}
    for name, value in node.get("inputs", {}).items():
        if isinstance(value, bool):
            out[name] = "BOOLEAN"
        elif isinstance(value, int):
            out[name] = "INT"
        elif isinstance(value, float):
            out[name] = "FLOAT"
        elif isinstance(value, str):
            out[name] = "STRING"
    return out


def _kind_of(fields: dict[str, str], names: list[str]) -> str:
    kinds = {fields[n] for n in names}
    for kind in ("STRING", "INT", "FLOAT", "BOOLEAN"):
        if kind in kinds:
            return kind
    return "BOOLEAN"


def _pick_field(fields: dict[str, str], value) -> str:
    """Выбрать, в какое поле положить простое значение (по типу и приоритету)."""
    matching = []
    for name, kind in fields.items():
        if kind == "STRING" and isinstance(value, str):
            matching.append(name)
        elif kind == "BOOLEAN" and isinstance(value, bool):
            matching.append(name)
        elif kind == "INT" and isinstance(value, int) and not isinstance(value, bool):
            matching.append(name)
        elif kind == "FLOAT" and isinstance(value, (int, float)) and not isinstance(value, bool):
            matching.append(name)
    if not matching and isinstance(value, int) and not isinstance(value, bool):
        matching = [n for n, kind in fields.items() if kind == "FLOAT"]  # целое годится и в дробное поле (denoise=1)
    if not matching:
        names = ", ".join(sorted(fields)) or "нет подходящих полей"
        raise ComfyError(f"не знаю, куда положить значение {value!r} (тип {type(value).__name__}). "
                         f"Поля узла: {names}. Уточни так: «Заголовок.имя_поля»")
    if len(matching) == 1:
        return matching[0]
    group = _kind_of(fields, matching)
    for priority in _PRIORITY[group]:                  # точное совпадение имени
        for name in matching:
            if name.lower() == priority:
                return name
    for priority in _PRIORITY[group]:                  # имя содержит ключевое слово
        for name in matching:
            if priority in name.lower():
                return name
    raise ComfyError(f"значению подходит несколько полей: {', '.join(sorted(matching))}. "
                     f"Уточни так: «Заголовок.имя_поля»")


def apply_inputs(wf: dict, inputs: dict) -> dict:
    """Подставить значения в воркфлоу по заголовкам узлов. Возвращает изменённую копию.

    Ключ — «Заголовок узла», «Заголовок.имя_поля» или номер узла строкой;
    значение-словарь вставляется в узел целиком (продвинутый вариант)."""
    if not inputs:
        return wf
    wf = {str(k): copy.deepcopy(v) for k, v in wf.items()}
    for key, value in inputs.items():
        node, field = _resolve_node(wf, str(key))
        if isinstance(value, dict):                    # словарь — вставить в узел целиком
            node.setdefault("inputs", {}).update(value)
            continue
        if not node.get("class_type"):
            raise ComfyError(f"узел «{key}» без class_type")
        if field is None:
            field = _pick_field(_fields_of(node), value)
        elif field not in node.get("inputs", {}):
            known = ", ".join(sorted(node.get("inputs", {})))
            raise ComfyError(f"у узла «{key}» нет поля «{field}». Есть: {known}")
        node["inputs"][field] = value
    return wf


# ------------------------------------------------------------------ загрузка
def upload(path: Path) -> str:
    """Передать исходник во временный каталог. В граф идёт имя с аннотацией ComfyUI."""
    src = Path(path)
    if not src.is_file():
        raise ComfyError(f"файл не найден: {src}")
    suffix = "".join(ch for ch in src.suffix.lower()
                     if ch.isascii() and (ch.isalnum() or ch == "."))
    if not (suffix.startswith(".") and suffix[1:].isalnum()):
        suffix = ".png"  # расширения нет или оно не ASCII — говорим серверу, что это png
    name = f"era-{uuid.uuid4().hex}{suffix}"
    _touch()
    mime = {"png": "image/png", "jpg": "image/jpeg", "jpeg": "image/jpeg",
            "webp": "image/webp", "gif": "image/gif", "mp4": "video/mp4",
            "wav": "audio/wav"}.get(suffix[1:], "application/octet-stream")
    try:
        with _client() as http, src.open("rb") as fh:
            resp = http.post("/upload/image", data={"type": "temp"},
                             files={"image": (name, fh, mime)}, timeout=120.0)
    except httpx.HTTPError as err:
        raise ComfyError(f"не удалось передать материал в ComfyUI: {err}") from None
    if resp.status_code >= 400:
        raise ComfyError(f"сервер не принял материал (HTTP {resp.status_code}): {resp.text[:300]}")
    try:
        answer = resp.json()
    except ValueError:
        raise ComfyError("ComfyUI после загрузки вернул не JSON") from None
    if (not isinstance(answer, dict) or answer.get("name") != name or answer.get("subfolder")
            or answer.get("type") != "temp"):
        raise ComfyError("ComfyUI не подтвердил временный путь материала. Проверь версию сервера.")
    return name + " [temp]"


# ------------------------------------------------------------------ запуск
def run(workflow: dict, out_dir: Path, *, timeout_s: int,
        cancelled: Callable[[], bool] | None = None,
        output_node: str | None = None) -> list[Path]:
    """Выполнить воркфлоу на сервере и вернуть список скачанных файлов.

    workflow — воркфлоу в формате API (значения уже подставлены apply_inputs);
    Результаты скачиваются из истории в out_dir. При заданном output_node
    сохраняются файлы только этого узла. Отмена касается только своего prompt_id.
    """
    def check() -> None:
        checkpoint()
        if cancelled is not None and cancelled():
            raise ComfyError("Генерация отменена")

    check()
    wf = copy.deepcopy(workflow)
    out_dir = Path(out_dir)
    _touch()
    with _client() as http:
        answer = _request(http, "POST", "/prompt",
                          body={"prompt": wf, "client_id": uuid.uuid4().hex}, timeout=30.0)
        prompt_id = answer.get("prompt_id")
        if not prompt_id:
            raise ComfyError(
                f"сервер не вернул номер задачи: {json.dumps(answer, ensure_ascii=False)[:500]}")
        deadline = time.monotonic() + timeout_s
        probe = time.monotonic() + 15
        misses = 0
        try:
            while True:
                check()
                left = deadline - time.monotonic()
                if left <= 0:
                    raise ComfyError(f"не дождался выполнения воркфлоу за {timeout_s} с "
                                     f"(задача {prompt_id}); {_log_hint()}")
                history = _request(http, "GET", f"/history/{prompt_id}", timeout=min(left, 15.0))
                entry = history.get(prompt_id)
                if entry is not None:
                    break  # в истории ComfyUI появляются только завершённые задачи
                if time.monotonic() >= probe:
                    queue = _queue(http)
                    present = any(_contains(queue[k], prompt_id)
                                  for k in ("queue_running", "queue_pending"))
                    misses = 0 if present else misses + 1
                    if misses >= 2:
                        raise ComfyError(f"Задача {prompt_id} исчезла из очереди ComfyUI. {_log_hint()}")
                    probe = time.monotonic() + 15
                time.sleep(min(1.0, max(0.0, deadline - time.monotonic())))
        except BaseException as exc:
            if not _interrupt(http, prompt_id):
                exc.add_note(f"Не удалось подтвердить остановку задачи ComfyUI {prompt_id}")
            raise

        check()
        status = entry.get("status", {})
        if not status.get("completed") or status.get("status_str") == "error":
            raise ComfyError(_format_execution_error(status, prompt_id))
        outputs = entry.get("outputs", {})
        if output_node is not None:
            outputs = {str(output_node): outputs.get(str(output_node), {})}
        files = _collect_outputs(http, outputs, out_dir)
        check()
        return files


def _contains(items: list, prompt_id: str) -> bool:
    return any(isinstance(row, list) and len(row) > 1 and row[1] == prompt_id
               for row in items)


def _interrupt(http: httpx.Client, prompt_id: str) -> bool:
    """Снять из очереди или прервать собственный расчёт и дождаться освобождения.

    Сначала удалить именно ожидающий запрос. Если он уже перешёл к выполнению,
    локальный ComfyUI поддерживает адресное прерывание по тому же prompt_id.
    """
    deadline = time.monotonic() + 60
    interrupted = False
    failures = 0
    while time.monotonic() < deadline:
        try:
            queue = _queue(http)
            if _contains(queue["queue_pending"], prompt_id):
                _request(http, "POST", "/queue", body={"delete": [prompt_id]}, timeout=5.0)
            elif _contains(queue["queue_running"], prompt_id):
                if not interrupted:
                    _request(http, "POST", "/interrupt", body={"prompt_id": prompt_id}, timeout=5.0)
                    interrupted = True
            else:
                return True
            failures = 0
        except ComfyError:
            failures += 1
            if failures >= 3:
                break
        time.sleep(0.5)
    return False


def _format_execution_error(status: dict, prompt_id: str) -> str:
    """Ошибку сервера — понятным текстом: узел, тип исключения, сообщение."""
    lines = []
    for message in status.get("messages", []):
        if not isinstance(message, list) or len(message) < 2:
            continue
        kind, data = message[0], message[1]
        if not isinstance(data, dict):
            lines.append(f"{kind}: {json.dumps(data, ensure_ascii=False)[:400]}")
        elif kind == "execution_error":
            # сервер присылает node_id/node_type; в старых версиях поля назывались id/type
            node = data.get("node_id", data.get("id", "?"))
            node_type = data.get("node_type", data.get("type", "?"))
            lines.append(f"узел #{node} ({node_type}): {data.get('exception_type', '?')}: "
                         f"{data.get('exception_message', '?')}")
            if data.get("traceback"):
                lines.append("  стек:\n  " + "\n  ".join(data["traceback"][-4:]))
        elif kind == "node_error":
            lines.append(f"ошибка в узле: {json.dumps(data, ensure_ascii=False)[:400]}")
    if not lines:
        lines.append(json.dumps(status, ensure_ascii=False)[:800])
    return "сервер сообщил об ошибке (задача {0}):\n{1}".format(prompt_id, "\n".join(lines))


def _collect_outputs(http: httpx.Client, outputs: dict, out_dir: Path) -> list[Path]:
    """Скачать файлы-результаты (type=output, при пустоте — temp) в out_dir."""
    wanted, fallback = [], []
    for node_out in (outputs or {}).values():
        for value in (node_out or {}).values():
            if not isinstance(value, list):
                continue
            for item in value:
                if not isinstance(item, dict) or not isinstance(item.get("filename"), str):
                    continue
                name, kind = item["filename"], item.get("type", "output")
                # LoadVideo and LoadAudio publish previews of their input in history.
                # They are never deliverables, even if a workflow forgot its save node.
                if (kind not in ("output", "temp") or not name
                        or re.fullmatch(r"era-[0-9a-f]{32}\.[a-z0-9]+", name)):
                    continue
                (fallback if kind == "temp" else wanted).append(item)
    chosen = wanted or fallback
    if not chosen:
        raise ComfyError("воркфлоу выполнился, но не сохранил файлов (нет узла сохранения?)")
    out_dir.mkdir(parents=True, exist_ok=True)
    saved: list[Path] = []
    taken: set[str] = set()
    for item in chosen:
        clean = Path(item["filename"].replace("\\", "/")).name
        stem, suffix = Path(clean).stem, Path(clean).suffix
        target = out_dir / clean
        counter = 2
        while str(target) in taken or target.exists():
            target = out_dir / f"{stem}_{counter}{suffix}"
            counter += 1
        taken.add(str(target))
        params = {"filename": item["filename"], "subfolder": item.get("subfolder", ""),
                  "type": item.get("type", "output")}
        try:
            resp = http.get("/view", params=params, timeout=120.0)
            resp.raise_for_status()
            target.write_bytes(resp.content)
        except httpx.HTTPError as err:
            raise ComfyError(f"не удалось скачать результат {item['filename']}: {err}") from None
        saved.append(target)
    return saved
