"""Build the local 4.6 ComfyUI graph. No hosted image nodes or external calls."""
import json
import math
import re

from . import comfy

_REFERENCE_PIXELS = 2048 * 1152
_MAX_PIXELS = 3840 * 2160
STEPS = 12

# All canvas dimensions are native. The middle column is the default for
# illustrations. Legacy clients can still request the original draft sizes.
QUALITIES = ("draft", "standard", "uhd")
FORMATS = {
    "wide":      ((1536, 864), (2048, 1152), (3840, 2160)),
    "vertical":  ((864, 1536), (1152, 2048), (2160, 3840)),
    "square":    ((1024, 1024), (1536, 1536), (2880, 2880)),
    "portrait":  ((832, 1248), (1152, 1728), (2304, 3456)),
    "landscape": ((1248, 832), (1728, 1152), (3456, 2304)),
    "social":    ((896, 1120), (1280, 1600), (2560, 3200)),
    "classic":   ((1152, 864), (1664, 1248), (3264, 2448)),
    "cinema":    ((1568, 672), (2240, 960), (4368, 1872)),
}


def render_size(width, height):
    """A multiple of 16 for the network, with at most 15 spare pixels per axis."""
    return (width + 15) // 16 * 16, (height + 15) // 16 * 16


def canvas(size, quality=None, width=None, height=None):
    if width is not None or height is not None:
        if not all(type(v) is int and 256 <= v <= 8192 for v in (width, height)):
            raise ValueError("width и height должны быть целыми числами от 256 до 8192 пикселей")
        if math.prod(render_size(width, height)) > _MAX_PIXELS or max(width, height) > 6 * min(width, height):
            raise ValueError("Максимум 8 294 400 пикселей с округлением вверх до 16 и пропорции до 6:1")
        if quality is not None:
            raise ValueError("При точном размере не задавай quality")
        return width, height
    if size == "wide2k":
        if quality not in (None, "standard"):
            raise ValueError("wide2k уже задаёт точный размер 2048×1152")
        return 2048, 1152
    if not isinstance(size, str) or size not in FORMATS:
        raise ValueError(f"неизвестный размер кадра «{size}»")
    if quality is None:
        quality = "draft"
    if quality not in QUALITIES:
        raise ValueError("quality — draft, standard или uhd")
    return FORMATS[size][QUALITIES.index(quality)]


def use_magic(prompt, magic, *, editing=False, references=False):
    if magic is not None:
        if type(magic) is not bool:
            raise ValueError("magic — true или false")
        return magic
    # Preserve typography, exact palettes and structured captions verbatim.
    if prompt.lstrip().startswith("{") or re.search(r'["«“]|#[a-f0-9]{6}\b', prompt, re.I):
        return False
    return editing or (not references and len(prompt) < 220)


def sample_start(strength):
    if isinstance(strength, bool) or not isinstance(strength, (int, float)) or not 0 < strength <= 1:
        raise ValueError("strength — число больше 0 и до 1 включительно")
    return STEPS - max(1, round(STEPS * strength))


