"""Local MiniMax H3 clips with optional keyframes and synchronous location sound."""
from __future__ import annotations

from contextlib import contextmanager
from fractions import Fraction
import json
from pathlib import Path, PureWindowsPath
import secrets
import shutil
import subprocess
import tempfile
import threading
import time
import uuid

from era import runtime, studio
from . import assets, comfy, continuation, gpu, h3_refs
from . import sync_audio as sync
from .framing import FITS, canvas, frame_node, framing

MODEL = "MiniMax H3"
FPS = 24
QUALITIES = {"draft": (864, 480, 4), "standard": (864, 480, 8), "detail": (864, 480, 4),
             "motion": (864, 480, 20),
             "hd_fast": (1344, 768, 4), "hd": (1344, 768, 8)}
_DOUBLE = {"detail", "motion"}
_UPSCALE = "minimax_h3_latent_upscaler_3d_conv_v1_bf16.safetensors"
_UPSCALE_SHA256 = "4f57821f5837f32f7142b67d815606dbd7550f194e5c769f7d6c3f83b146a5e6"
_LICENSE = {"id": "minimax-h3-community", "file": "models/video/MiniMax-H3/LICENSE"}
_PREFIX = "video\\MiniMax-H3\\"
_WEIGHTS = {
    "unet_name": r"diffusion_models\minimax_h3_fl2va_pruned_int8_convrot.safetensors",
    "clip_name": r"text_encoders\qwen3vl_32b_minimax_h3_nvfp4_awq.safetensors",
    "vae_name": r"vae\minimax_h3_video_vae_int8_convrot.safetensors",
}
_TURBO = {4: "minimax_h3_fl2v_turbo_4step_v1.3_768p_comfyui_bf16.safetensors",
          8: "minimax_h3_fl2v_turbo_8step_v1.1_768p_comfyui_bf16.safetensors"}
_TURBO_12 = "minimax_h3_fl2v_turbo_8step_v1.2_768p_comfyui_bf16.safetensors"
_AUDIO_VAE = r"vae\minimax_h3_audio_vae_fp32.safetensors"


def settings_for(quality, reference=False):
    w, h, steps = QUALITIES[quality]
    # Ref2VA ships a dedicated four-step LoRA. All other modes use the base model.
    return w, h, (20 if reference and steps != 4 else steps)


def _weights(steps, *, audio=False, turbo=None, reference=False):
    if reference:
        if steps not in (4, 20) or turbo is not None:
            raise ValueError("Для образцов H3 доступно 4 шага Ref2V Turbo или 20 базовых шагов.")
        weights = dict(_WEIGHTS, unet_name=h3_refs.MODEL)
        if steps == 4:
            weights["lora_name"] = h3_refs.ADAPTER
    elif steps == 20:
        if turbo is not None:
            raise ValueError("В режиме motion используется базовая модель без Turbo")
        weights = dict(_WEIGHTS)
    elif turbo is not None and turbo not in (("1.1", "1.2") if steps == 8 else ("1.3",)):
        raise ValueError("Для 8 шагов выбери Turbo 1.1 или 1.2, для 4 шагов — 1.3")
    else:
        weights = dict(_WEIGHTS, lora_name=_TURBO_12 if turbo == "1.2" else _TURBO[steps])
    if audio:
        weights["audio_vae"] = _AUDIO_VAE
    return {k: _PREFIX + v for k, v in weights.items()}


def _header(path):
    # Only the safetensors index is needed. Do not load tensors into RAM or CUDA.
    with path.open("rb") as f:
        size = int.from_bytes(f.read(8), "little")
        if not 2 <= size <= min(32 << 20, path.stat().st_size - 8):
            raise ValueError("повреждён заголовок весов")
        data = json.loads(f.read(size))
    if not isinstance(data, dict):
        raise ValueError("нет индекса тензоров")
    return data


