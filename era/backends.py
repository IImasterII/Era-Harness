"""Выбор языковой модели: какие серверы знает Эра и как ими управлять.

Одна видеокарта — одна модель. Профили:
  basalt     Qwen4 35B NVFP4 в Basalt, 512K. basalt1m открывает 1M.
  qwen4      Qwen4 35B в Strata через сохранённый пресет, порт 8080.
  flashnext  Qwen3.8-Flash-Next в Strata, порт 8080. Запускается Brain как
             прежде (era.brain.Brain._start_strata); модель выгружается и
             возвращается официальными ручками сервера (/v1/unload, /v1/load).
  mistral    Mistral 5 Nano в chonk.cpp, порт 8095. Ручек выгрузки у него нет:
             карту освобождает только остановка процесса llama-server.exe.

Какая секция brain действует — решает config.load(): для mistral она подменяет
адрес, ключ и запас ответа (brain_cfg), остальной код Эры об этом не знает.

Переключение идёт под общим замком видеокарты (era.studio.gpu): тяжёлая
генерация не начнётся посреди загрузки, а запросы модели ждут (wait_idle —
его зовёт Brain._wait_studio_barrier). При выходе Эра останавливает только
свой chonk и свой Basalt. Strata остаётся работать, как и раньше.
"""
from __future__ import annotations

import subprocess
import sys
import threading
import time
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path

from era import basalt, config, strata as era_strata

PROFILES = {
    "basalt": {
        "title": "Qwen4 35B · 512K", "engine": "Basalt", "kind": "basalt",
        "port": basalt.PORT, "model": basalt.MODEL, "vision": True,
        "ctx": basalt.CONTEXTS["basalt"], "note": "NVFP4, один поток",
    },
    "basalt1m": {
        "title": "Qwen4 35B · 1M", "engine": "Basalt", "kind": "basalt",
        "port": basalt.PORT, "model": basalt.MODEL, "vision": True,
        "ctx": basalt.CONTEXTS["basalt1m"], "note": "Длинный контекст · больше нагрузки на память",
    },
    "qwen4": {
        "title": "Qwen4 35B · 256K", "engine": "Strata", "kind": "strata", "port": 8080,
        "model": "qwen4-35b-a3b-ud-q4_k_xl", "vision": True,
        "preset": "Qwen4 Q4_K_XL", "note": "Один поток, контекст 256K, DFlash2",
    },
    "flashnext": {
        "title": "Qwen3.8 Flash Next", "engine": "Strata", "kind": "strata", "port": 8080,
        "model": "qwen3.8-flash-next", "vision": True,
        "note": "Альтернативная модель в Strata",
    },
    "mistral": {
        "title": "Mistral 5 Nano", "engine": "chonk.cpp", "kind": "chonk", "port": 8095,
        "root": Path("C:/hyperai/chonk.cpp"), "ctx": 131072, "vision": False,
        "note": "Сильнее в сложных задачах, всегда размышляет (ответ не мгновенный), без зрения",
    },
    "api": {
        "title": "Подключить по API", "engine": "API", "kind": "api",
        "vision": False, "note": "OpenAI-совместимый сервер",
    },
}
DEFAULT = "flashnext"
SHOWN = ("title", "engine", "note", "vision")   # что о профиле уходит в панель
CHONK_MAX_TOKENS = 32768      # запас «размышление + ответ» под контекст chonk 131072
_STRATA_KEYS = ("strata_port", "strata_config", "strata_python", "strata_server", "strata_preset",
                "strata_vision_mmproj", "reasoning_budget_tokens")

# У Mistral нет режима «без размышлений»: none и off сервер молча превращает
# в high. Самый короткий уровень — low.
_EFFORT = {"none": "low", "off": "low", "": "low", "minimal": "low", "medium": "low",
           "false": "low", "low": "low", "high": "high", "xhigh": "max", "max": "max"}
# выборка по карточке Mistral: без штрафов за повторы — они портят JSON
_MISTRAL_SAMPLING = {"temperature": 1.0, "top_p": 1.0, "min_p": 0.005}

