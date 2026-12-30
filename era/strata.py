"""Сервер модели Эры — работающая Strata: её ключ, загруженная модель и запуск.

Эра не хранит ни имя модели, ни API-ключ: и то и другое берётся у сервера.
Strata пишет ключ в конфиг запуска и называет путь к нему в командной строке
своего процесса, поэтому перезапуск Strata с другой моделью или новым ключом
Эра подхватывает сама. LM Studio остаётся альтернативным сервером.
"""
from __future__ import annotations

import hashlib
import json
import os
import re
import shutil
import subprocess
import uuid
from dataclasses import dataclass
from pathlib import Path
from urllib.parse import urlsplit

import httpx

_LOCAL = ("localhost", "127.0.0.1", "::1")
_KEYS: dict[int, str] = {}  # порт → ключ запущенной Strata


def enabled(cfg: dict) -> bool:
    """Сервер Эры — Strata: она понимает поля, которых другим серверам нет,
    и Эра может её запустить."""
    return cfg.get("backend") != "api" and bool(cfg.get("strata_config") or cfg.get("strata_port"))


def port(cfg: dict) -> int:
    return int(cfg.get("strata_port") or urlsplit(cfg["base_url"]).port or 8080)


# ---------- какая модель обслуживает сервер ----------

def pick_model(data, configured: str = "") -> str | None:
    """Из списка /v1/models: загруженная → настроенная brain.model → первая."""
    models = [m for m in (data or []) if isinstance(m, dict) and m.get("id")]
    loaded = [str(m["id"]) for m in models if m.get("state") == "loaded" or (
        isinstance(m.get("status"), dict) and m["status"].get("value") == "loaded")]
    ids = [str(m["id"]) for m in models]
    return (loaded or [name for name in ids if name == configured] or ids or [None])[0]


def loaded_model(cfg: dict, http: httpx.Client) -> str | None:
    """Модель, которой сервер отвечает прямо сейчас; None — не отвечает.

    LM Studio отдаёт /api/v0/models со state=loaded; Strata и другие
    OpenAI-совместимые серверы — /v1/models. Берём ЗАГРУЖЕННУЮ: имя из
    brain.model — лишь запасное для сервера, который не помечает загруженные."""
    from era import basalt

    if cfg.get("backend") in basalt.CONTEXTS:
        return cfg["model"] if basalt.ready(cfg) else None
    if cfg.get("backend") == "api":
        return cfg["model"]
    base = cfg["base_url"].rstrip("/")
    root = base[:-3] if base.endswith("/v1") else base
    try:
        r = http.get(f"{root}/api/v0/models", timeout=3)
        if r.status_code == 200:
            for m in r.json().get("data", []):
                # type бывает "llm" и "vlm" (зрячие модели) — годятся обе,
                # исключаем только embeddings
                if m.get("state") == "loaded" and m.get("type") in ("llm", "vlm"):
                    return str(m.get("id"))
            return None
    except Exception:  # noqa: BLE001 — не LM Studio: пробуем OpenAI API
        pass
    try:
        r = http.get(f"{base}/models", timeout=3)
        if r.status_code == 200:
            return pick_model(r.json().get("data"), str(cfg.get("model") or ""))
    except Exception:  # noqa: BLE001 — сервер недоступен
        pass
    return None


# ---------- ключ запущенного сервера ----------

def _flag(args: list[str], name: str) -> str | None:
    """Значение флага командной строки: «--name X» или «--name=X»."""
    for i, arg in enumerate(args):
        if arg == name and i + 1 < len(args):
            return args[i + 1]
        if arg.startswith(name + "="):
            return arg[len(name) + 1:]
    return None


def _read(path: str | None) -> dict:
    """Конфиг запуска Strata (strata-<model>.json); {} — не читается."""
    if not path:
        return {}
    try:
        data = json.loads(Path(path).read_text(encoding="utf-8-sig"))
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def _processes() -> list[tuple[int, list[str]]]:
    import psutil

    return [(proc.info["pid"], args) for proc in psutil.process_iter(["pid", "cmdline"], ad_value=[])
            if (args := proc.info["cmdline"])]


def _is_server(args: list[str]) -> bool:
    """Сервер Strata запускается модулем (`-m serve.server`) или файлом serve/server.py."""
    script = any(arg == "serve.server" or arg.replace("\\", "/").endswith("serve/server.py")
                 for arg in args)
    return script and _flag(args, "--engine") in (None, "strata")


def server(target: int) -> dict | None:
    """Сервер Strata, который слушает этот порт (возможно, ещё грузит модель):
    {pid, args, config} — его командная строка и путь к конфигу запуска."""
    for pid, args in _processes():
        if not _is_server(args):
            continue
        config = _flag(args, "--config")
        bound = _flag(args, "--port") or _read(config).get("port") or 8080
        if str(bound) == str(target):
            return {"pid": pid, "args": args, "config": config}
    return None