def _adapter_error(model, adapter):
    """Comfy can log a shape error and still return a nominally successful file."""
    try:
        layers, updates = _header(model), _header(adapter)
        for name, item in updates.items():
            if not name.endswith(".adaln_proj.linear.lora_A.weight"):
                continue
            stem = name.removesuffix(".lora_A.weight")
            key = stem.removeprefix("diffusion_model.") + ".weight"
            shape = (layers.get(key) or layers.get("diffusion_model." + key))["shape"]
            target = [updates[stem + ".lora_B.weight"]["shape"][0], item["shape"][1]]
            if target != shape:
                return (f"{adapter.name} несовместим с {model.name}. "
                        f"У {key} форма {shape}, адаптер требует {target}.")
    except (OSError, KeyError, ValueError, TypeError, IndexError) as exc:
        return f"Не удалось проверить совместимость весов H3 и Turbo: {exc}"
    return ""


def check(quality="standard", *, audio=False, turbo=None, reference=False):
    if quality not in QUALITIES:
        raise ValueError("Доступные значения quality — " + ", ".join(QUALITIES))
    base = studio.root() / "models"
    weights = _weights(settings_for(quality, reference)[2], audio=audio, turbo=turbo, reference=reference)
    paths = {k: base / name.replace("\\", "/") for k, name in weights.items()}
    if quality in _DOUBLE:
        paths["upsampler"] = studio.root() / "runtime/ComfyUI/models/latent_upscale_models" / _UPSCALE
    missing = [p.name for p in paths.values() if not p.is_file() or not p.stat().st_size]
    error = "" if missing or "lora_name" not in paths else _adapter_error(paths["unet_name"], paths["lora_name"])
    if not missing and not error and quality in _DOUBLE and assets.digest(paths["upsampler"]) != _UPSCALE_SHA256:
        error = "Контрольная сумма весов увеличения H3 отличается. Для исходного размера выбери draft."
    return dict(model=MODEL, weights_found=not missing, missing=missing, adapter_error=error)


def frame_count(seconds):
    # The local node operates on a 17*k + 5 grid at 24 fps.
    if (isinstance(seconds, bool) or not isinstance(seconds, (int, float))
            or not 5 <= seconds <= 15.09):
        raise ValueError("Укажи от 5 до 15 секунд на один клип H3. Длинное видео собирай из сцен.")
    return 5 + 17 * round((seconds * FPS - 5) / 17)


def _dimensions(path):
    from PIL import Image

    try:
        with Image.open(path, formats=["PNG", "JPEG", "WEBP"]) as im:
            w, h = im.size
            if getattr(im, "is_animated", False) or w * h > 32_000_000 or min(w, h) < 32:
                raise ValueError("Для H3 нужен статичный кадр от 32 пикселей по каждой стороне до 32 Мп")
            if im.getexif().get(274) in (5, 6, 7, 8):
                w, h = h, w
            im.load()
            return w, h
    except (OSError, SyntaxError, Image.DecompressionBombError) as exc:
        raise ValueError("Не читается кадр для H3. Укажи статичный PNG, JPEG или WebP.") from exc