_CARD_WAIT_S = 300          # очередь к карте: сколько ждать чужой тяжёлой задачи
_START_S = 600              # большая модель грузится не одну минуту
# chonk закрепляет 46,5 ГиБ. Проверено вживую 21.12.2026 (Эра): старт при
# 44,9 ГиБ свободных занял 33 с; недостающее Windows добирает у других программ.
_RAM_FOR_CHONK = 40 << 30
_RAM_WAIT_S = 10            # память возвращается системе не мгновенно
_LOCK = threading.RLock()   # одно переключение за раз
_IDLE = threading.Condition()
_state = {"busy": None, "error": None, "depth": 0}
_ours: set[str] = set()     # chonk, запущенный Эрой: при выходе останавливается


@dataclass
class _Launch:
    process: subprocess.Popen | None
    port: int
    command: str = ""
    preset: str = ""
    owner: str = ""
    server: era_strata.Listener | None = None


_launch: _Launch | None = None


# ---------- профиль и его настройки ----------

def active() -> str:
    name = str((config.load().get("brain") or {}).get("backend") or DEFAULT)
    return name if name in PROFILES else DEFAULT


def profile(ident: str | None = None) -> dict:
    return dict(PROFILES[ident or active()])


def available_profiles(brain: dict) -> tuple[str, ...]:
    optional = basalt.installed(brain)
    return tuple(key for key in PROFILES if optional or key not in basalt.CONTEXTS)


def choices() -> list[dict]:
    cfg = config.load()
    rows = [{"id": key, **{k: PROFILES[key][k] for k in SHOWN}}
            for key in available_profiles(cfg.get("brain") or {})]
    api = cfg.get("model_api")
    if isinstance(api, dict) and api.get("model") and api.get("base_url"):
        row = next(r for r in rows if r["id"] == "api")
        row.update(title=str(api["model"]), note="Подключение по API", vision=bool(api.get("vision")))
    return rows


def is_basalt(brain: dict | None) -> bool:
    return (brain or {}).get("backend") in basalt.CONTEXTS


def context_length(brain: dict) -> int:
    profile = PROFILES.get(brain.get("backend"), {})
    return int(profile.get("ctx") or brain.get("context_length") or 262144)


def is_chonk(brain: dict | None) -> bool:
    """Профиль chonk по секции brain (или её части): без ключа — Strata, как прежде."""
    kind = PROFILES.get(str((brain or {}).get("backend") or DEFAULT))
    return bool(kind) and kind["kind"] == "chonk"


def brain_cfg(brain: dict, api: dict | None = None) -> dict:
    """Секция brain активного профиля. Для Strata — как есть; для chonk — другой
    адрес, без ключа и ручек Strata, с запасом ответа под её контекст и
    встроенным движком диалога (dsh под Mistral не настраивался)."""
    if is_basalt(brain):
        out = {k: v for k, v in brain.items() if k not in _STRATA_KEYS}
        reasoning = out.get("basalt_reasoning_effort") or "none"
        out.update(model=basalt.MODEL, smart_model=basalt.MODEL, fast_model=None,
                   base_url=basalt.URL + "/v1", api_key="", vision=True, keep_alive=False,
                   context_length=context_length(brain), only_loaded=True,
                   reasoning_effort=reasoning, agent_reasoning_effort=reasoning)
        return out
    if brain.get("backend") == "api":
        from era import model_api

        settings = model_api.settings(api if api is not None else brain)
        out = {k: v for k, v in brain.items() if k not in _STRATA_KEYS}
        out.update(settings, api_key="", smart_model=settings["model"], fast_model=None,
                   agent_max_tokens=settings["max_tokens"], dialog_engine="native")
        out["request_timeout_s"] = out.get("request_timeout_s") or 180
        return out
    if brain.get("backend") == "qwen4":
        profile4 = PROFILES["qwen4"]
        # Не передавать Qwen4 конфигурацию весов и проектора Flash Next.
        out = {k: v for k, v in brain.items() if k not in _STRATA_KEYS}
        out.update(model=profile4["model"], smart_model=profile4["model"], fast_model=None,
                   strata_port=profile4["port"], base_url="http://127.0.0.1:8080/v1",
                   api_key="", strata_preset=profile4["preset"])
        return out
    if not is_chonk(brain):
        return brain
    target = PROFILES["mistral"]
    out = {k: v for k, v in brain.items() if k not in _STRATA_KEYS}
    model_id = str(target["root"] / "models" / "NemoChonk-Nano-95B-A7B-Preview-Q8_0-MXFP4.gguf")
    out.update(base_url=f"http://127.0.0.1:{target['port']}/v1", model=model_id,
               smart_model=model_id, fast_model=None, api_key="", dialog_engine="native")
    for key in ("max_tokens", "agent_max_tokens"):
        if out.get(key):
            out[key] = min(int(out[key]), CHONK_MAX_TOKENS)
    return out


