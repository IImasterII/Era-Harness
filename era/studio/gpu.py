"""Диспетчер видеопамяти: одна карта — языковой модели, лёгким задачам и тяжёлой генерации.

На карте постоянно живёт языковая модель — Qwen в Basalt или Strata, либо Mistral
в chonk.cpp (профили в era.backends). Лёгкие задачи (эффекты, озвучка — единицы
ГиБ) идут параллельно с ней, если измеренного свободного места хватает. Средние и
тяжёлые (картинки, музыка — 8–15 ГиБ) идут по очереди: Эра освобождает карту и
возвращает модель. У Basalt для этого есть /pause, /wake и /v1/load,
у Strata — /v1/unload и /v1/load
(настройки запуска не меняются); у chonk ручек нет — он останавливается и
запускается заново.

Согласование потоков и процессов:
  gpu.lock        межпроцессный байтовый замок (msvcrt на Windows, fcntl дальше) —
                  очередь эксклюзивных; ОС отпускает его сама, если владелец умер;
  slots/*.json    лёгкие слоты {name, pid, create_time, need_mib, since}; чужие
                  протухшие (процесса нет или у него другое время создания — pid
                  переиспользован) подчищаются при каждом обращении;
  RLock           внутрипроцессная очередь к карте.

Ни одна точка ожидания не висит вечно: у HTTP-вызовов, nvidia-smi и очередей
свои таймауты, у слота в целом — wait_s (не дождались — StudioBusy).
"""
from __future__ import annotations

import json
import os
import re
import subprocess
import threading
import time
import uuid
from contextlib import contextmanager
from dataclasses import dataclass
from typing import Callable, Iterator

from era import backends, runtime
from era.studio import StudioBusy, StudioError
from era.studio import basalt, strata

# паузы ожидания — константы модуля, чтобы тесты не ждали по-настоящему
_POLL_S = 0.2                # шаг опроса: чужой эксклюзивный слот, лёгкие слоты
_RETRY_S = 1.0               # пауза между повторами /v1/unload после отказа
_SLOT_MAX_AGE_S = 4 * 3600   # предел жизни файла лёгкого слота: зависший владелец
                             # не держит очередь вечно (лёгкие задачи минутные)

_PROCESS_LOCK = threading.RLock()     # внутрипроцессная очередь к карте
_EXCLUSIVE_LOCK = threading.Lock()
_EXCLUSIVE: int | None = None         # идентификатор потока-владельца эксклюзивного слота
_LOCAL = threading.local()            # слот текущего потока — для повторного входа


# ---------- измерение карты ----------