def build_graph(prompt, *, width, height, frames, steps, seed, images=(), fit="auto",
                guides=(), soundscape="", turbo=None, context_clip=None, context_audio=False, upscale=False,
                sync_track=None, references=(), ref_image_size=None):
    """Images are uploaded names with dimensions. Guides also carry a frame index."""
    def node(kind, **inputs):
        return {"class_type": kind, "inputs": inputs}

    if sync_track and (context_audio or soundscape):
        raise ValueError("Выбери одну полную звуковую дорожку.")
    ref = bool(references)
    weights = _weights(steps, audio=bool(soundscape or sync_track), turbo=turbo, reference=ref)
    if ref:
        prompt = h3_refs.label(prompt, len(references))
        if images:
            if context_clip or len(images) > 2:
                raise ValueError("Проверь начальные условия H3 для образцов.")
            guides = [(i, *img) for i, img in zip((0, frames-1), images)] + list(guides)
            images = ()
    scene = prompt if prompt.startswith("[Shot ") else "[Shot 1] " + prompt
    prefix = ""
    if len(images) == 1:
        prefix = ("For the target video, at 0.00 seconds into the target video, "
                  "<Picture 1> (from [Shot 1]) is fully referenced.\n\n")
    elif len(images) == 2:
        prefix = ("How the reference pictures align with the target video — Picture 1 (from Shot 1) "
                  "aligns with the 0.00-second mark of the target video; Picture 2 (from Shot 1) "
                  f"aligns with the {frames / FPS:.2f}-second mark of the target video.\n\n")
    text = (f"{prefix}integrated_multimodal_description: {scene}\n"
            f"overall_soundscape: {soundscape or 'N/A'}\nnon_diegetic_music: N/A")
    graph = {
        "1": node("UNETLoader", unet_name=weights["unet_name"], weight_dtype="default"),
        "4": node("CLIPLoader", clip_name=weights["clip_name"], type="minimax", device="default"),
        "5": node("VAELoader", vae_name=weights["vae_name"]),
        "7": node("MiniMaxH3ImageToVideo", clip=["4", 0], vae=["5", 0], prompt=text,
                  width=width, height=height, length=frames),
        "8": node("RandomNoise", noise_seed=seed),
        "9": node("KSamplerSelect", sampler_name="res_multistep" if steps == 20 or ref else "euler"),
        "10": node("BasicScheduler", model=["1", 0], scheduler="simple", steps=steps, denoise=1.0),
        "11": node("BasicGuider", model=["1", 0], conditioning=["7", 0]),
        "12": node("SamplerCustomAdvanced", noise=["8", 0], guider=["11", 0],
                   sampler=["9", 0], sigmas=["10", 0], latent_image=["7", 1]),
        "13": node("VAEDecode", samples=["12", 0], vae=["5", 0]),
        "15": node("CreateVideo", images=["13", 0], fps=float(FPS)),
        "16": node("SaveVideo", video=["15", 0], filename_prefix="video/era_h3_" + uuid.uuid4().hex,
                   format="auto"),
    }
    if ref:
        h3_refs.connect(graph, references, ref_image_size)
    if "lora_name" in weights:
        graph["2"] = node("LoraLoaderModelOnly", model=["1",0], lora_name=weights["lora_name"], strength_model=1.0)
        if not ref:
            graph["3"] = node("MiniMaxH3SigmaShift", model=["2",0], shift_video=6.0, shift_audio=3.0)
        for n in ("10", "11"):
            graph[n]["inputs"]["model"] = ["2" if ref else "3",0]

    def load_frame(filename, dims, load_id, scale_id):
        src = str(load_id)
        graph[src] = node("LoadImage", image=filename)
        resize = frame_node(src, dims, width, height, fit)
        if resize:
            src = str(scale_id)
            graph[src] = resize
        return [src, 0]

    for idx, (filename, dims) in enumerate(images):
        key = ("first_frame", "last_frame")[idx]
        graph["7"]["inputs"][key] = load_frame(filename, dims, 17 + idx, 19 + idx)
    conditioning = ["7", 0]
    if context_clip:
        if images or (context_audio and not soundscape):
            raise ValueError("Несовместимые начальные условия продолжения")
        graph["51"] = node("LoadVideo", file=context_clip)
        graph["52"] = node("GetVideoComponents", video=["51", 0])
        graph["53"] = node("MiniMaxH3AddGuide", positive=conditioning, vae=["5", 0],
                           latent=["7", 1], image=["52", 0], frame_idx=0)
        if context_audio:
            graph["53"]["inputs"].update(audio=["52", 1], audio_vae=["6", 0])
        conditioning = ["53", 0]
    for idx, (frame, filename, dims) in enumerate(guides):
        start = 21 + idx * 3
        image = load_frame(filename, dims, start, start + 1)
        guide = str(start + 2)
        graph[guide] = node("MiniMaxH3AddGuide", positive=conditioning, vae=["5", 0],
                            latent=["7", 1], image=image, frame_idx=frame)
        conditioning = [guide, 0]
    if sync_track:
        graph["55"] = node("LoadAudio", audio=sync_track)
        graph["56"] = node("MiniMaxH3AddGuide", positive=conditioning, latent=["7",1],
                           audio=["55",0], audio_vae=["6",0], frame_idx=0)
        conditioning = ["56",0]
    graph["11"]["inputs"]["conditioning"] = conditioning
    if upscale:
        graph["61"] = node("LatentUpscaleModelLoader", model_name=_UPSCALE)
        graph["62"] = node("MiniMaxH3LatentUpscaleWithModel", model=["61", 0], samples=["12", 0],
                           width=2*width, height=2*height)
        graph["13"]["inputs"]["samples"] = ["62", 0]
    if soundscape or sync_track:
        graph["6"] = node("VAELoader", vae_name=weights["audio_vae"])
    if sync_track:
        graph["15"]["inputs"]["audio"] = ["55",0]
    elif soundscape:
        graph["14"] = node("VAEDecodeAudio", samples=["12", 0], vae=["6", 0])
        graph["15"]["inputs"]["audio"] = ["14", 0]
    return graph


