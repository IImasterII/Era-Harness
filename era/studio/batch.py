"""A serial, restartable group of existing ComfyUI tools inside one video project."""
from __future__ import annotations

import hashlib
import json
import re
import shutil
import tempfile
import time
from contextlib import ExitStack
from pathlib import Path

from era import config, media_terms, runtime
from era.professions import save
from . import ace, assets, comfy, generate, h3, ideogram, order_plan, tools

_TYPES = {"image_gen": ("png", "ideogram"), "image_edit": ("png", "ideogram"),
          "video_gen": ("mp4", "video"), "music_gen": ("flac", "music"), "sfx_gen": ("flac", "sfx")}
_INPUTS = ("source", "first_frame", "last_frame", "mask", "reference")
_FORMAT = 1  # Bump on a change in default graph settings that affects the output.
_LIMIT = 128 * 1024
_NAMES = {"video_gen":"видео", "image_gen":"иллюстрация", "image_edit":"правка рисунка",
          "music_gen":"музыка", "sfx_gen":"звуковой эффект"}


def _hash(value):
    buf = json.dumps(value, ensure_ascii=False, allow_nan=False, sort_keys=True,
                     separators=(",", ":")).encode("utf-8")
    if len(buf) > _LIMIT:
        raise ValueError("Слишком большой запрос для серии. Раздели материалы.")
    return hashlib.sha256(buf).hexdigest()


def _read(path):
    if path.is_symlink() or not path.is_file() or path.stat().st_size > 2 * _LIMIT:
        raise ValueError("В этом проекте нет такой серии")
    rows = json.loads(path.read_text("utf-8"))
    if _hash(rows)[:24] != path.stem:
        raise ValueError("Сохранённое задание серии изменено. Передай items заново.")
    return rows


def _history(root):
    recent = []
    if root.is_dir():
        for path in sorted(root.glob("*.json"), key=lambda p: p.lstat().st_mtime, reverse=True):
            try:
                rows = _read(path)
                recent.append({"resume": path.stem, "ids": [row["id"] for row in rows]})
            except (ValueError, TypeError, OSError, RecursionError, KeyError):
                continue
            if len(recent) == 20:
                break
    return {"series": recent, "next": "Проверь состав через resume с preview_only."}


def _paths(args, transform, clip_transform=None, audio_transform=None):
    """Only path fields are expanded. A literal @ in a prompt is never a reference."""
    result = dict(args)
    for key in _INPUTS:
        if key in args:
            result[key] = transform(args[key])
    if "continue_from" in args:
        result["continue_from"] = (clip_transform or transform)(args["continue_from"])
    if "sync_audio" in args:
        guide = args["sync_audio"]
        result["sync_audio"] = dict(guide, path=(audio_transform or transform)(guide["path"]))
    if "references" in args:
        result["references"] = [transform(ref) for ref in args["references"]]
    if "guides" in args:
        result["guides"] = [dict(g, path=transform(g["path"])) for g in args["guides"]]
    return result


