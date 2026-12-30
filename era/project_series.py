"""Project-local, owner-approved creative references.

A group can share a plan. Only the project that pinned a series can introduce it
into a new local run. Running stages use its frozen copy in their brief.
"""
from __future__ import annotations

import base64
import hashlib
import io
import json
from pathlib import Path

from . import config, job_results, project_space, runtime, workmode

FIELDS = {"hero": 1000, "palette": 600, "pronunciation": 1000, "rules": 1400}
MAX_REFS = 3
MAX_FILE = 64 * 1024**2
MISSING = "Образец перемещён или изменился. Открой «Серия» и выбери его заново."
STALE = "Карточка серии изменилась. Открой её заново перед продолжением."


def _read(db, key):
    row = db.execute("SELECT rev,content FROM series WHERE project=?", (key,)).fetchone()
    return (row["rev"], json.loads(row["content"])) if row else (0, {})


def current(key):
    with project_space.connection() as db:
        return _read(db, key)


def _images(available):
    from .videomake import IMAGE_EXT
    return {k: v for k, v in available.items()
            if Path(v[0]["file"]).suffix.casefold() in IMAGE_EXT
            and v[1].suffix.casefold() in IMAGE_EXT and 0 < v[0]["size"] <= MAX_FILE}


def _item(available, ident):
    if not isinstance(ident, str) or ident not in available:
        raise ValueError(MISSING)
    return available[ident]


def _image(entry, expected=None, *, preview=False):
    """Decode only an owner-selected image. The hash covers the exact preview source."""
    info, src, ns, original = entry
    if (job_results.linked(src) or src.stat().st_nlink != 1
            or not workmode._inside(src, Path(config.workdir()))):
        raise ValueError(MISSING)
    runtime.checkpoint()
    with src.open("rb") as stream:
        data = stream.read(info["size"] + 1)
    digest = hashlib.sha256(data).hexdigest()
    if (len(data) != info["size"] or src.stat().st_mtime_ns != ns or
            (original and original != digest) or (expected is not None and expected != digest)):
        raise ValueError(MISSING)
    if not preview:
        return digest
    from PIL import Image, ImageOps
    from .studio.ideogram import check_reference
    out = io.BytesIO()
    try:
        with Image.open(io.BytesIO(data), formats=["JPEG", "PNG", "BMP", "WEBP"]) as im:
            w, h = im.size
            check_reference(w, h, getattr(im, "is_animated", False))
            if im.getexif().get(274) in (5, 6, 7, 8):
                w, h = h, w
            im.thumbnail((440, 300))
            image = ImageOps.exif_transpose(im).convert("RGBA")
            image.save(out, format="PNG")
    except (OSError, Image.DecompressionBombError) as exc:
        raise ValueError("Не удалось прочитать изображение.") from exc
    return dict(sha256=digest, size=info["size"], width=w, height=h,
                preview="data:image/png;base64,"+base64.b64encode(out.getvalue()).decode("ascii"))


def _validate(raw, available):
    if not isinstance(raw, dict) or set(raw) - set(FIELDS) - {"refs"}:
        raise ValueError("Проверь поля карточки.")
    result = {}
    for k, limit in FIELDS.items():
        value = raw.get(k, "")
        if not isinstance(value, str) or len(value) > limit or "\0" in value:
            raise ValueError(f"Проверь текст поля. Допустимо до {limit} символов.")
        if value.strip():
            result[k] = value.strip()
    refs = raw.get("refs", [])
    if not isinstance(refs, list) or len(refs) > MAX_REFS:
        raise ValueError("Закрепи до трёх разных рисунков.")
    seen = set()
    for ref in refs:
        if not isinstance(ref, dict) or not isinstance(ref.get("sha256"), str):
            raise ValueError("Сначала просмотри образец.")
        entry = _item(available, ref.get("id"))
        label = ref.get("label", "")
        if not isinstance(label, str) or len(label) > 160 or "\0" in label:
            raise ValueError("Укажи назначение рисунка до 160 символов.")
        image = _image(entry, ref["sha256"], preview=True)
        if image["sha256"] in seen:
            raise ValueError("Этот рисунок уже закреплён.")
        seen.add(image["sha256"])
        result.setdefault("refs", []).append(dict(id=ref["id"], label=label.strip(),
            file=entry[0]["file"], sha256=image["sha256"], size=image["size"]))
    return result