def launching() -> bool:
    """Пресет уже поднимается без монитора (`strata launch … --no-tui`), хотя сервера
    ещё нет: второй запуск не нужен."""
    for _pid, args in _processes():
        if "launch" in args and "--no-tui" in args and any(
                arg.replace("\\", "/").lower().endswith(("/strata.cmd", "/strata.py", "/strata"))
                for arg in args):
            return True
    return False


def api_key(cfg: dict, *, refresh: bool = False) -> str:
    """Ключ сервера: brain.api_key, иначе у запущенной Strata — тем же порядком, каким
    выбирает она сама: --api-key командной строки → api_key конфига запуска; затем
    $STRATA_API_KEY, общий для обеих программ. Найденный ключ кэшируется по порту;
    refresh=True перечитывает после отказа 401 — Strata перезапущена с другим ключом."""
    if cfg.get("backend") == "api":
        from era.model_api import api_key as provider_key
        return provider_key(cfg)
    explicit = str(cfg.get("api_key") or "").strip()
    if explicit or not enabled(cfg):
        return explicit
    target = port(cfg)
    if refresh or target not in _KEYS:
        running = server(target)
        _KEYS[target] = ""
        if running:
            raw = (_flag(running["args"], "--api-key")
                   or str(_read(running["config"]).get("api_key") or ""))
            _KEYS[target] = "" if raw.strip().lower() == "none" else raw.strip()
    return _KEYS[target] or os.environ.get("STRATA_API_KEY", "").strip()


class KeyAuth(httpx.Auth):
    """Подставляет ключ сервера в момент запроса и обновляет его после отказа
    401: Strata может быть запущена или перезапущена уже после создания клиента."""

    def __init__(self, cfg: dict) -> None:
        self.cfg = cfg

    def auth_flow(self, request):  # type: ignore[override]
        if self.cfg.get("backend") == "api":
            from era.model_api import ApiError, base_url
            base = base_url(self.cfg["base_url"])
            if str(request.url) not in (base + "/chat/completions", base + "/models"):
                raise ApiError("Адрес запроса не совпадает с настройками API.")
        key = api_key(self.cfg)
        if key:
            request.headers["Authorization"] = f"Bearer {key}"
        response = yield request
        if self.cfg.get("backend") == "api":
            return
        fresh = api_key(self.cfg, refresh=True) if response.status_code == 401 else ""
        if fresh and fresh != key:
            request.headers["Authorization"] = f"Bearer {fresh}"
            yield request


def client(cfg: dict, **options) -> httpx.Client:
    """Клиент к серверу модели: с его ключом; локальный адрес — напрямую,
    минуя системный прокси."""
    if cfg.get("backend") == "api":
        options.update(trust_env=False, follow_redirects=False)
        return httpx.Client(auth=KeyAuth(cfg), **options)
    local = (urlsplit(cfg["base_url"]).hostname or "").lower() in _LOCAL
    return httpx.Client(auth=KeyAuth(cfg), trust_env=not local, **options)


# ---------- запуск ----------

def cli() -> str | None:
    """Команда `strata` терминала Strata: из PATH либо из его установной папки."""
    found = shutil.which("strata")
    if found:
        return found
    local = os.environ.get("LOCALAPPDATA", "")
    bundled = os.path.join(local, "Strata", "terminal", "current", "bin", "strata.cmd")
    return bundled if local and os.path.isfile(bundled) else None


def _command(command: str, *args: str):
    """Пакетный файл Windows идёт через cmd.exe; внешние кавычки нужны, потому что
    `cmd /c` иначе снимает первую и последнюю."""
    if command.lower().endswith((".cmd", ".bat")):
        return f'cmd.exe /d /c ""{command}" {subprocess.list2cmdline(args)}"'
    return [command, *args]


def _run(command: str, *args: str) -> str:
    NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)
    return subprocess.run(_command(command, *args), capture_output=True, text=True,
                          encoding="utf-8", errors="replace", timeout=60,
                          stdin=subprocess.DEVNULL, creationflags=NO_WINDOW).stdout


def last_preset(command: str, *, exclude: str = "") -> str | None:
    """Пресет, которым Strata запускали последним (`strata launch` ведёт учёт)."""
    try:
        presets = json.loads(_run(command, "launch", "--list-presets",
                                  "--output", "json")).get("presets") or []
        presets = [p for p in presets if str(p.get("name") or "").casefold() != exclude.casefold()]
        newest = max(presets, key=lambda p: str(p.get("last_used") or p.get("created") or ""))
        return str(newest["name"]) if newest.get("name") else None
    except (OSError, ValueError, KeyError, TypeError, AttributeError,
            subprocess.SubprocessError):
        return None


def launch(command: str, preset: str, log_path: str, *, dflash2: bool = False,
           owner: str = "") -> subprocess.Popen:
    """Запустить Strata так же, как вручную: пресет, без монитора. Команда ждёт
    готовности модели и печатает адрес; сервер работает и после её выхода."""
    flags = (getattr(subprocess, "CREATE_NO_WINDOW", 0)
             | getattr(subprocess, "DETACHED_PROCESS", 0))
    with open(log_path, "a", encoding="utf-8") as log:
        options = ("--drafting", "dflash2", "--access", "local") if dflash2 else ()
        # The supervisor and its server inherit this one-use marker, even after the CLI exits.
        env = {**os.environ, "ERA_STRATA_LAUNCH_ID": owner} if owner else None
        return subprocess.Popen(_command(command, "launch", "--preset", preset, *options, "--no-tui"),
                                stdin=subprocess.DEVNULL, stdout=log,
                                stderr=subprocess.STDOUT, creationflags=flags, env=env)