def _validate(tool, raw):
    props, required = next(s[3:5] for s in tools.SPECS if s[0] == tool)
    unknown = raw.keys() - props.keys()
    if unknown:
        raise ValueError(f"{tool} не поддерживает поля " + ", ".join(sorted(unknown)))
    for key in required.split():
        if not isinstance(raw.get(key), str) or not raw[key].strip():
            raise ValueError(f"Заполни {key} для {tool}")
    a = {k: v for k, v in raw.items() if k != "name"}
    for k, v in a.items():
        schema = props[k]
        kind = schema["type"]
        if ("enum" in schema and v not in schema["enum"]
                or kind == "string" and not isinstance(v, str)
                or kind == "array" and not isinstance(v, list)
                or kind == "integer" and type(v) is not int
                or kind == "boolean" and type(v) is not bool
                or kind == "object" and not isinstance(v, dict)
                or kind == "number" and type(v) not in (int, float)):
            raise ValueError(f"Недопустимое значение {k} для {tool}")
    if a.get("preview_only") or a.get("count", 1) != 1:
        raise ValueError("Один материал на id. Задай preview_only для всей серии.")
    for key in ("seed", "magic_seed"):
        if key in a and not 0 <= a[key] < 2 ** (32 if tool == "video_gen" else 64):
            raise ValueError(f"Недопустимый {key} для {tool}")
    prompt = tools._text(a, "instruction" if tool == "image_edit" else "prompt",
                         tool, 6000 if tool == "video_gen" else 2000)
    if tool == "video_gen":
        h3._sequence(**{k: v for k, v in a.items() if k not in ("seed", "preview_only")})
    elif tool == "music_gen":
        tools._int(a, "seconds", 10, 240, 30)
        ace.controls(prompt, **{k: a[k] for k in ("bpm", "keyscale", "timesignature",
                                                  "language", "lyrics") if k in a})
    elif tool == "sfx_gen":
        tools._int(a, "seconds", 2, 120, 4)
    else:
        if any(k in a for k in ("image", "path", "ref")):
            raise ValueError("В серии используй поля source и reference")
        if ("references" in a and ("reference" in a or not 1 <= len(a["references"]) <= 3)):
            raise ValueError("Передай один reference либо список references из 1–3 изображений")
        if tool == "image_gen":
            _, quality, _, _ = tools.image_size(a)
            if quality is None:
                a.pop("quality", None)
            if "layout" in a:
                if a.get("magic") or "reference" in a or "references" in a:
                    raise ValueError("Для layout используй композицию без образца и Magic Prompt")
                ideogram.caption(prompt, a["layout"])
        elif "strength" in a:
            ideogram.sample_start(a["strength"])
        if a.get("precise") and a.get("engine", "qwen") != "qwen":
            raise ValueError("precise=true требует движок qwen")
    return a


def _prepare(w, rows, *, portable, shapes=None, timings=None):
    if not isinstance(rows, list) or not 1 <= len(rows) <= 12:
        raise ValueError("Нужен список items от 1 до 12 материалов")
    known, external, plan = {}, {}, []
    for row in rows:
        if not isinstance(row, dict) or row.keys() != {"id", "tool", "args"}:
            raise ValueError("Каждая позиция содержит id, tool и args")
        tag, tool, raw = row["id"], row["tool"], row["args"]
        if (not isinstance(tag, str) or not re.fullmatch(r"[\w-]{1,32}", tag)
                or tag.casefold() in known):
            raise ValueError("Нужны разные короткие id из букв, цифр, дефиса и подчёркивания")
        if not isinstance(tool, str) or tool not in _TYPES or not isinstance(raw, dict):
            raise ValueError(f"Проверь tool и объект args у {tag}")
        try:
            args = _validate(tool, raw)
        except ValueError as exc:
            raise ValueError(f"{tag} · {exc}") from exc

        def check_sound(ref, duration=None):
            total = h3.frame_count(args.get("seconds", 5)) / h3.FPS
            timing = h3.sync.info(dict(args["sync_audio"], path=ref), total, duration=duration)
            if timings is not None:
                timings[tag] = dict(timing, estimated=duration is not None)

        def check(ref, motion=False, audio=False):
            if not isinstance(ref, str) or not ref.strip():
                raise ValueError(f"Нужен путь к материалу у {tag}")
            if ref.startswith("@") and not ref.startswith(("@media/", "@series/")):
                ext = known.get(ref[1:].casefold())
                allowed = {"mp4", "flac"} if audio else {"mp4"} if motion else {"png"}
                if ext not in allowed:
                    kind = "звук или клип со звуком" if audio else "видеоклип" if motion else "рисунок"
                    raise ValueError(f"В {tag} ссылка {ref} должна указывать на предыдущий {kind}")
                if motion or audio:
                    _, source_tool, args_before, *_ = next(p for p in plan if p[0].casefold() == ref[1:].casefold())
                    if ext == "mp4" and (audio or args.get("context_audio")) and not (
                            args_before.get("sync_audio") or args_before.get("soundscape", "").strip()):
                        raise ValueError(f"У предыдущего клипа {ref} нет звука.")
                if audio:
                    duration = (h3.frame_count(args_before.get("seconds", 5)) / h3.FPS if ext == "mp4"
                                else args_before.get("seconds", 30 if source_tool == "music_gen" else 4))
                    check_sound(ref, duration)
                elif motion:
                    if args.get("continue_at") is not None and not (
                            args.get("context_frames",22)/h3.FPS-.0005 <= args["continue_at"] <=
                            h3.frame_count(args_before.get("seconds",5))/h3.FPS+.0005):
                        raise ValueError("Проверь время стыка с предыдущим клипом.")
                return ref
            path = w.source(ref)
            # Store project-relative paths for new orders, including absolute
            # paths returned by tools. Old immutable requests keep their keys.
            if portable and not ref.startswith("@series/") and path.is_relative_to(w.project):
                candidate = path.relative_to(w.project).as_posix()
                if not candidate.startswith("@") and w.source(candidate) == path:
                    ref = candidate
            if ref not in external:
                external[ref] = (path, assets.digest(path))
            if audio:
                check_sound(path)
                return ref
            if motion:
                info, _ = h3.continuation.inspect(path, args.get("continue_at"), args.get("context_frames",22),
                                                  args.get("context_audio",False))
                dims = info["w"], info["h"]
            elif tool == "video_gen":
                dims = h3._dimensions(path)
            else:
                dims = ideogram._source_size(path)
            if shapes is not None:
                shapes[ref] = dims
            return ref

        try:
            args = _paths(args, check, lambda ref: check(ref, motion=True), lambda ref: check(ref, audio=True))
        except ValueError as exc:
            raise ValueError(f"{tag} · {exc}") from exc
        extension, resource = _TYPES[tool]
        known[tag.casefold()] = extension
        plan.append((tag, tool, args, extension, generate.NEED_MIB[resource]))
    return plan, external


