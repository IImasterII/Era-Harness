"""Карточка задачи: детерминированная сводка сложного хода.

Карточку строит код, а не модель: только из сигналов, которые уже нашли
regex-классы и маршрутизатор (task_routes, _CALC_ASK, _WRITE_TARGET,
вложения). Ничего не выдумывается: нет признака — нет критерия.
Карточка не инструмент: модель её не создаёт и не правит. Цель — маленькая
модель не теряла цель и обязательства длинного хода (вложения, расчёт,
поиск, сохранение файла), даже когда контекст сжимается.
"""
from __future__ import annotations

import hashlib
import json
import os
import re
from dataclasses import dataclass, field
from pathlib import Path, PureWindowsPath

from era import reasoning

MARK = "[КАРТОЧКА ЗАДАЧИ]"
BLOCK_LIMIT = 350     # потолок блока в контексте модели
REQUEST_LIMIT = 600   # потолок дословной просьбы в карточке
STEPS_KEEP = 12       # журнал «инструмент → исход» храним коротким
ERRORS_KEEP = 5

# Инструменты «только читают»: их успех не подтверждает выполнение действия.
READ_TOOLS = {"doc_read", "doc_fields", "fs_read", "fs_list", "fs_glob",
              "fs_grep", "list_files", "image_inspect"}
WEB_TOOLS = {"web_search", "research", "read_page", "read_pages", "browser"}
WRITE_TOOLS = {"doc_create", "doc_fill", "fs_write", "fs_edit", "fs_append", "fs_copy_lines"}
# bash создаёт артефакт кодом (график matplotlib, скрипт → png)
CREATE_TOOLS = WRITE_TOOLS | {"bash"}


def mark_tools(*, writes: tuple[str, ...] = (), reads: tuple[str, ...] = ()) -> None:
    """Инструменты поверх ядра (режимы работы): создающие результат карточка
    читает как запись и артефакт, читающие — как чтение. Без этого собранный
    в режиме ролик не закрывал критерий «создать артефакт», и ход получал
    переспрашивание «не выполнено» уже после готового результата."""
    WRITE_TOOLS.update(writes)
    CREATE_TOOLS.update(writes)
    READ_TOOLS.update(reads)


# Явная цель записи: имя файла или даже голое расширение рядом с глаголом.
# Общие «сделай/составь/подготовь» без файла критерия записи не дают.
_DESKTOP = re.compile(r"\b(?:рабоч\w*\s+стол\w*|desktop)\b", re.I)
_DESKTOP_CHANGE = re.compile(r"\b(?:сохран|запиш|созда|сдела|допиш|измени|перепиш|скопир|выгруз|экспортир|полож)\w*", re.I)
DESKTOP_WRITES = frozenset({"write", "copy", "edit", "append", "mkdir"})
_DESKTOP_READ = re.compile(
    r"\b(?:прочти|прочита\w*|посмотри|проверь|открой|изучи|проанализируй|сравни|"
    r"покажи|перескажи|найди|отыщи|импортир\w*|(?:из|по)\s+(?:файл|документ)\w*)\b", re.I)
_DESKTOP_IMPORT = re.compile(r"\b(?:импортир\w*|скопир\w*|сделай\s+копию)\b", re.I)
_TO_WORKSPACE = re.compile(r"\bв\s+(?:рабочую\s+папку|папку\s+(?:задачи|проекта)|workspace)\b", re.I)
# Quoted names may contain spaces. Never consume prose before an unquoted name.
_QUOTED_STEM = r"""(?<=[«"'‘\x60])[\w.-][\w.() -]{0,180}?"""
_IMPORT_NAME = re.compile(rf"(?:{_QUOTED_STEM}|[\w.\-]+)\.\w{{1,12}}\b(?![/\\])", re.I)
_OUTPUT_EXT = rf"(?:{reasoning.TEXT_EXT}|docx|pdf|xlsx?|xlsm|png|jpe?g)"
_WRITE_TARGET = re.compile(
    rf"(?<!не )\b{reasoning.FILE_VERB}\b"
    rf"(?:(?![.!?]\s)[\s\S]){{0,120}}?((?:{_QUOTED_STEM}|[\w\-.]*)\.{_OUTPUT_EXT})\b", re.I)
