"""Загрузка конфига Эры и служебных путей."""
from __future__ import annotations

import copy
import os
import re
import threading

import yaml

BASE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
DATA_DIR = os.path.abspath(os.environ.get("ERA_DATA_DIR") or os.path.join(BASE, "data"))
MEMORY_DIR = os.path.join(DATA_DIR, "memory")
DIALOGS_DIR = os.path.join(MEMORY_DIR, "dialogs")
STATE_DIR = os.path.join(DATA_DIR, "state")
CACHE_DIR = os.path.join(DATA_DIR, "cache")

_DEFAULTS: dict = {
    "hotkey": "ctrl+alt+space",
    "tts": {},
    "stt": {"model": "small", "device": "cpu", "compute_type": "int8"},
    "brain": {"base_url": "http://localhost:1234/v1", "max_tool_calls": 8, "screen_reasoning_tokens": 1024,
              "adaptive_steps": True,
              # без model Brain падал KeyError на свежем/минимальном конфиге
              "model": "unsloth/qwen3.8-27b",
              # Старые настройки без backend сохраняют прежний локальный сервер.
              # Для новой установки профиль указан в config.example.yaml.
              "backend": "flashnext"},
    "web": {"research_pages": 8, "read_pages_max": 12, "cache_ttl_search_h": 6,
            "cache_ttl_page_h": 24, "ddg_cooldown_min": 10},
    "workdir": "workspace",
    "quick": {},
    "audio": {"silence_ms": 780, "max_ms": 30000, "timeout_ms": 7000, "pre_ms": 300,
              "vad_enabled": True, "vad_threshold": .55, "save_phrases": False},
    "memory": {"embeddings": False},
    "safety": {"audit_log": "actions.jsonl", "desktop_files": True},
    "router": {"enabled": True, "min_confidence": 0.55},
    "studio": {
        "enabled": True,
        "root": "C:/hyperai",            # папка студии (псевдоним без пробелов и кириллицы)
        "narrator": "muzhskoj-2",         # диктор новых роликов, независимо от голоса чата
        "comfy_url": "http://127.0.0.1:8188",
        "timeout_s": 300,                # потолок одной генерации ComfyUI, секунд
        "keep_comfy_s": 600,             # держать ComfyUI запущенным после задачи (модели выгружены)
        "gpu": {"margin_mib": 700,       # запас поверх заявленной потребности
                "share_limit_mib": 6000,  # что считается «лёгким» и может идти параллельно
                "wait_s": 240,           # сколько ждать своей очереди на карту
                # slack_mib — допуск «впритык» после выгрузки модели: тяжёлая модель
                # студии занимает почти всю карту, ComfyUI сам заполняет свободное
                # и при нехватке выгружает веса в ОЗУ (медленнее, но работает).
                # Лёгким рядом с загруженной Strata по-прежнему нужен строгий запас.
                "slack_mib": 1500,
                # elastic_launch: запускать Strata с ключом vram_elastic (Эра кладёт
                # его в служебную копию конфига запуска — файл владельца не меняется).
                # Тогда движок теоретически умеет отдавать часть видеопамяти
                # (POST /v1/vram), и лёгкие задачи идут параллельно диалогу без
                # выгрузки модели. Вступает в силу после перезапуска Strata; одна
                # NVIDIA-карта. ПРОВЕРЕНО ВЖИВУЮ 13.12.2026: с движком владельца
                # толку нет — он работает в резидентном режиме и отказывает команде
                # («VRAM: not with the resident low-RAM mode»); диспетчер тогда
                # как прежде выгружает модель. Поэтому выключено.
                "elastic_launch": False},
    },
    "agent": {
        "enabled": True,
        "backend": "native",
        "dsh_idle_s": 300,
        "max_steps": 200,          # интервал проверки прогресса локальной фоновой задачи
        "adaptive_steps": True,    # false сохраняет жёсткое ограничение
        "context_chars": 48000,
        "keep_last_messages": 8,
        "max_depth": 2,            # глубина вложенности subagent
        "verify_rounds": 3,        # проверка → исправление → повторная проверка
        "shift_research": True,    # смене доступен поиск в интернете через Harness
        "shift_wait_timeout_h": 12,  # часы ожидания ответа, потом смена закрывается с отчётом
        "stage_minutes": 30,       # верхняя граница этапа смены: срез + приёмка
        "stage_min_minutes": 8,    # нижняя граница этапа: короче уже не планируем
        "accept_reserve_minutes": 8,  # запас перед концом срока на приёмку и отчёт
        "polish_minutes": 60,      # финальный отрезок полной смены: закрытие дыр
        "selfcheck": True,         # самопроверка (тесты, импорт, CLI) до приёмки
        "selfcheck_timeout_s": 240,  # потолок одного прогона самопроверки, секунд
        "self_repair": True,       # ограниченная починка повторяемых сбоев кода
        "allow_shell": False,
        "blocked_commands": [],
    },
}