def _locate(folder, row, prior, external):
    tag, tool, args, extension, _ = row
    hashes = {}

    def link(ref):
        if ref.startswith("@") and not ref.startswith(("@media/", "@series/")):
            item = prior[ref[1:].casefold()]
            value = item.get("sha256")
        else:
            value = external[ref][1]
        hashes[ref] = value
        return ref

    _paths(args, link)
    if None in hashes.values():
        return None, None, hashes
    version = {"sfx_gen": "small-sfx/8/1/-6"}.get(tool, _FORMAT)
    key = _hash([version, tool, args, hashes])
    stem = f"{tag}-{key[:16]}"
    for path in sorted(folder.glob(f"{stem}*.{extension}")):
        if path.stem != stem and not re.fullmatch(re.escape(stem) + r"-\d+", path.stem):
            continue
        meta = assets.verified(path)
        if meta and isinstance(meta.get("recipe"), dict) and meta["recipe"].get("key") == key:
            return (path, meta), key, hashes
    return None, key, hashes


def _entry(row, found):
    tag, tool, _, _, _ = row
    entry = {"id": tag, "tool": tool, "reused": bool(found)}
    if found:
        path, meta = found
        entry.update(path=str(path))
        for field in ("seed", "model", "duration_s", "width", "height", "audio_check",
                      "audio", "sha256", "notice", "continuation", "sync_audio",
                      "sampling_width", "sampling_height", "upscaler", "reference_mode", "references", "ref_image_size"):
            if field in meta:
                entry[field] = meta[field]
    return entry