_panel = threading.local()


@contextmanager
def _panel_slot():
    """Share the AI_pack panel's actual lock even when Era and the panel use different data dirs."""
    wait = float(studio.settings().get("gpu", {}).get("wait_s") or 240)
    deadline = time.monotonic() + wait
    path = studio.root() / "runtime" / "gpu.lock"
    runtime.checkpoint()
    if getattr(_panel, "path", None) == path:
        # A batch of clips on the same thread already holds the panel lock.
        yield
        return
    if not path.parent.is_dir():
        raise studio.StudioError(f"Нет папки runtime в AI_pack: {path.parent}")
    with path.open("a+b") as handle:
        while True:
            runtime.checkpoint()
            try:
                handle.seek(0)
                gpu._lock_byte(handle)
                break
            except OSError as exc:
                if time.monotonic() >= deadline:
                    raise studio.StudioBusy("Видеокарта занята в AI_pack. Дождись окончания задачи.") from exc
                runtime.sleep(.5)
        previous = getattr(_panel, "path", None)
        _panel.path = path
        try:
            yield
        finally:
            _panel.path = previous
            # Closing the file releases its byte lock on Windows and POSIX.


def verify(path, width, height, frames, *, audio=False):
    """Count the decoded frames before handing the clip to the timeline or UI."""
    try:
        if path.suffix.lower() != ".mp4" or not path.stat().st_size:
            raise ValueError("пустой файл или другой формат")
        proc = subprocess.run(
            ["ffprobe", "-v", "error", "-count_frames", "-show_entries",
             "stream=codec_type,width,height,avg_frame_rate,nb_read_frames,sample_rate,channels,duration",
             "-of", "json", str(path)],
            check=True, capture_output=True, timeout=90)
        streams = json.loads(proc.stdout)["streams"]
        expected = ["audio", "video"] if audio else ["video"]
        if proc.stderr or sorted(s["codec_type"] for s in streams) != expected:
            raise ValueError("ожидались одна картинка и один поток звука" if audio
                             else "ожидалась одна видеодорожка без звука")
        s = next(s for s in streams if s["codec_type"] == "video")
        if ((s["width"], s["height"]) != (width, height) or int(s["nb_read_frames"]) != frames
                or Fraction(s["avg_frame_rate"]) != FPS):
            raise ValueError("размер, число кадров или частота отличаются от запрошенных")
        if audio:
            a = next(s for s in streams if s["codec_type"] == "audio")
            if (int(a["channels"]) < 1 or int(a["sample_rate"]) < 8000
                    or int(a["nb_read_frames"]) < 1 or not abs(float(a["duration"]) - frames / FPS) <= .12):
                raise ValueError("нет читаемого звука на всю длину видео")
            return {"rate_hz": int(a["sample_rate"]), "channels": int(a["channels"]),
                    "duration_s": float(a["duration"])}
    except (KeyError, ValueError, IndexError, ZeroDivisionError, subprocess.SubprocessError, OSError) as exc:
        raise comfy.ComfyError(f"Проверка MP4 от H3 не пройдена: {exc}") from exc