def effort(value):
    """Уровень рассуждений, понятный Mistral."""
    return _EFFORT.get(str(value or "").strip().lower(), "low")


def sampling() -> dict:
    return dict(_MISTRAL_SAMPLING)


# ---------- состояние: панель и ожидающие запросы ----------

def busy() -> str | None:
    with _IDLE:
        return _state["busy"]


def error() -> str | None:
    with _IDLE:
        return _state["error"]


def announce(ident: str | None = None) -> None:
    """Сразу показать в панели, что загрузка началась: её ведёт другой поток."""
    _begin(profile(ident)["title"])


def _begin(title: str) -> None:
    with _IDLE:
        if not _state["depth"]:
            _state.update(busy=f"Загружаю {title}…", error=None)
        _state["depth"] += 1
        _IDLE.notify_all()


def finish(error: str | None = None) -> None:
    """Закрыть одну загрузку, включая уже работающий сервер и ошибки запуска."""
    with _IDLE:
        if error:
            _state["error"] = error
        _state["depth"] -= 1
        if not _state["depth"]:
            _state["busy"] = None
        _IDLE.notify_all()


def restoring(ident: str) -> None:
    """Keep the loading barrier closed during a second, independent attempt."""
    with _IDLE:
        if _state["depth"] == 1:
            _state.update(busy=f"Возвращаю {profile(ident)['title']}…", error=None)


def wait_idle(cancel=lambda: False, timeout_s: float = 900.0) -> bool:
    """Подождать конца загрузки или выгрузки модели. False — отмена или истёк срок."""
    deadline = time.monotonic() + timeout_s
    with _IDLE:
        while _state["busy"]:
            left = deadline - time.monotonic()
            if cancel() or left <= 0:
                return False
            _IDLE.wait(min(0.5, left))
    return True


@contextmanager
def _switching(title: str):
    """«Загружаю …» на всё время переключения; вложенные держат статус до конца
    последнего."""
    _begin(title)
    try:
        yield
    finally:
        finish()


@contextmanager
def _card(timeout_s: float = _CARD_WAIT_S):
    """Общий замок видеокарты — тот же файл, что у утилиты gpu_lock.py."""
    from era.studio import gpu

    deadline = time.monotonic() + timeout_s
    with gpu._process_guard(deadline):
        with gpu._card_lock(deadline - time.monotonic()):
            yield


def _wait(probe, timeout_s: float, cancel=lambda: False) -> bool:
    deadline = time.monotonic() + max(0.0, timeout_s)
    while True:
        try:
            if probe():
                return True
        except Exception:  # noqa: BLE001 — сервер ещё поднимается, опросим ещё раз
            pass
        if cancel() or time.monotonic() >= deadline:
            return False
        time.sleep(1.0)


# ---------- Strata ----------

def _strata_cfg() -> dict:
    """Адрес и ключ Strata — из её же процесса, как всегда (era.strata.api_key)."""
    target = PROFILES["flashnext"]
    return {"base_url": f"http://127.0.0.1:{target['port']}/v1", "strata_port": target["port"],
            "model": target["model"]}