_TO_FILE = re.compile(
    rf"\b(?:в|как|под именем)\s+(?:файл\s+)?[«\"'‘\x60]?(?:[\w.:\-/\\]+[/\\])?"
    rf"((?:{_QUOTED_STEM}|[\w\-.]+)\.{_OUTPUT_EXT})\b", re.I)
_FILE_NAME = re.compile(rf"(?:{_QUOTED_STEM}|[\w\-.]+)\.(?:xlsx|xlsm|csv|tsv|json|docx|pdf|txt|md|jpe?g|png)\b", re.I)
# Пути и имена документов: цифры в них к делу не относятся (путь фикстуры
# вида C:/Temp/run42/данные.xlsx — не «числа из просьбы»).
_PATHY = re.compile(
    r"(?:[\w\-.]+[/\\])+[\w\-.]*"
    r"|[\w\-.]*\.(?:xlsx|xlsm|csv|tsv|json|docx|pdf|txt|md|jpe?g|png)\b", re.I)
# Просьба посчитать: только глаголы и вопросы вычисления. Существительные
# («сумм», «итого») описывают данные, а не просят вычислить, поэтому сами
# по себе критерий не дают — только рядом с числами самой просьбы.
_MATH_VERB = r"(?:посчита|рассчита|пересчита|вычисл|скольк|округли|сложи|умнож|раздели)\w*"
_CALC_ASK = re.compile(rf"\b(?:{_MATH_VERB}|процент\w*|средн\w*)\b|%", re.I)
_CALC_NOUN = re.compile(
    r"\b(?:сумм\w*|разниц\w*|остат\w*|итого|всего|произведени\w*)\b", re.I)
_LITERAL_EDIT = re.compile(
    r"\b(?:замени(?:ть)?|исправь|исправить|измени|поменяй|поменять|поправь|скорректируй)\b"
    r"[^.!?\n]{0,120}?\d[\d.,]*\s*%?"
    r"[^.!?\n]{0,30}?\b(?:на|вместо)\s+\d", re.I)
_MATH_REQUEST = re.compile(rf"\b(?:{_MATH_VERB}|(?:проверь|найди|определи)\s+"
                           r"(?:сумм|разниц|итог|остат|процент|средн)\w*)\b", re.I)
_STATUS_RU = {"pending": "нет", "done": "да", "failed": "ошибка",
              "skipped": "пропущено по условию"}


def output_match(request, start=0):
    target = _WRITE_TARGET.search(request, start)
    if target:
        clause = request[target.start():target.start(1)]
        if re.search(r"\b(?:копи[юия]|из|на основе|по данным|перепиши|скопируй|перенеси)\b", clause, re.I):
            end = re.search(r"[.!?]\s", request[target.end():])
            dest = _TO_FILE.search(request, target.end(),
                                   target.end() + min(120, end.start() if end else 120))
            if dest:
                return dest
            if re.search(r"\b(?:копи[юия]|из|на основе|по данным)\s+(?:файла\s+)?"
                         r"[«\"'\x60]?[\w.:\-/\\]*$", clause, re.I):
                return None
    return target


def output_name(request, target):
    if not target or target[1].startswith("."):
        return None
    prefix = re.search(r"[\w.:\-/\\]+[/\\]$", request[:target.start(1)])
    return (prefix[0] if prefix else "") + target[1]


def _desktop_output(request: str) -> bool:
    """Упоминание источника не задаёт место публикации результата."""
    if not _DESKTOP_CHANGE.search(request):
        return False
    for place in _DESKTOP.finditer(request):
        before = request[:place.start()]
        if re.search(r"\b(?:с|со|из)\s*$", before, re.I):
            continue
        reads = list(_DESKTOP_READ.finditer(before))
        if reads and not _DESKTOP_CHANGE.search(before, reads[-1].end()):
            continue
        transfer = _DESKTOP_IMPORT.search(before)
        if transfer and not _DESKTOP_CHANGE.search(before, transfer.end()) and (_TO_WORKSPACE.search(request)
                or (request[place.end():].startswith(("/", "\\")) and not _FILE_NAME.search(before))):
            continue
        return True
    return False