_digest = assets.digest


def _sequence(*, first_frame=None, last_frame=None, quality="standard", orientation=None,
              seconds=5, fit="auto", guides=None, soundscape="", turbo=None,
              continue_from=None, continue_at=None, context_frames=None, context_audio=False,
              sync_audio=None, references=None, ref_image_size=None, prompt=None):
    frames = frame_count(seconds)
    pictures = h3_refs.pictures(references, ref_image_size)
    if pictures and prompt is not None:
        h3_refs.label(prompt, len(pictures))
    if last_frame and not (first_frame or continue_from):
        raise ValueError("Для last_frame нужен first_frame или continue_from")
    if continue_from and first_frame:
        raise ValueError("Укажи только один источник начала, first_frame или continue_from.")
    if not isinstance(quality, str) or quality not in QUALITIES or fit not in FITS:
        raise ValueError("Выбери fit auto, contain или cover. Значения quality — " + ", ".join(QUALITIES))
    if not isinstance(soundscape, str) or len(soundscape) > 1000:
        raise ValueError("soundscape — описание окружающего звука до 1000 знаков")
    sync.validate(sync_audio,frames/FPS,ambient=soundscape,context_audio=context_audio)
    context = continuation.validate(continue_from, continue_at, context_frames, context_audio, soundscape)
    if guides is not None and (not isinstance(guides, list) or len(guides) > 6):
        raise ValueError("guides — список до шести промежуточных кадров с path и at в секундах")
    points = {}
    for g in guides or []:
        if not isinstance(g, dict) or not isinstance(g.get("path"), (str, Path)) or not g["path"]:
            raise ValueError("Укажи path для каждого промежуточного кадра")
        at = g.get("at")
        if type(at) not in (int, float) or not 0 < at < frames / FPS:
            raise ValueError("at — время в секундах внутри клипа")
        frame = round(at * FPS)
        if frame in points or not 0 < frame < frames - 1:
            raise ValueError("Опорные кадры должны попадать на разные кадры между началом и концом")
        if frame < context or (continue_from and str(g["path"]) == str(continue_from)):
            raise ValueError("Для опорного рисунка выбери момент после фрагмента продолжения.")
        points[frame] = g["path"]
    refs = [(i, Path(p)) for i, p in ((0, first_frame), (frames - 1, last_frame)) if p]
    refs.extend((i, Path(p)) for i, p in sorted(points.items()))
    return frames, refs