_DIRS_READY = False
_DIRS_LOCK = threading.Lock()
_CACHE: dict[str, tuple[tuple[int, int] | None, dict]] = {}
_CACHE_LOCK = threading.Lock()


def ensure_dirs() -> None:
    global _DIRS_READY
    if _DIRS_READY:
        return
    with _DIRS_LOCK:
        if _DIRS_READY:
            return
        for d in (DATA_DIR, MEMORY_DIR, DIALOGS_DIR, STATE_DIR, CACHE_DIR):
            os.makedirs(d, exist_ok=True)
        _DIRS_READY = True


def _settings_text(path: str) -> str:
    """У CLI без config.yaml те же настройки первого запуска, что у start_era.bat."""
    try:
        with open(path, encoding="utf-8-sig") as f:
            return f.read()
    except FileNotFoundError:
        if path != os.path.join(BASE, "config.yaml") or os.environ.get("ERA_CONFIG"):
            return ""
    try:
        with open(os.path.join(BASE, "config.example.yaml"), encoding="utf-8-sig") as f:
            return f.read()
    except FileNotFoundError:
        return ""


def configured_brain() -> dict:
    """Настройки локального сервера до наложения выбранного профиля."""
    path = os.environ.get("ERA_CONFIG") or os.path.join(BASE, "config.yaml")
    cfg = yaml.safe_load(_settings_text(path)) or {}
    return {**_DEFAULTS["brain"], **(cfg.get("brain") or {})}