def _import_request(request: str, desktop_output: bool) -> tuple[str, str] | None:
    """Импорт в папку задачи. Источник и новое имя — разные аргументы."""
    action = _DESKTOP_IMPORT.search(request)
    if not action or not (_DESKTOP.search(request) or _TO_WORKSPACE.search(request)
                          or action[0].casefold().startswith("импортир")):
        return None
    if desktop_output and not action[0].casefold().startswith("импортир"):
        return None
    files = list(_IMPORT_NAME.finditer(request))
    if not files:
        return None
    source = files[0]
    # Сохраняем явный путь. Одного совпадения имени в другой папке недостаточно.
    prefix = re.search(r"(?:[a-z]:|(?<!\S)|рабочий стол|desktop)[/\\][^\"«»\n]*$",
                       request[:source.start()], re.I)
    if not prefix:
        # В названии после «с рабочего стола» может быть указан относительный
        # путь с подпапками, без Desktop/ и буквы диска.
        prefix = re.search(r"(?:[\w.-]+[/\\])+$", request[:source.start()])
    raw = (prefix[0] if prefix else "") + source[0]
    target = ""
    if len(files) >= 2:
        between = request[source.end():files[1].start()]
        if not _DESKTOP_CHANGE.search(between):
            target = files[1][0]
    return raw, target


def _source_matches(actual: str, expected: str) -> bool:
    # Как в desktop_files.import, короткое имя относится к рабочему столу.
    # Сверяем пути без чтения оригинала, он мог измениться после копирования.
    from era import desktop_files

    base = desktop_files.desktop_root()
    return (desktop_files.expand_path(actual, base)
            == desktop_files.expand_path(expected, base))


def desktop_read_only(text: str) -> bool:
    request = text.partition(reasoning._ATTACH)[0]
    return bool(_DESKTOP.search(request) and _DESKTOP_READ.search(request)
                and not _DESKTOP_IMPORT.search(request)
                and not _desktop_output(request) and not _WRITE_TARGET.search(request)
                and not re.search(r"\b(?:сохрани|запиши|создай|заполни|удали|измени|отправь|запусти)\b",
                                  request, re.I))


def _attachments(text: str) -> list[str]:
    """Имена из служебного блока «[прикреплённые файлы: …]», по порядку."""
    _, sep, after = text.partition(reasoning._ATTACH)
    if not sep:
        return []
    out = []
    for piece in after.split(";"):
        name = piece.strip().rstrip("]").strip()
        if name and name not in out:
            out.append(name)
    return out


def _mentions(args: dict, target: str) -> bool:
    """Вызов адресован этому файлу: имя встречается в аргументах вызова."""
    return str(target).lower() in json.dumps(args, ensure_ascii=False).lower()


def _read_matches(actual, target: str, workdir: str | None, *, desktop=False) -> bool:
    """Compare full attachment paths, never a basename or JSON-escaped argument text."""
    if not isinstance(actual, (str, os.PathLike)) or not actual or not target:
        return False
    try:
        # Compare lexically: a recorded successful read may be replayed after the file moved.
        def parse(value):
            raw = str(value).strip()
            path = PureWindowsPath(raw) if os.name == "nt" or PureWindowsPath(raw).drive else Path(raw)
            if (not path.name or ".." in path.parts or "\x00" in raw
                    or (path.anchor and not path.is_absolute())):
                raise ValueError
            return path

        source, expected = parse(actual), parse(target)
        if desktop and not source.is_absolute():
            from era import desktop_files

            source = parse(desktop_files.expand_path(actual, desktop_files.desktop_root()))
        if not expected.is_absolute() and expected.parts[0].casefold() == "desktop":
            from era import desktop_files

            expected = parse(desktop_files.expand_path(target, desktop_files.desktop_root()))
            if not source.is_absolute() and source.parts[0].casefold() == "desktop":
                source = parse(desktop_files.expand_path(actual, desktop_files.desktop_root()))
        if source.is_absolute() != expected.is_absolute():
            from era import config

            # Worker events have a bound cwd. In regular chat fs_read uses config.workdir().
            base = parse(workdir or config.workdir())
            if not base.is_absolute():
                return False
            if not source.is_absolute():
                source = base / source
            else:
                expected = base / expected
        return source == expected
    except (OSError, RuntimeError, TypeError, ValueError):
        return False


