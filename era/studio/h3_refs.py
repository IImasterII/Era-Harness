"""Free references for H3. A picture here does not pin a frame on the timeline."""
from __future__ import annotations

import math
from pathlib import Path
import re
import shutil

from era import media_terms, runtime
from . import assets

MODEL = r"diffusion_models\minimax_h3_ref2va_pruned_int8_convrot.safetensors"
ADAPTER = r"loras\minimax_h3_ref2v_turbo_4step_v0.1_comfyui_bf16.safetensors"
_MARK = re.compile(r"<(Picture|Video|Audio)\s+([0-9]{1,6})>", re.I)


def pictures(references, size):
    if references is None:
        if size is not None:
            raise ValueError("Для ref_image_size нужны изображения в references.")
        return []
    if not isinstance(references, list) or not 1 <= len(references) <= 9 or any(
            not isinstance(p, (Path, str)) or not str(p).strip() for p in references):
        raise ValueError("Для H3 задай references списком из 1–9 путей к изображениям.")
    if size not in (None, "match", "max"):
        raise ValueError("ref_image_size принимает match или max.")
    return [Path(p) for p in references]


def label(prompt, pictures=0, videos=0, audios=0):
    """Normalize tag spelling, without supplying a plot or assigning a creative role."""
    expected = [f"<{kind} {i+1}>" for kind, count in
                (("Picture", pictures), ("Video", videos), ("Audio", audios)) for i in range(count)]
    if not expected:
        return prompt
    text = _MARK.sub(lambda m: f"<{m[1].title()} {int(m[2])}>", prompt)
    used = {m[0] for m in _MARK.finditer(text)}
    if not used and len(expected) == 1:
        return expected[0] + " " + text
    if used != set(expected):
        raise ValueError("В prompt обозначь роль каждого подключённого образца. Доступны " + ", ".join(expected))
    return text


def picture_info(size, w, h, mode):
    # Mirrors MiniMaxH3ReferenceToVideo, before encoding the original aspect ratio.
    x, y = size
    ratio = min(1., 2048 / min(x, y) if mode == "max" else math.sqrt(w * h / (x * y)))
    dims = [max(32, round(d * ratio / 32) * 32) for d in size]
    return dict(source_size=list(size), encoded_size=dims)


def describe(paths, dimensions, width, height, mode):
    meta = []
    for idx, path in enumerate(paths):
        runtime.checkpoint()
        meta.append(dict(tag=f"<Picture {idx+1}>", name=path.name, sha256=assets.digest(path),
                         **picture_info(dimensions(path), width, height, mode)))
    return meta


def pin(paths, records, folder, origins):
    files = []
    for i, (path, info) in enumerate(zip(paths, records, strict=True)):
        runtime.checkpoint()
        target = folder / f"ref-{i}" / path.name
        target.parent.mkdir()
        shutil.copyfile(path, target)
        if assets.digest(target) != info["sha256"]:
            raise ValueError(f"Образец изменился при чтении {info['tag']}.")
        origins = media_terms.combine(origins, media_terms.read(path, info["sha256"]))
        files.append(target)
    return files, origins


def connect(graph, files, size):
    """API form of the native ComfyUI Autogrow inputs, in caller order."""
    target = graph["7"]
    target["class_type"] = "MiniMaxH3ReferenceToVideo"
    values = target["inputs"]
    values["ref_image_size"] = size or "match"
    for i, name in enumerate(files):
        node = str(70+i)
        graph[node] = dict(class_type="LoadImage", inputs={"image": name})
        values[f"ref_images.ref_image_{i}"] = [node, 0]