def _run(w, plan, external, folder, preview, shapes, timings=None):
    items, need, ready, pending, sizes = {}, 0, {}, {}, {}

    def size(ref):
        return shapes[ref] if ref in shapes else sizes.get(ref[1:].casefold())

    for row in plan:
        runtime.checkpoint()
        found, _, _ = _locate(folder, row, items, external)
        name = row[0].casefold()
        items[name] = _entry(row, found)
        if found:
            ready[name] = found
            if row[3] == "png":
                sizes[name] = h3._dimensions(found[0])
            elif row[3] == "mp4":
                sizes[name] = found[1]["width"], found[1]["height"]
        else:
            try:
                graph, meta, kind = order_plan.describe(row[1], row[2], size)
            except ValueError as exc:
                raise ValueError(f"{row[0]} · {exc}") from exc
            pending[row[0]] = graph, kind
            if "width" in meta:
                sizes[name] = meta["width"], meta["height"]
            if preview:
                if timings and row[0] in timings:
                    meta["sync_audio"] = timings[row[0]]
                items[name]["plan"] = meta
            need = max(need, generate.NEED_MIB[kind])
    info = dict(count=len(plan), pending=len(plan) - len(ready), need_mib=need)
    if pending:
        runtime.checkpoint()
        issues = order_plan.files(pending)
        if issues and not preview:
            raise ValueError("До генерации проверь " + " · ".join(
                f"{tag} — {', '.join(messages)}" for tag, messages in issues.items()))
        if preview:
            info["missing"] = issues
    if preview or not need:
        return dict(info, items=list(items.values()), preview_only=preview)
    tools._studio()
    folder.mkdir(parents=True, exist_ok=True)
    uses_video = any(row[1] == "video_gen" and row[0].casefold() not in ready for row in plan)
    done = {}
    with ExitStack() as stack:
        tmp = Path(stack.enter_context(tempfile.TemporaryDirectory(dir=folder, prefix=".inputs-")))
        pinned, origins = {}, {}

        def pin(ref):
            if ref.startswith("@") and not ref.startswith(("@media/", "@series/")):
                entry = done[ref[1:].casefold()]
                src, expected = Path(entry["path"]), entry["sha256"]
            else:
                src, expected = external[ref]
            if ref not in pinned:
                target = tmp / str(len(pinned)) / src.name
                target.parent.mkdir()
                shutil.copyfile(src, target)
                if assets.digest(target) != expected:
                    raise ValueError(f"Материал {src.name} изменился. Пересмотри серию.")
                origins[target, expected] = media_terms.read(src, expected)
                pinned[ref] = str(target)
            return pinned[ref]

        # Snapshot external references before waiting for the card.
        for ref in external:
            pin(ref)
        if uses_video:
            stack.enter_context(h3._panel_slot())
        w.progress(f"Серия · {len(ready)} из {len(plan)} готовы · ожидаю видеокарту")
        stack.enter_context(generate._gpu_slot("studio_batch", need))
        stack.enter_context(comfy.session())
        runtime.checkpoint()
        order_plan.verify_nodes(pending)
        for row in plan:
            runtime.checkpoint()
            tag, tool, args, _, _ = row
            name = tag.casefold()
            found, key, hashes = _locate(folder, row, done, external)
            reused = bool(found)
            if not found and name in ready:
                raise ValueError(f"Во время работы изменился готовый материал {tag}. Проверь входы серии.")
            if not found:
                w.progress(f"Серия · {len(done)+1} из {len(plan)} · {_NAMES[tool]}")
                resolved = _paths(args, pin)
                resolved["name"] = f"{tag}-{key[:16]}"
                fn = next(s[5] for s in tools.SPECS if s[0] == tool)
                with assets.recipe(key, hashes), media_terms.pinned(origins):
                    result = fn(w, resolved)
                path = Path(result["path"])
                if getattr(w, "job", None) and not path.is_absolute():
                    path = w.project / path
                meta = assets.verified(path)
                if not meta or meta.get("recipe", {}).get("key") != key:
                    raise ValueError(f"Нет подтверждения целостности файла {tag}")
                found = path, meta
            done[name] = dict(_entry(row, found), reused=reused)
        w.progress(f"Серия · {len(done)} из {len(plan)} готовы · возвращаюсь к работе над проектом")
    return dict(info, items=list(done.values()), pending=0, preview_only=False)