def _strata_info() -> dict:
    """Что делает Strata: up — отвечает; model — модель, которую она обслуживает;
    loaded — стоит ли модель на карте (None — сервер не сказал)."""
    from era import strata as era_strata
    from era.studio import strata as handles

    cfg = _strata_cfg()
    out = {"up": False, "model": None, "loaded": None}
    try:
        with era_strata.client(cfg, timeout=3) as http:
            response = http.get(cfg["base_url"] + "/models")
        if response.status_code < 500:
            out["up"] = True
        if response.status_code == 200:
            out["model"] = era_strata.pick_model(response.json().get("data") or [], cfg["model"])
    except Exception:  # noqa: BLE001 — нет ответа, так и запишем
        return out
    try:
        status = handles.status(cfg)
        if status:
            out["loaded"] = bool(status.get("loaded"))
    except Exception:  # noqa: BLE001
        pass
    return out


def _unload_strata(*, wait_s: int = 30) -> bool:
    from era.studio import strata as handles

    cfg = _strata_cfg()
    for _ in range(3):
        code = handles.unload(cfg, wait_s=wait_s)
        if code is not None and 200 <= code < 300:
            return True
        if code != 409:                     # 409 — сервер занят, повторим
            break
        time.sleep(1.0)
    return _strata_info()["loaded"] is False


def note_strata_launch(process, port: int, *, command="", preset="", owner="") -> None:
    """Remember the attempt. Only a verified listener will be eligible for shutdown."""
    global _launch
    _launch = _Launch(process, port, command, preset, owner)


def confirm_strata_launch(process) -> None:
    """Bind once, during startup. Never adopt a same-name replacement at switch time."""
    launch = _launch
    if not launch or launch.process is not process or launch.server:
        return
    server = era_strata.listener(launch.port, launch.owner)
    if not server:
        return
    if launch.preset:
        if not launch.owner or not launch.command:
            return
    elif process.pid != server.pid or process.poll() is not None:
        return
    launch.server = server
    if launch.preset == PROFILES["qwen4"]["preset"]:
        era_strata.remember_launch(server, launch.owner, "qwen4")
    elif not launch.preset:
        era_strata.remember_launch(server, launch.owner, "flashnext")


def _reconnect_strata(cfg: dict) -> None:
    """Only on opening an already matching profile, never while trying to stop a server."""
    global _launch
    name = cfg.get("backend")
    if _launch is not None or name not in ("qwen4", "flashnext"):
        return
    if name == "flashnext" and not cfg.get("strata_config"):
        return
    port = era_strata.port(cfg)
    if port != PROFILES[name]["port"]:
        return
    proof = era_strata.remembered_launch(port, name)
    if not proof:
        return
    server, owner = proof
    preset = PROFILES[name].get("preset", "")
    command = era_strata.cli() if preset else ""
    if preset and not command:
        return
    _launch = _Launch(None, port, command, preset, owner, server)