def load(path: str | None = None) -> dict:
    """Загрузить config.yaml с кэшем по mtime/размеру.

    Инструменты зовут load() на каждом шаге (прокси, аудит, рабочая папка),
    поэтому повторный разбор YAML — лишняя задержка. Файл проверяем на изменение,
    а наружу отдаём копию: вызывающий код не может испортить кэш.
    """
    from era import backends

    path = os.path.abspath(
        path or os.environ.get("ERA_CONFIG") or os.path.join(BASE, "config.yaml"))
    try:
        st = os.stat(path)
        stamp: tuple[int, int] | None = (st.st_mtime_ns, st.st_size)
    except OSError:
        stamp = None
    with _CACHE_LOCK:
        hit = _CACHE.get(path)
        if hit is not None and stamp is not None and hit[0] == stamp:
            # Удаление локального пакета не меняет время записи YAML.
            brain = hit[1]["brain"]
            if not backends.is_basalt(brain) or backends.basalt.installed(brain):
                ensure_dirs()
                return copy.deepcopy(hit[1])
    try:
        cfg = yaml.safe_load(_settings_text(path)) or {}
    except yaml.YAMLError as e:
        raise RuntimeError(
            f"Не читается конфиг {path}: ошибка синтаксиса YAML. "
            f"Исправь файл или удали — Эра соберётся на дефолтах. Подробности: {e}") from e
    if not isinstance(cfg, dict):
        raise RuntimeError(
            f"Конфиг {path} должен быть YAML-словарем «ключ: значение», "
            f"а не {type(cfg).__name__}")
    merged = {**_DEFAULTS, **cfg}
    for key in ("tts", "stt", "brain", "web", "quick", "audio",
                "memory", "safety", "router", "agent", "studio"):
        merged[key] = {**_DEFAULTS[key], **(cfg.get(key) or {})}
    # вложенная studio.gpu сливается отдельно: владелец может переопределить
    # только запас (margin_mib), не переписывая остальные ключи секции
    merged["studio"]["gpu"] = {**_DEFAULTS["studio"]["gpu"],
                               **((cfg.get("studio") or {}).get("gpu") or {})}
    _validate(merged, path)
    # секция brain выбранной модели: у Mistral другой адрес, ключ и запас ответа —
    # весь код Эры получает их из load(), не зная о профилях (era/backends.py)
    if backends.is_basalt(merged["brain"]) and not backends.basalt.installed(merged["brain"]):
        # Старое значение после удаления локального движка. Не меняем YAML
        # и не передаём диалог внешнему провайдеру.
        merged["brain"]["backend"] = "mistral"
    if merged["brain"]["backend"] == "api":
        from era import model_api

        try:
            merged["model_api"] = model_api.settings(merged.get("model_api") or {})
        except model_api.ApiError as exc:
            raise RuntimeError(f"config.yaml, раздел model_api: {exc}") from None
        # У Harness собственные разрешения и локальные адреса. Не передавать
        # удалённой модели автоматические отчёты об ошибках с кодом и трассировкой.
        merged["agent"].update(backend="native", self_repair=False)
    merged["brain"] = backends.brain_cfg(merged["brain"], merged.get("model_api"))
    # Обычный дочерний процесс под учётной записью пользователя не ограничен cwd.
    if merged["safety"].get("desktop_files") is True:
        merged["agent"]["allow_shell"] = False
    if backends.is_basalt(merged["brain"]) and merged["agent"]["context_chars"] == 48000:
        # Лимит истории измеряется в символах. Оставляем место под ответ и инструменты.
        b = merged["brain"]
        reserve = max(int(b.get(k) or 32768) for k in ("max_tokens", "agent_max_tokens"))
        merged["agent"]["context_chars"] = max(48000, b["context_length"] - reserve - 8192)
    # Только для текущего запуска. save_values работает с исходным YAML.
    merged["_implicit_max_tool_calls"] = "max_tool_calls" not in (cfg.get("brain") or {})
    ensure_dirs()
    if stamp is not None:
        with _CACHE_LOCK:
            _CACHE[path] = (stamp, copy.deepcopy(merged))
    return merged