def _prepare(*, first_frame=None, last_frame=None, quality="standard", orientation=None,
             seconds=5, fit="auto", guides=None, soundscape="", turbo=None,
             continue_from=None, continue_at=None, context_frames=None, context_audio=False,
             sync_audio=None, references=None, ref_image_size=None, prompt=None):
    """CPU-only description used by both preflight and actual generation."""
    frames, refs = _sequence(first_frame=first_frame, last_frame=last_frame, quality=quality,
                             seconds=seconds, fit=fit, guides=guides, soundscape=soundscape,
                             continue_from=continue_from, continue_at=continue_at,
                             context_frames=context_frames, context_audio=context_audio, sync_audio=sync_audio,
                             references=references, ref_image_size=ref_image_size, prompt=prompt)
    dims = [_dimensions(p) for _, p in refs]
    reference = bool(references)
    width, height, steps = settings_for(quality, reference)
    anchor = dims[0] if dims else None
    if continue_from:
        count = 22 if context_frames is None else context_frames
        info, end = continuation.inspect(continue_from, continue_at, count, context_audio)
        anchor = (info["w"], info["h"])
    width, height, orientation = canvas(width, height, orientation, anchor)
    images = [dict(frame=i, at_s=round(i / FPS, 4), name=p.name, sha256=_digest(p),
                   **framing(size, width, height, fit)) for (i, p), size in zip(refs, dims)]
    audio = bool(soundscape.strip() or sync_audio)
    weights = _weights(steps, audio=audio, turbo=turbo, reference=reference)
    meta = dict(width=width, height=height, frames=frames, fps=FPS, requested_seconds=seconds,
                duration_s=round(frames / FPS, 3), audio=audio, quality=quality,
                orientation=orientation, steps=steps, fit=fit, keyframes=images,
                accelerator=PureWindowsPath(weights["lora_name"]).name if "lora_name" in weights else None,
                sampler="res_multistep" if steps == 20 or reference else "euler")
    if references:
        paths = [Path(path) for path in references]
        meta.update(reference_mode="ref2va", ref_image_size=ref_image_size or "match",
                    references=h3_refs.describe(paths, _dimensions, width, height, ref_image_size))
    if sync_audio:
        audio_path = Path(sync_audio["path"])
        meta["sync_audio"] = dict(sync.info(sync_audio,frames/FPS),
                                  name=audio_path.name,sha256=_digest(audio_path))
    if continue_from:
        meta["continuation"] = continuation.plan(Path(continue_from), info, end, count, context_audio,
                                                 frames, width, height, fit)
    if quality in _DOUBLE:
        meta.update(width=width*2, height=height*2, sampling_width=width, sampling_height=height,
                    upscaler=_UPSCALE, upscaler_sha256=_UPSCALE_SHA256)
    return meta, refs


def preflight(**kwargs):
    """Report size, crop, timing and installed weights without starting ComfyUI."""
    meta, _refs = _prepare(**kwargs)
    available = check(meta["quality"], audio=meta["audio"], turbo=kwargs.get("turbo"),
                      reference=bool(meta.get("reference_mode")))
    return {**meta, **available, "studio": studio.available(), "ffprobe": bool(shutil.which("ffprobe"))}


