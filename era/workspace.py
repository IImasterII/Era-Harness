"""Рабочие инструменты агента: файлы и команды.

Это то, чего Эре не хватало после удаления zcode: возможность реально
создавать сайты и программы, а не обещать их. Все пути ограничены рабочей
папкой (config.workdir или cwd задачи); запись и команды — только внутри неё.

Большие выводы не раздувают контекст: в модель уходит хвост, полный текст
лежит в data/spill/.
"""
from __future__ import annotations

import fnmatch
import os
import re
import stat
import subprocess
import sys
import tempfile
import time
from functools import lru_cache
from pathlib import Path
from typing import Iterable

from era import config, desktop_files
from era.runtime import checkpoint, managed_process

_MAX_READ = 20000
_MAX_GREP = 120
_SKIP_DIRS = {".git", ".hg", ".svn", ".venv", "venv", "node_modules", "__pycache__",
              ".pytest_cache", ".mypy_cache", ".idea", ".vscode", "dist", "build"}


def _root(root: str | None = None) -> str:
    return os.path.realpath(root or config.workdir())


def _resolve(path: str, root: str | None = None, must_exist: bool = False) -> str:
    root = _root(root)
    raw = str(path or ".").strip() or "."
    raw = os.path.expandvars(os.path.expanduser(raw))
    target = desktop_files.expand_path(raw, root)
    if desktop_files.is_desktop(target):
        raise ValueError("рабочий стол вне рабочей папки, используй desktop_files")
    target = os.path.realpath(target)
    try:
        inside = os.path.commonpath([os.path.normcase(root),
                                     os.path.normcase(target)]) == os.path.normcase(root)
    except ValueError:
        inside = False
    if not inside:
        raise ValueError(f"путь вне рабочей папки: {path}")
    if os.path.isfile(target) and os.stat(target).st_nlink != 1:
        raise ValueError("файлы с несколькими жёсткими ссылками недоступны")
    if must_exist and not os.path.exists(target):
        raise FileNotFoundError(f"нет такого пути: {path}")
    return target


def _visible(path, root):
    try:
        info = os.lstat(path)
        if stat.S_ISLNK(info.st_mode) or getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT:
            return False
        _resolve(path, root)
        return True
    except (ValueError, OSError):
        return False


def _rel(path: str, root: str) -> str:
    try:
        return os.path.relpath(path, root)
    except ValueError:
        return path


def _spill(text: str, kind: str = "tool") -> str:
    """Полный вывод — в файл, чтобы его можно было прочитать позже."""
    try:
        d = config.path_in_data("spill")
        os.makedirs(d, exist_ok=True)
        name = f"{time.strftime('%Y%m%d-%H%M%S')}-{kind}-{os.getpid()}.log"
        p = os.path.join(d, name)
        with open(p, "w", encoding="utf-8", errors="replace") as f:
            f.write(text)
        return p
    except Exception:  # noqa: BLE001
        return ""