def _validate(cfg: dict, path: str) -> None:
    """Критичные ключи проверяются на старте («refused, never truncated» —
    заимствовано из dsh): тихо неверный конфиг проявился бы часами позже,
    непонятным поведением, а не понятной ошибкой при запуске."""
    b = cfg.get("brain") or {}
    url = str(b.get("base_url") or "")
    if not url.startswith(("http://", "https://")):
        raise RuntimeError(f"config.yaml: brain.base_url должен быть "
                           f"http(s)-адресом модельного сервера (LM Studio/Strata), "
                           f"сейчас: {url!r}")
    if not str(b.get("model") or "").strip():
        raise RuntimeError("config.yaml: brain.model пуст — укажи запасную модель")
    if not isinstance(b.get("adaptive_steps", True), bool):
        raise RuntimeError("config.yaml: brain.adaptive_steps — true или false")
    screen_tokens = b.get("screen_reasoning_tokens", 1024)
    if type(screen_tokens) is not int or screen_tokens < 0:
        raise RuntimeError("config.yaml: brain.screen_reasoning_tokens — целое ≥ 0")
    mtc = b.get("max_tool_calls", 8)
    if not isinstance(mtc, int) or isinstance(mtc, bool) or mtc < 1:
        raise RuntimeError(f"config.yaml: brain.max_tool_calls — целое ≥ 1, "
                           f"сейчас: {mtc!r}")
    mc = (cfg.get("router") or {}).get("min_confidence", 0.55)
    try:
        ok = 0.0 <= float(mc) <= 1.0
    except (TypeError, ValueError):
        ok = False
    if not ok:
        raise RuntimeError(f"config.yaml: router.min_confidence — число 0..1, "
                           f"сейчас: {mc!r}")
    engine = b.get("dialog_engine")
    if engine is not None and str(engine).strip().lower() not in ("native", "dsh"):
        raise RuntimeError("config.yaml: brain.dialog_engine — native или dsh")
    backend = str(b.get("backend") or "flashnext")
    from era import backends
    if backend not in backends.PROFILES:
        raise RuntimeError(f"config.yaml: brain.backend — {', '.join(backends.available_profiles(b))} "
                           f"(профили в era/backends.py), сейчас: {backend!r}")
    a = cfg.get("agent") or {}
    for key in ("max_steps", "context_chars", "stage_minutes", "stage_min_minutes",
                "keep_last_messages", "max_depth", "verify_rounds", "dsh_idle_s",
                "selfcheck_timeout_s", "polish_minutes"):
        val = a.get(key)
        if not isinstance(val, int) or isinstance(val, bool) or val < 1:
            raise RuntimeError(f"config.yaml: agent.{key} — целое ≥ 1, "
                               f"сейчас: {val!r}")
    reserve = a.get("accept_reserve_minutes")
    if not isinstance(reserve, int) or isinstance(reserve, bool) or reserve < 0:
        raise RuntimeError("config.yaml: agent.accept_reserve_minutes — целое ≥ 0 (минут)")
    if a.get("stage_min_minutes") > a.get("stage_minutes"):
        raise RuntimeError("config.yaml: agent.stage_min_minutes не может превышать "
                           "agent.stage_minutes — нижняя граница этапа больше верхней")
    if not isinstance(a.get("adaptive_steps", True), bool):
        raise RuntimeError("config.yaml: agent.adaptive_steps — true или false")
    if not isinstance(a.get("selfcheck"), bool):
        raise RuntimeError("config.yaml: agent.selfcheck — true или false")
    if not isinstance(a.get("self_repair"), bool):
        raise RuntimeError("config.yaml: agent.self_repair — true или false")
    if not isinstance(a.get("shift_research"), bool):
        raise RuntimeError("config.yaml: agent.shift_research — true или false")
    swt = a.get("shift_wait_timeout_h")
    if not isinstance(swt, int) or isinstance(swt, bool) or swt < 1:
        raise RuntimeError("config.yaml: agent.shift_wait_timeout_h — целое ≥ 1 (часов)")
    if a.get("backend") not in ("dsh", "native"):
        raise RuntimeError("config.yaml: agent.backend — dsh или native")


def path_in_data(*parts: str) -> str:
    p = os.path.join(DATA_DIR, *parts)
    os.makedirs(os.path.dirname(p), exist_ok=True)
    return p


def workdir() -> str:
    """Разрешает относительную папку от корня Эры."""
    import stat
    from pathlib import Path
    from era import desktop_files

    def safe(folder):
        if desktop_files.is_desktop(folder):
            return False
        try:
            if os.path.lexists(folder):
                info = folder.lstat()
                if (not stat.S_ISDIR(info.st_mode)
                        or getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT):
                    return False
            return not desktop_files.desktop_root().resolve().is_relative_to(folder.resolve())
        except (OSError, ValueError, RuntimeError):
            return False

    raw = str(load().get("workdir") or "workspace")
    path = Path(os.path.abspath(os.path.join(BASE, os.path.expanduser(raw))))
    fallback = Path(BASE) / "workspace"
    if safe(path):
        return str(path)
    if path != fallback and safe(fallback):
        return str(fallback)
    raise ValueError("Нужна отдельная рабочая папка без ссылок и без доступа ко всему рабочему столу.")


