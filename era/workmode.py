"""Режимы работы: готовая рабочая среда под класс задач.

Вкладка «Работа» держит список режимов («Монтаж роликов» и другие). Включённый
режим — липкий маршрут: фразы владельца идут в него, пока он не выключен, а
модель получает инструменты режима, короткую инструкцию и карту методик вместо
общего промпта. Маршрутизатор доменов (era.router) не меняется: режим надстроен
над ним и без включённого режима всё работает как раньше.

Режим описан папкой modes/<id>/: mode.yaml (миссия, этапы, пресеты, триггеры),
skills/*.md (методики) и, необязательно, python-модуль с инструментами. Режим
без кода — просто папка с инструкциями: его добавляет кто угодно, не трогая ядро.

Проект — папка work/<режим>/<проект>/ в рабочей папке Эры: бриф, исходники,
результаты по версиям. Результат сдаётся владельцу на предпросмотр
(work_deliver): «Принять» или «Переделать» — следующими фразами в том же режиме.
"""
from __future__ import annotations

import json
import os
import re
import shutil
import tempfile
import threading
import time
from dataclasses import dataclass, field
from pathlib import Path

import yaml

from era import config, project_store, runtime

MODES_DIR = Path(config.BASE) / "modes"
GENERAL_BASE = ("calc", "list_files", "fs_list", "fs_read", "image_inspect", "open_url")
COMMON = ("work_mode", "work_skill", "work_project", "work_deliver")
CREATE_ROUTES = {"make", "agent"}  # «создать что-то» — повод подобрать режим
ASIDE_ROUTES = {"quick", "youtube", "memory"}  # бытовые команды мимо липкости режима
PICK_PROMPT = """Определи, нужна ли для просьбы пользователя работа в одном из перечисленных режимов.
Выбирай режим только для выполнения его профильной задачи. Для беседы, вопроса о режиме,
открытия или запуска готового результата и при сомнении выбери none.
Верни только объект JSON с двумя обязательными полями.
mode — строка с идентификатором режима из списка или значением none.
confidence — число от 0 до 1, степень уверенности в выборе."""
SWAP_PROMPT = """Владелец работает в режиме «{current}». Определи, требует ли новая просьба
перехода в другой режим из списка. Для продолжения задачи, её отдельных этапов,
ответов на вопросы, замечаний по результату и при сомнении сохрани текущий режим.
Верни только объект JSON с двумя обязательными полями.
mode — строка с идентификатором другого режима из списка или значением current для текущего.
confidence — число от 0 до 1, степень уверенности в выборе."""


# ---------- описание режима ----------

@dataclass(frozen=True)
class Skill:
    name: str
    title: str
    summary: str
    body: str


@dataclass(frozen=True)
class Preset:
    id: str
    title: str
    spec: dict


@dataclass(frozen=True)
class Mode:
    id: str
    title: str
    summary: str
    dir: Path
    icon: str = "gear"
    order: int = 100
    aliases: tuple[str, ...] = ()
    triggers: tuple[tuple[re.Pattern, ...], ...] = ()  # группы: внутри — «и», между — «или»
    mission: str = ""
    stages: tuple[str, ...] = ()
    module: str | None = None
    base_tools: tuple[str, ...] = GENERAL_BASE
    writes: tuple[str, ...] = ()   # инструменты режима, создающие результат
    reads: tuple[str, ...] = ()    # инструменты режима, только читающие
    stage_of: dict[str, str] = field(default_factory=dict)  # инструмент → этап проекта
    skills: tuple[Skill, ...] = ()
    presets: dict[str, Preset] = field(default_factory=dict)
    deliver: dict = field(default_factory=dict)
    capabilities: tuple[dict, ...] = ()

    @property
    def route(self) -> str:
        return f"mode:{self.id}"

    def public(self) -> dict:
        """Короткое описание для панели."""
        return {"id": self.id, "title": self.title, "summary": self.summary, "icon": self.icon,
                "stages": list(self.stages),
                "presets": [{"id": p.id, "title": p.title,
                             **({"starter":p.spec["starter"]} if p.spec.get("starter") else {})}
                            for p in self.presets.values()],
                "skills": [{"name": s.name, "title": s.title, "summary": s.summary}
                           for s in self.skills],
                "capabilities": [dict(c) for c in self.capabilities]}

    def keyword(self) -> str:
        """Как назвать режим в подсказке: первый псевдоним или заголовок."""
        return self.aliases[0] if self.aliases else self.title


def _norm(text: str) -> str:
    return re.sub(r"[^a-zа-яё0-9]+", " ", (text or "").lower().replace("ё", "е")).strip()


def _same(word: str, name: str) -> bool:
    """Слово фразы и слово имени режима — одно и то же с точностью до
    окончания: «монтажа» → «монтаж», «текстов» → «тексты»."""
    if word == name:
        return True
    if min(len(word), len(name)) < 5:  # короткие слова не угадываем («пост» ≠ «поставка»)
        return False
    common = len(os.path.commonprefix([word, name]))
    return common >= 5 and common >= 0.7 * min(len(word), len(name))


def _names(mode: Mode) -> list[list[str]]:
    """Все имена режима — по словам: id, заголовок, псевдонимы."""
    out = []
    for name in (mode.id, mode.title, *mode.aliases):
        words = _norm(name).split()
        if words and words not in out:
            out.append(words)
    return out


def _skill(path: Path) -> Skill | None:
    """Методика — Markdown: `# Заголовок`, абзац-описание, затем текст."""
    try:
        text = path.read_text(encoding="utf-8").strip()
    except OSError:
        return None
    lines = text.splitlines()
    titled = bool(lines) and lines[0].startswith("#")
    title = lines[0].lstrip("# ").strip() if titled else path.stem
    rest = "\n".join(lines[1:] if titled else lines).strip()
    summary, _, body = rest.partition("\n\n")
    if not body:  # короткая методика: всё — описание
        body, summary = summary, summary[:160]
    return Skill(name=path.stem, title=title, summary=" ".join(summary.split())[:240],
                 body=f"# {title}\n\n{body.strip()}")


def _mode(folder: Path) -> Mode | None:
    try:
        raw = yaml.safe_load((folder / "mode.yaml").read_text(encoding="utf-8")) or {}
    except OSError:
        return None
    except yaml.YAMLError as e:
        # автор манифеста должен видеть причину, а не молча отсутствующий режим
        print(f"[work] {folder / 'mode.yaml'} не разобрался: "
              + " ".join(str(e).split())[:300], flush=True)
        return None
    if not isinstance(raw, dict) or not raw.get("id") or not raw.get("title"):
        return None
    skills = tuple(s for s in (_skill(p) for p in sorted((folder / "skills").glob("*.md"))) if s)
    presets = {}
    for item in raw.get("presets") or []:
        if isinstance(item, dict) and item.get("id") and item.get("title"):
            spec = {k: v for k, v in item.items() if k not in ("id", "title")}
            presets[str(item["id"])] = Preset(str(item["id"]), str(item["title"]), spec)
    triggers = []
    for group in raw.get("triggers") or []:
        # триггер — группа шаблонов: срабатывает, когда совпали все («глагол
        # работы» и «видео»), иначе «включи ролик» уводил бы в монтаж
        patterns = group if isinstance(group, (list, tuple)) else [group]
        try:
            triggers.append(tuple(re.compile(str(p), re.I) for p in patterns))
        except re.error:
            print(f"[work] режим {raw['id']}: триггер не разобрался: {group}", flush=True)
    stages = tuple(str(s) for s in raw.get("stages") or [])
    stage_of = {}
    for tool, stage in (raw.get("stage_of") or {}).items():
        # этап задаётся номером из stages (с единицы) или текстом
        name = stages[int(stage) - 1] if str(stage).isdigit() and 0 < int(stage) <= len(stages) \
            else str(stage)
        if name in stages:
            stage_of[str(tool)] = name
    return Mode(
        id=str(raw["id"]), title=str(raw["title"]), summary=str(raw.get("summary") or ""),
        dir=folder, icon=str(raw.get("icon") or "gear"), order=int(raw.get("order") or 100),
        aliases=tuple(dict.fromkeys(_norm(a) for a in raw.get("aliases") or [] if str(a).strip())),
        triggers=tuple(triggers), mission=str(raw.get("mission") or "").strip(),
        stages=stages,
        module=(str(raw["module"]) if raw.get("module") else None),
        base_tools=tuple(raw.get("base_tools") or GENERAL_BASE),
        writes=tuple(str(t) for t in raw.get("writes") or []),
        reads=tuple(str(t) for t in raw.get("reads") or []),
        stage_of=stage_of,
        skills=skills, presets=presets, deliver=dict(raw.get("deliver") or {}),
        capabilities=tuple(dict(c) for c in raw.get("capabilities") or [] if isinstance(c, dict)))