@dataclass(frozen=True)
class Listener:
    pid: int
    started: float
    name: str
    port: int
    config: Path


def listening_pids(target: int) -> set[int | None]:
    import psutil

    return {c.pid for c in psutil.net_connections(kind="tcp")
            if c.status == psutil.CONN_LISTEN and c.laddr.port == target}


def listener(target: int, owner: str = "") -> Listener | None:
    """Identify one real listening server. A CLI PID or a process name alone is not sufficient."""
    import psutil

    try:
        pids = listening_pids(target)
        if len(pids) != 1 or None in pids:
            return None
        proc = psutil.Process(pids.pop())
        name, args = proc.name().lower(), proc.cmdline()
        if name not in ("strata.exe", "strata") and not (
                name.startswith("python") and _is_server(args)):
            return None
        path = _flag(args, "--config")
        if not path or _flag(args, "--port") not in (None, str(target)):
            return None
        if owner and proc.environ().get("ERA_STRATA_LAUNCH_ID") != owner:
            return None
        return Listener(proc.pid, proc.create_time(), name, target, Path(path).resolve())
    except (psutil.Error, OSError, ValueError, RuntimeError):
        return None


def _launch_digest(server: Listener, owner: str, profile: str, state: Path) -> str:
    # The record is local to one installation and one data directory. It contains
    # neither the environment marker nor paths, server keys or executable names.
    parts = (str(state.resolve()).casefold(), str(Path(__file__).resolve()).casefold(),
             profile, server.pid, server.started, server.port, server.name,
             str(server.config).casefold(), owner)
    return hashlib.sha256(json.dumps(parts).encode()).hexdigest()


def remember_launch(server: Listener, owner: str, profile: str) -> None:
    """Only called for a verified listener from our own launch."""
    from era import config

    if not re.fullmatch("[0-9a-f]{32}", owner):
        return
    try:
        state = Path(config.path_in_data("state", "strata-owner.sha256"))
        digest = _launch_digest(server, owner, profile, state)
        tmp = state.with_suffix(f".{uuid.uuid4().hex}.tmp")
        try:
            tmp.write_text(digest, encoding="ascii")
            tmp.replace(state)
        finally:
            tmp.unlink(missing_ok=True)
    except (OSError, RuntimeError):
        pass  # a read-only profile can still use this session


def remembered_launch(port: int, profile: str) -> tuple[Listener, str] | None:
    """Recheck a warm server. Missing or stale proof leaves it externally managed."""
    import psutil
    from era import config

    try:
        state = Path(config.STATE_DIR, "strata-owner.sha256")
        if state.stat().st_size != 64:
            return None
        digest = state.read_text(encoding="ascii")
        server = listener(port)
        if not server:
            return None
        proc = psutil.Process(server.pid)
        if proc.create_time() != server.started:
            return None
        owner = proc.environ().get("ERA_STRATA_LAUNCH_ID", "")
        if (re.fullmatch("[0-9a-f]{32}", owner)
                and digest == _launch_digest(server, owner, profile, state)
                and listener(port, owner) == server):
            return server, owner
    except (psutil.Error, OSError, ValueError, RuntimeError):
        pass
    return None


def preset_matches(command: str, preset: str, server: Listener) -> bool:
    """Strata prints one JSON line followed by human-readable status lines."""
    slug = re.sub(r"-+", "-", re.sub(r"[^a-z0-9_-]+", "-", preset.lower())).strip("-_")
    if not slug:
        return False
    slug = (slug if slug[0].isalpha() else "l" + slug)[:48]
    try:
        output = _run(command, "launch", "--status", "--output", "json")
        status = json.loads(output.splitlines()[0])
        rows = [r for r in status["running"] if int(r["port"]) == server.port
                or r.get("profile") == "launch-" + slug]
        if status.get("ok") is False or len(rows) != 1:
            return False
        row = rows[0]
        return (row["name"] == slug and row["profile"] == "launch-" + slug
                and int(row["port"]) == server.port and bool(row.get("config"))
                and Path(row["config"]).resolve() == server.config)
    except (OSError, ValueError, KeyError, IndexError, TypeError, AttributeError, RuntimeError,
            subprocess.SubprocessError):
        return False


def shared_processes(cfg: dict) -> tuple[str, ...]:
    """Что Эра сама запускает у Strata и что нельзя убивать вместе с процессом Эры:
    сервер по strata_config либо команду запуска пресета."""
    if cfg.get("strata_config"):
        server_path = cfg.get("strata_server") or str(
            Path(cfg["strata_config"]).resolve().parent / "serve" / "server.py")
        return (str(server_path),)
    command = cli() if enabled(cfg) else None
    return (command,) if command else ()