def caption(description, layout):
    """Serialize an original composition in the field order learned by Ideogram."""
    def field(mapping, name):
        value = mapping.get(name)
        if not isinstance(value, str) or not value.strip():
            raise ValueError(f"Для композиции заполни {name}")
        return value.strip()

    def palette(source, target, max_colors):
        colors = source.get("color_palette")
        if colors is not None:
            if (not isinstance(colors, list) or not 1 <= len(colors) <= max_colors
                    or any(not isinstance(c, str) or not re.fullmatch(r"#[0-9a-fA-F]{6}", c) for c in colors)):
                raise ValueError(f"color_palette — до {max_colors} цветов в формате #RRGGBB")
            target["color_palette"] = [c.upper() for c in colors]

    if not isinstance(layout, dict) or not isinstance(layout.get("elements"), list):
        raise ValueError("layout требует background и список elements")
    result = dict(high_level_description=description)
    if "style" in layout:
        style = layout["style"]
        if not isinstance(style, dict) or ("art_style" in style) == ("photo" in style):
            raise ValueError("Укажи в style одно из полей art_style или photo")
        keys = ("photo", "medium") if "photo" in style else ("medium", "art_style")
        rendered = {k: field(style, k) for k in ("aesthetics", "lighting", *keys)}
        if ("photo" in style) != (rendered["medium"] == "photograph"):
            raise ValueError("Для medium=photograph используй photo, для рисунка — art_style")
        palette(style, rendered, 16)
        result["style_description"] = rendered
    elements = []
    for element in layout["elements"]:
        if not isinstance(element, dict) or element.get("type") not in ("text", "obj"):
            raise ValueError("Тип элемента — obj или text")
        item = dict(type=element["type"])
        if "bbox" in element:
            box = element["bbox"]
            if (not isinstance(box, list) or len(box) != 4 or any(type(n) is not int for n in box)
                    or not (0 <= box[0] < box[2] <= 1000 and 0 <= box[1] < box[3] <= 1000)):
                raise ValueError("bbox — верх, лево, низ, право в диапазоне 0…1000")
            item["bbox"] = box
        if item["type"] == "text":
            item["text"] = field(element, "text")
        elif "text" in element:
            raise ValueError("Тексту нужен type=text")
        item["desc"] = field(element, "desc")
        palette(element, item, 5)
        elements.append(item)
    result["compositional_deconstruction"] = dict(background=field(layout, "background"), elements=elements)
    serialized = json.dumps(result, ensure_ascii=False, separators=(",", ":"))
    if len(serialized) > 5200:
        raise ValueError("Описание композиции слишком длинное, сократи layout")
    return serialized


def check():
    """Report the local weights separately from server reachability."""
    from . import generate, root
    workflow = generate._workflow("images/ideogram46_t2i_api.json")
    fields = {"UNETLoader": "unet_name", "CLIPLoader": "clip_name",
              "VAELoader": "vae_name", "LoraLoader": "lora_name"}
    missing = []
    base = root() / "models"
    for node in workflow.values():
        key = fields.get(node["class_type"])
        if key:
            path = base / node["inputs"][key].replace("\\", "/")
            if not path.is_file() or not path.stat().st_size:
                missing.append(path.name)
    return dict(model=generate.IDEOGRAM, weights_found=not missing, missing=missing)


def _source_size(path):
    """Bound the cost of reference conditioning and respect the latent grid."""
    from PIL import Image
    with Image.open(path) as source:
        w, h = source.size
        if source.getexif().get(274) in (5, 6, 7, 8):
            w, h = h, w
        check_reference(w, h, getattr(source, "is_animated", False))
        source.load()
    return w, h


def check_reference(w, h, animated=False):
    if animated:
        raise ValueError("Для иллюстрации нужен один неподвижный кадр")
    if max(w, h) > 8192 or w*h > 4096**2:
        raise ValueError("Уменьши образец до 16 Мп, максимум 8192 по длинной стороне")
    if min(w, h) < 32 or max(w, h) > 6 * min(w, h):
        raise ValueError("Образец для Ideogram должен быть от 32 пикселей, пропорции от 1:6 до 6:1")