class Registry:
    """Режимы из modes/: перечитываются, когда папка изменилась."""

    def __init__(self, root: Path | None = None) -> None:
        self.root = Path(root or MODES_DIR)
        self._lock = threading.Lock()
        self._stamp: tuple | None = None
        self._modes: dict[str, Mode] = {}

    def _scan(self) -> tuple:
        seen = []
        if self.root.is_dir():
            for folder in sorted(self.root.iterdir()):
                manifest = folder / "mode.yaml"
                try:
                    skills = tuple(sorted((p.name, p.stat().st_mtime_ns)
                                          for p in (folder / "skills").glob("*.md")))
                    seen.append((folder.name, manifest.stat().st_mtime_ns, skills))
                except OSError:
                    # файл ушёл или меняется прямо сейчас — в следующий раз пересчитаем
                    continue
        return tuple(seen)

    def all(self) -> dict[str, Mode]:
        stamp = self._scan()
        with self._lock:
            if stamp != self._stamp:
                modes = {}
                for name, _mtime, _skills in stamp:
                    mode = _mode(self.root / name)
                    if mode is not None:
                        modes[mode.id] = mode
                self._modes, self._stamp = modes, stamp
            return dict(self._modes)

    def get(self, mode_id: str) -> Mode | None:
        return self.all().get(str(mode_id or "").strip().lower())

    def ordered(self) -> list[Mode]:
        return sorted(self.all().values(), key=lambda m: (m.order, m.title))

    def find(self, name: str) -> tuple[Mode | None, str]:
        """Режим по идентификатору, названию или псевдониму — с точностью до
        падежа. Возвращает (режим, остаток фразы после имени); остаток может
        быть задачей: «монтажа и сделай ролик про море» → (видео, «и сделай …»)."""
        words = _norm(name).split()
        if not words:
            return None, ""
        best: tuple[Mode, int] | None = None
        for mode in self.ordered():
            for wanted in _names(mode):  # самое длинное имя побеждает
                size = len(wanted)
                if size <= len(words) and all(_same(w, n) for w, n in zip(words, wanted)) \
                        and (best is None or size > best[1]):
                    best = (mode, size)
        if best is None:
            return None, " ".join(words)
        return best[0], " ".join(words[best[1]:])

    def match(self, text: str) -> Mode | None:
        """Автоподбор без модели: у какого режима сработал триггер (все шаблоны
        одной группы)."""
        # A source path is not an instruction to change professions. In particular
        # an Office attachment must not turn a request for a text file into a project.
        low = (text or "").partition("\n[прикреплённые файлы:")[0].lower()
        # Explicit interaction in a running app takes precedence over generic
        # words about calculations, writing or design in the same request.
        if (re.search(r"\b(?:на экране|в (?:открытом |активном )?(?:окне|приложении|программе))\b", low)
                and re.search(r"\b(?:кнопк\w*|нажми\w*|клик\w*|введи\w*|заполни\w*|"
                              r"прокрути\w*|переключи\w*|мышью|курсором)\b", low)
                and not re.search(r"\b(?:спроектируй|сверстай|разработай|запрограммируй)\b", low)):
            operator = self.get("operator")
            if operator is not None:
                return operator
        for mode in self.ordered():
            if any(all(p.search(low) for p in group) for group in mode.triggers):
                if mode.id == "documents" and _text_result(low):
                    continue
                return mode
        return None


def _text_result(request: str) -> bool:
    """Keep ordinary reading and editing tools for a named, one-off text output."""
    from era import reasoning, task_card

    target = task_card.output_match(request)
    if not target or not re.search(rf"\.{reasoning.TEXT_EXT}\b$", target[1], re.I):
        return False
    if re.search(r"\b(?:проект\w*|презентаци\w*|бланк\w*|протокол\w*|стенограмм\w*)\b"
                 r"|\b(?:в|как|формат\w*|также|ещ[её]|и)\s+(?:word|excel|powerpoint|pdf|docx|xlsx|pptx)\b"
                 r"|\.(?:docx|xlsx|pptx|pdf)\b", request[target.end():], re.I):
        return False
    return not re.search(r"\b(?:word|excel|powerpoint|pdf|презентаци\w*|бланк\w*|проект\w*)\b",
                         request[target.start():target.start(1)], re.I)


REGISTRY = Registry()


# ---------- состояние: активный режим и его проект ----------

_STATE_LOCK = threading.RLock()  # переходный: создание проекта держит замок и само ставит текущим
_LISTENERS: list = []
_NOTIFY_LOCK = threading.Lock()