def _orders(request):
    """Normalise one typed array. Never infer a missing operation or repair broken JSON."""
    field = "clips" if "clips" in request else "items"
    rows = request[field]
    if isinstance(rows, str):
        if len(rows.encode("utf-8")) > _LIMIT:
            raise ValueError("Слишком большой запрос для серии. Раздели материалы.")

        def unique(pairs):
            obj = dict(pairs)
            if len(obj) != len(pairs):
                raise ValueError("Повторяющиеся поля в серии. Проверь каждый материал.")
            return obj

        try:
            rows = json.loads(rows, object_pairs_hook=unique)
        except json.JSONDecodeError as exc:
            raise ValueError(f"Ошибка JSON в {field}, символ {exc.pos+1}. Генерация не началась. "
                             "Для нескольких видео передай clips как массив параметров video_gen без обёрток.") from exc
        except RecursionError as exc:
            raise ValueError("Слишком глубокая вложенность серии.") from exc
    if not isinstance(rows, list) or not 1 <= len(rows) <= 12:
        raise ValueError(f"Нужен массив {field} из 1–12 материалов.")
    if field == "clips":
        result = []
        for i, row in enumerate(rows, 1):
            if not isinstance(row, dict) or "args" in row or "tool" in row:
                raise ValueError(f"Проверь клип {i}. Передай параметры video_gen напрямую без tool и args.")
            args = dict(row)
            result.append(dict(id=args.pop("id", f"clip{i}"), tool="video_gen", args=args))
        rows = result
    _hash(rows)
    return rows


def run(w, request):
    """No separate scheduler. The current tool owns one GPU lease until it returns."""
    runtime.checkpoint()
    started = time.monotonic()
    if (not isinstance(request, dict) or request.keys() - {"items", "clips", "resume", "list_only", "preview_only"}
            or any(type(request.get(k, False)) is not bool for k in ("list_only", "preview_only"))):
        raise ValueError("Проверь поля items, clips, resume, list_only и preview_only")
    root = w.state(".studio/series")
    if request.get("list_only"):
        return _history(root)
    preview = request.get("preview_only", False)
    if len(request.keys() & {"resume", "items", "clips"}) != 1:
        raise ValueError("Укажи одно поле. clips для видео, items для смешанного заказа, resume для продолжения.")
    if "resume" in request:
        uid = request["resume"]
        if not isinstance(uid, str) or not re.fullmatch(r"[0-9a-f]{24}", uid):
            raise ValueError("Нужен код resume из списка серий этого проекта")
        rows = _read(root / (uid + ".json"))
    else:
        rows = _orders(request)
    project_id = _hash(str(w.project))[:24]
    stage = getattr(w, "job", None)
    folder = w.state("out/series" if stage else "sources")
    if stage:
        w._out = folder
    with ExitStack() as stack:
        if not preview:
            lock = config.path_in_data("state", "series", project_id + ".lock")
            stack.enter_context(runtime.model_slot(lock, 1, runtime.checkpoint, "серия этого проекта"))
        shapes, timings = {}, {}
        plan, external = _prepare(w, rows, portable="resume" not in request, shapes=shapes, timings=timings)
        if "resume" not in request:
            rows = [dict(id=tag, tool=tool, args=args) for tag, tool, args, *_ in plan]
            uid = _hash(rows)[:24]
        if not preview:
            root.mkdir(exist_ok=True, parents=True)
            dest = root / (uid + ".json")
            if dest.exists() or dest.is_symlink():
                if _read(dest) != rows:
                    raise ValueError("Расхождение сохранённого задания с серией")
            else:
                save(dest, rows)
        try:
            result = _run(w, plan, external, folder, preview, shapes, timings)
        except runtime.Cancelled:
            raise
        except Exception as exc:
            if preview:
                raise
            raise ValueError(f"Серия прервана. Для проверки сохранившихся материалов и продолжения "
                             f"resume={uid}. {str(exc)[:420]}") from exc
    if not preview:
        result["resume"] = uid
        result["next"] = "Используй фактические пути из items в video_make или work_deliver."
    if stage:
        for item in result["items"]:
            if item.get("path"):
                item["path"] = Path(item["path"]).relative_to(w.project).as_posix()
        if not preview:
            result["next"] = "Используй пути из items в video_make или stage_publish."
    return dict(result, seconds=round(time.monotonic() - started, 2))