def _truncate(text: str, limit: int = _MAX_READ, kind: str = "tool") -> str:
    text = text or ""
    if len(text) <= limit:
        return text
    p = _spill(text, kind)
    head = text[:limit // 2]
    tail = text[-limit // 2:]
    note = f"\n…[сокращено {len(text) - limit} символов"
    if p:
        note += f"; полный вывод: {p}"
    return head + note + "]\n" + tail


# ---------- files ----------
def fs_list(path: str = ".", pattern: str = "*", root: str | None = None,
            limit: int = 200, *, recursive=False, offset=0) -> str:
    root_abs = _root(root)
    try:
        target = _resolve(path, root_abs, must_exist=True)
    except (ValueError, FileNotFoundError) as e:
        return f"ошибка: {e}"
    if not os.path.isdir(target):
        return f"ошибка: это не папка: {_rel(target, root_abs)}"
    if recursive or offset or (isinstance(pattern, str) and pattern.startswith(("**/", "**\\"))):
        from era.file_listing import listing
        try:
            page = listing(Path(target), dict(recursive=recursive, pattern=pattern, offset=offset),
                           desktop=False, limit=min(200, max(1, limit)), default_order="name")
        except (OSError, ValueError) as exc:
            return f"ошибка поиска: {exc}"
        entries = [_rel(os.path.join(target, rel), root_abs).replace(os.sep, "/") +
                   ("/" if rel.endswith("/") else "") for rel in page["items"]
                   if _visible(os.path.join(target, rel.rstrip("/")), root_abs)]
        lines = [f"Пути от рабочей папки. Всего совпадений: {page['matches']}.", *entries]
        if more := page.get("next_offset"):
            lines.append(f"Продолжение с offset={more}.")
        if page.get("partial"):
            lines.append(page["note"])
        return "\n".join(lines)
    rows = []
    try:
        for entry in sorted(os.scandir(target), key=lambda e: (not e.is_dir(), e.name.lower())):
            if pattern and pattern != "*" and not fnmatch.fnmatch(entry.name, pattern):
                continue
            if not _visible(entry.path, root_abs):
                continue
            if entry.is_dir():
                rows.append(f"[dir]  {entry.name}/")
            else:
                try:
                    size = entry.stat().st_size
                except OSError:
                    size = 0
                rows.append(f"{size:>9}  {entry.name}")
            if len(rows) >= limit:
                rows.append(f"…(ещё есть, показаны первые {limit})")
                break
    except OSError as e:
        return f"ошибка чтения папки: {e}"
    if not rows:
        return f"в «{_rel(target, root_abs)}» ничего не найдено"
    return f"«{_rel(target, root_abs)}»:\n" + "\n".join(rows)


def fs_read(path: str, max_chars: int = _MAX_READ, root: str | None = None,
            start_line: int | None = None, line_count: int = 120) -> str:
    root_abs = _root(root)
    try:
        target = _resolve(path, root_abs, must_exist=True)
    except (ValueError, FileNotFoundError) as e:
        return f"ошибка: {e}"
    if os.path.isdir(target):
        return f"ошибка: это папка, используй fs_list: {path}"
    limit = max(1, min(int(max_chars), _MAX_READ))
    try:
        with open(target, "rb") as raw:
            codec = desktop_files.text_codec(raw.read(65536), sample=True)
        with open(target, "r", encoding=codec) as f:
            if start_line is None:
                data = f.read(limit + 1)
            else:
                first = max(1, int(start_line))
                count = max(1, min(int(line_count), 500))
                lines = []
                chars = 0
                for number, line in enumerate(f, 1):
                    if number < first:
                        continue
                    if number >= first + count:
                        break
                    item = f"{number}: {line}"
                    lines.append(item)
                    chars += len(item)
                    if chars > limit:
                        break
                data = "".join(lines)
                if not data:
                    return f"(после строки {first - 1} файл закончился)"
    except (OSError, ValueError) as e:
        return f"ошибка чтения: {e}"
    if len(data) > limit:
        data = data[:limit] + f"\n…(обрезано на {limit} символах)"
    return data or "(пустой файл)"


def _check_write(target, root):
    """Phone input receipts refer to originals. Only the editing copy is writable."""
    if Path(target).is_relative_to(Path(root) / "phone-input"):
        raise ValueError("Это оригинал вложения с телефона. Сохрани изменения в отдельной копии в рабочей папке.")


def _atomic_write(target, payload, root, *, create_only=False, expected=None):
    """Publish complete bytes locally. Keep the previous file on cancellation or ENOSPC."""
    target = Path(target)
    checkpoint()
    _check_write(target, root)
    target.parent.mkdir(parents=True, exist_ok=True)
    if Path(_resolve(str(target), root)) != target:
        raise ValueError("Папка назначения изменилась")
    old = target.stat() if target.exists() else None
    if old and (create_only or not stat.S_ISREG(old.st_mode) or old.st_nlink != 1):
        raise ValueError("Путь уже занят. Выбери новое имя копии.")
    if expected is not None and (not old or target.read_bytes() != expected):
        raise ValueError("Файл изменён до записи. Перечитай его.")
    tmp = None
    try:
        with tempfile.NamedTemporaryFile(dir=target.parent, prefix=".era-", suffix=".tmp", delete=False) as staged:
            tmp = Path(staged.name)
            for pos in range(0, len(payload), 1 << 20):
                checkpoint()
                staged.write(payload[pos:pos+(1 << 20)])
        if Path(_resolve(str(target), root)) != target:
            raise ValueError("Путь назначения изменился")
        if old:
            now = target.stat()
            if (not os.path.samestat(old, now) or old.st_mtime_ns != now.st_mtime_ns
                    or old.st_size != now.st_size or now.st_nlink != 1):
                raise ValueError("Файл изменился во время записи. Перечитай его.")
            if os.name != "nt":
                tmp.chmod(stat.S_IMODE(old.st_mode))
            checkpoint()
            tmp.replace(target)
        else:
            checkpoint()
            if os.name == "nt":
                tmp.rename(target)
            else:
                os.link(tmp, target)
    finally:
        if tmp is not None:
            tmp.unlink(missing_ok=True)


def fs_write(path: str, content: str, root: str | None = None) -> str:
    checkpoint()
    root_abs = _root(root)
    try:
        target = _resolve(path, root_abs)
    except ValueError as e:
        return f"ошибка: {e}"
    try:
        _atomic_write(target, str(content or "").encode("utf-8"), root_abs)
    except (OSError, ValueError) as e:
        return f"ошибка записи: {e}"
    size = os.path.getsize(target)
    return f"записала {_rel(target, root_abs)} ({size} байт)"


def fs_append(path: str, content: str, expected_size: int,
              root: str | None = None) -> str:
    """Append a small chunk only at the expected byte offset.

    A retry after a lost tool result cannot silently duplicate the chunk.
    """
    checkpoint()
    root_abs = _root(root)
    try:
        target = _resolve(path, root_abs, must_exist=True)
        _check_write(target, root_abs)
        size = os.path.getsize(target)
        if size != int(expected_size):
            return (f"ошибка: размер {_rel(target, root_abs)} сейчас {size} байт, "
                    f"ожидалось {expected_size}; прочитай файл перед повтором")
        with open(target, "rb") as raw:
            sample = raw.read(65536)
        codec = desktop_files.text_codec(sample, sample=True)
        _, extra = desktop_files.text_replacement(sample.decode(codec, errors="ignore"), "", str(content or ""))
        payload = extra.encode(codec)
        with open(target, "ab") as f:
            f.write(payload)
    except (ValueError, FileNotFoundError, OSError) as e:
        return f"ошибка добавления: {e}"
    return f"добавлено в {_rel(target, root_abs)} ({os.path.getsize(target)} байт)"


def fs_edit(path: str, old: str, new: str, replace_all: bool = False,
            root: str | None = None) -> str:
    checkpoint()
    root_abs = _root(root)
    try:
        target = _resolve(path, root_abs, must_exist=True)
    except (ValueError, FileNotFoundError) as e:
        return f"ошибка: {e}"
    try:
        raw = Path(target).read_bytes()
        codec = desktop_files.text_codec(raw)
        text = raw.decode(codec)
        old, new = desktop_files.text_replacement(text, old, new)
    except (OSError, ValueError) as e:
        return f"ошибка чтения: {e}"
    count = text.count(old)
    if count == 0:
        return "ошибка: фрагмент для замены не найден — прочитай файл и уточни old"
    if count > 1 and not replace_all:
        return (f"ошибка: фрагмент встречается {count} раз(а); уточни old "
                "или передай replace_all=true")
    updated = text.replace(old, new) if replace_all else text.replace(old, new, 1)
    try:
        # Проверяем представимость замены до открытия файла на запись.
        payload = updated.encode(codec)
        _atomic_write(target, payload, root_abs, expected=raw)
        if Path(target).read_bytes() != payload:
            return "ошибка: после записи содержимое изменилось, перечитай файл"
    except (OSError, ValueError) as e:
        return f"ошибка записи: {e}"
    return (f"исправлено {_rel(target, root_abs)} (замен: {count if replace_all else 1}). "
            f"Запись сверена побайтно с результатом замены, кодировка {codec}.")


def fs_glob(pattern: str, root: str | None = None, limit: int = 200) -> str:
    root_abs = _root(root)
    pattern = str(pattern or "*").strip() or "*"
    try:
        _resolve(".", root_abs)
        parts = Path(pattern).parts
        if Path(pattern).anchor or ".." in parts or not parts or len(parts) > 100:
            raise ValueError("нужен относительный шаблон внутри рабочей папки")
    except (ValueError, OSError) as e:
        return f"ошибка поиска: {e}"

    @lru_cache(maxsize=4096)
    def match(names, mask):
        if not mask:
            return not names
        if mask[0] == "**":
            return match(names, mask[1:]) or bool(names and match(names[1:], mask))
        return bool(names and fnmatch.fnmatch(names[0], mask[0]) and match(names[1:], mask[1:]))

    out = []
    for folder, dirs, files in os.walk(root_abs):
        dirs[:] = [d for d in dirs if _visible(os.path.join(folder, d), root_abs)]
        for name in dirs + files:
            item = os.path.join(folder, name)
            rel = _rel(item, root_abs)
            if match(Path(rel).parts, parts) and _visible(item, root_abs):
                out.append(rel + ("/" if name in dirs else ""))
                if len(out) >= limit:
                    return "\n".join(sorted(out))
        if "**" not in parts and len(Path(folder).relative_to(root_abs).parts) + 1 >= len(parts):
            dirs.clear()
    if not out:
        return f"по шаблону «{pattern}» ничего не найдено"
    return "\n".join(sorted(out))


def fs_grep(pattern: str, path: str = ".", glob: str = "*", root: str | None = None,
            limit: int = _MAX_GREP) -> str:
    root_abs = _root(root)
    try:
        base = _resolve(path, root_abs, must_exist=True)
        rx = re.compile(pattern)
    except (ValueError, FileNotFoundError, re.error) as e:
        return f"ошибка: {e}"
    out: list[str] = []
    for dirpath, dirnames, filenames in os.walk(base):
        dirnames[:] = [d for d in dirnames if d not in _SKIP_DIRS and not d.startswith(".")
                       and _visible(os.path.join(dirpath, d), root_abs)]
        for name in filenames:
            if glob and glob != "*" and not fnmatch.fnmatch(name, glob):
                continue
            full = os.path.join(dirpath, name)
            try:
                if not _visible(full, root_abs) or os.path.getsize(full) > 2_000_000:
                    continue
                with open(full, "r", encoding="utf-8", errors="replace") as f:
                    for n, line in enumerate(f, 1):
                        if rx.search(line):
                            out.append(f"{_rel(full, root_abs)}:{n}: {line.rstrip()[:240]}")
                            if len(out) >= limit:
                                return "\n".join(out) + f"\n…(показаны первые {limit})"
            except (OSError, UnicodeError):
                continue
    return "\n".join(out) if out else f"по шаблону «{pattern}» совпадений нет"


# ---------- shell ----------
_DEFAULT_BLOCKED = [
    r"\bformat\s+[a-z]:", r"\bdiskpart\b", r"\bshutdown\b", r"\breboot\b",
    r"\bbcdedit\b", r"\bcipher\s+/w\b", r"\bmkfs\b", r"\bdd\s+if=",
    r"\bdel\s+/[fsq]\b.*\b[a-z]:\\?\s*$", r"\brmdir\s+/s\b.*\b[a-z]:\\?\s*$",
    r"\brd\s+/s\b.*\b[a-z]:\\?\s*$", r"\brm\s+-rf\s+/(\s|$)",
    r"remove-item\s+.*-recurse.*\b[a-z]:\\?\s*$",
]


def _blocked(command: str) -> str | None:
    cfg = config.load().get("agent") or {}
    patterns = list(_DEFAULT_BLOCKED) + list(cfg.get("blocked_commands") or [])
    for p in patterns:
        try:
            if re.search(p, command, flags=re.I | re.S):
                return p
        except re.error:
            continue
    return None


def _kill_tree(pid: int) -> None:
    try:
        from era.jobs import _terminate_tree

        _terminate_tree(pid)
    except Exception:  # noqa: BLE001
        try:
            subprocess.run(["taskkill", "/PID", str(pid), "/T", "/F"],
                           capture_output=True, timeout=10)
        except Exception:  # noqa: BLE001
            pass


def _subprocess_env() -> dict:
    """PATH с нашими интерпретаторами впереди.

    Бос: из era.exe PATH без venv — «python» в cmd resolve'ится в
    WindowsApps-заглушку (exit=9009, «Python» в выводе), и каждая попытка
    запустить скрипт сгорала зря. Подставляем venv проекта и папку
    текущего интерпретатора первыми; остальной PATH сохраняем.
    """
    env = os.environ.copy()
    key_env = (config.load().get("model_api") or {}).get("key_env")
    if key_env:
        for key in list(env):
            if key.casefold() == key_env.casefold():
                del env[key]
    extra: list[str] = []
    try:
        venv = os.path.join(config.BASE, ".venv", "Scripts")
        if os.path.isdir(venv):
            extra.append(venv)
    except Exception:  # noqa: BLE001 — BASE всегда есть, но не роняем инструмент
        pass
    exe_dir = os.path.dirname(sys.executable)
    if exe_dir and os.path.isdir(exe_dir):
        extra.append(exe_dir)
    if extra:
        env["PATH"] = ";".join(extra) + ";" + env.get("PATH", "")
    return env


def _not_found_hint(code: int, output: str, command: str) -> bool:
    """Похоже на «команда не найдена»: cmd-сообщение, код 9009 или вывод
    WindowsApps-заглушки python (она печатает «Python» и выходит с 9009)."""
    if code == 0:
        return False
    return (code == 9009
            or re.search(r"is not recognized|не является внутренней или внешней",
                         output, re.I) is not None
            or output.strip() == "Python")


def bash(command: str, cwd: str = ".", timeout_s: int = 120,
         root: str | None = None) -> str:
    checkpoint()
    cfg = config.load().get("agent") or {}
    if cfg.get("allow_shell") is not True:
        return "ошибка: выполнение команд отключено в config.yaml (agent.allow_shell)"
    command = str(command or "").strip()
    if not command:
        return "ошибка: пустая команда"
    hit = _blocked(command)
    if hit:
        return f"ошибка: команда запрещена правилом безопасности ({hit})"
    root_abs = _root(root)
    try:
        work = _resolve(cwd, root_abs, must_exist=True)
    except (ValueError, FileNotFoundError) as e:
        return f"ошибка рабочей папки: {e}"
    if not os.path.isdir(work):
        return f"ошибка: cwd не папка: {cwd}"
    timeout_s = max(1, min(int(timeout_s or 120), 3600))
    kwargs: dict = {"cwd": work, "shell": True, "stdout": subprocess.PIPE,
                    "stderr": subprocess.STDOUT, "stdin": subprocess.DEVNULL,
                    "text": True, "encoding": "utf-8", "errors": "replace",
                    "env": _subprocess_env()}
    if os.name == "nt":
        kwargs["creationflags"] = getattr(subprocess, "CREATE_NO_WINDOW", 0)
    try:
        proc = subprocess.Popen(command, **kwargs)
    except OSError as e:
        return f"ошибка запуска: {e}"
    try:
        with managed_process(proc):
            deadline = time.monotonic() + timeout_s
            while True:
                checkpoint()
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    raise subprocess.TimeoutExpired(command, timeout_s)
                try:
                    out, _ = proc.communicate(timeout=min(0.1, remaining))
                    break
                except subprocess.TimeoutExpired:
                    continue
            checkpoint()
            code = proc.returncode
    except RuntimeError:
        _kill_tree(proc.pid)
        proc.communicate(timeout=5)
        raise
    except subprocess.TimeoutExpired:
        _kill_tree(proc.pid)
        try:
            out, _ = proc.communicate(timeout=5)
        except Exception:  # noqa: BLE001
            out = ""
        p = _spill(out or "", "bash-timeout")
        return (f"ошибка: команда не уложилась в {timeout_s} с и была остановлена. "
                f"Вывод до остановки:\n{(out or '')[-4000:]}" + (f"\nполный: {p}" if p else ""))
    full = out or ""
    p = _spill(full, "bash") if len(full) > _MAX_READ else ""
    shown = _truncate(full, _MAX_READ, "bash")
    head = f"exit={code}\n"
    if _not_found_hint(code, full, command):
        # «команда не найдена»: модель раньше повторяла ту же команду по кругу —
        # подсказка экономит шаги
        first = command.split()[0] if command.split() else "?"
        head += (f"подсказка: «{first}» не найдена в cmd — проверь имя и путь; "
                 f"python и pip этого проекта уже в PATH\n")
    if p:
        head += f"(полный вывод: {p})\n"
    return head + (shown or "(пустой вывод)")


# ---------- tool pack ----------
def workspace_tools(root: str | None = None, read_only: bool = False,
                    allow_shell: bool = False) -> list:
    from era.brain import Tool

    out = [
        Tool("fs_list",
             "Показать файлы внутри рабочей папки. Для поиска в подпапках включи recursive.",
             {"type": "object",
              "properties": {"path": {"type": "string"},
                             "pattern": {"type": "string"},
                             "recursive": {"type": "boolean"},
                             "offset": {"type": "integer", "minimum": 0},
                             "limit": {"type": "integer"}}},
             lambda a: fs_list(a.get("path", "."), a.get("pattern", "*"),
                               root, int(a.get("limit") or 200), recursive=a.get("recursive", False),
                               offset=a.get("offset", 0))),
        Tool("fs_read",
             "Прочитать текстовый файл (код, html, css, txt, json, md). "
             "Для нужного участка передай start_line и line_count: строки "
             "будут пронумерованы. Для docx/pdf используй doc_read.",
             {"type": "object",
              "properties": {"path": {"type": "string"},
                             "max_chars": {"type": "integer"},
                             "start_line": {"type": "integer"},
                             "line_count": {"type": "integer"}},
              "required": ["path"]},
             lambda a: fs_read(a["path"], int(a.get("max_chars") or _MAX_READ),
                               root, a.get("start_line"),
                               int(a.get("line_count") or 120))),
        Tool("fs_glob",
             "Найти файлы в рабочей папке по glob-маске.",
             {"type": "object",
              "properties": {"pattern": {"type": "string"}, "limit": {"type": "integer"}},
              "required": ["pattern"]},
             lambda a: fs_glob(a["pattern"], root, int(a.get("limit") or 200))),
        Tool("fs_grep",
             "Найти строку/регулярку по файлам проекта. Возвращает путь:строка: текст.",
             {"type": "object",
              "properties": {"pattern": {"type": "string"},
                             "path": {"type": "string"},
                             "glob": {"type": "string"},
                             "limit": {"type": "integer"}},
              "required": ["pattern"]},
             lambda a: fs_grep(a["pattern"], a.get("path", "."),
                               a.get("glob", "*"), root, int(a.get("limit") or _MAX_GREP))),
    ]
    if not read_only:
        from era.text_copy import transform
        out += [
            Tool("fs_copy_lines",
                 "Создать новую дословную копию текста без повторного набора. Путь источника source, "
                 "путь новой копии path. Номера строк от единицы включительно. heading принимает "
                 "keep для сохранения, drop для удаления первой выбранной строки или strip для снятия "
                 "разметки заголовка Markdown. reverse меняет порядок строк. utf8 перекодирует в UTF-8.",
                 {"type": "object", "properties": {
                     "source": {"type": "string"}, "path": {"type": "string"},
                     "first_line": {"type": "integer"}, "last_line": {"type": "integer"},
                     "reverse": {"type": "boolean"}, "utf8": {"type": "boolean"},
                     "heading": {"type": "string", "enum": ["keep", "drop", "strip"]}},
                  "required": ["source", "path"]},
                 lambda a: transform(_root(root), a), exclusive=True),
            Tool("fs_write",
                 "Создать или перезаписать текстовый файл (html, css, js, py, json, md). "
                 "Родительские папки создаются автоматически. Это основной инструмент создания сайтов.",
                 {"type": "object",
                  "properties": {"path": {"type": "string"},
                                 "content": {"type": "string"}},
                  "required": ["path", "content"]},
                 lambda a: fs_write(a["path"], a.get("content", ""), root),
                 timeout_s=None, exclusive=True),  # большие файлы пишутся без потолка
            Tool("fs_edit",
                 "Точечно заменить фрагмент в файле. old должен встречаться один раз, "
                 "если replace_all не задан. Сохраняет кодировку, BOM и окончания строк, проверяет записанные байты.",
                 {"type": "object",
                  "properties": {"path": {"type": "string"},
                                 "old": {"type": "string"},
                                 "new": {"type": "string"},
                                 "replace_all": {"type": "boolean"}},
                  "required": ["path", "old", "new"]},
                 lambda a: fs_edit(a["path"], a["old"], a["new"],
                                   bool(a.get("replace_all")), root),
                 timeout_s=None, exclusive=True),
            Tool("fs_append",
                 "Добавить следующий небольшой фрагмент к существующему файлу. "
                 "Передай expected_size из последнего результата записи: повтор "
                 "того же фрагмента не продублирует его. Для большого кода пиши "
                 "частями по 2000–4000 символов.",
                 {"type": "object", "properties": {
                     "path": {"type": "string"}, "content": {"type": "string"},
                     "expected_size": {"type": "integer"}},
                  "required": ["path", "content", "expected_size"]},
                 lambda a: fs_append(a["path"], a["content"],
                                     a["expected_size"], root),
                 timeout_s=None, exclusive=True),
        ]
    if allow_shell:
        out.append(
            Tool("bash",
                 "Выполнить команду в рабочей папке Windows через cmd.exe: "
                 "node, git, uv, pytest, dir. Это НЕ Unix shell: ls, head, tail, "
                 "nohup обычно недоступны. Возвращает exit-код и вывод. "
                 "Не запускай здесь бесконечные серверы.",
                 {"type": "object",
                  "properties": {"command": {"type": "string"},
                                 "cwd": {"type": "string"},
                                 "timeout_s": {"type": "integer"}},
                  "required": ["command"]},
                 lambda a: bash(a["command"], a.get("cwd", "."),
                                int(a.get("timeout_s") or 120), root),
                 timeout_s=None, exclusive=True))  # долгие сборки/тесты не рвём снаружи
    return out