def _grid(w, h):
    scale = min(max(1, 256 / min(w, h)), math.sqrt(_REFERENCE_PIXELS / (w*h)))
    x, y = (max(256, int(v * scale) // 32 * 32) for v in (w, h))
    return min(x, y * 6), min(y, x * 6)


def dimensions(path):
    return _grid(*_source_size(path))


def build_graph(template, prompt, width, height, seed, magic, references, editing,
                *, mode="local", strength=1.0, mask=None, magic_seed=None, output_size=None,
                full_decode=False):
    wf = comfy.apply_inputs(template, {
        "Промпт.value": prompt, "Ширина.value": width, "Высота.value": height,
        "Magic Prompt: включить.value": magic,
        "Magic Prompt: переписать промпт.seed": seed if magic_seed is None else magic_seed,
        "Сид.noise_seed": seed, "Сохранить картинку.filename_prefix": "images/era-ideogram46",
    })
    # Small independent VAE tiles shift the tone of flat backgrounds. Decode the
    # full frame first, even for UHD. ComfyUI can retry on an actual OOM.
    decoder = wf["18"]
    if full_decode and decoder["class_type"] == "VAEDecodeTiled":
        decoder["class_type"] = "VAEDecode"
        for field in ("tile_size", "overlap", "temporal_size", "temporal_overlap"):
            decoder["inputs"].pop(field, None)
    elif not full_decode and width * height > _REFERENCE_PIXELS:
        # Preserve the public graph builder contract for Forge and older callers.
        decoder["class_type"] = "VAEDecodeTiled"
        decoder["inputs"].update(tile_size=512, overlap=64, temporal_size=64, temporal_overlap=8)
    if not editing and output_size and output_size != (width, height):
        w, h = output_size
        region = dict(width=w, height=h, x=(width - w) // 2, y=(height - h) // 2)
        wf["trim"] = dict(class_type="ImageCropV2", inputs=dict(image=["18", 0], crop_region=region))
        wf["19"]["inputs"]["images"] = ["trim", 0]
    if not references:
        return wf

    # Both the VLM and the diffusion model must receive the same references in
    # the same order. Their dynamic inputs start at different indices.
    latent = {"positive": ["9", 0], "vae": ["3", 0], "resolution": "keep resolution"}
    for index, (filename, (w, h)) in enumerate(references):
        load, scaled = f"load{index}", f"scale{index}"
        wf[load] = dict(class_type="LoadImage", inputs=dict(image=filename))
        wf[scaled] = dict(class_type="ImageScale", inputs=dict(
            image=[load, 0], width=w, height=h, upscale_method="lanczos", crop="disabled"))
        latent[f"images.image{index}"] = [scaled, 0]
        wf["7"]["inputs"][f"images.image{index+1}"] = [scaled, 0]
    wf["refs"] = dict(class_type="ReferenceMultiLatent", inputs=latent)
    wf["16"]["inputs"]["conditioning"] = ["refs", 0]
    if editing:
        wf["17"]["inputs"]["latent_image"] = ["refs", 2]
        start = sample_start(strength)
        if start:
            wf["encode_source"] = dict(class_type="VAEEncode", inputs=dict(
                pixels=["scale0", 0], vae=["3", 0]))
            wf["split"] = dict(class_type="SplitSigmas", inputs=dict(sigmas=["13", 0], step=start))
            wf["17"]["inputs"].update(latent_image=["encode_source", 0], sigmas=["split", 1])
        # Snapback silently skips an edit when its size differs from the original
        # by more than the 32 px grid rounding. Restore the canvas *after* decoding
        # so even a larger source keeps its unedited pixels at native resolution.
        wf["canvas"] = dict(class_type="GetImageSize", inputs=dict(image=["load0", 0]))
        wf["restore"] = dict(class_type="ImageScale", inputs=dict(
            image=["18", 0], width=["canvas", 0], height=["canvas", 1],
            upscale_method="bicubic", crop="disabled"))
        final = "restore"
        if mask:
            wf["mask"] = dict(class_type="LoadImageMask", inputs=dict(image=mask, channel="red"))
            wf["masked"] = dict(class_type="ImageCompositeMasked", inputs=dict(
                destination=["load0", 0], source=["restore", 0], mask=["mask", 0],
                x=0, y=0, resize_source=False))
            final = "masked"
        elif mode == "local":
            wf["snap"] = dict(class_type="Ideogram46Snapback", inputs=dict(
                image=["restore", 0], reference=["load0", 0], change_threshold=15.0,
                blur=8.0, feather=60.0, shade_match=True))
            final = "snap"
        wf["19"]["inputs"]["images"] = [final, 0]
    return wf
