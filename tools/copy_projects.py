"""Local, offline copy of Era projects to a NEW private profile. Never run this on untrusted input.

Use the destination installation's venv. Keep both Era windows closed during the copy.
Data is private. This is separate from the source exporter and creates no public archive.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import shutil
import sqlite3
import stat
import tempfile
from contextlib import closing
from pathlib import Path


def require(condition, message):
    if not condition:
        raise ValueError(message)


def regular(path, *, directory=False):
    info = path.lstat()
    require(not (getattr(info, "st_file_attributes", 0) & 0x400) and
            (stat.S_ISDIR(info.st_mode) if directory else
             stat.S_ISREG(info.st_mode) and info.st_nlink == 1),
            "Ссылка, специальный файл или точка подключения. Копирование отменено.")
    return info.st_size, info.st_mtime_ns, info.st_ino


def digest(path):
    with path.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def copy_tree(src, dest, checks):
    checks[src] = regular(src, directory=True)
    dest.mkdir(parents=True)
    for item in src.iterdir():
        target = dest / item.name
        if item.is_dir():
            copy_tree(item, target, checks)
            continue
        checks[item] = regular(item)
        shutil.copy2(item, target)
        require(digest(item) == digest(target) and regular(item) == checks[item],
                "Файл изменился во время копирования. Исходные проекты сохранены.")


def mapped(path, before, after):
    p = Path(path)
    if not p.is_absolute():
        p = before / p
    require(p.is_relative_to(before) and ".." not in p.parts,
            "Версия ссылается на внешний файл. Сначала сохрани его в проекте.")
    return after / p.relative_to(before)


def results(info, before, staged, after):
    """Rewrite only known file fields. Never follow a path from old metadata into the old PC."""
    for entry in info.get("results", []):
        chosen = entry.get("saved") or entry["path"]
        source = mapped(chosen, before, staged)
        require(source.resolve().is_relative_to(staged), "Проверь расположение сданной версии.")
        size, stamp, _ = regular(source)
        require(size == entry.get("size", size), "Размер сданной версии изменился.")
        if entry.get("sha256"):
            require(digest(source) == entry["sha256"], "Содержимое сданной версии изменилось.")
        if not entry.get("saved") and not entry.get("sha256"):
            require(entry.get("mtime", stamp) == stamp, "Изменился файл версии без контрольной суммы.")
        if entry.get("saved"):
            entry["saved"] = str(mapped(chosen, before, after))
        else:
            entry["mtime"] = stamp
        original = Path(entry["path"])
        if entry.get("saved") and original.is_absolute() and not original.is_relative_to(before):
            entry["path"] = entry["saved"]
        else:
            entry["path"] = str(mapped(original, before, after))


def relocate_refs(card, info, staged, before, after):
    """Use the pinned SHA, filename and identity. Never silently select a similarly named drawing."""
    from era import project_runs, project_series
    from era.professions.handover import candidate_id

    if not card.get("refs"):
        return
    local = json.loads(json.dumps(info))
    for item in local.get("results", []):
        for field in ("path", "saved"):
            if item.get(field):
                item[field] = str(mapped(item[field], after, staged))
    available = project_series._images(project_runs.material_list(staged, local))
    for ref in card["refs"]:
        matches, exact = [], []
        for ident, (row, path, ns, expected) in available.items():
            if (row["file"] != ref["file"] or row["size"] != ref["size"] or
                    expected and expected != ref["sha256"]):
                continue
            require(path.is_relative_to(staged), "Образец вне папки проекта.")
            if digest(path) != ref["sha256"]:
                continue
            if row["kind"] == "source":
                old_id = new_id = ident
            else:
                args = row["size"], ns, row["kind"], row["version"]
                old_id = candidate_id(before / path.relative_to(staged), *args)
                new_id = candidate_id(after / path.relative_to(staged), *args)
            if old_id == ref["id"]:
                exact.append(new_id)
            matches.append(new_id)
        matches = exact or matches
        require(len(matches) == 1, "Образец серии изменён или неоднозначен. Проверь карточку на исходном ПК.")
        ref["id"] = matches[0]


def load_books(source, db, projects, counts):
    from era import project_space as space

    if not source.exists():
        return
    require(not any(Path(str(source) + ext).exists() and Path(str(source) + ext).stat().st_size
                    for ext in ("-wal", "-journal")), "База ещё обновляется. Закрой Эру и повтори.")
    with closing(sqlite3.connect(source.as_uri() + "?mode=ro&immutable=1", uri=True)) as old:
        old.row_factory = sqlite3.Row
        old.execute("PRAGMA trusted_schema=OFF")
        tables = {r[0] for r in old.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        linked = set()
        for row in old.execute("SELECT * FROM members"):
            require(row["project"] in projects,
                    "У плана нет исходного проекта. Проверь обе папки и прежний абсолютный путь workspace.")
            key, info, staged, before, after = projects[row["project"]]
            require((info["id"], info["mode"]) == (row["slug"], row["mode"]),
                    "Режим или идентификатор проекта изменился.")
            book = row["book"]
            if book not in linked:
                plan = old.execute("SELECT * FROM books WHERE id=?", (book,)).fetchone()
                require(plan is not None, "Не найден связанный план.")
                space.validate(json.loads(plan["content"]))
                db.execute("INSERT INTO books VALUES(?,?,?,?)", tuple(plan[k] for k in
                           ("id", "rev", "content", "stamp")))
                for change in old.execute("SELECT * FROM changes WHERE book=?", (book,)):
                    db.execute("INSERT INTO changes VALUES(?,?,?,?,?)", tuple(change[k] for k in
                               ("book", "rev", "stamp", "label", "content")))
                    counts["revisions"] += 1
                linked.add(book)
            db.execute("INSERT INTO members VALUES(?,?,?,?,?,?)",
                       (key, book, row["mode"], row["slug"], row["title"], row["joined"]))
            if "series" in tables:
                card = old.execute("SELECT * FROM series WHERE project=?", (row["project"],)).fetchone()
                if card:
                    data = json.loads(card["content"])
                    relocate_refs(data, info, staged, before, after)
                    db.execute("INSERT INTO series VALUES(?,?,?)", (key, card["rev"], json.dumps(data)))
                    counts["series"] += 1
        counts["plans"] = len(linked)
        for row in old.execute("SELECT * FROM proposals WHERE state='pending'"):
            require(row["project"] in projects and row["book"] in linked, "Предложение без плана.")
            db.execute("INSERT INTO proposals VALUES(?,?,?,?,?,?,?,?)",
                       (row["id"], row["book"], projects[row["project"]][0], row["field"],
                        row["body"], row["role"], row["stamp"], row["state"]))
            if "proposal_formats" in tables:
                for fmt in old.execute("SELECT formats FROM proposal_formats WHERE proposal=?", (row["id"],)):
                    db.execute("INSERT INTO proposal_formats VALUES(?,?)", (row["id"], fmt[0]))
            counts["proposals"] += 1


def profile(root):
    # No API credentials, machine names or inherited permissions.
    return json.dumps(dict(workdir=str(root / "workspace"),
        brain=dict(backend="qwen4", dialog_engine="native", adaptive_reasoning=True, reasoning_effort="xhigh"),
        audio=dict(always_listen=False, speak=False, self_voice=False), studio=dict(enabled=False),
        agent=dict(backend="native", allow_shell=False)), indent=2, ensure_ascii=False)


def copy(args):
    work, data = args.workspace.resolve(strict=True), args.data.resolve(strict=True)
    previous = args.recorded_workspace or work
    require(previous.is_absolute() and ".." not in previous.parts, "Нужен полный прежний путь workspace.")
    target = args.to.parent.resolve(strict=True) / args.to.name
    require(not os.path.lexists(target) and not target.is_relative_to(work)
            and not target.is_relative_to(data), "Укажи новую папку вне исходной установки.")
    require(not str(target).startswith("\\\\") and not str(work).startswith("\\\\") and
            not str(data).startswith("\\\\"), "Используй локальные диски.")
    regular(work / "work", directory=True)
    regular(data / "state", directory=True)
    dbfile = data / "state/project-books.sqlite3"
    checks = {}
    if dbfile.exists():
        checks[dbfile] = regular(dbfile)
    counts = dict(projects=0, versions=0, plans=0, revisions=0, proposals=0, series=0)
    with tempfile.TemporaryDirectory(dir=target.parent, prefix=".era-copy-") as tmp:
        stage = Path(tmp).resolve() / "profile"
        stage.mkdir()
        cfg = stage / "config.yaml"
        cfg.write_text(profile(stage), encoding="utf-8")
        os.environ.update(ERA_CONFIG=str(cfg), ERA_DATA_DIR=str(stage / "data"))
        from era import config, desktop_files, project_space as space, project_store

        require(Path(config.DATA_DIR).resolve() == stage / "data"
                and Path(config.workdir()).resolve() == stage / "workspace"
                and not desktop_files.is_desktop(target / "workspace"),
                "Для профиля выбери отдельную папку за пределами рабочего стола.")
        records = {}
        for role in space.MODES:
            base = work / "work" / role
            if not base.exists():
                continue
            checks[base] = regular(base, directory=True)
            for path in base.iterdir():
                if path.name.startswith(".") or not path.is_dir():
                    continue
                relative = path.relative_to(work)
                before, staged, after = (p / relative for p in
                                         (previous, stage / "workspace", target / "workspace"))
                copy_tree(path, staged, checks)
                info = project_store.read(staged)
                require((info["mode"], info["id"]) == (role, path.name), "Проверь метаданные проекта.")
                results(info, before, staged, after)
                project_store.write(staged / "project.json", info)
                records[space.key_at(before)] = space.key_at(after), info, staged, before, after
                counts["versions"] += len(info.get("results", []))
        counts["projects"] = len(records)
        require(records, "В выбранной папке нет профессиональных проектов.")
        with space.connection(True) as db:
            load_books(dbfile, db, records, counts)
            require(not db.execute("PRAGMA foreign_key_check").fetchall(), "Повреждены связи в планах.")
        cfg.write_text(profile(target), encoding="utf-8")
        for path, stamp in checks.items():
            require(regular(path, directory=path.is_dir()) == stamp,
                    "Исходная папка изменилась во время копирования. Повтори после завершения работы.")
        require(not os.path.lexists(target), "Папка назначения уже занята.")
        stage.rename(target)
    return counts


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--workspace", type=Path, required=True)
    parser.add_argument("--data", type=Path, required=True)
    parser.add_argument("--to", type=Path, required=True)
    parser.add_argument("--recorded-workspace", type=Path, help="Original absolute workspace path if copying from a backup.")
    try:
        print(json.dumps(copy(parser.parse_args()), ensure_ascii=False))
    except (OSError, ValueError, KeyError, TypeError, sqlite3.Error, RuntimeError) as exc:
        reason = str(exc) if type(exc) is ValueError else type(exc).__name__
        print("Копия не создана. " + reason)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
