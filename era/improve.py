"""Propose, verify and promote one source-file change with an exact rollback."""
from __future__ import annotations

import argparse
import difflib
import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import uuid
from pathlib import Path

from era import config, jobs
from era.runtime import model_slot
from era.selfrepair import _write_atomic


def _hash(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _source(root: Path, name: str) -> Path:
    relative = Path(name)
    path = root / relative
    if (relative.is_absolute() or len(relative.parts) != 2 or relative.parts[0] != "era"
            or relative.suffix != ".py" or not path.is_file()
            or path.resolve() != (root.resolve() / relative)):
        raise ValueError("укажи существующий файл era/*.py без ссылок")
    return path


def _copy_tree(source: Path, target: Path) -> None:
    for folder in ("era", "tests"):
        if folder == "tests" and not (source / folder).is_dir():
            (target / folder).mkdir()
            continue
        shutil.copytree(source / folder, target / folder,
                        ignore=shutil.ignore_patterns("__pycache__", "*.pyc", ".pytest_cache",
                                                     "archive", "artifacts", "suites_data"))
    for name in ("pyproject.toml", "README.md"):
        shutil.copy2(source / name, target / name)


def _inventory(folder: Path) -> dict[str, str]:
    folder = folder.resolve()
    files = {}
    for path in folder.rglob("*"):
        if path.is_symlink() or path.resolve() != path:
            raise ValueError(f"кандидат содержит ссылку: {path.relative_to(folder)}")
        if path.is_file():
            files[path.relative_to(folder).as_posix()] = _hash(path.read_bytes())
    return files


def _record(directory: Path, data: dict) -> None:
    _write_atomic(directory / "run.json", json.dumps(
        data, ensure_ascii=False, indent=2).encode("utf-8"))


def start(filename: str, task: str, regression: Path | None = None) -> dict:
    if config.load()["brain"].get("backend") == "api":
        raise ValueError("Для самоулучшения выберите локальный профиль с DeepSeek Harness.")
    if not task.strip():
        raise ValueError("опиши одно улучшение и ожидаемое поведение")
    root = Path(config.BASE)
    source = _source(root, filename)
    filename = source.relative_to(root).as_posix()
    if regression is None and not (root / "tests").is_dir():
        raise ValueError("Добавь проверку ошибки через --regression. Без тестов правка не применяется.")
    if regression is not None and (regression.suffix != ".py" or not regression.is_file()):
        raise ValueError("регрессия должна быть отдельным файлом pytest .py")
    run_id = uuid.uuid4().hex[:12]
    directory = Path(config.path_in_data("improvements", run_id))
    directory.mkdir()
    candidate = Path(jobs.normalize_cwd(f"improve-{run_id}"))
    candidate.mkdir(parents=True)
    _copy_tree(root, candidate)
    inventory = _inventory(candidate)
    before = (candidate / filename).read_bytes()
    _write_atomic(directory / "before.py", before)
    if regression is not None:
        _write_atomic(directory / "test_improvement_regression.py", regression.read_bytes())
    data = {"id": run_id, "file": filename, "candidate": str(candidate),
            "inventory": inventory, "checked": None}
    _record(directory, data)
    prompt = (
        f"Ты улучшаешь Эру в отдельной копии её исходников. Исправь один дефект. "
        f"Разрешена запись только в {filename}. Изучи нужный код и существующие "
        "тесты внутри этой копии, внеси минимальную правку, затем перечитай изменённый участок. "
        "Тесты запускает отдельный контролёр после просмотра патча. "
        "В конце кратко опиши причину дефекта и правку.\n\n"
        + task.strip()
    )
    job = jobs.launch(prompt, kind="improvement", cwd=str(candidate), meta={"backend": "dsh"})
    data["job"] = job["id"]
    _record(directory, data)
    return data


def _candidate(directory: Path, data: dict) -> tuple[bytes, bytes]:
    folder = Path(jobs.normalize_cwd(data["candidate"]))
    filename = data["file"]
    hashes = _inventory(folder)
    expected = data["inventory"]
    unexpected = sorted(name for name in hashes.keys() | expected.keys()
                        if name != filename and hashes.get(name) != expected.get(name))
    if unexpected:
        raise ValueError("изменены файлы вне задания: " + ", ".join(unexpected[:8]))
    before = (directory / "before.py").read_bytes()
    if _hash(before) != expected[filename]:
        raise ValueError("контрольная сумма резервной копии не совпала")
    after = _source(folder, filename).read_bytes()
    if before == after:
        raise ValueError("кандидат пока не содержит правки")
    return before, after


def _assert_base(live: Path, before: bytes) -> None:
    if live.read_bytes() != before:
        raise ValueError("рабочий файл изменился после создания копии; создай новое улучшение")


def _pytest(folder: Path, output: Path, *args: str) -> int:
    env = {**os.environ, "ERA_DATA_DIR": str(folder / "data"),
           "ERA_CONFIG": str(folder / "config.yaml"), "PYTHONIOENCODING": "utf-8"}
    for name in ("PYTEST_ADDOPTS", "PYTEST_PLUGINS", "PYTHONPATH"):
        env.pop(name, None)
    with output.open("w", encoding="utf-8") as log:
        result = subprocess.run([sys.executable, "-m", "pytest", "-q", *args],
                                cwd=folder, env=env, stdout=log,
                                stderr=subprocess.STDOUT, timeout=180)
    return result.returncode


def _check(directory: Path, data: dict, live: Path, before: bytes, after: bytes) -> None:
    _assert_base(live, before)
    if jobs.store().get(data["job"])["status"] != "completed":
        raise ValueError("дождись завершения задачи подготовки кандидата")
    data["checked"] = None
    _record(directory, data)
    compile(after, data["file"], "exec")
    with tempfile.TemporaryDirectory(prefix="era-improvement-") as temp:
        folder = Path(temp)
        root = Path(config.BASE)
        _copy_tree(root, folder)
        # Never pass the owner's credentials, paths or server profile to the candidate.
        (folder / "config.yaml").write_text(json.dumps({"workdir": str(folder / "work")}), encoding="utf-8")
        target = folder / data["file"]
        _assert_base(target, before)
        regression = directory / "test_improvement_regression.py"
        if regression.is_file():
            test = "tests/test_improvement_regression.py"
            shutil.copy2(regression, folder / test)
            baseline = _pytest(folder, directory / "baseline.log", test)
            if baseline != 1:
                raise ValueError("регрессия должна воспроизводить сбой на исходной версии; см. baseline.log")
        _write_atomic(target, after)
        if _pytest(folder, directory / "pytest.log") != 0:
            raise ValueError("кандидат не прошёл pytest; см. pytest.log")
    _assert_base(live, before)
    data["checked"] = _hash(after)
    _record(directory, data)


def action(verb: str, run_id: str) -> str:
    if not re.fullmatch(r"[a-f0-9]{12}", run_id):
        raise ValueError("нужен ID улучшения из 12 шестнадцатеричных символов")
    directory = Path(config.path_in_data("improvements", run_id, "run.json")).parent
    with model_slot(str(directory / "lock"), 0, resource="улучшение"):
        data = json.loads((directory / "run.json").read_text(encoding="utf-8"))
        live = _source(Path(config.BASE), data["file"])
        if verb == "rollback":
            before = (directory / "before.py").read_bytes()
            if _hash(before) != data["inventory"][data["file"]]:
                raise ValueError("контрольная сумма резервной копии не совпала")
            lock = config.path_in_data("improvements", "promote.lock")
            with model_slot(lock, 0, resource="установка улучшения"):
                current = live.read_bytes()
                if current != before:
                    if _hash(current) != data["checked"]:
                        raise ValueError("рабочий файл не совпадает с проверенной версией; откат остановлен")
                    _write_atomic(live, before)
            return f"Восстановлен {data['file']}."
        before, after = _candidate(directory, data)
        if verb == "diff":
            return "\n".join(difflib.unified_diff(
                before.decode("utf-8").splitlines(),
                after.decode("utf-8").splitlines(),
                f"до/{data['file']}", f"после/{data['file']}", lineterm=""))
        if verb == "check":
            _check(directory, data, live, before, after)
            return f"Кандидат прошёл проверки. Журнал {directory / 'pytest.log'}"
        if verb == "apply":
            if _hash(after) != data["checked"]:
                raise ValueError("эта версия кандидата ещё не прошла проверку")
            lock = config.path_in_data("improvements", "promote.lock")
            with model_slot(lock, 0, resource="установка улучшения"):
                if live.read_bytes() != after:
                    _assert_base(live, before)
                    _write_atomic(live, after)
            return f"Установлен {data['file']}. Для отката используй improve rollback {run_id}."
    raise ValueError("неизвестная команда улучшения")


def build_parser() -> argparse.ArgumentParser:
    """Команды самоулучшения. Вынесено из main, чтобы тесты сверяли
    документацию с тем, что действительно понимает CLI."""
    parser = argparse.ArgumentParser(prog="era improve")
    sub = parser.add_subparsers(dest="verb", required=True)
    create = sub.add_parser("start", help="подготовить кандидат в отдельной копии")
    create.add_argument("file")
    create.add_argument("task")
    create.add_argument("--regression", type=Path)
    for verb in ("diff", "check", "apply", "rollback"):
        sub.add_parser(verb).add_argument("id")
    return parser


def main(argv: list[str]) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        if args.verb == "start":
            data = start(args.file, args.task, args.regression)
            print(f"Улучшение {data['id']}, задача {data['job']}\nКопия {data['candidate']}")
        else:
            print(action(args.verb, args.id))
        return 0
    except (OSError, ValueError, KeyError, SyntaxError, subprocess.TimeoutExpired) as exc:
        print(f"Улучшение остановлено. {exc}", file=sys.stderr)
        return 1