def _stop_own_strata() -> None:
    """Stop this launch only, including a preset whose CLI has detached."""
    global _launch
    launch = _launch
    if not launch or not launch.server:
        return
    server = launch.server
    if era_strata.listener(launch.port, launch.owner) != server:
        _launch = None
        return  # already stopped, replaced, or no longer identifiable
    try:
        if launch.preset:
            if (not era_strata.preset_matches(launch.command, launch.preset, server)
                    or era_strata.listener(launch.port, launch.owner) != server):
                raise RuntimeError("Не удалось подтвердить активный пресет Strata. Сервер оставлен работать.")
            era_strata._run(launch.command, "launch", "--stop", "--preset", launch.preset)
        elif ((launch.process is None and launch.owner) or
              (launch.process is not None and launch.process.pid == server.pid and launch.process.poll() is None)):
            subprocess.run(["taskkill", "/F", "/T", "/PID", str(server.pid)], capture_output=True,
                           timeout=30, creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
        else:
            return
    except (OSError, subprocess.SubprocessError) as exc:
        raise RuntimeError("Не удалось остановить свой сервер Strata") from exc
    if not _wait(lambda: not era_strata.listening_pids(launch.port), 15):
        raise RuntimeError(f"Strata не освободила порт {launch.port}")
    _launch = None


# ---------- chonk.cpp ----------

def chonk_alive() -> bool:
    import httpx

    try:
        with httpx.Client(trust_env=False, timeout=3) as http:
            return http.get(f"http://127.0.0.1:{PROFILES['mistral']['port']}/health").status_code == 200
    except httpx.HTTPError:
        return False


def chonk_process():
    """Процесс llama-server.exe профиля mistral: порт 8095 и файл из папки chonk.cpp."""
    import psutil

    from era import strata as era_strata

    tail = "\\chonk.cpp\\app\\bin\\llama-server.exe"
    for proc in psutil.process_iter(["pid", "name", "exe", "cmdline"], ad_value=None):
        try:
            args = proc.info["cmdline"] or []
            if str(proc.info["name"] or "").lower() != "llama-server.exe":
                continue
            if era_strata._flag(args, "--port") != str(PROFILES["mistral"]["port"]):
                continue
            origin = str(proc.info["exe"] or (args[0] if args else "")).replace("/", "\\").lower()
            if origin.endswith(tail):
                return proc
        except psutil.Error:
            continue
    return None


def _available_ram() -> int:
    import psutil

    return psutil.virtual_memory().available


def _ram_wait() -> bool:
    return _wait(lambda: _available_ram() >= _RAM_FOR_CHONK, _RAM_WAIT_S)


def _log_note(path: str) -> str:
    """Последняя ошибка из журнала запуска — чтобы было видно, почему не вышло."""
    try:
        rows = Path(path).read_text(encoding="utf-8", errors="replace").splitlines()
    except OSError:
        return ""
    errors = [row.strip()[:220] for row in rows[-80:]
              if "error" in row.lower() or row.startswith("E ")]
    return errors[-1] if errors else ""


def chonk_files():
    root = Path(PROFILES["mistral"]["root"])
    return (root / "app" / "chonk_launch.py",
            root / "models" / "NemoChonk-Nano-95B-A7B-Preview-Q8_0-MXFP4.gguf",
            root / "models" / "mtp-NemoChonk-Nano-Q3Kout-Q2Kexp.gguf")


def start_chonk(cancel=lambda: False) -> bool:
    """Запустить chonk.cpp (команда та же, что в ярлыке «Запуск Mistral 5 Nano»)
    и дождаться готовности. Вызывающий заранее освобождает карту и память."""
    target = PROFILES["mistral"]
    root = Path(target["root"])
    launcher, model, draft = chonk_files()
    if not all(p.is_file() for p in (launcher, model, draft)):
        raise RuntimeError(f"не найдена установка chonk.cpp в {root}")
    command = [sys.executable, str(launcher), "--bin-dir", str(root / "app" / "bin"),
               "-m", str(model), "-md", str(draft), "--backend", "cuda", "--os", "windows",
               "--port", str(target["port"]), "-c", str(target["ctx"]), "--jinja",
               "--skip-ram-check"]
    flags = getattr(subprocess, "CREATE_NO_WINDOW", 0) | getattr(subprocess, "DETACHED_PROCESS", 0)
    log_path = config.path_in_data("logs", "chonk-start.log")
    with open(log_path, "a", encoding="utf-8") as log:
        process = subprocess.Popen(command, cwd=str(root), stdin=subprocess.DEVNULL, stdout=log,
                                   stderr=subprocess.STDOUT, creationflags=flags, close_fds=True)
    deadline = time.monotonic() + _START_S
    while not chonk_alive():
        # процесс запуска живёт, пока жив сервер: закончился раньше — сервер упал
        if process.poll() is not None or cancel() or time.monotonic() >= deadline:
            stop_chonk()
            detail = _log_note(log_path)
            raise RuntimeError("chonk.cpp не запустился" + (f": {detail}" if detail else
                               " — см. logs/chonk-start.log"))
        time.sleep(1.0)
    return True


def stop_chonk(timeout_s: float = 60) -> bool:
    """Остановить сервер chonk.cpp: других ручек выгрузки у него нет."""
    import psutil

    proc = chonk_process()
    if proc is None:
        return True
    try:
        proc.terminate()
        proc.wait(timeout_s)
    except psutil.NoSuchProcess:
        pass
    except psutil.TimeoutExpired:
        try:
            proc.kill()
        except psutil.Error:
            pass
    return _wait(lambda: chonk_process() is None and not chonk_alive(), timeout_s)


def pause_chonk() -> bool:
    """Освободить карту для тяжёлой задачи студии: остановить chonk."""
    with _switching(PROFILES["mistral"]["title"]):
        return stop_chonk()


def restore_chonk() -> bool:
    """Вернуть chonk на карту после тяжёлой задачи студии."""
    with _switching(PROFILES["mistral"]["title"]):
        if chonk_alive():
            return True
        try:
            start_chonk()
        except Exception:  # noqa: BLE001 — возврат не должен ронять задачу студии
            return False
        _ours.add("mistral")                # теперь это процесс Эры — она его и уберёт
        return True


# ---------- переключение ----------

def local_strata(cfg: dict) -> bool:
    """К чужому адресу настройки запуска и освобождение видеокарты неприменимы."""
    from urllib.parse import urlsplit

    from era import strata

    endpoint = urlsplit(cfg["base_url"])
    return (strata.enabled(cfg) and endpoint.hostname in ("127.0.0.1", "localhost", "::1")
            and endpoint.port == strata.port(cfg))


def matches_model(cfg: dict, model: str) -> bool:
    """Для штатных локальных профилей сервер должен назвать выбранную модель.
    Имя файла может включать путь, квантизацию и расширение."""
    if is_basalt(cfg) or cfg.get("backend") == "api":
        return model == cfg.get("model")
    name = model.replace("\\", "/").split("/")[-1].lower()
    if is_chonk(cfg):
        return name.startswith(("nemochonk", "mistral"))
    if cfg.get("backend") == "qwen4":
        return name.removesuffix(".gguf") == PROFILES["qwen4"]["model"]
    qwen = PROFILES["flashnext"]["model"]
    if local_strata(cfg) and qwen in str(cfg.get("model", "")).lower():
        return name.startswith(qwen)
    return True  # пользовательский сервер с собственным идентификатором


def release_chonk() -> None:
    if chonk_process() is not None and not stop_chonk():
        raise RuntimeError("Не удалось остановить Mistral 5 Nano. Видеокарта ещё занята.")
    _ours.discard("mistral")


def ensure_basalt(cfg: dict, cancel=lambda: False) -> bool:
    """На смене окна и при холодном старте занимаем карту до проверки /health."""
    from era.studio import gpu, strata

    if basalt.ready(cfg):
        return True
    with _LOCK, _switching(PROFILES[cfg["backend"]]["title"]):
        basalt.preflight(cfg)
        with _card():
            if cancel():
                raise RuntimeError("Загрузка Basalt отменена")
            if basalt.ready(cfg):
                return True
            if active() != cfg["backend"]:
                raise RuntimeError("Профиль уже изменился. Повторите запрос с выбранной моделью.")
            gpu._wait_light_slots(time.monotonic() + _CARD_WAIT_S)
            if chonk_process() is not None and "mistral" not in _ours:
                raise RuntimeError("Завершите отдельный запуск chonk.cpp перед запуском Basalt.")
            release_chonk()
            previous = strata.status(_strata_cfg()) if era_strata.listening_pids(8080) else None
            parked = bool(previous and previous.get("loaded"))
            if parked and not _unload_strata(wait_s=60):
                raise RuntimeError("Strata не освободила видеокарту для Basalt")
            try:
                basalt.start(cfg, cancel)
            except BaseException:
                if parked and not basalt.owned_here():
                    strata.load(_strata_cfg())
                raise
            return True


@contextmanager
def selection(cfg: dict, cancelled):
    """Не выгружать модель посреди запроса другого процесса Эры. Для Mistral
    карту берёт ensure_chonk, для Qwen держим её до подтверждения загрузки."""
    from era.runtime import model_slot
    from era.studio import strata

    path = config.path_in_data("state", "model-request.lock")
    with model_slot(path, _CARD_WAIT_S, cancelled, "переключение модели"):
        if is_basalt(cfg):
            ensure_basalt(cfg, cancelled)
            yield
            return
        if (is_chonk(cfg) or local_strata(cfg)) and basalt.external_running():
            raise RuntimeError("На видеокарте работает отдельный Basalt. "
                               "Завершите его в окне запуска перед сменой локальной модели.")
        if basalt.owned_here():
            with _LOCK, _card():
                if cancelled():
                    raise RuntimeError("Загрузка модели отменена")
                basalt.stop()
        if not local_strata(cfg):
            yield
            return
        with _LOCK, _card():
            if cancelled():
                raise RuntimeError("Загрузка модели отменена")
            release_chonk()
            # Оба пресета занимают 8080. /load возвращает прежнюю модель и не
            # меняет её веса. Перезапускаем только сервер, запущенный этой Эрой.
            other = _strata_info()
            if other["up"] and other.get("model") and not matches_model(cfg, other["model"]):
                _stop_own_strata()
                if _strata_info()["up"]:
                    raise RuntimeError("На порту 8080 работает другая Strata. Остановите её и повторите выбор.")
            elif other["up"] and other.get("model"):
                _reconnect_strata(cfg)
            # /v1/models может отвечать и после /v1/unload. Если Strata уже
            # работает без модели, запуск второго процесса не вернёт её на карту.
            reloading = (strata.status(cfg) or {}).get("loaded") is False
            if reloading:
                code = strata.load(cfg)
                if not code or not 200 <= code < 300:
                    raise RuntimeError("Strata не смогла вернуть модель на видеокарту")
            yield
            loaded = (strata.status(cfg) or {}).get("loaded")
            if loaded is False or (reloading and not loaded):
                raise RuntimeError("Strata отвечает, но модель не загружена")


def _in_place() -> bool:
    """Mistral уже на карте, Strata — без модели: переключать нечего, и общий
    замок видеокарты можно не трогать."""
    if not chonk_alive():
        return False
    other = _strata_info()
    return not (other["up"] and other["loaded"] is not False and other["model"])


def ensure_chonk(*, cancel=lambda: False, before=lambda: None) -> str | None:
    """Загрузить Mistral, другую модель — убрать с карты. None — готово, иначе
    текст ошибки. before — распоряжение Эры о своей Strata (Brain._launcher)."""
    with _LOCK, _switching(PROFILES["mistral"]["title"]):
        try:
            if _in_place():
                return None
            with _card():
                before()
                other = _strata_info()
                if other["up"] and other["loaded"] is not False and other["model"]:
                    if matches_model({"backend":"qwen4"}, other["model"]):
                        raise RuntimeError("На порту 8080 работает Qwen4 без подтверждения владения. "
                                           "Сервер оставлен работать.")
                    if not _unload_strata():  # чужой сервер остаётся, но без модели
                        raise RuntimeError("Strata не освободила видеокарту")
                if chonk_process() is not None:
                    if chonk_alive():
                        return None
                    release_chonk()             # завис, не отвечает — перезапускаем
                free = _available_ram()
                if free < _RAM_FOR_CHONK and not _ram_wait():
                    raise RuntimeError(
                        f"свободно {free / (1 << 30):.0f} ГиБ оперативной памяти, нужно не меньше 40: "
                        "модель закрепляет 46,5 ГиБ. Остановите Strata (батник «Strata — Стоп сервер») "
                        "или закройте тяжёлые программы и повторите.")
                start_chonk(cancel)             # не запустился — ошибка с текстом из журнала
                _ours.add("mistral")
        except Exception as exc:  # noqa: BLE001 — ошибка уходит в панель, а не роняет поток
            with _IDLE:
                _state["error"] = f"Не удалось загрузить {PROFILES['mistral']['title']}: {exc}"
            return _state["error"]
    return None


def release_at_exit() -> None:
    """При выходе остановить chonk, который Эра запустила сама. Strata не трогаем:
    она, как и раньше, остаётся работать до команды владельца."""
    with _LOCK:
        try:
            if "mistral" in _ours and chonk_process() is not None:
                stop_chonk()
        except Exception:  # noqa: BLE001 — выход не должен падать из-за сервера
            pass
        finally:
            _ours.clear()
