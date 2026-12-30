"""Локальный Basalt для Эры. Режим определяется моделью и размером окна.

Сервер принадлежит запустившему его процессу. Рабочие процессы Эры могут
пользоваться тем же сервером, но не получают права завершать процесс.
"""
from __future__ import annotations

import atexit
import json
import os
import subprocess
import threading
import time
import uuid
from dataclasses import dataclass
from pathlib import Path

import httpx
import psutil

from era import config, strata

PORT = 8097
URL = f"http://127.0.0.1:{PORT}"
MODEL = "qwen4-35b-a3b"
PACK = "Qwen4-35B-A3B-NVFP4.basalt"
PACK_BYTES = 34384266513
CONTEXTS = {"basalt": 524288, "basalt1m": 1048576}
_LOCK = threading.RLock()


@dataclass
class _Launch:
    proc: subprocess.Popen
    job: object
    backend: str
    token: str


_launch: _Launch | None = None


def root(cfg: dict) -> Path:
    folder = os.environ.get("ERA_BASALT_DIR") or cfg.get("basalt_dir")
    if folder:
        return Path(folder).expanduser().resolve()
    adjacent = Path(config.BASE).parent / "AI_pack" / "Basalt"
    for candidate in (adjacent, Path.home() / "Desktop" / "AI_pack" / "Basalt",
                      Path("C:/hyperai/Basalt")):
        if candidate.is_dir():
            return candidate.resolve()
    return adjacent


def _files(cfg: dict) -> tuple[Path, Path, Path]:
    base = root(cfg)
    app = base / "basalt-v0.11.0-windows-x64"
    exe = app / "bin" / "basalt.exe"
    model = base / "models" / PACK
    for path in (exe, app / ".venv" / "Scripts" / "python.exe", model):
        if not path.is_file():
            raise RuntimeError(f"Не найден {path}. Проверьте установку Basalt или путь brain.basalt_dir.")
    if model.stat().st_size != PACK_BYTES:
        raise RuntimeError(f"Неполный или другой пакет Qwen4. Проверьте {model}.")
    return app, exe, model


def installed(cfg: dict) -> bool:
    """Наличие необязательного движка и весов без обращения к серверу."""
    try:
        _files(cfg)
        return True
    except (OSError, RuntimeError, TypeError, ValueError):
        return False


def command(cfg: dict) -> tuple[Path, list[str]]:
    """Те же файлы, что у ручных запусков 01 и 04. Без запуска чужих .cmd."""
    app, exe, model = _files(cfg)
    name = cfg["backend"]
    context = CONTEXTS[name]
    large = name == "basalt1m"
    draft = app.parent / "qwen4" / ("qwen4-ru-full.bin" if large else "qwen4-ru-8192.bin")
    args = [str(exe), "serve", os.path.relpath(model, app), "--host", "127.0.0.1",
            "--port", str(PORT), "--alias", MODEL, "--max-running", "1",
            "--vision", "dynamic", "--kv", "int8", "--max-context", str(context),
            "--spec", "8", "--reasoning-effort", "none", "--ple-io", "ram",
            "--fit-max-tokens", "--temperature", str(float(cfg.get("basalt_temperature", 0)))]
    if large:
        args += ["--kv-resident", "32768"]
    # На новой установке Basalt использует словарь из пакета модели.
    if draft.is_file():
        args += ["--draft-vocab", os.path.relpath(draft, app)]
    return app, args


def _record() -> Path:
    return Path(config.path_in_data("state", "basalt-server.json"))


def _listener(token: str) -> dict | None:
    """Порт открывает дочерний Python. Один номер PID без времени и метки недостаточен."""
    try:
        pids = strata.listening_pids(PORT)
        if len(pids) != 1 or None in pids:
            return None
        proc = psutil.Process(next(iter(pids)))
        if not token or proc.environ().get("ERA_BASALT_LAUNCH_ID") != token:
            return None
        return {"pid": proc.pid, "created": proc.create_time(), "token": token}
    except (OSError, psutil.Error, ValueError):
        return None


def owns(cfg: dict) -> bool:
    """Используется также в отдельном процессе студии перед управлением памятью."""
    if (cfg.get("backend") not in CONTEXTS or cfg.get("base_url") != URL + "/v1"
            or cfg.get("model") != MODEL):
        return False
    try:
        saved = json.loads(_record().read_text(encoding="utf8"))
        return (saved["backend"] == cfg["backend"] and saved["listener"] ==
                _listener(saved["listener"]["token"]))
    except (OSError, ValueError, TypeError, KeyError):
        return False


def _health() -> dict:
    try:
        with httpx.Client(timeout=2, trust_env=False) as client:
            response = client.get(URL + "/health")
        data = response.json()
        if response.is_success and isinstance(data, dict) and data.get("service") == "basalt":
            return data
    except (httpx.HTTPError, ValueError):
        pass
    return {}


def _matches(cfg: dict, state: dict) -> bool:
    return (state.get("service") == "basalt" and state.get("model") == MODEL
            and state.get("max_context") == CONTEXTS.get(cfg.get("backend"))
            and state.get("images") is True and not state.get("loading")
            and not state.get("paused") and state.get("loaded") is True)