def measure() -> tuple[int, int] | None:
    """(всего, свободно) в МиБ по nvidia-smi; None — карты или утилиты нет:
    проверки места тогда пропускаются, модель всё равно выгружается."""
    cmd = ["nvidia-smi", "--query-gpu=memory.total,memory.free",
           "--format=csv,noheader,nounits"]
    try:
        run = subprocess.run(cmd, capture_output=True, text=True, encoding="utf-8",
                             errors="replace", timeout=10,
                             creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    except (OSError, subprocess.SubprocessError):
        return None                      # утилиты нет или она не ответила в срок
    line = next((s for s in (run.stdout or "").splitlines() if re.search(r"\d", s)), "")
    numbers = re.findall(r"\d+", line)
    if run.returncode != 0 or len(numbers) < 2:
        return None
    return int(numbers[0]), int(numbers[1])


# ---------- состояние ----------

def _dir() -> str:
    """Папка состояния диспетчера: data/state/gpu внутри ERA_DATA_DIR —
    изоляция лабораторных запусков работает сама. Берём DATA_DIR в момент
    вызова (как config.path_in_data), а не константу STATE_DIR: тесты
    подменяют именно DATA_DIR, и очередь не должна писать в данные владельца."""
    from era import config

    return os.path.join(config.DATA_DIR, "state", "gpu")


def _lock_path() -> str:
    return os.path.join(_dir(), "gpu.lock")


def _slots_dir() -> str:
    return os.path.join(_dir(), "slots")


def _gpu_settings() -> dict:
    from era import studio

    return studio.settings().get("gpu") or {}


def _brain_cfg() -> dict:
    """Настройки модельного сервера активного профиля."""
    from era import config

    return config.load().get("brain") or {}


def _strata_on(cfg: dict) -> bool:
    """У Strata собственный протокол управления памятью."""
    from era import strata as era_strata

    return not backends.is_basalt(cfg) and era_strata.enabled(cfg)


def _strata_snapshot(cfg: dict) -> dict:
    """Что видно о Strata для status(): enabled False — не настроена,
    loaded/elastic None — настроена, но не ответила."""
    if not _strata_on(cfg):
        return {"enabled": False, "loaded": None, "elastic": None}
    try:
        info = strata.status(cfg)
    except Exception:                    # noqa: BLE001 — панель не падает от студии
        info = None
    return {"enabled": True,
            "loaded": bool(info.get("loaded")) if info else None,
            "elastic": bool(info.get("elastic")) if info else None}


def status() -> dict:
    """Состояние карты для панели и решений: сколько всего/свободно, держит ли
    кто-то карту целиком, какие лёгкие задачи живут и что отвечает сервер."""
    live = _cleanup_slots()
    measured = measure()
    cfg = _brain_cfg()
    result = {
        "total_mib": measured[0] if measured else None,
        "free_mib": measured[1] if measured else None,
        "exclusive": exclusive_active(),
        "light": [{"name": rec.get("name"), "pid": rec.get("pid"),
                   "need_mib": rec.get("need_mib"), "since": rec.get("since")}
                  for rec in live],
        "strata": _strata_snapshot(cfg),
    }
    if backends.is_basalt(cfg):
        state = basalt.status(cfg) or {}
        result["basalt"] = {"enabled": True, "loaded": state.get("loaded"),
                            "paused": state.get("paused", False) if state else None}
    return result


# ---------- лёгкие слоты (файлы) ----------

def _read_json(path: str) -> dict | None:
    try:
        with open(path, encoding="utf-8") as f:
            data = json.load(f)
    except (OSError, ValueError):
        return None
    return data if isinstance(data, dict) else None


def _unlink(path: str) -> None:
    try:
        os.unlink(path)
    except OSError:
        pass                             # не успели / не наше — доживёт до следующей уборки


def _process_matches(pid, create_time) -> bool:
    """Владелец слота жив и это тот же процесс: pid могли переиспользовать,
    поэтому сверяем время создания (как jobs.py отличает свои задачи)."""
    try:
        import psutil

        return abs(psutil.Process(int(pid)).create_time() - float(create_time)) <= 0.05
    except ImportError:
        return True                      # без psutil чужие файлы не трогаем
    except Exception:                    # noqa: BLE001 — нет процесса или битая запись
        return False


def _cleanup_slots() -> list[dict]:
    """Читает лёгкие слоты, подчищает чужие протухшие. Возвращает живые."""
    try:
        names = os.listdir(_slots_dir())
    except OSError:
        return []
    live = []
    for name in names:
        if not name.endswith(".json"):
            continue                     # .tmp-заготовки не трогаем — их ещё пишут
        path = os.path.join(_slots_dir(), name)
        rec = _read_json(path)
        if rec is None:
            _unlink(path)                # повреждённый мусор — убрать
            continue
        since = rec.get("since")
        expired = (not isinstance(since, (int, float))
                   or time.time() - float(since) > _SLOT_MAX_AGE_S
                   or not _process_matches(rec.get("pid"), rec.get("create_time")))
        if expired:
            _unlink(path)
            continue
        live.append(rec)
    return live


def _register_light(name: str, need_mib: int) -> str:
    """Файл лёгкого слота — маркер «на карте живёт лёгкая задача»: эксклюзив
    дождётся его конца, а если владелец умрёт — файл подчистят."""
    import psutil

    folder = _slots_dir()
    try:
        os.makedirs(folder, exist_ok=True)
    except OSError as exc:
        raise StudioError(f"Не создалась папка состояния {folder}: {exc}") from exc
    try:
        create_time = psutil.Process().create_time()
    except Exception:                    # noqa: BLE001 — psutil капризничает редко
        create_time = time.time()
    rec = {"name": name, "pid": os.getpid(), "create_time": create_time,
           "need_mib": int(need_mib), "since": time.time()}
    path = os.path.join(folder, f"{os.getpid()}-{uuid.uuid4().hex}.json")
    tmp = f"{path}.tmp"
    try:
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(rec, f)
        os.replace(tmp, path)            # атомарно: читатель не увидит полуфайл
    except OSError as exc:
        _unlink(tmp)
        raise StudioError(f"Не записался слот лёгкой задачи {path}: {exc}") from exc
    return path


# ---------- межпроцессный замок ----------

def _lock_byte(handle) -> bool:
    """Попробовать захватить первый байт файла замка. True — получилось."""
    if os.name == "nt":
        import msvcrt

        msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
    else:
        import fcntl

        fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
    return True


def _unlock_byte(handle) -> None:
    if os.name == "nt":
        import msvcrt

        msvcrt.locking(handle.fileno(), msvcrt.LK_UNLCK, 1)
    else:
        import fcntl

        fcntl.flock(handle.fileno(), fcntl.LOCK_UN)


def _open_lock() -> object:
    """Описатель файла замка с гарантированным первым байтом: замок ставится
    на реальный байт, а не «за концом файла» — иначе две пробы в разных
    процессах обе «захватят» пустоту и обе сочтут карту занятой."""
    path = _lock_path()
    try:
        os.makedirs(os.path.dirname(path), exist_ok=True)
        handle = open(path, "a+b")
    except OSError as exc:
        raise StudioError(f"Не открылся замок карты {path}: {exc}") from exc
    try:
        handle.seek(0, os.SEEK_END)
        if handle.tell() == 0:
            handle.write(b"0")
            handle.flush()
    except OSError as exc:
        handle.close()
        raise StudioError(f"Не записался замок карты {path}: {exc}") from exc
    return handle


def _lock_busy() -> bool:
    """Занят ли межпроцессный замок: кто-то держит эксклюзив (может, в другом
    процессе). Проба своим описателем — замок другого потока того же процесса
    тоже не дастся."""
    try:
        with _open_lock() as handle:
            handle.seek(0)
            try:
                _lock_byte(handle)
            except OSError:
                return True
            try:
                _unlock_byte(handle)
            except OSError:
                pass
    except (OSError, StudioError):
        return False                     # файл замка не открылся — никто не держит
    return False


@contextmanager
def _card_lock(timeout_s: float):
    """Межпроцессный замок карты. Не дождались в срок — StudioBusy: очередь
    обязана кончаться. ОС отпустит замок сама, если владелец умрёт."""
    with _open_lock() as handle:
        acquired = False
        deadline = time.monotonic() + max(0.0, float(timeout_s))
        try:
            while True:
                runtime.checkpoint()
                try:
                    handle.seek(0)
                    _lock_byte(handle)
                    acquired = True
                    break
                except OSError:
                    if time.monotonic() >= deadline:
                        raise StudioBusy(
                            "Видеокарта занята тяжёлой задачей студии: не дождались "
                            "своей очереди — попробуйте ещё раз через несколько минут.")
                    runtime.sleep(_POLL_S)
            yield
        finally:
            if acquired:
                try:
                    handle.seek(0)
                    _unlock_byte(handle)
                except OSError:
                    pass                 # замок отпустится при закрытии описателя


@contextmanager
def _process_guard(deadline: float):
    """Внутрипроцессная очередь к карте: RLock с тем же предельным сроком,
    что и всё остальное ожидание — зависшая задача не держит очередь вечно."""
    while True:
        runtime.checkpoint()
        if _PROCESS_LOCK.acquire(timeout=min(_POLL_S, max(0, deadline - time.monotonic()))):
            break
        if time.monotonic() >= deadline:
            raise StudioBusy("Видеокарта занята тяжёлой задачей студии в этой же "
                             "программе: не дождались своей очереди — попробуйте ещё раз позже.")
    try:
        yield
    finally:
        _PROCESS_LOCK.release()


# ---------- эксклюзив и барьер ----------

def _mark_exclusive(on: bool) -> None:
    global _EXCLUSIVE
    with _EXCLUSIVE_LOCK:
        _EXCLUSIVE = threading.get_ident() if on else None


def exclusive_active() -> bool:
    """Держит ли кто-то эксклюзивный слот прямо сейчас: в этом процессе (флаг
    потока-владельца) или в соседнем (межпроцессный замок занят)."""
    with _EXCLUSIVE_LOCK:
        if _EXCLUSIVE is not None:
            return True
    return _lock_busy()


def wait_model(cancelled: Callable[[], bool] = lambda: False,
               timeout_s: float = 1800.0) -> bool:
    """Барьер для запросов к языковой модели: пока держат эксклюзивный слот,
    модель выгружена с карты — запрос «в пустоту» был бы ошибкой, ждём.
    True — можно идти; False — отмена или истёк срок ожидания. Владелец
    эксклюзивного слота проходит мгновенно (сам себя не ждёт)."""
    held = getattr(_LOCAL, "slot", None)
    if held is not None and held.get("exclusive"):
        return True
    limit = time.monotonic() + max(0.0, float(timeout_s))
    while exclusive_active():
        if cancelled() or time.monotonic() >= limit:
            return False
        time.sleep(_POLL_S)
    return True


# ---------- тексты для владельца ----------

def _busy_text(measured, need: int, margin: int, *, silent: bool = False) -> str:
    """Понятный отказ: сколько свободно, сколько нужно, что делать."""
    numbers = (f"свободно {measured[1]} из {measured[0]} МиБ" if measured
               else "сколько свободно — неизвестно (nvidia-smi не отвечает)")
    if silent:
        cfg = _brain_cfg()
        if backends.is_basalt(cfg):
            tail = "не удалось освободить карту через Basalt — проверьте выбранный сервер"
        elif backends.is_chonk(cfg):
            tail = "Сервер модели не отвечает — проверьте, что он запущен"
        else:
            tail = "Strata не отвечает — проверьте, что сервер модели запущен"
    else:
        tail = ("закройте программы, занявшие карту (игры, редакторы, браузер "
                "с ускорением видео), и повторите позже")
    return (f"Не хватает видеопамяти: {numbers}, нужно ≈{need} МиБ "
            f"(с запасом — {need + margin} МиБ). {tail}.")


def _no_strata_text(measured, need: int, margin: int) -> str:
    """Сервер — не Strata: просить его освободить память Эра не умеет,
    эксклюзивная задача идёт только когда место уже свободно."""
    numbers = (f"свободно {measured[1]} из {measured[0]} МиБ" if measured
               else "сколько свободно — неизвестно")
    return (f"Не хватает видеопамяти: {numbers}, нужно ≈{need} МиБ "
            f"(с запасом — {need + margin} МиБ). Эра не может попросить языковую "
            "модель освободить карту (сервер Strata не настроен) — закройте "
            "программы, занявшие карту, или настройте Strata.")


def _tight_note(measured, need: int) -> None:
    """Предупреждение в журнал: идём почти впритык, генерация будет медленнее."""
    free = measured[1] if measured else 0
    print(f"[studio] памяти впритык: свободно {free}, план {need} — будет "
          "медленнее", flush=True)


# ---------- очередь: лёгкие и эксклюзивные ----------

def _wait_exclusive_gone(deadline: float) -> None:
    """Дождаться конца чужого эксклюзивного слота; не дождались — StudioBusy."""
    while exclusive_active():
        if time.monotonic() >= deadline:
            raise StudioBusy("Видеокарта занята тяжёлой задачей студии (картинки, "
                             "музыка): не дождались своей очереди — попробуйте "
                             "ещё раз позже.")
        runtime.sleep(_POLL_S)


def _try_light(name: str, need: int, margin: int, deadline: float) -> str | None:
    """Попытка лёгкой задачи в параллель: зарегистрировать слот, если свободного
    места хватает (свободно − запас ≥ потребность) и никто не держит карту
    целиком. None — эскалация: дальше как эксклюзивная. Замок карты берём на
    миллисекунды — только чтобы «измерили и записались» случились как одно
    целое, даже когда решения принимают два процесса."""
    while True:
        if exclusive_active():
            _wait_exclusive_gone(deadline)   # идёт тяжёлая — карты нам сейчас не дают
            continue
        budget = deadline - time.monotonic()
        if budget <= 0:
            raise StudioBusy("Видеокарта занята тяжёлой задачей студии: не дождались "
                             "своей очереди — попробуйте ещё раз позже.")
        try:
            with _card_lock(min(5.0, budget)):
                _cleanup_slots()
                measured = measure()
                free = measured[1] if measured else None
                if free is None or free - margin >= need:
                    return _register_light(name, need)
                return None                  # рядом с моделью места мало — в тяжёлую очередь
        except StudioBusy:
            _wait_exclusive_gone(deadline)   # замок успел забрать кто-то тяжёлый


def _wait_light_slots(deadline: float) -> None:
    """Эксклюзив дожидается конца лёгких слотов: они держат свою часть карты.
    Протухшие файлы подчищаются здесь же; не дождались в срок — StudioBusy."""
    while True:
        live = _cleanup_slots()
        if not live:
            return
        if time.monotonic() >= deadline:
            names = ", ".join(sorted({str(rec.get("name")) for rec in live}))
            raise StudioBusy(f"Карту держат лёгкие задачи студии ({names}): не "
                             "дождались своей очереди — попробуйте ещё раз позже.")
        runtime.sleep(_POLL_S)


def _unload_with_retries(cfg: dict, deadline: float) -> bool:
    """При занятой Strata ждём короткими интервалами, чтобы проверять отмену
    между ответами 409. После успешной выгрузки сначала запоминаем, что вернуть."""
    stubborn = 0                     # отказы не-409 подряд: тишина, 503, чужой сервер
    while True:
        runtime.checkpoint()
        budget = deadline - time.monotonic()
        if budget <= 0:
            return False
        code = strata.unload(cfg, wait_s=min(5, max(1, int(budget))))
        if code is not None and 200 <= code < 300:
            return True
        stubborn = 0 if code == 409 else stubborn + 1
        if stubborn >= 3 or time.monotonic() >= deadline:
            return False
        runtime.sleep(_RETRY_S)


def _admit_after_release(measured, need: int, margin: int, slack: int) -> None:
    """Проверка места, когда модель с карты уже сошла. Строгий запас нужен был
    рядом с моделью; теперь карта наша целиком — ComfyUI сам заполняет
    свободное и при нехватке выгружает веса в ОЗУ (медленнее, но работает),
    поэтому «впритык» идём с предупреждением, а совсем мало — отказ."""
    if measured is None:
        return                           # замера нет — проверки места пропускаются
    free = measured[1]
    if free - margin >= need:
        return
    if free >= need - slack:
        _tight_note(measured, need)
        return
    raise StudioBusy(_busy_text(measured, need, margin))


def _admit_without_server(measured, need: int, margin: int, slack: int) -> None:
    """Сервер молчит, а карта — судя по замеру — свободна: выгружать нечего,
    поэтому тяжёлая задача идёт как после выгрузки (впритык — с предупреждением).
    Если модель на самом деле стоит на карте, замер это покажет: свободного
    мало — отказ. Лёгким здесь не место: им рядом с моделью нужен строгий запас."""
    if measured is None:
        return
    try:
        _admit_after_release(measured, need, margin, slack)
    except StudioBusy:
        raise StudioBusy(_busy_text(measured, need, margin, silent=True)) from None


@dataclass(frozen=True)
class _BasaltPause:
    # Настройки могут поменяться, пока другая модель ждёт освобождения карты.
    cfg: dict
    reload: bool


@dataclass(frozen=True)
class _StrataPause:
    cfg: dict
    kind: str


def _secure_memory(need: int, margin: int, slack: int, *, light: bool,
                   deadline: float) -> tuple[str, int] | _BasaltPause | _StrataPause | None:
    """Освободить карту для эксклюзивной задачи. Возвращает, как вернуть всё
    как было: _StrataPause с load — выгрузили модель, с vram — взяли у неё
    память через эластику; («chonk», 0) — остановили chonk.cpp; _BasaltPause —
    приостановили Basalt; None — карту не трогали, возвращать нечего."""
    measured = measure()
    runtime.checkpoint()
    free = measured[1] if measured else None
    if free is not None and free - margin >= need:
        return None                      # хватает даже рядом с моделью — не трогаем
    cfg = _brain_cfg()
    if backends.is_basalt(cfg):
        reload = basalt.pause(cfg, deadline=deadline)
        if reload is None:
            _admit_without_server(measured, need, margin, slack)
            return None
        token = _BasaltPause(cfg, reload)
        try:
            _admit_after_release(measure(), need, margin, slack)
        except BaseException:
            _restore_memory(token)
            raise
        return token
    if backends.is_chonk(cfg):
        # chonk.cpp отдаёт карту только целиком и только остановкой процесса
        if backends.chonk_process() is None:
            if measured is None:         # замера нет — проверки места пропускаются
                return None
            _admit_without_server(measured, need, margin, slack)
            return None
        if not backends.pause_chonk():
            raise StudioBusy(_busy_text(measured, need, margin, silent=True))
        try:
            _admit_after_release(measure(), need, margin, slack)
        except BaseException:
            backends.restore_chonk()     # токен ещё не у вызывающего — вернём сами
            raise
        return ("chonk", 0)
    if not _strata_on(cfg):
        if measured is None:             # замера нет — проверки места пропускаются
            return None
        raise StudioBusy(_no_strata_text(measured, need, margin))
    info = strata.status(cfg)            # None — сервер молчит или это не Strata
    runtime.checkpoint()
    if info is None or not info.get("strata"):
        if light:
            raise StudioBusy(_busy_text(measured, need, margin, silent=True))
        _admit_without_server(measured, need, margin, slack)
        return None
    if light and info.get("elastic"):
        # эластика — только лёгкой задаче: тяжёлой нужна карта целиком
        reserve = need + margin
        got = strata.shrink(cfg, reserve)
        if got is not None and got >= reserve:
            return _StrataPause(cfg, "vram")
        # не отдал (или отдал меньше) — падаем дальше, до полной выгрузки
    if not info.get("loaded", True):
        # модель уже выгружена (кем-то раньше): впритык идём, совсем мало — отказ
        _admit_after_release(measured, need, margin, slack)
        return None                      # выгрузкой не занимались — возвращать нечего
    if not _unload_with_retries(cfg, deadline):
        # выгрузить не вышло (сервер молчит или занят): решает замер — модель
        # могла остаться на карте; лёгкой по-прежнему нужен строгий запас
        measured = measure()
        if light:
            free = measured[1] if measured else None
            if free is None or free - margin >= need:
                return None
            raise StudioBusy(_busy_text(measured, need, margin, silent=True))
        _admit_without_server(measured, need, margin, slack)
        return None
    try:
        _admit_after_release(measure(), need, margin, slack)
    except BaseException:
        # slot() ещё не получил указание на возврат Strata.
        _restore_memory(_StrataPause(cfg, "load"))
        raise
    return _StrataPause(cfg, "load")


def _restore_memory(restore: tuple[str, int] | _BasaltPause | _StrataPause | None) -> None:
    """Вернуть карту «как было»: выгружали модель — загрузить; забирали память
    через эластику — отдать назад (reserve_mib: null); остановленный chonk.cpp —
    запустить. Ошибка пишется в журнал, но не поднимается: результат задачи уже
    получен и важнее."""
    if not restore:
        return
    try:
        if isinstance(restore, _BasaltPause):
            if not basalt.restore(restore.cfg, reload=restore.reload):
                print("[studio] Не удалось вернуть Basalt. Выберите модель заново.", flush=True)
            return
        if isinstance(restore, tuple) and restore[0] == "chonk":
            if not backends.restore_chonk():
                print("[studio] не вернул Mistral 5 Nano на карту (chonk.cpp не ответил) — "
                      "выберите модель в настройках ещё раз.", flush=True)
            return
        # Выбор в настройках уже мог измениться, пока пользователь ждёт карту.
        cfg, kind = restore.cfg, restore.kind
        if kind == "load":
            code = strata.load(cfg)
            if code is None or not 200 <= code < 300:
                print(f"[studio] не вернул модель на карту (POST /v1/load: "
                      f"{'нет ответа' if code is None else f'HTTP {code}'}) — "
                      "следующая фраза диалога попробует сама.", flush=True)
        elif kind == "vram":
            if not strata.release(cfg):
                print("[studio] не вернул зарезервированную память модели "
                      "(POST /v1/vram — нет ответа): модель доберёт её при "
                      "следующем запросе.", flush=True)
    except Exception as exc:             # noqa: BLE001 — возврат не затирает результат
        print(f"[studio] ошибка возврата видеопамяти: {exc}", flush=True)


@contextmanager
def slot(name: str, need_mib: int, *, wait_s: float | None = None) -> Iterator[dict]:
    """Контекст «я занял карту».

    Лёгкая задача (≤ share_limit_mib): если прямо сейчас свободно − запас ≥
    потребность — стартует в параллель с моделью, остаётся только файл-слот.
    Иначе (или если карта занята эксклюзивом) — эскалация: дальше как
    эксклюзивная. Эксклюзивная берёт межпроцессный замок, дожидается конца
    лёгких слотов, просит модель уступить память (выгрузка, а для лёгкой при
    включённой эластике — /v1/vram) и держит карту до конца задачи. В finally
    всё возвращается как было; wait_s — предел всех ожиданий вместе,
    не дождались — StudioBusy с текстом для владельца."""
    runtime.checkpoint()
    held = getattr(_LOCAL, "slot", None)
    if held is not None:                 # вложенный вызов: слот уже занят этим потоком
        yield held
        return

    gpu_cfg = _gpu_settings()
    need = max(1, int(need_mib))
    margin = max(0, int(gpu_cfg.get("margin_mib") or 700))
    slack = max(0, int(gpu_cfg.get("slack_mib") or 1500))
    share_limit = int(gpu_cfg.get("share_limit_mib") or 6000)
    if wait_s is None:
        wait_s = float(gpu_cfg.get("wait_s") or 240.0)
    deadline = time.monotonic() + max(0.0, float(wait_s))
    info = {"name": name, "need_mib": need, "exclusive": False}
    _LOCAL.slot = info
    slot_file: str | None = None
    try:
        if need <= share_limit:
            slot_file = _try_light(name, need, margin, deadline)
        if slot_file is None:
            # тяжёлая задача или эскалация лёгкой: карта целиком до конца задачи
            with _process_guard(deadline):
                with _card_lock(deadline - time.monotonic()):
                    info["exclusive"] = True
                    _mark_exclusive(True)
                    try:
                        _cleanup_slots()
                        _wait_light_slots(deadline)
                        restore = _secure_memory(need, margin, slack,
                                                 light=need <= share_limit,
                                                 deadline=deadline)
                        try:
                            runtime.checkpoint()
                            yield info
                        finally:
                            _restore_memory(restore)   # ошибки — в журнал, не вверх
                    finally:
                        _mark_exclusive(False)
                        info["exclusive"] = False
            return
        runtime.checkpoint()
        yield info                     # лёгкая: замок отпущен, место помечено файлом
    finally:
        _LOCAL.slot = None
        if slot_file is not None:
            _unlink(slot_file)