def _hits(criterion: dict, name: str, args: dict, workdir: str | None = None) -> bool:
    t = criterion.get("type")
    if name in {"video_gen", "studio_batch"} and (args.get("preview_only") or args.get("list_only")):
        return False
    if t == "read":
        if name == "studio_batch":
            return any(_hits(criterion, row["tool"], row["args"], workdir)
                       for row in args.get("items") or [] if isinstance(row, dict)
                       and row.get("tool") in ("video_gen", "image_gen", "image_edit")
                       and isinstance(row.get("args"), dict))
        if name in ("video_gen", "image_gen", "image_edit"):
            # Засчитываем использованные кадры. Одно упоминание пути в prompt не подходит.
            first = args.get("first_frame") or args.get("image") or args.get("source")
            target = str(criterion.get("target") or "").replace("\\", "/").casefold()
            refs = [first, args.get("last_frame"), args.get("reference"), args.get("mask")]
            refs.extend(args.get("references") or [])
            refs.extend(g.get("path") for g in args.get("guides") or [] if isinstance(g, dict))
            return any(p and str(p).replace("\\", "/").casefold() == target for p in refs)
        # Listing names or matching a pattern doesn't show the contents of the attachment.
        return (name in READ_TOOLS and name not in {"fs_list", "fs_glob", "fs_grep", "list_files"}
                and _read_matches(args.get("path"), criterion.get("target"), workdir))
    elif t == "calc":
        ok = name in {"calc", "data_reconcile"}
    elif t == "web":
        ok = name in WEB_TOOLS and not (name == "browser" and args.get("action") in {"tabs", "close", "shot"})
    elif t == "write":
        ok = name in WRITE_TOOLS
    elif t == "make":
        ok = name in CREATE_TOOLS
    else:
        return False
    target = criterion.get("target")
    return bool(ok) and (not target or _mentions(args, target))


def _key(path: str, workdir: str) -> Path | None:
    """Относительное имя в папке задачи, без переходов в соседние каталоги."""
    try:
        raw = Path(os.path.expandvars(os.path.expanduser(path.strip())))
        if not raw.name or ".." in raw.parts:
            return None
        base = Path(workdir)
        if not raw.is_absolute():
            return raw if not raw.anchor else None
        return raw.relative_to(base if raw.is_relative_to(base) else base.resolve())
    except (OSError, RuntimeError, ValueError):
        return None


def _destination(name: str, args: dict, workdir: str) -> Path | None:
    path = _key(str(args.get("path") or ""), workdir)
    if path is None:
        return None
    if name == "doc_fill":
        if not (args.get("fields") or args.get("replacements")):
            return None  # запрос списка полей
        dst = str(args.get("dst") or "").strip()
        return _key(dst, workdir) if dst else path.with_stem(path.stem + "_заполнено")
    if name == "doc_create" and not path.suffix:
        return path.with_suffix(".docx")
    return path


def _digest(workdir: str, key: Path) -> str:
    from era.job_results import file_inside

    path = file_inside(Path(workdir).resolve(strict=True), key)
    with path.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def written_digest(name: str, args: dict, workdir: str) -> str:
    """Версия результата успешного вызова, до любых последующих действий."""
    path = _destination(name, args, workdir)
    if path is None:
        return ""
    if name == "fs_write" and "content" in args:
        # fs_write пишет UTF-8 с newline="\n". Это позволяет восстановить
        # доказательство и для старого события без сохранённой суммы.
        return hashlib.sha256(str(args["content"] or "").encode("utf-8")).hexdigest()
    try:
        return _digest(workdir, path)
    except (OSError, ValueError, RuntimeError):
        return ""


