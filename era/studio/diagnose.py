"""Compare the graphs used by Era with an optional, read-only local ComfyUI inventory."""
from __future__ import annotations

import json
import time
from functools import lru_cache
from pathlib import Path
from urllib.parse import urlsplit

import httpx

from . import StudioError, comfy, generate, h3, ideogram, root, voice

_MODEL_FIELDS = {"unet_name", "ckpt_name", "vae_name", "lora_name", "clip_name"}
_LIMIT = 24 << 20


def local_nodes():
    """No autostart, discovery, credentials, redirects, proxies or prompt submissions."""
    try:
        url = urlsplit(comfy.base_url())
        if (url.scheme not in {"http", "https"} or url.hostname not in {"127.0.0.1", "::1", "localhost"}
                or url.username is not None or url.password is not None or url.path not in ("", "/")
                or url.query or url.fragment):
            return None, "restricted"
        host = "[::1]" if url.hostname == "::1" else "127.0.0.1"
        port = url.port or (443 if url.scheme == "https" else 80)
        target = f"{url.scheme}://{host}:{port}/object_info"
        data = bytearray()
        until = time.monotonic() + 6
        with httpx.stream("GET", target, headers={"Accept-Encoding": "identity"},
                          timeout=3.0, trust_env=False, follow_redirects=False) as reply:
            if reply.status_code != 200 or reply.headers.get("content-encoding", "identity") != "identity":
                return None, "invalid"
            for block in reply.iter_raw():
                if time.monotonic() > until or len(data) + len(block) > _LIMIT:
                    return None, "invalid"
                data.extend(block)
        catalog = json.loads(data)
        if not isinstance(catalog, dict) or not isinstance(catalog.get("LoadImage"), dict):
            return None, "invalid"
        return catalog, "checked"
    except (httpx.HTTPError, OSError):
        return None, "offline"
    except (TypeError, ValueError, RecursionError):
        return None, "invalid"


def _choices(spec):
    """COMBO uses either a list or a v3 options block."""
    if not isinstance(spec, list) or not spec:
        return None
    if isinstance(spec[0], list):
        return spec[0]
    if spec[0] == "COMBO" and len(spec) > 1 and isinstance(spec[1], dict):
        return spec[1].get("options")
    return None


def mismatch(node, catalog):
    """Report only names taken from our graph. The server also lists private files."""
    name, values = node["class_type"], node["inputs"]
    desc = catalog.get(name)
    if not isinstance(desc, dict):
        return ["нет узла " + name]
    schema = desc.get("input")
    if not isinstance(schema, dict):
        return ["нет схемы " + name]
    required, optional = schema.get("required", {}), schema.get("optional", {})
    if not isinstance(required, dict) or not isinstance(optional, dict):
        return ["не читается схема " + name]
    fields = {**required, **optional}
    problems = []
    present = {key.split(".")[0] for key in values}
    for key in required.keys() - present:
        spec = required[key]
        if not (isinstance(spec, list) and len(spec) > 1 and isinstance(spec[1], dict)
                and "default" in spec[1]):
            problems.append("изменились обязательные поля " + name)
            break
    for key, value in values.items():
        root_key = key.split(".")[0]
        if root_key not in fields:
            problems.append(f"нет входа {name}.{root_key}")
            continue
        if not isinstance(value, str) or key not in (_MODEL_FIELDS | {
            "model_name", "type", "sampler_name", "scheduler", "format", "weight_dtype",
        }):
            continue
        choices = _choices(fields[root_key])
        if isinstance(choices, list) and value.replace("\\", "/") not in {
            v.replace("\\", "/") for v in choices if isinstance(v, str)
        }:
            problems.append(f"{name} не предлагает {Path(value).name}")
    return problems


def weight_error(path: Path):
    """A Git LFS pointer and a truncated download must not pass as a model."""
    try:
        size = path.stat().st_size
        if not path.is_file() or not size:
            return "нет файла"
        if path.suffix == ".safetensors":
            with path.open("rb") as f:
                start = 8 + int.from_bytes(f.read(8), "little")
            offsets = [v["data_offsets"][1] for key, v in h3._header(path).items()
                       if key != "__metadata__"]
            if not offsets or start + max(offsets) != size:
                return "неполный файл"
        if path.suffix == ".gguf":
            with path.open("rb") as f:
                if f.read(4) != b"GGUF":
                    return "неверный формат"
        return ""
    except OSError:
        return "нет доступа" if path.exists() else "нет файла"
    except (ValueError, TypeError, KeyError, IndexError, RecursionError):
        return "повреждён индекс"


def _drawing(edit=False, mask=False, ref=False):
    return ideogram.build_graph(
        generate._workflow("images/ideogram46_t2i_api.json"), "", 1024, 1024, 0, False,
        [("ref.png", (1024, 1024))] if edit or ref else [], edit, strength=0.5 if edit else 1,
        mask="mask.png" if mask else None, full_decode=True)