def ready(cfg: dict) -> bool:
    return owns(cfg) and _matches(cfg, _health())


def owned_here() -> bool:
    return _launch is not None


def external_running() -> bool:
    """При отдельном запуске чужую модель нужно оставить на карте."""
    return bool(not owned_here() and strata.listening_pids(PORT) and _health())


def preflight(cfg: dict) -> None:
    command(cfg)
    if strata.listening_pids(PORT) and not owns(cfg):
        current = _launch
        if not current or not _listener(current.token):
            raise RuntimeError(f"Порт {PORT} занят. Завершите отдельный запуск Basalt "
                               "клавишей Enter в его окне и повторите выбор модели.")


def stop() -> None:
    """Завершить только группу процессов собственного запуска, включая CUDA-движок."""
    global _launch
    with _LOCK:
        item = _launch
        if item is None:
            return
        _launch = None
        try:
            item.job.Close()
            item.proc.wait(timeout=12)
        finally:
            try:
                path = _record()
                if json.loads(path.read_text(encoding="utf8"))["listener"]["token"] == item.token:
                    path.unlink()
            except (OSError, ValueError, KeyError, TypeError):
                pass
        until = time.monotonic() + 10
        while _listener(item.token) and time.monotonic() < until:
            time.sleep(.15)


def _spawn(cfg: dict) -> _Launch:
    import win32job

    app, args = command(cfg)
    token = uuid.uuid4().hex
    env = dict(os.environ, ERA_BASALT_LAUNCH_ID=token, PYTHONUTF8="1",
               PYTHONUNBUFFERED="1", PYTHONIOENCODING="utf-8", VIRTUAL_ENV=str(app / ".venv"))
    for key in ("PYTHONHOME", "PYTHONPATH"):
        env.pop(key, None)
    env["PATH"] = os.pathsep.join((str(app / "bin"), str(app / ".venv" / "Scripts"), env["PATH"]))
    log_path = Path(config.path_in_data("logs", "basalt-start.log"))
    log_path.parent.mkdir(parents=True, exist_ok=True)
    job = win32job.CreateJobObject(None, "")
    info_class = win32job.JobObjectExtendedLimitInformation
    info = win32job.QueryInformationJobObject(job, info_class)
    info["BasicLimitInformation"]["LimitFlags"] |= win32job.JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE
    win32job.SetInformationJobObject(job, info_class, info)
    with log_path.open("ab") as log:
        log.write(("\n" + time.strftime("%Y-%m-%d %H:%M:%S ") +
                   subprocess.list2cmdline(args) + "\n").encode("utf-8"))
        log.flush()
        proc = subprocess.Popen(args, cwd=app, env=env, stdin=subprocess.DEVNULL, stdout=log,
                                stderr=subprocess.STDOUT, creationflags=subprocess.CREATE_NO_WINDOW)
        try:
            win32job.AssignProcessToJobObject(job, int(proc._handle))
        except BaseException:
            proc.terminate()
            job.Close()
            raise
    return _Launch(proc, job, cfg["backend"], token)


def start(cfg: dict, cancel=lambda: False, timeout=360) -> None:
    """Вызывается под замком карты. Не присоединяться к чужому процессу на 8097."""
    global _launch
    with _LOCK:
        if ready(cfg):
            return
        preflight(cfg)
        if cancel():
            raise RuntimeError("Загрузка Basalt отменена")
        if owns(cfg):
            state = _health()
            if state.get("paused"):
                raise RuntimeError("Basalt приостановлен на время работы с видеокартой")
            if state and not state.get("loaded") and not state.get("loading"):
                with httpx.Client(timeout=timeout, trust_env=False) as client:
                    client.post(URL + "/v1/load", json={"model": MODEL}).raise_for_status()
                if ready(cfg):
                    return
        stop()
        if strata.listening_pids(PORT):
            raise RuntimeError(f"Порт {PORT} уже занят другой программой")
        _launch = item = _spawn(cfg)
        try:
            end = time.monotonic() + timeout
            while time.monotonic() < end:
                if cancel():
                    raise RuntimeError("Загрузка Basalt отменена")
                if item.proc.poll() is not None:
                    raise RuntimeError(f"Basalt завершился с кодом {item.proc.returncode}. "
                                       "Подробности в logs/basalt-start.log")
                state = _health()
                if state.get("loaded") and not state.get("loading"):
                    listener = _listener(item.token)
                    if not listener or not _matches(cfg, state):
                        raise RuntimeError("Не подтверждены процесс, модель, зрение или контекст Basalt")
                    path = _record()
                    path.parent.mkdir(parents=True, exist_ok=True)
                    tmp = path.with_suffix(".tmp")
                    tmp.write_text(json.dumps({"backend": cfg["backend"], "listener": listener}), "utf8")
                    os.replace(tmp, path)
                    return
                time.sleep(.5)
            raise RuntimeError("Basalt не загрузился вовремя. Проверьте logs/basalt-start.log")
        except BaseException:
            stop()
            raise


atexit.register(stop)