@dataclass
class TaskCard:
    request: str                      # дословная просьба без служебных префиксов
    routes: tuple[str, ...] = ()
    inputs: list[str] = field(default_factory=list)     # вложения и упомянутые файлы
    criteria: list[dict] = field(default_factory=list)  # {type, text, target, status}
    artifacts: list[str] = field(default_factory=list)  # что записано
    errors: list[str] = field(default_factory=list)
    steps: list[str] = field(default_factory=list)      # «инструмент → исход»

    # ---------- обновление по итогам вызовов ----------
    def visible_page(self, name, result):
        if name not in {"ui_read", "ui_click", "ui_key", "ui_wait", "ui_scroll", "ui_batch", "screen"}:
            return False
        criteria = [c for c in self.criteria if c["type"] == "visible_page" and c.get("status") != "done"]
        if not criteria:
            return False
        from era.step_progress import structured
        data = structured(result)
        state = data.get("состояние") or data
        if (not isinstance(state, dict) or not state.get("ок")
                or state.get("область") == "window" or state.get("после_ввода")
                or not (state.get("область") == "page" or state.get("видимый_адрес")
                        or re.search(r"(?i)chrome|edge|firefox|браузер", str(state.get("окно", ""))))
                or not (state.get("текст") or state.get("элементы"))):
            return False
        for c in criteria:
            c.update(status="done")
        return True

    def observe(self, name: str, args: dict, error: bool, *,
                workdir: str | None = None, digest: str = "") -> bool:
        """Отметить исход одного вызова инструмента. True — статус критерия
        изменился (для журнала хода)."""
        self.steps.append(f"{name} → {'ошибка' if error else 'ок'}")
        del self.steps[:-STEPS_KEEP]
        changed = False
        desktop_write = name == "desktop_files" and args.get("action") in DESKTOP_WRITES
        imported = name == "desktop_files" and args.get("action") == "import"
        path = str(args.get("path") or "").strip()
        for c in self.criteria:
            if imported:
                if (c["type"] != "import" or error or not digest or not path
                        or not _source_matches(args.get("source") or "", c["source"])):
                    continue
                key = _key(path, workdir or ".")
                if key is None or (c.get("target") and key.name.casefold() != c["target"].casefold()):
                    continue
                changed |= c.get("import_path") != str(key) or c.get("sha256") != digest
                c.update(import_path=str(key), sha256=digest, status="done")
                continue
            if c["type"] == "import":
                # После импорта разрешена правка именно этой копии. Позднее
                # чтение или запись одноимённого файла на столе её не меняют.
                if (not error and digest and workdir and c.get("import_path")
                        and name in WRITE_TOOLS
                        and _destination(name, args, workdir) == Path(c["import_path"])):
                    changed |= c.get("sha256") != digest
                    c.update(sha256=digest, status="done")
                continue
            if name == "desktop_files" and c["type"] in ("write", "make", "read"):
                if error or not path:
                    continue
                target = str(c.get("target") or "").replace("\\", "/").casefold()
                actual = path.replace("\\", "/").casefold()
                if c["type"] == "read":
                    if args.get("action") != "read" or not _read_matches(
                            path, c.get("target"), workdir, desktop=True):
                        continue
                elif target and not (actual == target or actual.endswith("/" + target)):
                    continue
                elif desktop_write and (digest or (args["action"] == "mkdir" and c["type"] == "make")):
                    changed |= c.get("desktop_path") != path or c.get("sha256") != digest
                    c.update(desktop_path=path, sha256=digest)
                else:
                    continue
                changed |= c["status"] != "done"
                c["status"] = "done"
                continue
            if c.get("desktop_required"):
                continue
            if workdir and c["type"] == "write" and c.get("target"):
                if error or name not in WRITE_TOOLS:
                    continue
                dst = _destination(name, args, workdir)
                if dst is None or dst != _key(c["target"], workdir):
                    continue  # упоминание имени в тексте другого файла не считается
                if not digest and name == "fs_write" and "content" in args:
                    digest = written_digest(name, args, workdir)
                changed |= c.get("sha256") != digest
                c.update(sha256=digest, status="done" if digest else "pending", observed_path=str(dst))
                continue
            if _hits(c, name, args, workdir):
                status = "failed" if error else "done"
                if c["status"] != status:
                    c["status"] = status
                    changed = True
        if error:
            self.errors.append(name)
            del self.errors[:-ERRORS_KEEP]
            return changed
        if desktop_write and path and not Path(path).is_absolute():
            path = "Desktop/" + path
        if (name in WRITE_TOOLS or desktop_write or (imported and digest)) and path and path not in self.artifacts:
            self.artifacts.append(path)
            changed |= imported
        return changed

    def write_issues(self, workdir: str, *, recorded_only: bool = False,
                     imports_only: bool = False) -> list[str]:
        """Подтверждает именно записанную версию, даже после перезапуска."""
        issues = []
        for c in self.criteria:
            if imports_only and c["type"] != "import":
                continue
            if c["type"] == "write" and c["status"] == "skipped":
                from era import conditional
                if conditional.valid(c, workdir):
                    continue
                issues.append("поменялись материалы или место назначения условной записи")
                c["status"] = "failed"
                continue
            if c.get("desktop_path"):
                from era.desktop_files import confirmed
                if confirmed(c["desktop_path"], c.get("sha256", "")):
                    c["status"] = "done"
                else:
                    issues.append("не удалось подтвердить результат на рабочем столе")
                    c["status"] = "failed"
                continue
            if c["type"] == "import":
                target = c.get("import_path")
            elif c["type"] == "write" and c.get("target"):
                target = c["target"]
            else:
                continue
            if not target or not c.get("sha256"):
                # No other check can infer which original an import used.
                if not recorded_only or c["type"] == "import":
                    issues.append(c["text"])
                continue
            try:
                key = _key(target, workdir)
                if key is None:
                    raise ValueError(target)
                if _digest(workdir, key) == c["sha256"]:
                    if proof := c.get("literal"):
                        if (proof["expected"] != c["sha256"] or
                                _digest(workdir, Path(proof["source"])) != proof["before"]):
                            issues.append("дословная копия расходится с исходником")
                            c["status"] = "failed"
                            continue
                    if c.get("reconcile"):
                        from era.table_check import issue
                        if error := issue(workdir, key, c, self.request):
                            issues.append(error)
                            c["status"] = "failed"
                            continue
                    c["status"] = "done"
                    continue
                issues.append(f"файл {target} изменён после записи")
            except FileNotFoundError:
                issues.append(f"файл {target} не найден на диске")
            except (OSError, ValueError, RuntimeError):
                issues.append(f"не удалось сверить файл {target} в папке задачи")
            c["status"] = "failed"
        return issues

    # ---------- представление ----------
    def status(self) -> str:
        done = sum(1 for c in self.criteria if c["status"] == "done")
        skipped = sum(1 for c in self.criteria if c["status"] == "skipped")
        return f"{done} из {len(self.criteria)}" + (f", пропущено по условию {skipped}" if skipped else "")

    def block(self) -> str:
        """Компактный блок для контекста модели: «Цель», «Обязательно», «Статус»."""
        items = [f"{c['text']} — {_STATUS_RU.get(c['status'], 'нет')}"
                 for c in self.criteria]
        while items and len("; ".join(items)) > 160:
            items.pop()  # длинные пути не должны съесть статус
        crit = "; ".join(items)
        tail = f"\nСтатус: {self.status()}"
        goal_limit = max(30, BLOCK_LIMIT - len(MARK) - len(tail)
                         - len("\nЦель: ") - len("\nОбязательно: ") - len(crit))
        out = f"{MARK}\nЦель: {reasoning.excerpt(self.request, goal_limit)}"
        if crit:
            out += f"\nОбязательно: {crit}"
        return (out + tail)[:BLOCK_LIMIT]

    def to_event(self) -> dict:
        return {"request": self.request[:REQUEST_LIMIT],
                "routes": list(self.routes),
                "inputs": list(self.inputs),
                "criteria": [dict(c) for c in self.criteria],
                "artifacts": list(self.artifacts),
                "errors": list(self.errors),
                "steps": list(self.steps)}