def video(prompt, out, *, first_frame=None, last_frame=None, quality="standard",
          orientation=None, seconds=5, seed=None, fit="auto", guides=None, soundscape="", turbo=None,
          continue_from=None, continue_at=None, context_frames=None, context_audio=False,
          sync_audio=None, references=None, ref_image_size=None):
    """Make a validated local clip. The public 'seconds' result is wall time, duration_s is playback."""
    from . import generate

    runtime.checkpoint()
    if not isinstance(prompt, str) or not 1 <= len(prompt.strip()) <= 6000:
        raise ValueError("Опиши сцену H3 в пределах 6000 знаков")
    prompt = prompt.strip()
    if isinstance(seed, bool) or seed is not None and (not isinstance(seed, int) or not 0 <= seed < 2**32):
        raise ValueError("seed — целое число от 0 до 4294967295")
    if seed is None:
        seed = secrets.randbits(32)
    meta, refs = _prepare(first_frame=first_frame, last_frame=last_frame, quality=quality,
                          orientation=orientation, seconds=seconds, fit=fit, guides=guides,
                          soundscape=soundscape, turbo=turbo, continue_from=continue_from,
                          continue_at=continue_at, context_frames=context_frames, context_audio=context_audio,
                          sync_audio=sync_audio, references=references, ref_image_size=ref_image_size, prompt=prompt)
    width, height, steps, frames = (meta[k] for k in ("width", "height", "steps", "frames"))
    out = Path(out)
    sidecar = out.with_suffix(".gen.json")
    if out.suffix.lower() != ".mp4" or not assets.vacant(out):
        raise ValueError(f"Для H3 нужен свободный путь с расширением MP4: {out}")
    if not studio.available():
        raise studio.StudioError("Нет локальной студии AI_pack или она отключена")
    report = check(quality, audio=meta["audio"], turbo=turbo, reference=bool(meta.get("reference_mode")))
    if report["missing"]:
        raise studio.StudioError("Не хватает файлов MiniMax H3 (VID-02) в AI_pack: " +
                                 ", ".join(report["missing"]))
    if report["adapter_error"]:
        raise studio.StudioError(report["adapter_error"])
    if not shutil.which("ffprobe"):
        raise studio.StudioError("Для проверки MP4 установи ffprobe из FFmpeg")
    out.parent.mkdir(parents=True, exist_ok=True)
    started = time.time()
    with tempfile.TemporaryDirectory(prefix="era-h3-", dir=out.parent) as tmp:
        # Pin exactly the bytes we measured, including during long waits for the GPU.
        from era import media_terms
        origins = ["h3"]
        pinned = []
        for (index, path), frame in zip(refs, meta["keyframes"]):
            copy = Path(tmp) / f"key-{index}" / path.name
            copy.parent.mkdir()
            shutil.copyfile(path, copy)
            if _digest(copy) != frame["sha256"]:
                raise ValueError(f"Опорный кадр изменился при чтении: {path.name}")
            origins = media_terms.combine(origins, media_terms.read(path, frame["sha256"]))
            pinned.append((index, copy, frame["source_size"]))
        pictures, origins = h3_refs.pin([Path(p) for p in references or []],
                                        meta.get("references", []), Path(tmp), origins)
        context = continuation.extract(Path(continue_from), meta, Path(tmp)) if continue_from else None
        if continue_from:
            origins = media_terms.combine(origins, media_terms.read(continue_from, meta["continuation"]["sha256"]))
        audio_guide = None
        if sync_audio:
            sound = Path(sync_audio["path"])
            audio_guide = sync.extract(sound,meta["sync_audio"],Path(tmp))
            origins = media_terms.combine(origins,media_terms.read(sound,meta["sync_audio"]["sha256"]))
        meta["origins"] = origins
        with _panel_slot(), generate._gpu_slot("video_gen", generate.NEED_MIB["video"]):
            runtime.checkpoint()
            with comfy.session():
                images = []
                middle = []
                for index, path, dims in pinned:
                    src = comfy.upload(path)
                    if index in (0, frames - 1) and not context:
                        images.append((src, dims))
                    else:
                        middle.append((index, src, dims))
                graph = build_graph(prompt, width=meta.get("sampling_width", width),
                                    height=meta.get("sampling_height", height), frames=frames, steps=steps,
                                    seed=seed, images=images, fit=fit, guides=middle,
                                    soundscape=soundscape.strip(), turbo=turbo,
                                    context_clip=comfy.upload(context) if context else None,
                                    context_audio=context_audio, upscale=quality in _DOUBLE,
                                    sync_track=comfy.upload(audio_guide) if audio_guide else None,
                                    references=[comfy.upload(p) for p in pictures], ref_image_size=ref_image_size)
                timeout = max(1800, generate._timeout())
                saved = comfy.run(graph, Path(tmp), timeout_s=timeout, output_node="16")
        runtime.checkpoint()
        if len(saved) != 1:
            raise comfy.ComfyError("Ожидался один ролик MiniMax H3")
        if meta["audio"]:
            meta["audio_stream"] = verify(saved[0], width, height, frames, audio=True)
        else:
            verify(saved[0], width, height, frames)
        meta["sha256"] = _digest(saved[0])
        runtime.checkpoint()
        if out.exists() or sidecar.exists():
            raise studio.StudioError(f"Путь уже занят: {out}")
        assets.publish(saved[0], out)
    result = generate._result(out, [str(out)], started, kind="video", model=MODEL,
                              notice="Сгенерировано ИИ · MiniMax H3", license_=_LICENSE,
                              seed=seed, originals=dict(meta, prompt=prompt, soundscape=soundscape.strip(),
                                  first_frame=Path(first_frame).name if first_frame else None,
                                  last_frame=Path(last_frame).name if last_frame else None))
    return {**result, **meta}