def _clip(quality, *, sound=False, continuation=False):
    w, h, steps = h3.QUALITIES[quality]
    refs = [("first.png", (1024, 1024)), ("last.png", (w, h))]
    return h3.build_graph(
        "", width=w, height=h, steps=steps, frames=124, seed=0,
        images=[] if continuation else refs,
        guides=[] if continuation else [(40, "guide.png", (w, h))],
        soundscape=" " if sound else "", context_clip="part.mp4" if continuation else None,
        context_audio=continuation and sound, upscale=quality in h3._DOUBLE)


def graph_options():
    """Build in memory without touching any source or uploading placeholder inputs."""
    read = generate._workflow
    yield "image", "Ideogram · иллюстрации", "ideogram", _drawing
    yield "reference", "Ideogram · референс", "ideogram", lambda: _drawing(ref=True)
    yield "edit", "Ideogram · локальная правка", "ideogram", lambda: _drawing(edit=True)
    yield "mask", "Ideogram · по маске", "ideogram", lambda: _drawing(edit=True, mask=True)
    yield "klein", "FLUX · иллюстрации", "image", lambda: read("images/flux3_klein_t2i_api.json")
    yield "klein_edit", "FLUX · правка", "edit", lambda: read("images/flux3_klein_edit_api.json")
    yield "precise", "Qwen Edit · точная правка", "edit precise", lambda: read("images/qwen_edit_2511_api.json")
    for key, label in (("draft", "4 шага · draft, hd_fast"), ("standard", "8 шагов · standard, hd"),
                       ("detail", "увеличение · detail"), ("motion", "20 шагов · motion")):
        yield "video_" + key, "H3 · " + label, "video", lambda key=key: _clip(key)
    yield "video_sound", "H3 · видео со звуком", "video", lambda: _clip("draft", sound=True)
    yield "video_sync", "H3 · движение по звуку", "video", lambda: h3.build_graph(
        "", width=864, height=480, frames=124, steps=4, seed=0, sync_track="guide.wav")
    for steps in (4, 20):
        label = "быстро" if steps == 4 else "полный расчёт"
        yield f"video_ref_{steps}", "H3 · образцы · " + label, "video", lambda steps=steps: h3.build_graph(
            "", width=864, height=480, frames=124, steps=steps, seed=0, references=["ref.png"])
    yield "video_extend", "H3 · продолжение со звуком", "video", lambda: _clip("draft", sound=True, continuation=True)
    yield "music", "ACE-Step · музыка", "music", lambda: generate._headroom(read("music/ace_step_15_api.json"))
    yield "song", "ACE Music · вокал", "song", lambda: read("music/ace_music_flash_api.json")
    yield "sfx", "Stable Audio · эффекты", "sfx", lambda: generate._headroom(read("audio/stable_audio_3_api.json"))


def inspect_graphs(catalog, *, options=None):
    """All caches are confined to one explicit scan. A second scan notices repairs."""
    base = root() / "models"
    check_file = lru_cache(maxsize=None)(weight_error)
    check_pair = lru_cache(maxsize=None)(h3._adapter_error)
    digest = lru_cache(maxsize=None)(h3.assets.digest)
    for key, label, resource, build in graph_options() if options is None else options:
        problems, files = [], {}
        try:
            graph = build()
            for node in graph.values():
                for field, value in node["inputs"].items():
                    if field in _MODEL_FIELDS and isinstance(value, str):
                        path = base / value.replace("\\", "/")
                    elif node["class_type"] == "LatentUpscaleModelLoader" and field == "model_name":
                        path = root() / "runtime/ComfyUI/models/latent_upscale_models" / value
                    else:
                        continue
                    files[field] = path
                    issue = check_file(path)
                    if issue:
                        problems.append(f"{issue} {path.name}")
                if catalog is not None:
                    problems.extend(mismatch(node, catalog))
            if resource == "video" and not problems:
                if "lora_name" in files and check_pair(files["unet_name"], files["lora_name"]):
                    problems.append("несовместимые H3 и Turbo")
                if "model_name" in files and digest(files["model_name"]) != h3._UPSCALE_SHA256:
                    problems.append("не совпала сумма модели увеличения H3")
        except (StudioError, OSError, TypeError, AttributeError, KeyError, IndexError, ValueError):
            problems.append("не удалось проверить граф и его файлы")
        yield key, label, generate.NEED_MIB[resource], list(dict.fromkeys(problems))


def inspect_voices():
    try:
        usable = any(r.get("id") and r.get("ref_text") and r.get("ref_audio")
                     and (root() / str(r["ref_audio"])).is_file() for r in voice.voices())
    except (StudioError, OSError, ValueError):
        usable = False
    for key, (dirname, mib) in voice._MODELS.items():
        folder = root() / "models/voice" / dirname
        problems = []
        if not voice._venv_python().is_file() or not voice._job_script().is_file():
            problems.append("нет среды озвучки")
        for prefix in ("", "speech_tokenizer/"):
            if (not (folder / prefix / "config.json").is_file()
                    or weight_error(folder / prefix / "model.safetensors")):
                problems.append("проверь " + dirname + "/" + (prefix or "model.safetensors"))
        if not usable:
            problems.append("нужен свой образец с расшифровкой")
        yield "voice_" + key, voice._TITLES[key], mib, problems