def from_event(data: dict | None) -> TaskCard | None:
    """Восстановить карточку из журнала хода (продолжение фоновой задачи)."""
    if not isinstance(data, dict) or not data.get("request"):
        return None
    return TaskCard(
        request=str(data.get("request") or ""),
        routes=tuple(data.get("routes") or ()),
        inputs=[str(x) for x in (data.get("inputs") or [])],
        criteria=[dict(c) for c in (data.get("criteria") or []) if isinstance(c, dict)],
        artifacts=[str(x) for x in (data.get("artifacts") or [])],
        errors=[str(x) for x in (data.get("errors") or [])],
        steps=[str(x) for x in (data.get("steps") or [])])


def build(text: str, route_names: tuple[str, ...] = (), *, worker: bool = False) -> TaskCard | None:
    """Карточка только для сложных ходов; простые — None (без новых вызовов
    модели: классификация целиком кодовая).

    Сложный ход: есть вложение, или task_routes даёт ≥2 домена, или маршрут
    содержит think/make/web, или просьба ≥300 знаков — и это не simple_text.
    """
    text = text or ""
    request = text.partition(reasoning._ATTACH)[0].strip()
    review = reasoning.review_input(text)
    desktop = not review and _desktop_output(request)
    imported = None if review else _import_request(request, desktop)
    desktop_input = _DESKTOP.search(request) and not desktop
    target_m = None if review else output_match(request)
    if (not target_m and not review and not imported
            and set(route_names) & {"screen", "mode:operator", "web"}):
        from era.tool_scope import screen_report
        if screen_report(request):
            candidates = list(re.finditer(
                rf"((?:{_QUOTED_STEM}|[\w.-]+)\.{reasoning.TEXT_EXT})\b", request, re.I))
            if len(candidates) == 1:
                target_m = candidates[0]
    named_output = desktop or imported or target_m
    if (not desktop and reasoning.simple_text(text)) or (not named_output and reasoning.level(text) < 2):
        return None  # карточка — только для сложных ходов
    routes = reasoning.task_routes(text)
    if not named_output and not (set(route_names) & {"think", "make", "web"}) and len(routes) < 2 \
            and reasoning._ATTACH not in text and len(text) < 300:
        return None
    attached = _attachments(text)
    criteria: list[dict] = []
    for name in attached:  # вложение → прочитать, прежде чем отвечать
        criteria.append({"type": "read", "target": name,
                         "text": f"прочитать вложение {name}", "status": "pending"})
    if imported:
        source, target = imported
        criteria.append({"type": "import", "source": source, "target": target or None,
                         "text": f"импортировать {source} в рабочую папку"
                                 + (f" как {target}" if target else ""), "status": "pending"})
    # Расчёт — только под явную просьбу посчитать, и числа в деле: текст
    # без служебного блока вложений и без путей (цифры пути — не данные).
    # Явное «посчитай» по вложению критерий сохраняет.
    cut = request.find("[прикреплённые файлы:")
    prose = _PATHY.sub(" ", request[:cut] if cut >= 0 else request)
    numbers = len(re.findall(r"\d+", prose))
    asks_calc = bool(_CALC_ASK.search(prose)) or (
        bool(_CALC_NOUN.search(prose)) and numbers >= 2)
    if asks_calc and _LITERAL_EDIT.search(prose) and not _MATH_REQUEST.search(prose):
        asks_calc = False
    if asks_calc and (attached or numbers):
        criteria.append({"type": "calc", "target": None,
                         "text": "вычислить через calc", "status": "pending"})
    from era.router import visible_browsing
    if visible_browsing(request):
        criteria.append({"type": "visible_page", "target": None,
                         "text": "прочитать страницу в открытом браузере", "status": "pending"})
    elif "web" in routes:
        criteria.append({"type": "web", "target": None,
                         "text": "выполнить поиск", "status": "pending"})
    # Запись — только при явной цели файла: имя или расширение рядом с
    # глаголом; общие «сделай/составь/подготовь» критерия не дают.
    if target_m and (desktop_input or imported):
        first = _FILE_NAME.search(request)
        if (first and target_m.start(1) == first.start()
                and (imported or _DESKTOP.search(request[target_m.start():]))):
            target_m = output_match(request, first.end())
        elif (imported and imported[1] and target_m[1].casefold() == imported[1].casefold()
              and target_m.start() > request.casefold().find(imported[0].casefold())):
            # "Copy ... as ..." names the import itself. Only a later save
            # instruction can request an additional publication.
            target_m = output_match(request, target_m.end())
    write_target = None
    if target_m:
        write_target = output_name(request, target_m)
        if desktop and write_target:
            write_target = target_m[1]
        from era import conditional
        guarded = bool(write_target and not desktop and not imported and conditional.requested(request))
        label = f"сохранить файл {write_target}" if write_target else "сохранить файл"
        criteria.append({"type": "write", "target": write_target,
                         **({"condition": {}} if guarded else {}),
                         "text": label + (" только при выполнении условия" if guarded else ""),
                         "status": "pending"})
    elif attached and reasoning.editing_copy(text):
        criteria.append({"type": "write", "target": attached[0], "status": "pending",
                         "text": f"сохранить правку в копии «{Path(attached[0]).name}»"})
    if (desktop or ("make" in routes and not desktop_input and not imported)) and not any(
            c["type"] == "write" for c in criteria):
        criteria.append({"type": "make", "target": None,
                         "text": "создать артефакт", "status": "pending"})
    if desktop:
        for c in criteria:
            if c["type"] in ("make", "write"):
                c.update(desktop_required=True, text=c["text"] + " на рабочем столе через desktop_files")
    inputs = [name for name in attached if name]
    for name in _FILE_NAME.findall(request):
        if imported and name == imported[1] and name != Path(imported[0]).name:
            continue
        if name != (target_m[1] if target_m else None) and name not in inputs:
            inputs.append(name)
    return TaskCard(request=request[:REQUEST_LIMIT], routes=routes, inputs=inputs,
                    criteria=criteria)