def state() -> dict:
    try:
        data = json.loads((Path(config.DATA_DIR) / "state" / "workmode.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        data = {}
    if not isinstance(data, dict):
        data = {}
    active_id = data.get("active")
    projects = data.get("projects") if isinstance(data.get("projects"), dict) else {}
    return {"active": active_id if REGISTRY.get(active_id) else None,
            "auto": data.get("auto") is not False,  # до появления переключателя подбор был включён
            "projects": {k: v for k, v in projects.items() if REGISTRY.get(k)}}


def _save_state(active_id: str | None, projects: dict, *, auto: bool | None = None) -> None:
    # Каталог и передача проектов меняют профиль, сохраняя выбор владельца.
    if auto is None:
        auto = state()["auto"]
    path = Path(config.DATA_DIR) / "state" / "workmode.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    data = {"active": active_id, "auto": auto, "projects": projects}
    project_store.write(path, data)


def subscribe(callback) -> None:
    """Слушатель смены режима или проекта (панель, голосовой цикл)."""
    with _NOTIFY_LOCK:
        if callback not in _LISTENERS:
            _LISTENERS.append(callback)


def notify() -> None:
    """Режим или проект сменились — сообщить слушателям; их ошибки не мешают."""
    snapshot = current()
    with _NOTIFY_LOCK:
        listeners = list(_LISTENERS)
    for callback in listeners:
        try:
            callback(snapshot)
        except Exception:  # noqa: BLE001
            pass


def active() -> Mode | None:
    return REGISTRY.get(state()["active"])


def activate(mode_id: str, *, reason: str = "", automatic: bool = False) -> Mode | None:
    """Включить режим. Проект не создаётся: его откроет работа по заданию."""
    mode = REGISTRY.get(mode_id)
    if mode is None:
        return None
    with _STATE_LOCK:
        st = state()
        # Пока модель подбирала режим, владелец мог отключить автоподбор.
        if automatic and not st["auto"]:
            return None
        _save_state(mode.id, st["projects"], auto=st["auto"])
    if reason:
        print(f"[work] режим {mode.id}: {reason}", flush=True)
    notify()
    return mode


def deactivate(*, auto: bool | None = None) -> Mode | None:
    with _STATE_LOCK:
        st = state()
        mode = REGISTRY.get(st["active"])
        _save_state(None, st["projects"], auto=st["auto"] if auto is None else auto)
    notify()
    return mode


def set_project(path: str | None) -> None:
    """Запомнить текущий проект активного режима (None — сбросить)."""
    with _STATE_LOCK:
        st = state()
        if not st["active"]:
            return
        if path:
            st["projects"][st["active"]] = str(path)
        else:
            st["projects"].pop(st["active"], None)
        _save_state(st["active"], st["projects"], auto=st["auto"])
    notify()


def current() -> dict:
    """Согласованный снимок режима, автоподбора и проекта для панели."""
    st = state()
    mode = REGISTRY.get(st["active"])
    path = st["projects"].get(st["active"])
    return {"active": mode.public() if mode else None, "auto": st["auto"],
            "project": project_info(path) if path and Path(path).is_dir() else None}


# ---------- проекты ----------

def projects_root(mode: Mode) -> Path:
    return Path(config.workdir()) / "work" / mode.id


def _inside(path: Path, root: Path) -> bool:
    """Путь лежит в папке root (сравнение по реальным путям — без «..» и ссылок
    наружу); разные диски и кривые пути — False."""
    try:
        real = [os.path.normcase(os.path.realpath(p)) for p in (root, path)]
    except (OSError, ValueError):
        return False
    try:
        return os.path.commonpath(real) == real[0]
    except ValueError:  # разные диски
        return False


def project_info(path: str | Path) -> dict:
    path = Path(path)
    try:
        data = project_load(path)
    except (OSError, ValueError):
        return {"path": str(path)}
    return {**data, "path": str(path)}


def _slug(text: str) -> str:
    keep = re.sub(r"[^\w\s-]", " ", text).strip()
    return re.sub(r"[\s_-]+", "-", keep).strip("-")[:48] or "проект"


def project_create(mode: Mode, title: str, brief: str = "", auto: bool = False, *, select: bool = True) -> Path:
    """Новый проект: work/<режим>/<дата>_<имя>/ с project.json. auto — заведён
    инструментом до того, как модель назвала проект сам."""
    root = projects_root(mode)
    root.mkdir(parents=True, exist_ok=True)
    base = f"{time.strftime('%Y-%m-%d')}_{_slug(title or 'проект')}"
    path, n = root / base, 2
    while True:
        try:
            path.mkdir()
            break
        except FileExistsError:
            path, n = root / f"{base}-{n}", n + 1
    for sub in ("sources", "out"):
        (path / sub).mkdir(parents=True)
    stamp = time.strftime("%Y-%m-%d %H:%M")
    project_store.save(path, {
        "id": path.name, "mode": mode.id, "title": (title or base)[:120], "brief": brief[:2000],
        "created": stamp, "updated": stamp, "stage": mode.stages[0] if mode.stages else "",
        "notes": [], "results": [], "data": {}, **({"auto": True} if auto else {}),
    }, stamp)
    if select and active() == mode:
        set_project(str(path))
    return path


def project_load(path: str | Path) -> dict:
    return project_store.read(path)


def project_save(path: str | Path, data: dict) -> None:
    project_store.save(path, data, time.strftime("%Y-%m-%d %H:%M"))


def project_list(mode: Mode, limit: int | None = 8, *, query="", offset=0) -> list[dict]:
    root = projects_root(mode)
    if not root.is_dir() or not _inside(root, Path(config.workdir())):
        return []
    listing = []
    for folder in root.iterdir():
        info = folder / "project.json"
        try:
            if not info.is_file() or info.is_symlink() or folder.resolve() != root.resolve() / folder.name:
                continue
            listing.append((info.stat().st_mtime_ns, folder.name, folder))
        except OSError:
            continue
    found = []
    query = query.strip().casefold()
    for _, name, folder in sorted(listing, reverse=True):
        item = project_info(folder)
        if not item.get("title") or item.get("mode", mode.id) != mode.id:
            continue
        if query and query not in name.casefold() and query not in str(item["title"]).casefold():
            continue
        if offset:
            offset -= 1
            continue
        if limit is not None and len(found) >= limit:
            break
        found.append(item)
    return found


_REQUEST = {"text": ""}


def remember_request(text: str) -> None:
    """Последняя просьба владельца в режиме: если модель не задала проекту
    название и задание сама, ими станет она."""
    clean = (text or "").strip()
    if clean:
        _REQUEST["text"] = clean[:600]


def adopt_project(path: str | Path, title: str, brief: str) -> bool:
    """Пустой проект, заведённый инструментом, получает название и задание вместо
    второго проекта рядом. В живом прогоне сборка успела завести свой проект раньше,
    чем модель назвала его в том же шаге — результат ушёл не в тот проект, а
    второй остался сиротой."""
    try:
        data = project_load(path)
    except (OSError, ValueError):
        return False
    if not data.get("auto") or data.get("results") or data.get("notes"):
        return False
    data.pop("auto", None)
    data["title"] = (title or data.get("title") or Path(path).name)[:120]
    if brief:
        data["brief"] = brief[:2000]
    project_save(path, data)
    return True


def current_project(create: bool = True, title: str = "", brief: str = "") -> tuple[Mode | None, Path | None]:
    """Проект активного режима. Нет режима — (None, None); нет проекта и create —
    (режим, None). Проект создаётся под замком: параллельные инструменты не
    заведут два проекта на одну задачу."""
    with _STATE_LOCK:
        st = state()
        mode = REGISTRY.get(st["active"])
        if mode is None:
            return None, None
        path = st["projects"].get(mode.id)
        if (path and Path(path).is_dir()
                and Path(path).resolve().parent == projects_root(mode).resolve()):
            return mode, Path(path)
        if not create:
            return mode, None
        ask = re.sub(r"^\s*(?:эра|ера|квазар|qua[sz]ar)[,!\s]+", "", _REQUEST["text"], flags=re.I).strip()
        auto = ask[:44].rstrip(" .,!?")
        if len(ask) > 44 and " " in auto:  # фраза обрезана посреди — до целого слова
            auto = auto[:auto.rfind(" ")]
        return mode, project_create(mode, title or auto or "проект", brief or ask,
                                    auto=not title and not brief)


def add_result(path: str | Path, result: dict) -> int:
    """Очередная версия результата в проекте. Возвращает номер версии."""
    with project_store.transaction(path):
        version = _register_result(path, project_load(path), result)
    notify()
    return version


def _register_result(path, data: dict, result: dict) -> int:
    results = data.setdefault("results", [])
    turn = runtime.current_turn()
    for item in results:
        if (isinstance(item, dict) and item.get("status") == "review"
                and not (turn and item.get("turn") == turn and item.get("path") != result["path"])):
            item["status"] = "rework"
    from era import jobs
    results.append({**result, **({"turn": turn} if turn else {}),
                    "api_target": jobs.api_target(), "version": len(results) + 1, "status": "review",
                    "at": time.strftime("%Y-%m-%d %H:%M")})
    mode = REGISTRY.get(data.get("mode"))
    if mode is not None and mode.stages:
        # результат на проверке — проект на этапе предпросмотра (и снова там,
        # если переделывали уже принятое)
        shown = mode.stage_of.get("work_deliver") or mode.stages[-1]
        now = data.get("stage")
        if now == "Завершён" or now not in mode.stages or mode.stages.index(now) < mode.stages.index(shown):
            data["stage"] = shown
    project_save(path, data)
    return len(results)


def point_result(path: str | Path, version: int, target: str | Path) -> None:
    """Сданная версия переехала под своим номером (roller.v1.mp4) — запись проекта
    и карточка ведут к ней, а не к файлу, в котором уже следующая версия."""
    if path is None:
        return
    with _STATE_LOCK:
        try:
            data = project_load(path)
            for item in data.get("results") or []:
                if isinstance(item, dict) and item.get("version") == version:
                    item["path"] = str(target)
            project_save(path, data)
        except (OSError, ValueError, TypeError, AttributeError):
            return


def observe_tool(name: str) -> None:
    """Инструмент режима отработал — этап проекта двигается сам, по карте
    stage_of манифеста. Отмечать этап руками модель забывает: в живом прогоне
    проект провисел на первом этапе до самого «принято»."""
    mode = active()
    if mode is None or name not in mode.stage_of:
        return
    path = state()["projects"].get(mode.id)
    if path and (Path(path) / "project.json").is_file():
        _advance(path, mode.stage_of[name], mode.stages)


def _advance(path: str | Path, stage: str, stages: tuple[str, ...]) -> None:
    """Этап проекта — только вперёд; после приёмки («Завершён») не трогается."""
    with _STATE_LOCK:
        try:
            data = project_load(path)
            now = data.get("stage")
            if now == "Завершён" or (now in stages and stages.index(now) >= stages.index(stage)):
                return
            data["stage"] = stage
            project_save(path, data)
        except (OSError, ValueError):
            return
    notify()


def project_brief(path: str | Path) -> dict:
    """Проект одним взглядом — для списка в панели."""
    info = project_info(path)
    return {"path": info.get("path", ""), "title": info.get("title", ""),
            "created": info.get("created", ""), "updated": info.get("updated", ""),
            "stage": info.get("stage", ""),
            "results": [{"version": r.get("version"), "status": r.get("status")}
                        for r in info.get("results") or [] if isinstance(r, dict)]}


def snapshot(limit: int = 6) -> dict:
    """Снимок для вкладки «Работа»: текущий режим с проектом и все режимы с их
    последними проектами."""
    modes = []
    for mode in REGISTRY.ordered():
        entry = mode.public()
        entry["projects"] = [project_brief(p["path"]) for p in project_list(mode, limit)]
        modes.append(entry)
    return {**current(), "modes": modes}


def ui_action(action: str, value: str = "") -> str:
    """Действие из панели: включить или выключить режим, начать или продолжить
    проект. Возвращает «ок» или причину отказа."""
    action, value = str(action or "").strip().lower(), str(value or "").strip()
    if action == "routing":
        if value not in {"auto", "plain"}:
            return "Выберите «Авто» или «Без режима»."
        deactivate(auto=value == "auto")
        return "ок"
    if action=="transfer_result":
        from era.professions.handover import transfer
        try:
            return transfer(value)
        except (ValueError,TypeError,OSError,KeyError) as exc:
            return "Не удалось передать результат: "+str(exc)[:280]
    if action not in {"activate", "deactivate", "new_project", "open_project"}:
        return "Неизвестная команда."
    if action == "activate":
        return "ок" if activate(value) is not None else "Нет такого режима."
    if action == "deactivate":
        deactivate()
        return "ок"
    mode = active()
    if mode is None:
        return "Сначала включите режим."
    if action == "new_project":
        project_create(mode, value[:120] or "проект", _REQUEST["text"])
        return "ок"
    if action == "open_project":
        wanted = Path(value)
        if not _inside(wanted, projects_root(mode)) or not (wanted / "project.json").is_file():
            return "Проект не найден."
        set_project(str(wanted))
        return "ок"


# ---------- команды без модели ----------

_WAKE = r"(?:(?:эра|ера|квазар|qua[sz]ar)[,!\s]+)?"
_SWITCH_RE = re.compile(
    r"^\s*" + _WAKE + r"(?:включи|включить|переключи(?:сь)?\s+на|открой|зайди\s+в|войди\s+в|поставь|"
    r"установи|выбери|запусти|введи|войти\s+в|перейди\s+в|перейти\s+в|поработаем\s+в|давай\s+в|"
    r"работаем\s+в|хочу\s+в|начни\s+работать\s+в)?\s*(?:режим(?:\s+работы)?(?![а-яё])|рабочий\s+режим)\s*"
    r"(.*?)\s*[.!]?\s*$", re.I)
_LIST_RE = re.compile(r"^\s*" + _WAKE + r"(?:какие\s+)?(?:есть\s+)?(?:режимы(?:\s+работы)?|список\s+режимов)"
                      r"\s*[?!.]*\s*$", re.I)
_ABOUT_RE = re.compile(r"(?:в\s+каких\s+режимах\s+(?:ты\s+)?(?:можешь|умеешь)|чем\s+можешь\s+заняться)",
                      re.I)
_EXIT_RE = re.compile(r"^\s*" + _WAKE + r"(?:(?:выйди|выйти|выйдем|выйдите|выходи|выходите|выход)\s+из\s+"
                      r"(?:рабочего\s+)?режима|(?:отключи|отключить|выключи|выключить|убери|сбрось)\s+режим|"
                      r"закрой\s+режим|обычный\s+режим|снова\s+обычный\s+режим|без\s+режима)"
                      r"\s*[.!]?\s*$", re.I)
_STATUS_RE = re.compile(r"^\s*" + _WAKE + r"(?:какой\s+(?:сейчас\s+|сейчас\s+)?|сейчас\s+)?(?:текущий\s+)?режим"
                        r"\s*[?!.]*\s*$|^\s*" + _WAKE + r"в\s+каком\s+ты\s+режиме", re.I)


def command(text: str) -> str | None:
    """Фраза о режимах исполняется сразу, без модели: переключение должно
    срабатывать всегда, даже когда модель занята. None — фраза не о режимах
    (или «режим X и сделай …»: режим уже включён, задачу решает модель)."""
    text = (text or "").strip()
    if not text or "режим" not in text.lower():
        return None
    if _EXIT_RE.match(text):
        mode = deactivate()
        return f"Вышла из режима «{mode.title}». Обычный диалог." if mode else "Режим и так не включён."
    if _STATUS_RE.match(text):
        mode = active()
        return (f"Сейчас режим «{mode.title}». {mode.summary}" if mode
                else "Режим не включён. Скажи «режимы» — перечислю, что есть.")
    if _LIST_RE.match(text) or _ABOUT_RE.search(text):
        modes = REGISTRY.ordered()
        if not modes:
            return "Режимов пока нет."
        now = active()
        lines = [f"«{m.title}» — {m.summary[:1].lower() + m.summary[1:]} Включить: «режим {m.keyword()}»."
                 for m in modes]
        return (f"Сейчас включён «{now.title}».\n" if now else "") + "Режимы работы:\n" + "\n".join(lines)
    found = _SWITCH_RE.match(text)
    if not found:
        return None
    mode, rest = REGISTRY.find(found.group(1))
    if mode is None:
        asked = found.group(1).split()
        if len(asked) > 2:
            return None  # «режим дня для ребёнка составь» — не про режимы Эры: решает модель
        names = ", ".join(f"«{m.keyword()}» — {m.title}" for m in REGISTRY.ordered()) or "пока нет"
        ask = "Какой режим включить?" if not asked else "Не знаю такого режима."
        return f"{ask} Есть: {names}. Скажи «режимы», расскажу подробнее."
    was, path = active(), state()["projects"].get(mode.id)
    activate(mode.id)
    rest = re.sub(r"^(?:и|а|потом|затем|ну\s+и)\b[\s,::-]*", "", rest.strip())
    if rest:  # «режим монтажа и сделай ролик»: задача уйдёт модели уже в режиме
        return None
    hint = (f" Продолжаем проект «{project_info(path)['title']}»." if path and Path(path).is_dir()
            else " Проект начнём с нового.")
    swap = f" Вместо «{was.title}»." if was is not None and was.id != mode.id else ""
    return f"Режим «{mode.title}» включён.{swap}{hint} Что нужно сделать?"


# ---------- маршрут и промпт режима ----------

def _recent(stamp: str, days: int = 7) -> bool:
    """Проект трогали за последние days дней: заброшенный не должен висеть
    в каждой подсказке модели."""
    try:
        return time.time() - time.mktime(time.strptime(str(stamp), "%Y-%m-%d %H:%M")) < days * 86400
    except (ValueError, OverflowError):
        return False


def prompt_block(mode: Mode, project: Path | None, note: str = "") -> str:
    """Часть системного промпта после общего ядра и контекста."""
    blocks = [f"[РЕЖИМ РАБОТЫ: {mode.title.upper()}]", mode.mission.strip()]
    if note:
        blocks.append(note)
    if mode.stages and mode.id != "video":
        blocks.append("ЭТАПЫ РАБОТЫ\nИди по порядку. Инструменты обновляют этап автоматически.\n"
                      + "\n".join(f"{i}. {s}" for i, s in enumerate(mode.stages, 1)))
    if mode.presets:
        blocks.append("ПРЕСЕТЫ (готовые форматы результата):\n" + "\n".join(
            f"- {p.id} — {p.title}" + (f": {p.spec['description']}" if p.spec.get("description") else "")
            for p in mode.presets.values()))
    if mode.id == "video":
        blocks.append("При необходимости work_skill по name: generated-media для студии, author-film для схем кодом, "
                      "speech-edit для ведущего, selects для монтажа отснятого материала.")
    elif mode.skills:
        blocks.append("МЕТОДИКИ (полный текст — work_skill по name; читай нужную ПЕРЕД работой):\n"
                      + "\n".join(f"- {s.name} — {s.title}: {s.summary}" for s in mode.skills))
    if project is not None:
        info = project_info(project)
        results = info.get("results") or []
        last = results[-1] if results else None
        notes = [str(n) for n in info.get("notes") or []][-6:]
        if info.get("stage") == "Завершён":
            # после приёмки новая фраза — чаще всего новая задача, а не правка
            head = ("ТЕКУЩИЙ ПРОЕКТ — ЗАВЕРШЁН, последняя версия принята. Новая задача — новый проект "
                    "(work_project action=new); продолжение или правка этого — работай в нём.")
        elif last is not None and last.get("status") in ("review", "rework"):
            head = ("ТЕКУЩИЙ ПРОЕКТ — РЕЗУЛЬТАТ НА ПРОВЕРКЕ. Если владелец явно не поставил новую "
                    "задачу, отнеси его ответ к последней версии. При явной приёмке вызови "
                    "work_project action=accept, при замечании вызови work_project action=reject "
                    "и внеси правки.")
        else:
            head = "ТЕКУЩИЙ ПРОЕКТ (продолжай его, нового не создавай):"
        if (mode.id == "video" or mode.module=="era.professions") and head.startswith("ТЕКУЩИЙ ПРОЕКТ ("):
            # нейтральную голову у видео и профессий говорим своими словами;
            # «ЗАВЕРШЁН» и «НА ПРОВЕРКЕ» не подменять: они держат маршрутизацию
            head = "Проект для продолжения или правок. При смене темы создай новый (work_project action=new)."
        if info.get("data",{}).get("origin"):
            origin=info["data"]["origin"]
            head=("ПРОЕКТ С ПЕРЕДАННЫМ МАТЕРИАЛОМ. Продолжай в нём. Исходник в sources/"+
                  origin["file"]+". Результат сохрани отдельно в out.")
            if origin.get("files"):
                head+="\nПереданные материалы: "+", ".join("sources/"+x["file"] for x in origin["files"])
            if origin.get("task"):
                head+="\nЗадание для этой передачи: "+origin["task"]
        blocks.append(
            head + "\n"
            f"- папка: {project}\n- название: {info.get('title', '')}\n- этап: {info.get('stage', '')}\n"
            f"- задание: {str(info.get('brief', ''))[:600]}"
            + (f"\n- замечания владельца: " + "; ".join(notes) if notes else "")
            + (f"\n- последняя версия: {last.get('path')} (статус: {last.get('status')})" if last else ""))
    unfinished = [p for p in project_list(mode, limit=8) if p.get("stage") != "Завершён"
                  and _recent(p.get("updated")) and (p.get("results") or p.get("notes"))
                  and str(p.get("path")) != str(project)]  # пустой проект — не работа
    if unfinished:
        blocks.append(
            "НЕЗАВЕРШЁННЫЕ ПРОЕКТЫ РЕЖИМА (просьба продолжает один из них — открой его: work_project "
            "action=open, title — часть названия; не о них — работай с текущим или новым):\n"
            + "\n".join(f"- «{p.get('title', '')}» — этап: {p.get('stage', '')}" for p in unfinished[:4]))
    if mode.module=="era.professions":
        from era import project_space
        blocks.append(project_space.prompt(project))
        blocks.append("work_context читает общий план этого проекта. Важное новое решение можно предложить "
                      "через action=suggest, не повторяй одно и то же. Предложение ожидает решения владельца. "
                      "Не переходи к следующей роли самовольно.")
        blocks.append("Учитывай запреты владельца на запуск проверок. Используй только реально созданные файлы. "
                      "После work_deliver дождись ответа, при явной приёмке work_project action=accept.")
        return "\n\n".join(b for b in blocks if b)
    if mode.id == "video":
        blocks.append("После готового выпуска жди ответа. При явной приёмке вызови work_project action=accept. "
                      "Для правок монтажного плана используй base. Для изменения самого движения в "
                      "сгенерированном клипе создай новый вариант, сохраняя исходник.")
        return "\n\n".join(b for b in blocks if b)
    blocks.append(
        "ПРАВИЛА РЕЖИМА:\n"
        "- Весь диалог сейчас — об этой работе. Для задачи вне режима предложи выйти из него.\n"
        "- Требования и замечания владельца запоминай (work_project action=note).\n"
        "- Перед сдачей проверь результат программно и покажи его владельцу (work_deliver), "
        "затем жди его ответа.\n"
        "- Явная приёмка — work_project action=accept и короткий итог. Замечание — work_project "
        "action=reject, правки, проверка, новая версия на предпросмотр.")
    return "\n\n".join(b for b in blocks if b)


def mode_tools(mode: Mode) -> tuple[str, ...]:
    """Инструменты, которые модель видит в режиме."""
    names = [t.name for t in mode_tools_of(mode)]
    if mode.module=="era.professions":
        names.append("work_context")
    return tuple(dict.fromkeys(names + list(mode.base_tools) + list(COMMON)))


def mode_route(mode: Mode, confidence: float, source: str, note: str = ""):
    """Маршрут режима: инструменты и промпт, которые модель получит в этом ходе."""
    from era.router import ROUTES, Route, RouteResult

    names = mode_tools(mode)
    ROUTES[mode.route] = Route(mode.route, names, prompt_block(mode, _project_of(mode), note), 24)
    return RouteResult((mode.route,), names, confidence, source)


def follow_route(current: tuple[str, ...]):
    """Маршрут для продолжения хода, если режим сменился посреди него
    (work_mode action=switch или exit), иначе None.

    Набор инструментов хода собирается один раз, на старте, — и после смены
    режима модель видела инструменты прежнего режима: включив дизайнера, она
    честно отвечала, что image_gen «не подключён». Ранее подключённые домены
    (switch_route) сохраняются."""
    from era.router import ROUTES, RouteResult

    mode_name = next((n for n in current if n.startswith("mode:")), None)
    if mode_name is None:
        return None
    extras = [n for n in current if n != mode_name and n in ROUTES]
    mode = active()
    if mode is None:                      # вышли из режима — обычный диалог
        return RouteResult((), None, 1.0, "mode") if not extras else RouteResult(
            tuple(extras), tuple(n for x in extras for n in ROUTES[x].tools), 1.0, "mode")
    if mode.route == mode_name:
        return None
    fresh = mode_route(mode, 0.9, "mode")
    if extras:
        fresh = RouteResult((mode.route, *extras),
                            tuple(dict.fromkeys(fresh.tools
                                               + tuple(n for x in extras for n in ROUTES[x].tools))),
                            0.9, "mode")
    return fresh


class ModeRouter:
    """Режим поверх маршрутизатора доменов: включённый режим забирает все фразы;
    без режима работает обычный маршрутизатор, а под задачу-создание режим
    подбирается сам — по триггеру, затем одним коротким вопросом модели."""

    def __init__(self, base, registry: Registry, *, auto: bool = True,
                 min_confidence: float = 0.6) -> None:
        self.base = base
        self.registry = registry
        self.auto = auto
        self.min_confidence = min_confidence
        self._post = getattr(base, "_post", None)

    def classify(self, text: str, model: str, prev_user: str = "", prev_route: str | None = None):
        from era.reasoning import editing_copy
        from era.router import RouteResult, public_browsing, visible_browsing

        if editing_copy(text) or public_browsing(text) or visible_browsing(text):
            return self.base.classify(text, model, prev_user, prev_route)

        def result(mode: Mode, confidence: float, source: str, note: str = "") -> RouteResult:
            remember_request(text)
            return mode_route(mode, confidence, source, note)

        st = state()
        mode = self.registry.get(st["active"])
        auto = self.auto and st["auto"]
        if mode is not None:
            side = self._aside(text)
            if side is not None:
                return side
            other = self.registry.match(text) if auto else None
            if other is not None and other.id != mode.id and not self._awaiting(mode):
                # «а теперь напиши пост» в режиме монтажа: похоже на работу другого
                # режима — один короткий вопрос модели, а не работа не по адресу
                swap = self._swap(text, model, mode)
                # За время ответа владелец мог выйти из режима или выбрать другой.
                selected = active()
                if selected is None:
                    return self.base.classify(text, model, prev_user, prev_route)
                if selected.id != mode.id:
                    return result(selected, 1.0, "mode")
                if swap is not None:
                    if activate(swap.id, reason="переключен по просьбе", automatic=True) is None:
                        return self.base.classify(text, model, prev_user, prev_route)
                    return result(swap, 0.9, "mode-llm", note=(
                        f"РЕЖИМ ТОЛЬКО ЧТО СМЕНИЛСЯ ПО ПРОСЬБЕ ВЛАДЕЛЬЦА (был «{mode.title}»). Начни "
                        f"ответ одной короткой фразой, что теперь работаешь в режиме «{swap.title}», "
                        "и делай новую задачу. Предыдущий проект сохранён. Можно вернуться в его режим."))
            return result(mode, 1.0, "mode")
        if not auto:
            return self.base.classify(text, model, prev_user, prev_route)
        plain = None
        picked, source = self.registry.match(text), "mode-trigger"
        if picked is None:
            plain = self.base.classify(text, model, prev_user, prev_route)
            if not set(plain.names) & CREATE_ROUTES:
                return plain
            # Для явного вывода в текстовый файл базовый маршрут уже собрал
            # чтение, расчёт и запись. Смена профиля может убрать fs_write.
            from era.reasoning import text_file_output
            if "make" in plain.names and text_file_output(text):
                return plain
            picked, source = self._pick(text, model)
            if picked is None:
                return plain
        if activate(picked.id, reason=f"подобран под просьбу ({source})", automatic=True) is None:
            return plain or self.base.classify(text, model, prev_user, prev_route)
        return result(picked, 0.9, source)

    def _aside(self, text: str):
        """Бытовая команда мимо липкости режима: «который час», «включи музыку»,
        «запомни …» — однозначные правила базового маршрутизатора, без модели.
        Включённый режим не должен мешать ими пользоваться; режим при этом
        остаётся включённым."""
        tier0 = getattr(self.base, "_tier0", None)
        if tier0 is None:
            return None
        try:
            found = tier0(text)
        except Exception:  # noqa: BLE001
            return None
        from era.router import WEB_LOOKUP

        if found is not None and found.names == ("web",) and WEB_LOOKUP.search(text):
            return found
        return found if found is not None and set(found.names) & ASIDE_ROUTES else None

    def _awaiting(self, mode: Mode) -> bool:
        """Результат проекта недавно показан владельцу и ждёт его ответа: новая
        фраза — скорее всего замечание или «принимаю», а не работа другого режима."""
        path = _project_of(mode)
        if path is None:
            return False
        try:
            data = project_load(path)
            fresh = time.time() - os.path.getmtime(path / "project.json") < 1800
        except (OSError, ValueError):
            return False
        results = data.get("results") or []
        last = results[-1] if results else None
        return fresh and bool(last and last.get("status") in ("review", "rework"))

    def _ask(self, model: str, system: str, user: str) -> tuple[str | None, float | None]:
        """Один короткий вопрос модели: id режима и уверенность. Не вышло — (None, None)."""
        if self._post is None:
            return None, None
        try:
            resp = self._post({"model": model, "reasoning_effort": "none", "max_tokens": 160,
                               "messages": [{"role": "system", "content": system},
                                            {"role": "user", "content": user}]})
            resp.raise_for_status()
            message = resp.json()["choices"][0]["message"]
            content = re.sub(r"<think>.*?</think>", "",
                             message.get("content") or message.get("reasoning_content") or "", flags=re.S)
            found = re.search(r'"mode"\s*:\s*"([\w-]+)"', content)
            conf = re.search(r'"confidence"\s*:\s*([0-9]*\.?[0-9]+)', content)
            return ((found.group(1) if found else None),
                    float(conf.group(1)) if conf else None)
        except Exception:  # noqa: BLE001 — не удалось спросить
            return None, None

    def _swap(self, text: str, model: str, mode: Mode) -> Mode | None:
        """Работа ли новая фраза другого режима, а не текущего: режимы не
        переключаются по одному триггеру — «напиши сценарий ролика» в монтаже
        входит в текущую работу."""
        listing = "\n".join(f"- {m.id} «{m.title}»: {m.summary}" for m in self.registry.ordered())
        name, confidence = self._ask(model, SWAP_PROMPT.format(current=mode.title),
                                     f"Режимы:\n{listing}\n\nФраза: {text[:300]}")
        picked = self.registry.get(name) if name else None
        if picked is not None and picked.id != mode.id and (confidence or 0.0) >= self.min_confidence:
            return picked
        return None

    def _pick(self, text: str, model: str) -> tuple[Mode | None, str]:
        modes = self.registry.ordered()
        if self._post is None or not modes:
            return None, ""
        listing = "\n".join(f"- {m.id} «{m.title}»: {m.summary}" for m in modes)
        name, confidence = self._ask(model, PICK_PROMPT, f"Режимы:\n{listing}\n\nПросьба: {text[:300]}")
        mode = self.registry.get(name) if name else None
        if mode is not None and (0.8 if confidence is None else confidence) >= self.min_confidence:
            return mode, "mode-llm"
        return None, ""


def _project_of(mode: Mode) -> Path | None:
    path = state()["projects"].get(mode.id)
    return Path(path) if path and Path(path).is_dir() else None


def install(brain, registry: Registry | None = None, ui_getter=None) -> ModeRouter:
    """Собрать режимы для мозга: общие инструменты и инструменты модулей режимов
    попадают в brain.tools, маршрутизатор режимов — в brain.router."""
    from era.router import Router

    registry = registry or REGISTRY
    from era import project_space
    for tool in [*common_tools(ui_getter),project_space.tool()]:
        brain.tools[tool.name] = tool
    writes, reads = ["work_deliver"], ["work_mode", "work_skill", "work_project"]
    for mode in registry.all().values():
        writes += list(mode.writes)
        reads += list(mode.reads)
        for tool in mode_tools_of(mode, ui_getter, brain=brain):
            brain.tools[tool.name] = tool
    from era import brain as brain_module
    from era import task_card

    marked = (tuple(dict.fromkeys(writes)), tuple(dict.fromkeys(reads)))
    brain_module.mark_tools(writes=marked[0], reads=marked[1])
    task_card.mark_tools(writes=marked[0], reads=marked[1])
    base = brain.router if brain.router is not None else Router({}, post=brain._post_chat)
    brain.router = ModeRouter(base, registry)
    return brain.router


def mode_module(mode: Mode):
    """Модуль режима (поле module манифеста); режим без кода или код не загрузился — None."""
    if not mode.module:
        return None
    try:
        import importlib

        return importlib.import_module(mode.module)
    except Exception as e:  # noqa: BLE001 — режим с битым кодом не должен ронять Эру
        print(f"[work] режим {mode.id}: модуль не загрузился: {e}", flush=True)
        return None


def mode_tools_of(mode: Mode, ui_getter=None, *, brain=None) -> list:
    """Инструменты модуля режима (module.tools(ui_getter)); режим без кода — без них."""
    module = mode_module(mode)
    if module is None:
        return []
    try:
        if mode.module=="era.professions":
            return list(module.for_mode(mode.id))
        if mode.id=="video" and getattr(module,"EDITORIAL_ENGINE",False):
            return list(module.tools(ui_getter,brain=brain))
        return list(module.tools(ui_getter))
    except Exception as e:  # noqa: BLE001 — режим с битым кодом не должен ронять Эру
        print(f"[work] режим {mode.id}: инструменты не загрузились: {e}", flush=True)
        return []


# ---------- инструменты, общие для всех режимов ----------

def _tool(name: str, description: str, properties: dict, required: list, fn, timeout_s=None):
    from era.brain import Tool

    return Tool(name, description, {"type": "object", "properties": properties, "required": required},
                fn=fn, timeout_s=timeout_s)


def common_tools(ui_getter=None) -> list:
    """work_mode, work_skill, work_project, work_deliver — есть в любом режиме."""
    return [
        _tool(
            "work_mode",
            "Режимы работы. action: status — текущий режим и проект; list — все режимы; "
            "switch — включить другой режим (id); exit — выйти из режима в обычный диалог.",
            {"action": {"type": "string", "enum": ["status", "list", "switch", "exit"]},
             "id": {"type": "string", "description": "switch: идентификатор режима"}},
            ["action"], _mode_tool),
        _tool(
            "work_skill",
            "Методики текущего режима — как делать работу качественно. name — прочитать методику "
            "полностью (читай нужную ПЕРЕД работой); без name — список с описаниями.",
            {"name": {"type": "string", "description": "имя методики из списка"}},
            [], _skill_tool),
        _tool(
            "work_project",
            "Проект текущего режима. action: status — проект, этап, версии результата; new — новый "
            "проект (title, brief); list — последние проекты режима; open — открыть другой проект "
            "режима по title или точному path. Для поиска у list есть query и offset. note — запомнить требование или "
            "замечание владельца (text); stage — отметить этап (name); accept — владелец принял "
            "последнюю версию; reject — владелец просит переделать (text — что менять).",
            {"action": {"type": "string",
                        "enum": ["status", "new", "list", "open", "note", "stage", "accept", "reject"]},
             "title": {"type": "string", "description": "new: название проекта; open: часть названия"},
             "path": {"type": "string", "description": "точный путь или имя папки из списка"},
             "query": {"type": "string", "description": "поиск в папках и названиях проектов"},
             "offset": {"type": "integer", "minimum": 0, "description": "сколько совпадений пропустить"},
             "version": {"type": "integer", "minimum": 1, "description": "версия результата для отдельной приёмки"},
             "brief": {"type": "string", "description": "new: задание — что и для кого, ограничения"},
             "text": {"type": "string", "description": "note/reject: что учесть или что менять"},
             "name": {"type": "string", "description": "stage: название этапа"}},
            ["action"], _project_tool),
        _tool(
            "work_deliver",
            "Показать владельцу результат на проверку — только после программной проверки. "
            "path — файл результата; title — название; summary — что получилось, 1–2 предложения; "
            "facts — список строк с названием и значением факта, разделёнными двоеточием. "
            "Открывает предпросмотр в чате. Дождись приёмки или замечаний владельца.",
            {"path": {"type": "string",
                      "description": "файл результата: абсолютный путь либо путь от папки проекта "
                                     "или от рабочей папки — как его вернул fs_write или video_make"},
             "title": {"type": "string"}, "summary": {"type": "string"},
             "facts": {"type": "array", "items": {"type": "string"}}},
            ["path", "title"], lambda a: _deliver_tool(a, ui_getter)),
    ]


def _mode_tool(args: dict) -> str:
    action = str(args.get("action") or "status")
    if action == "exit":
        mode = deactivate()
        return f"Вышла из режима «{mode.title}». Дальше — обычный диалог." if mode else "Режим не был включён."
    if action == "switch":
        mode = activate(str(args.get("id") or ""), automatic=True)
        if mode is None and not state()["auto"]:
            return "ошибка: автоподбор отключён. Владелец может включить профиль вручную."
        return f"Режим «{mode.title}» включён. {mode.mission[:300]}" if mode \
            else "ошибка: нет такого режима. Список — action: list."
    if action == "list":
        return "\n".join(f"- {m.id} — {m.title}: {m.summary}" for m in REGISTRY.ordered()) or "Режимов нет."
    mode, path = current_project(create=False)
    if mode is None:
        return "Режим не включён. Действуй в обычном диалоге."
    return f"Режим «{mode.title}». " + (f"Проект: {path}" if path else "Проект ещё не создан.")


def _skill_tool(args: dict) -> str:
    mode = active()
    if mode is None:
        return "ошибка: режим не включён — методики есть только внутри режима."
    name = str(args.get("name") or "").strip().lower()
    if not name:
        return ("Методики (полный текст — name):\n" + "\n".join(
            f"- {s.name} — {s.title}: {s.summary}" for s in mode.skills)) if mode.skills \
            else "В этом режиме методик нет."
    skill = next((s for s in mode.skills if s.name == name), None)
    if skill is None:
        return "ошибка: такой методики нет. Есть: " + ", ".join(s.name for s in mode.skills)
    return skill.body[:12000]


def _project_tool(args: dict) -> str:
    mode, path = current_project(create=False)
    if mode is None:
        return "ошибка: режим не включён."
    action = str(args.get("action") or "status")
    if action == "list":
        offset = args.get("offset", 0)
        if type(offset) is not int or offset < 0:
            return "ошибка: offset должен быть целым неотрицательным числом"
        query = str(args.get("query") or args.get("title") or "")
        items = project_list(mode, 13, query=query, offset=offset)
        if not items:
            return "Совпадений нет." if query or offset else "Проектов этого режима пока нет."
        return ("Последние проекты:\n" + "\n".join(
            f"- {p['title']} — {p.get('updated', '')} — {p['path']}" for p in items[:12])
            + (f"\nДальше укажи offset={offset + 12}." if len(items) > 12 else ""))
    if action == "open":
        wanted = str(args.get("path") or args.get("title") or "").strip().casefold()
        listing = project_list(mode, limit=None) if wanted else []
        by_path = [p for p in listing if wanted in
                   (p["path"].casefold(), Path(p["path"]).name.casefold())]
        exact = [p for p in listing if wanted == str(p["title"]).casefold()]
        matches = by_path or ([] if args.get("path") else
                              exact or [p for p in listing if wanted in str(p["title"]).casefold()])
        if not matches:
            return ("ошибка: проект не найден — искать можно по path или части названия из списка "
                    "(action: list).")
        if len(matches) > 1:
            return ("ошибка: несколько подходящих проектов. Уточни нужную папку через path.\n" +
                    "\n".join(f"- {p['title']} — {Path(p['path']).name}" for p in matches[:12]))
        found = Path(matches[0]["path"])
        with _STATE_LOCK:
            if active() != mode:
                return "ошибка: режим изменился. Открой проект ещё раз."
            set_project(str(found))
        info = project_info(found)
        return (f"Открыла проект «{info.get('title', '')}»: {found}\nЭтап: {info.get('stage', '')}"
                + (f"\nЗадание: {str(info.get('brief', ''))[:300]}" if info.get("brief") else ""))
    if action == "new":
        title, brief = str(args.get("title") or "проект"), str(args.get("brief") or "")
        with _STATE_LOCK:
            held = state()["projects"].get(mode.id)
            held = Path(held) if held and Path(held).is_dir() else None
            adopted = adopt_project(held, title, brief) if held is not None else False
            path = held if adopted else project_create(mode, title, brief)
        if adopted:
            notify()
        return (f"Проект «{title}»: {path}" if adopted
                else f"Создала проект «{project_info(path)['title']}»: {path}")
    if path is None:
        if action == "status":
            return f"Режим «{mode.title}». Открытого проекта пока нет."
        return "ошибка: проект ещё не создан. Начни с action: new (title, brief)."
    data = project_load(path)
    if action == "note":
        note = str(args.get("text") or "").strip()[:1000]
        data.setdefault("notes", []).append(note)
        project_save(path, data)
        return f"Запомнила: {note[:200]}"
    if action == "stage":
        name = str(args.get("name") or "")
        data["stage"] = name if not mode.stages or name in mode.stages else mode.stages[0]
        project_save(path, data)
        return f"Этап: {data['stage']}"
    if action in ("accept", "reject"):
        results = data.get("results") or []
        if not results:
            return "ошибка: пока нет показанного результата для оценки"
        latest = results[-1]
        group = [r for r in results if r == latest or latest.get("turn") and r.get("turn") == latest["turn"]]
        if "version" in args:
            group = [r for r in group if r["version"] == args["version"]]
        else:
            pending = [r for r in group if r.get("status") == "review"]
            group = pending or [latest]
        if not group:
            return "ошибка: версия устарела, проверь текущие результаты"
        if action == "accept":
            for item in group:
                if item.get("sha256") and not _current_bytes(path, item):
                    return "ошибка: файл изменён после показа. Открой актуальную версию перед приёмкой."
            for item in group:
                item["status"] = "accepted"
            if not any(r.get("status") == "review" for r in results):
                data["stage"] = "Завершён"
        else:
            data.setdefault("notes", []).append(str(args.get("text") or "")[:1000])
            for item in group:
                item["status"] = "rework"
            if data.get("stage") == "Завершён" and mode.stages:
                data["stage"] = mode.stages[0]
        project_save(path, data)
        notify()
        if action == "reject":
            return "Замечание запомнено. Внеси правки, проверь результат и покажи новую версию (work_deliver)."
        count = sum(item.get("status") == "review" for item in results)
        if count:
            return f"Принято. Осталось на проверке файлов — {count}."
        return f"Принято. Проект «{data.get('title', '')}» завершён."
    results = data.get("results") or []
    last = results[-1] if results else None
    notes = [str(n) for n in data.get("notes") or []][-6:]
    return (f"Проект «{data.get('title', '')}»: {path}\nЭтап: {data.get('stage', '')}\n"
            f"Версий результата: {len(results)}"
            + (f", последняя — {last.get('path')} ({last.get('status')})" if last else "")
            + ("\nЗамечания: " + "; ".join(notes) if notes else ""))


# Тип карточки по файлу, а не по манифесту: режим обещает один класс результата
# (видео — «video», звукорежиссёр — «file»), а студия сдаёт медиа из любого режима.
_MEDIA_KIND = {ext: kind for kind, exts in (
    ("audio", (".mp3", ".wav", ".flac", ".ogg", ".oga", ".m4a")),
    ("image", (".png", ".jpg", ".jpeg", ".webp", ".gif", ".bmp")),
    ("video", (".mp4", ".webm", ".mov", ".mkv"))) for ext in exts}


def _gen_notice(target: Path, original: Path | None) -> str:
    """Пометка «Сгенерировано ИИ» из сопроводителя студии <имя>.gen.json — рядом
    со сданным файлом или рядом с копией в out проекта. Требование лицензий
    генераторов (Ideogram, ACE Music, Stability). Битый или посторонний json пометкой
    не становится: сдача результата важнее честной подписи."""
    sides = [target.with_name(target.stem + ".gen.json")]
    if original is not None:
        sides.append(original.with_name(original.stem + ".gen.json"))
    for side in sides:
        try:
            if side.is_file():
                notice = json.loads(side.read_text(encoding="utf-8")).get("notice")
                if isinstance(notice, str) and notice.strip():
                    return notice.strip()
        except (OSError, ValueError, AttributeError):  # не читается / не json / не словарь
            continue
    return ""


def _poster_for(mode: Mode, kind: str, target: Path, project: Path | None) -> Path | None:
    """Картинка карточки результата: сама картинка, кадр ролика рядом с файлом
    (его делает сборка) или в папке out проекта, иначе кадр из модуля режима."""
    if kind == "image" and _MEDIA_KIND.get(target.suffix.lower()) == "image":
        return target
    frame = target.with_suffix(".jpg")
    frames = (frame, project / "out" / frame.name if project is not None else None)
    if kind == "video" and project is not None and _inside(target, project / "sources"):
        # Одноимённое фото может быть исходным кадром другого клипа.
        frames = ()
    for candidate in frames:
        if candidate is not None and candidate.is_file():
            return candidate
    module = mode_module(mode)
    make = getattr(module, "poster", None) if module is not None else None
    if make is not None:
        try:
            found = Path(make(target))
        except Exception:  # noqa: BLE001 — без постера карточка покажет имя файла
            return None
        if found.is_file():
            return found
    return None


def _snapshot(project: Path | None, target: Path, version: int) -> Path | None:
    """Копия сданной версии — versions/имя.vN.расш в папке проекта: правки не
    должны затирать то, что владельцу уже показывали (пост переписывали тем же
    файлом). В out/ версии бережёт модуль режима (roller.v1.mp4) — там копия не нужна."""
    if project is None or _inside(target, project / "out") or target.stat().st_size > 256 << 20:
        return None
    from era.studio import assets
    folder = project / "versions"
    if not _inside(folder, project):
        raise ValueError("Папка версий оказалась вне проекта")
    folder.mkdir(parents=True, exist_ok=True)
    copy = assets.take_path(folder / f"{target.stem}.v{version}{target.suffix}")
    with tempfile.TemporaryDirectory(dir=folder) as tmp:
        staged = Path(tmp) / "copy"
        shutil.copy2(target, staged)
        runtime.checkpoint()
        assets.publish(staged, copy)
    return copy


def _current_bytes(project, item):
    from era.studio import assets
    path = Path(project) / (item.get("saved") or item["path"])
    try:
        return (_inside(path, Path(config.workdir())) and not path.is_symlink() and path.is_file()
                and path.stat().st_size == item["size"] and assets.digest(path) == item["sha256"])
    except OSError:
        return False


def _deliver_tool(args: dict, ui_getter) -> str:
    from era.studio import assets
    runtime.checkpoint()
    mode, path = current_project(create=True)
    if mode is None:
        return "ошибка: режим не включён — результат сдаётся внутри режима."
    asked = str(args.get("path") or "").strip()
    target = Path(asked)
    if asked and not target.is_absolute():
        # модель пишет путь так, как его вернул fs_write или video_make: от рабочей
        # папки, от папки проекта или просто именем файла
        bases = [base for base in (path, Path(config.workdir())) if base is not None]
        base = next((b for b in bases if (b / asked).is_file()), bases[0] if bases else None)
        if base is not None:
            target = base / asked
    if not target.is_file():
        return f"ошибка: файла результата нет — {target}. Сначала создай и проверь его."
    if not _inside(target, Path(config.workdir())):
        return ("ошибка: результат лежит вне рабочей папки и проекта — показать можно только то, "
                "что лежит в них. Положи файл в папку out проекта и передай его путь.")
    # Клип из sources может носить то же имя, что прошлый выпуск в out.
    # Пометка генератора и путь к ролику должны остаться от выбранного файла.
    work_root = Path(config.workdir()).resolve() / "work"
    if target.resolve().is_relative_to(work_root) and not _inside(target, path):
        parts = target.resolve().relative_to(work_root).parts
        if len(parts) >= 3 and (work_root / parts[0] / parts[1] / "project.json").is_file():
            return "ошибка: результат принадлежит другому проекту. Открой его или передай копию."
    if not target.stat().st_size:
        return "ошибка: файл результата пуст"
    original = (path / "out" / target.name
                if path is not None and not _inside(target, path / "sources") else None)
    digest = assets.digest(target)
    if (target.parent != path / "out" and original is not None and original.is_file()
            and _inside(original, path) and original.stat().st_size == target.stat().st_size
            and assets.digest(original) == digest):
        target = original  # копия в рабочей папке: карточка ведёт к версии проекта
    if target != original:
        original = None
    title = str(args.get("title") or target.stem)
    # тип карточки: манифест режима, а если файл — медиа другого класса, то файл
    # (согласованный случай — ролик в видео, PNG у дизайнера — не меняется вовсе)
    kind = _MEDIA_KIND.get(target.suffix.lower()) or (mode.deliver or {}).get("kind") or "file"
    facts = [str(f) for f in (args.get("facts") or []) if str(f).strip()][:12]
    if kind == "audio":
        report = (assets.verified(target) or {}).get("audio_check") or {}
        if isinstance(report, dict):
            facts = [str(w) for w in report.get("warnings") or []][:3] + facts
            facts = facts[:12]
    notice = _gen_notice(target, original)
    if notice and notice not in facts:
        # для пометки лицензии место резервируется: мост держит потолок 12 фактов
        facts = facts[:11] + [notice]
    payload = {"path": str(target), "title": title, "summary": str(args.get("summary") or ""),
               "facts": facts, "kind": kind, "folder": str(target.parent)}
    poster = _poster_for(mode, kind, target, path)
    if poster is not None:
        payload["poster"] = str(poster)
    try:
        with project_store.transaction(path):
            data = project_load(path)
            results = data.get("results") or []
            turn = runtime.current_turn()
            for item in reversed(results):
                if turn and item.get("turn") == turn and item.get("path") == str(target) and item.get("sha256") == digest:
                    return f"Версия {item['version']} готова к проверке: {target}\nЭтот файл уже показан."
            stat = target.stat()
            saved = _snapshot(path, target, len(results) + 1)
            if assets.digest(saved or target) != digest:
                raise ValueError("Материал изменился во время подготовки версии")
            if target.stat().st_mtime_ns != stat.st_mtime_ns:
                raise ValueError("Файл изменился перед сдачей")
            st = state()
            if st["active"] != mode.id or st["projects"].get(mode.id) != str(path):
                raise ValueError("Проект переключён. Файл остался в исходной папке")
            runtime.checkpoint()
            payload["version"] = _register_result(path, data, {
                **{k: payload[k] for k in ("path", "title", "summary", "facts")},
                "size": stat.st_size, "mtime": stat.st_mtime_ns, "sha256": digest,
                **({"saved": str(saved)} if saved is not None else {})})
    except (OSError, ValueError) as exc:
        return f"ошибка: не удалось зафиксировать версию. {exc}"
    notify()
    if kind == "text" and target.suffix.lower() in (".txt", ".md") and target.stat().st_size < 200_000:
        # текстовый результат читают прямо в карточке, не открывая файл
        try:
            payload["text"] = target.read_text(encoding="utf-8", errors="replace").strip()[:4000]
        except OSError:
            pass
    shown = False
    try:
        ui = ui_getter() if ui_getter else None
        if ui is not None and hasattr(ui, "log_preview"):
            ui.log_preview(payload)
            shown = True
    except Exception:  # noqa: BLE001 — без панели путь к файлу и так есть в ответе
        shown = False
    tail = ("Предпросмотр открыт в чате. Дождись приёмки или замечаний владельца."
            if shown else f"Скажи владельцу путь к результату и спроси, принимает ли он его.")
    return f"Версия {payload['version']} готова к проверке: {target}\n{tail}"
