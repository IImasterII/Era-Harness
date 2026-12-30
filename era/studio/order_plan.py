"""Describe pending operations without staging files, starting a model or using the GPU."""
from __future__ import annotations

import shutil

from . import diagnose, generate, h3, h3_refs, ideogram


def _image(tool, a, size):
    edit = tool == "image_edit"
    engine = a.get("engine", "qwen" if a.get("precise") else "ideogram")
    refs = a.get("references", [a["reference"]] if "reference" in a else [])
    mask, mode = a.get("mask"), a.get("mode", "local")
    magic, magic_seed = a.get("magic"), a.get("magic_seed")
    if edit and engine != "ideogram":
        rel = generate._edit_workflow(engine, refs, mode, a.get("strength"), mask, magic, magic_seed)
        return generate._workflow(rel), {}, "edit precise" if engine == "qwen" else "edit"
    if edit:
        refs = [a["source"], *refs]
        shape = size(a["source"])
        if mask and shape and size(mask) and shape != size(mask):
            raise ValueError("Маска для правки должна совпадать по размеру с оригиналом")
    else:
        preset, width, height = a.get("size", "wide"), a.get("width"), a.get("height")
        quality = a.get("quality", "standard" if width is None and height is None else None)
        if engine == "flux":
            if "layout" in a:
                raise ValueError("Для layout используй Ideogram")
            w, h = generate._flux_canvas(preset, quality, width, height, refs or None, magic, magic_seed)
            return generate._workflow("images/flux3_klein_t2i_api.json"), dict(width=w, height=h), "image"
        shape = ideogram.canvas(preset, quality, width, height)
    # An earlier external editor can change dimensions. In that case only the
    # loader and the model requirements are known before its result exists.
    inputs = [(f"{i}.png", ideogram._grid(*(size(ref) or (1024, 1024)))) for i, ref in enumerate(refs)]
    w, h = inputs[0][1] if edit else ideogram.render_size(*shape)
    graph = ideogram.build_graph(generate._workflow("images/ideogram46_t2i_api.json"),
        "", w, h, 0, False, inputs, edit, mode=mode,
        strength=a.get("strength", .75 if mode == "variation" else 1.),
        mask="mask.png" if mask else None, full_decode=True, output_size=shape)
    return graph, dict(width=shape[0], height=shape[1]) if shape else {}, "ideogram"


def _video(a, size):
    quality = a.get("quality", "standard")
    samples = a.get("references", [])
    ref_size = a.get("ref_image_size")
    w, h, steps = h3.settings_for(quality, bool(samples))
    previous = a.get("continue_from")
    count = a.get("context_frames", 22) if previous else 0
    first = previous or a.get("first_frame")
    if not first and a.get("guides"):
        first = min(a["guides"], key=lambda g: g["at"])["path"]
    anchor = size(first) if first else None
    w, h, orientation = h3.canvas(w, h, a.get("orientation"), anchor)
    fit = a.get("fit", "auto")
    frames = h3.frame_count(a.get("seconds", 5))
    pictures, guides, crops = [], [], []
    refs = [(0, a.get("first_frame")), (frames - 1, a.get("last_frame"))]
    refs += [(round(g["at"] * h3.FPS), g["path"]) for g in a.get("guides", [])]
    for i, ref in sorted(refs):
        if ref:
            dims = size(ref)
            if dims:
                box = h3.framing(dims, w, h, fit)
                if box["fit"] != "exact":
                    crops.append(dict(frame=i, fit=box["fit"], crop_percent=box["crop_percent"]))
            inputs = (f"{i}.png", dims or (w, h))
            if not previous and i in (0, frames - 1):
                pictures.append(inputs)
            else:
                guides.append((i, *inputs))
    sync = a.get("sync_audio")
    ambient = a.get("soundscape", "").strip()
    sound = bool(ambient or sync)
    double = quality in h3._DOUBLE
    graph = h3.build_graph(a["prompt"], width=w, height=h, steps=steps, frames=frames, seed=0, guides=guides,
                           images=pictures, fit=fit, soundscape=ambient, sync_track="guide.wav" if sync else None,
                           references=[f"ref{i}.png" for i in range(len(samples))], ref_image_size=ref_size,
                           context_clip="clip.mp4" if previous else None,
                           context_audio=a.get("context_audio", False), upscale=double)
    factor = 2 if double else 1
    meta = dict(quality=quality, steps=steps, frames=frames, fps=h3.FPS, audio=sound,
                duration_s=round(frames/h3.FPS, 4), new_s=round((frames-count)/h3.FPS, 4))
    if not first or anchor or a.get("orientation"):
        meta.update(width=w*factor, height=h*factor, orientation=orientation)
        if crops:
            meta["framing"] = crops
    if previous:
        meta["overlap_frames"] = count
    if samples:
        records = []
        for i, ref in enumerate(samples):
            dims = size(ref)
            record = dict(tag=f"<Picture {i+1}>")
            if dims and "width" in meta:
                record.update(h3_refs.picture_info(dims, w, h, ref_size))
            records.append(record)
        meta.update(reference_mode="ref2va", ref_image_size=ref_size or "match", references=records)
    if sync:
        meta["sync_audio"] = {"at_s":sync.get("at",0.), "offset_s":sync.get("offset",0.)}
    return graph, meta, "video"


def describe(tool, args, size):
    if tool in ("image_gen", "image_edit"):
        return _image(tool, args, size)
    if tool == "video_gen":
        return _video(args, size)
    if tool == "music_gen":
        kind, name, seconds = "music", "music/ace_step_15_api.json", 30
    else:
        kind, name, seconds = "sfx", "audio/stable_audio_3_api.json", 4
    return generate._headroom(generate._workflow(name)), dict(requested_s=args.get("seconds", seconds)), kind


def files(pending):
    """Check only missing assets. Completed takes stay usable on an edit-only machine."""
    options = ((tag, tag, kind, lambda graph=graph: graph) for tag, (graph, kind) in pending.items())
    issues = {}
    for tag, _, _, problems in diagnose.inspect_graphs(None, options=options):
        graph, kind = pending[tag]
        if kind == "video":
            if not shutil.which("ffprobe"):
                problems.append("нет ffprobe")
            if any(n["class_type"] in ("LoadVideo","LoadAudio") for n in graph.values()) and not shutil.which("ffmpeg"):
                problems.append("нет ffmpeg для опорного видео или звука")
        if problems:
            issues[tag] = problems
    return issues


def verify_nodes(pending):
    """A single optional schema lookup after startup and before the first submission."""
    catalog, _ = diagnose.local_nodes()
    if catalog is None:
        return
    for tag, (graph, _) in pending.items():
        for node in graph.values():
            problems = diagnose.mismatch(node, catalog)
            if problems:
                raise ValueError(f"{tag} · " + ", ".join(problems))