def act(action, path, key, info, payload):
    """Desktop panel only. No model-facing tool can edit or approve the card."""
    from .project_runs import material_list
    available = _images(material_list(path, info))
    if action == "series_preview":
        return _image(_item(available, payload.get("id")), payload.get("sha256"), preview=True)
    if action == "series_save":
        content = _validate(payload.get("series"), available)
        with workmode._STATE_LOCK:
            project_space.current({"key": key})
            with project_space.connection(True) as db:
                project_space.ensure(db, key, info)
                rev, old = _read(db, key)
                require_version(rev, payload.get("seriesRev"))
                if content != old:
                    db.execute("""INSERT INTO series VALUES(?,?,?)
                        ON CONFLICT(project) DO UPDATE SET rev=excluded.rev,content=excluded.content""",
                        (key, rev+1, json.dumps(content, ensure_ascii=False)))
    rev, content = current(key)
    folder = path / "sources"
    return dict(seriesRev=rev, series=content, limits=FIELDS,
                images=[v[0] for v in available.values()],
                folder=str(folder) if folder.is_dir() and not job_results.linked(folder) else "",
                local=config.load()["brain"].get("backend") != "api")


def require_version(actual, expected):
    if type(expected) is not int or actual != expected:
        raise ValueError(STALE)


def option(key, available):
    rev, content = current(key)
    if not content:
        return None
    refs = content.get("refs", [])
    return dict(rev=rev, refs=[dict(id=v["id"], file=v["file"]) for v in refs],
                fields=[k for k in FIELDS if k in content],
                local=config.load()["brain"].get("backend") != "api",
                missing=any(v["id"] not in available for v in refs))


def select(key, rev, available, chosen, brain):
    """Add chosen references once. copy_one verifies the pinned digest while copying."""
    if rev is None:
        return None
    if brain.get("backend") == "api":
        raise ValueError("Карточка серии предназначена для локальной модели.")
    version, content = current(key)
    require_version(version, rev)
    if not content:
        raise ValueError(STALE)
    for ref in content.get("refs", []):
        ident = ref["id"]
        raw, path, ns, original = _item(_images(available), ident)
        if original and original != ref["sha256"]:
            raise ValueError(MISSING)
        available[ident] = raw, path, ns, ref["sha256"]
        if ident not in chosen:
            chosen.append(ident)
    return dict(rev=version, **content)


def freeze(selected, rows, library):
    lookup = {row[0]["id"]: (i, entry) for i, (row, entry) in enumerate(zip(rows, library, strict=True), 1)}
    for ref in selected.get("refs", []):
        index, entry = lookup[ref["id"]]
        if ref["sha256"] != entry["sha256"]:
            raise ValueError(MISSING)
        ref["path"] = f"@media/0.{index}"
    return selected


def brief(content):
    public = {k: v for k, v in content.items() if k in FIELDS or k == "rev"}
    if content.get("refs"):
        public["refs"] = [{k: v[k] for k in ("path", "label", "file")} for v in content["refs"]]
    return public


def _alias(key, rev, ref):
    token = hashlib.sha256(f"{key}:{rev}:{ref['sha256']}".encode()).hexdigest()[:24]
    return f"@series/{token}"


def context(db, key):
    rev, content = _read(db, key)
    if not content or config.load()["brain"].get("backend") == "api":
        return {}
    for ref in content.get("refs", []):
        ref["path"] = _alias(key, rev, ref)
    return brief(dict(rev=rev, **content))


def resolve(project, name):
    """Chat references expire on card edits and cannot cross project boundaries."""
    from .project_runs import material_list
    key, info = project_space.identity(project)
    rev, content = current(key)
    if config.load()["brain"].get("backend") != "api":
        for ref in content.get("refs", []):
            if name == _alias(key, rev, ref):
                row = _item(_images(material_list(project, info)), ref["id"])
                _image(row, ref["sha256"])
                return row[1]
    raise ValueError("Образец серии недоступен в этом проекте или редакции. Обнови work_context.")