def _yaml_scalar(v: object) -> str:
    """Скаляр в YAML-виде. safe_dump для одиночного значения дописывает
    маркер конца документа «...» — форматируем сами."""
    if v is True:
        return "true"
    if v is False:
        return "false"
    if v is None:
        return "null"
    if isinstance(v, (int, float)):
        return str(v)
    import json

    return json.dumps(str(v), ensure_ascii=False)  # JSON-строка — валидный YAML


_SAVE_LOCK = threading.Lock()


def save_values(mapping: dict[str, object], path: str | None = None) -> None:
    """Сохранить настройки панели одной заменой файла, сохранив комментарии."""
    import tempfile

    path = os.path.abspath(path or os.environ.get("ERA_CONFIG") or os.path.join(BASE, "config.yaml"))
    with _SAVE_LOCK:
        original = _settings_text(path)
        text = _update_yaml(original, mapping)
        parsed = yaml.safe_load(text)
        for dotted, value in mapping.items():
            section, key = dotted.split(".")
            if parsed[section][key] != value:
                raise ValueError(f"Не удалось сохранить {dotted}")
        with tempfile.NamedTemporaryFile(mode="w", dir=os.path.dirname(path), delete=False,
                                         encoding="utf-8", suffix=".yaml.tmp") as temp:
            try:
                temp.write(text)
                temp.flush()
                os.fsync(temp.fileno())
                temp.close()
                os.replace(temp.name, path)
            finally:
                temp.close()
                if os.path.exists(temp.name):
                    os.unlink(temp.name)
        with _CACHE_LOCK:
            _CACHE.pop(path, None)


def _update_yaml(text: str, mapping: dict[str, object]) -> str:
    """Точные границы значений YAML позволяют сохранить пробелы, # и вложенные ключи."""
    if not text.endswith("\n"):
        text += "\n"
    tree = yaml.compose(text)
    if isinstance(tree, yaml.MappingNode) and tree.flow_style:
        # A complete JSON document is also valid YAML. Appending a block section
        # after its closing brace would produce a second, invalid document.
        data = yaml.safe_load(text)
        for dotted, value in mapping.items():
            section, key = dotted.split(".")
            node = data.setdefault(section, {})
            if not isinstance(node, dict):
                raise ValueError(f"Ожидалась секция {section} в config.yaml")
            node[key] = value
        return yaml.safe_dump(data, allow_unicode=True, sort_keys=False)
    sections = {k.value: v for k, v in tree.value} if tree else {}
    changes = []
    missing = {}
    for dotted, value in mapping.items():
        section, key = dotted.split(".")
        node = sections.get(section)
        if node is not None and not isinstance(node, yaml.MappingNode):
            raise ValueError(f"Ожидалась секция {section} в config.yaml")
        old = next((v for k, v in node.value if k.value == key), None) if node else None
        if old is not None:
            start, end = old.start_mark.index, old.end_mark.index
            changes.append((start, end, _yaml_scalar(value)))
        else:
            missing.setdefault(section, []).append(f"{key}: {_yaml_scalar(value)}")
    for section, rows in missing.items():
        node = sections.get(section)
        if node is None:
            pos = len(text)
            block = section + ":\n" + "".join("  " + row + "\n" for row in rows)
        elif node.flow_style:
            pos = node.end_mark.index - 1
            block = (", " if node.value else "") + ", ".join(rows)
        else:
            pos = node.start_mark.index
            indent = " " * node.start_mark.column
            block = ("\n" + indent).join(rows + [""])
        changes.append((pos, pos, block))
    for start, end, content in sorted(changes, reverse=True):
        text = text[:start] + content + text[end:]
    return text
