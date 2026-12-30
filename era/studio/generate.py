"""Генераторы видео, картинок, музыки, песни и звуковых эффектов через студию.

Каждая функция: проверка аргументов → слот на видеокарту (через прослойку
_gpu_slot, тесты подменяют её целиком) → сессия с ComfyUI → запуск воркфлоу →
результат ровно с запрошенным именем out и файл-сопроводитель
<имя-без-расширения>.gen.json. Сопроводитель — тот же словарь, что возвращает
функция, плюс исходные данные: происхождение файла (промпт и сид для повтора)
и пометка «Сгенерировано ИИ» с лицензией для карточки без участия модели.

Промпты моделей — на английском (это ограничение моделей, не Эры). Тексты
возврата и ошибок — по-русски, для владельца.
"""
from __future__ import annotations

import json
import random
import tempfile
import time
from contextlib import contextmanager
from datetime import datetime
from pathlib import Path
from typing import Callable

import era.studio as _studio
from era import runtime
from . import assets, comfy, ideogram
from .comfy import ComfyError
from .h3 import video as video

IDEOGRAM = "Ideogram 4.6 dev"
SIZES = {key: sizes[0] for key, sizes in ideogram.FORMATS.items()}
SIZES["wide2k"] = ideogram.canvas("wide2k")

# Потребность в видеопамяти в МиБ сверх уже занятой рабочим столом.
NEED_MIB = {
    "video": 14500,         # H3 Turbo, VID-02. Часть весов остаётся в ОЗУ.
    "ideogram": 14000,
    "image": 10500,          # FLUX 3 Klein, текст-в-картинку
    "edit": 12000,           # FLUX 3 Klein, правка по 1–2 картинкам
    "edit precise": 14000,   # Qwen-Edit 2511, 20 шагов — карта целиком
    "music": 14800,          # ACE-Step 1.5 — самая тяжёлая: пик ~14,5 ГиБ и на 20 с, и на 120 с, карта целиком
    "song": 8300,            # ACE Music V1 Flash
    "sfx": 1500,             # Stable Audio 3 small — замер 1447: единственная, что помещается
                             # рядом с загруженной моделью Strata (свободно ~2,4–2,7 ГБ)
}

_TIMEOUT_PRECISE_S = 900  # precise-правка: 2–4 минуты генерации + загрузка весов
_TEXT_LIMIT = 2000        # потолок промпта/инструкции/описания (§4 спеки)

# Границы длительности по карточкам моделей: ACE-Step 1.5 — от 10 с до 10 минут,
# ACE-Music — максимум 600 с, Stable Audio 3 small-sfx — от 2 до 120 с.
_SECONDS = {"music": (10, 600), "song": (10, 600), "sfx": (2, 120)}

# Сверяйте условия использования с лицензией конкретной модели.
_LICENSES = {
    "ideogram": {"id": "ideogram-4.6-non-commercial",
                 "file": "models/images/Ideogram-4.6-dev/model_licenses/LICENSE-IDEOGRAM-4-6-NON-COMMERCIAL"},
    "flux": {"id": "flux-kommunity",
             "required": ["пометка «создано с помощью ИИ» на публикуемых материалах",
                          "выручка до 5 млн долларов в год"]},
    "qwen": {"id": "apache-2.0", "required": []},
    "mit": {"id": "mit", "required": []},
    "ace-music": {"id": "ace-music-community",
                  "required": ["подпись «ACE Music» в интерфейсе продукта (со ссылкой acemusic.ai)",
                               "выручка до 500 тысяч долларов в год"]},
    "stability": {"id": "stability-community",
                  "required": ["подпись «Powered by Stability AI» в интерфейсе или документации",
                               "для коммерции — разовая регистрация на stability.ai/community-license",
                               "выручка до 1 млн долларов в год"]},
}


def _gpu_slot(name: str, need_mib: int):
    """Единая прослойка к слоту видеокарты: тесты подменяют её целиком, поэтому
    ни один генератор не зависит от деталей era.studio.gpu."""
    from era.studio import gpu
    return gpu.slot(name, need_mib)


# --------------------------------------------------------------- проверка ввода
def _text(value, what: str, *, allow_empty: bool = False) -> str:
    if not isinstance(value, str):
        raise ValueError(f"{what} должен быть строкой, пришло {type(value).__name__}")
    value = value.strip()
    if not value and not allow_empty:
        raise ValueError(f"{what} пуст — опиши, что нужно сгенерировать")
    if len(value) > _TEXT_LIMIT:
        raise ValueError(f"{what} длиннее {_TEXT_LIMIT} знаков ({len(value)}) — сократи")
    return value


def _lyrics(value) -> str:
    if not isinstance(value, str):
        raise ValueError(f"текст песни должен быть строкой, пришло {type(value).__name__}")
    return value


def _seconds(value, kind: str) -> float:
    lo, hi = _SECONDS[kind]
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ValueError(f"длительность ({kind}) — число секунд, пришло {value!r}")
    if not lo <= value <= hi:
        raise ValueError(f"длительность {value:g} с — вне пределов модели {kind} "
                         f"(можно от {lo} до {hi} с)")
    return float(value)


def _seed(value) -> int:
    if value is None:
        return random.randint(0, 2**64 - 1)  # ComfyUI принимает 64-битный сид
    if isinstance(value, bool) or not isinstance(value, int):
        raise ValueError(f"seed — целое число, пришло {value!r}")
    return value


def _timeout() -> int:
    """Потолок одной генерации из настроек студии (по умолчанию 300 с)."""
    return int(_studio.settings().get("timeout_s") or 300)


# ------------------------------------------------------------------ исполнение
def _workflow(rel: str) -> dict:
    """Снимок воркфлоу из era/studio/workflows (формат API)."""
    path = Path(__file__).resolve().parent / "workflows" / rel
    if not path.is_file():
        raise _studio.StudioError(
            f"нет копии воркфлоу {rel} — обнови снимки: python -m era.studio.sync_workflows")
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except ValueError as err:
        raise _studio.StudioError(f"копия воркфлоу {path} не читается: {err}") from None


def _move_results(saved: list[Path], out: Path) -> list[str]:
    """Первый файл — ровно в запрошенное имя out; лишние (наш пакет всегда из одного) — рядом."""
    files = []
    for i, src in enumerate(saved):
        dst = out if i == 0 else out.with_name(f"{out.stem}-{i + 1}{out.suffix}")
        assets.publish(src, dst)
        files.append(str(dst))
    return files


def _result(out: Path, files: list[str], started: float, *, kind: str, model: str,
            notice: str, license_: dict, seed: int | None, originals: dict) -> dict:
    """Итоговый словарь владельцу и рядом сопроводитель <имя>.gen.json."""
    result = {
        "path": str(out),
        "files": files,
        "seconds": round(time.time() - started, 1),
        "model": model,
        "notice": notice,
        "license": license_,
    }
    if seed is not None:
        result["seed"] = seed
    sidecar = {"kind": kind, "made": datetime.now().isoformat(timespec="seconds"),
               "seed": seed, **originals, **result}
    receipt = assets.receipt(out, sidecar)
    result.update(sha256=receipt["sha256"], bytes=receipt["bytes"])
    return result


def _run(build: Callable[[], dict], out: Path, *, name: str, need_mib: int,
         timeout_s: int, kind: str, model: str, notice: str, license_: dict,
         seed: int | None, originals: dict) -> dict:
    """Слот на карту → сессия с сервером → воркфлоу (build уже внутри сессии,
    чтобы картинки грузились на поднятый сервер) → файл по имени out."""
    out = Path(out)
    if not out.name or out.name in (".", ".."):
        raise ValueError(f"out должен быть путём к файлу, а не папкой: {out}")
    if out.exists() and out.is_dir():
        raise ValueError(f"out указывает на существующую папку: {out}")
    if not assets.vacant(out):
        raise ValueError(f"Это имя уже занято. Сохрани новый вариант отдельно от {out.name}")
    out.parent.mkdir(parents=True, exist_ok=True)
    started = time.time()
    with _gpu_slot(name, need_mib):
        with comfy.session():
            wf = build()
            with tempfile.TemporaryDirectory(prefix="era-studio-", dir=out.parent) as tmp:
                saved = comfy.run(wf, Path(tmp), timeout_s=timeout_s)
                if not saved:
                    raise ComfyError("сервер не вернул файлов результата")
                if kind in ("music", "song", "sfx"):
                    from .audio_quality import measure
                    try:
                        originals["audio_check"] = measure(saved[0], requested=originals.get("duration"),
                                                           kind=kind)
                    except runtime.Cancelled:
                        raise
                    except (ValueError, OSError, RuntimeError) as exc:
                        raise ComfyError(f"Проверка звука не пройдена: {exc}") from exc
                runtime.checkpoint()
                files = _move_results(saved, out)
                result = _result(out, files, started, kind=kind, model=model, notice=notice,
                                 license_=license_, seed=seed, originals=originals)
    result["seconds"] = round(time.time() - started, 1)
    if "audio_check" in originals:
        result["audio_check"] = originals["audio_check"]
    return result


# ------------------------------------------------------------------ картинки
@contextmanager
def image_batch(engine="ideogram"):
    """One reservation for all variants. Free Comfy before restoring the chat model."""
    with _gpu_slot("image_gen", NEED_MIB["ideogram" if engine == "ideogram" else "image"]):
        with comfy.session():
            yield


def _image_refs(reference):
    if reference is None:
        return []
    refs = list(reference) if isinstance(reference, (tuple, list)) else [reference]
    if len(refs) > 3:
        raise ValueError("Допускается до трёх образцов")
    return refs


def _ideogram(prompt, out, *, size, seed, name, refs=(), editing=False, magic=None,
              quality=None, width=None, height=None, mode="local", strength=None, mask=None,
              magic_seed=None):
    """Choose a canvas for a scene, or restore the exact input canvas after editing."""
    igo = ideogram
    if not 0 <= seed < 2**64 or (magic_seed is not None and not 0 <= _seed(magic_seed) < 2**64):
        raise ValueError("Сид должен быть от 0 до 2⁶⁴−1")
    if mode not in ("local", "restyle", "variation"):
        raise ValueError("Режим правки — local, restyle или variation")
    if strength is None:
        strength = 0.75 if mode == "variation" else 1.0
    start = igo.sample_start(strength)
    refs = [Path(p) for p in refs]
    mask = Path(mask) if mask is not None else None
    if any(p.resolve() == Path(out).resolve() for p in refs + ([mask] if mask else [])):
        raise ValueError("Файл результата должен отличаться от исходника, маски и образцов")
    original_sizes = [igo._source_size(p) for p in refs]
    grids = [igo._grid(*dims) for dims in original_sizes]
    if mask and (not editing or igo._source_size(mask) != original_sizes[0]):
        raise ValueError("Маска для правки должна совпадать по размеру с оригиналом")
    custom_size = width is not None or height is not None
    final_w, final_h = original_sizes[0] if editing else igo.canvas(size, quality, width, height)
    width, height = grids[0] if editing else igo.render_size(final_w, final_h)
    # Rewriting a multi-image instruction can drop a character's defining features.
    simple_edit = editing and mode == "local" and len(refs) == 1 and not mask
    auto_magic = magic is None
    magic = igo.use_magic(prompt, magic, editing=simple_edit, references=bool(refs))
    rewrite_seed = seed if magic_seed is None else magic_seed

    def build():
        return igo.build_graph(
            _workflow("images/ideogram46_t2i_api.json"), prompt, width, height, seed, magic,
            [(comfy.upload(p), grid) for p, grid in zip(refs, grids)], editing, mode=mode,
            strength=strength, mask=comfy.upload(mask) if mask else None, magic_seed=rewrite_seed,
            output_size=(final_w, final_h), full_decode=True)

    settings = dict(size="custom" if custom_size else size, width=final_w, height=final_h,
                    render_width=width, render_height=height,
                    steps=igo.STEPS, effective_steps=igo.STEPS - start, sampler="euler",
                    quality=quality, magic=magic, magic_seed=rewrite_seed if magic else None,
                    mode=mode if editing else ("reference" if refs else "text"),
                    snapback=editing and mode == "local" and not mask,
                    strength=strength if editing else None, mask=mask.name if mask else None,
                    references=[p.name for p in refs])

    def render():
        from era import media_terms
        origins = media_terms.combine(["ideogram46"], *(media_terms.read(p, assets.digest(p)) for p in refs))
        return _run(build, Path(out), name=name or ("image_edit" if editing else "image_gen"),
                    need_mib=NEED_MIB["ideogram"],
                    timeout_s=max(900 if width * height > igo._REFERENCE_PIXELS else 600, _timeout()),
                    kind="edit" if editing else "image", model=IDEOGRAM,
                    notice="Сгенерировано ИИ: "+IDEOGRAM, license_=_LICENSES["ideogram"], seed=seed,
                    originals=dict(prompt=prompt, origins=origins, **settings)) | {"settings": settings}

    try:
        return render()
    except ComfyError as exc:
        # This error is raised before sampling. Do not retry cancellation, timeout,
        # VRAM errors or an explicitly requested rewrite.
        if not (auto_magic and magic and "magic prompt returned no valid JSON" in str(exc)):
            raise
        magic = False
        settings.update(magic=False, magic_seed=None, magic_fallback="invalid_json")
        return render()


def _flux_canvas(size, quality, width, height, reference, magic, magic_seed):
    if reference is not None or magic or magic_seed is not None:
        raise ValueError("Для нового кадра с образцом используй Ideogram")
    width, height = ideogram.canvas(size, quality, width, height)
    if ideogram.render_size(width, height) != (width, height):
        raise ValueError("Для FLUX нужны стороны, кратные 16. Для точного размера используй Ideogram")
    if width * height > 2048 * 1152:
        raise ValueError("Для UHD выбери Ideogram")
    return width, height


def image(prompt, out, *, negative="", size="square", seed=None, name=None,
          engine="ideogram", reference=None, magic=None, magic_seed=None, quality=None,
          width=None, height=None, layout=None) -> dict:
    """Create a new composition. FLUX is retained for explicit legacy calls only."""
    prompt = _text(prompt, "промпт")
    negative = _text(negative, "негативный промпт", allow_empty=True)
    if layout is not None:
        if engine != "ideogram" or reference is not None or magic or negative:
            raise ValueError("layout используется для Ideogram без образца, negative и Magic Prompt")
        prompt = ideogram.caption(prompt, layout)
        magic = False
    seed = _seed(seed)
    if engine == "ideogram":
        if negative:
            prompt = _text(prompt + " Exclude: " + negative, "промпт")
        refs = _image_refs(reference)
        if magic is None and quality is None and width is None and height is None:
            # Keep the previous defaults for video, except for exact text and palettes.
            magic = bool(refs) and ideogram.use_magic(prompt, None, editing=True)
        return _ideogram(prompt, out, size=size, seed=seed, name=name, refs=refs,
                         magic=magic, quality=quality, width=width, height=height, magic_seed=magic_seed)
    if engine != "flux":
        raise ValueError("Для генерации выбери ideogram или flux")
    width, height = _flux_canvas(size, quality, width, height, reference, magic, magic_seed)
    inputs = {"Промпт": prompt,
              "Негативный промпт": negative,
              "Размер кадра.width": width,
              "Размер кадра.height": height,
              "Шаги и сид.seed": seed}

    def build() -> dict:
        return comfy.apply_inputs(_workflow("images/flux3_klein_t2i_api.json"), inputs)

    return _run(build, Path(out), name=name or "image_gen", need_mib=NEED_MIB["image"],
                timeout_s=_timeout(), kind="image", model="FLUX 3 Klein",
                notice="Сгенерировано ИИ: FLUX 3 Klein", license_=_LICENSES["flux"],
                seed=seed, originals={"prompt": prompt,"size":size,"width":width,"height":height,
                                      "sampler":"er_sde","steps":16,"cfg":1.0})


def _edit_workflow(engine, refs, mode, strength, mask, magic, magic_seed):
    if len(refs) > 1 or mode != "local" or strength is not None or mask or magic or magic_seed is not None:
        raise ValueError("Эти параметры правки поддерживает только Ideogram")
    if engine == "qwen":
        return "images/qwen_edit_2511_api.json" if refs else "images/qwen_edit_2511_noref_api.json"
    if engine == "flux":
        return "images/flux3_klein_edit_multi_api.json" if refs else "images/flux3_klein_edit_api.json"
    raise ValueError("Неизвестный движок правки")


def edit(source, instruction, out, *, reference=None, precise=False,
         seed=None, name=None, engine="ideogram", magic=None, mode="local",
         strength=None, mask=None, magic_seed=None) -> dict:
    """Правка картинки по инструкции. По умолчанию Ideogram 4.6.

    Быстрая правка — FLUX 3 Klein (секунды); precise=True — Qwen-Image-Edit 2511
    (2–4 минуты, «хирургические» правки и консистентность героя). reference —
    вторая картинка (материал, стиль, персонаж).
    """
    instruction = _text(instruction, "инструкция")
    source = Path(source)
    if not source.is_file():
        raise ValueError(f"файл-источник не найден: {source}")
    refs = [Path(p) for p in _image_refs(reference)]
    for path in refs:
        if not path.is_file():
            raise ValueError(f"файл-референс не найден: {path}")
    if any(p.resolve() == Path(out).resolve() for p in [source, *refs]):
        raise ValueError("Сохрани правку отдельно от исходных файлов")
    seed = _seed(seed)
    if not precise and engine == "ideogram":
        return _ideogram(instruction, out, size="source", seed=seed, name=name,
                         refs=[source, *refs], editing=True, magic=magic, mode=mode,
                         strength=strength, mask=mask, magic_seed=magic_seed)
    if not precise and engine == "qwen":
        raise ValueError("Для Qwen нужна точная правка")
    rel = _edit_workflow("qwen" if precise else engine, refs, mode, strength, mask, magic, magic_seed)
    reference = refs[0] if refs else None
    if precise:
        image_inputs = [("Картинка-источник.image", source)]
        if reference is not None:
            image_inputs.append(("Картинка-референс.image", reference))
        other = {"Инструкция (что сделать)": instruction,
                 "Шаги, CFG и сид.seed": seed,
                 # шаблон с референсом — на 40 шагов; 20 дают тот же результат вдвое быстрее (IMG-03)
                 "Шаги, CFG и сид.steps": 20}
        need, model = NEED_MIB["edit precise"], "Qwen-Image-Edit 2511"
        notice, license_id = "Сгенерировано ИИ: Qwen-Image-Edit 2511", "qwen"
        timeout_s = _TIMEOUT_PRECISE_S
    else:
        image_inputs = [("Картинка-1.image" if reference else "Картинка-источник.image", source)]
        if reference is not None:
            image_inputs.append(("Картинка-2.image", reference))
        other = {"Инструкция (что сделать)": instruction, "Шаги и сид.seed": seed}
        need, model = NEED_MIB["edit"], "FLUX 3 Klein"
        notice, license_id = "Сгенерировано ИИ: FLUX 3 Klein", "flux"
        timeout_s = _timeout()

    def build() -> dict:
        applied = dict(other)
        for key, path in image_inputs:
            # имена era-<hex8><расширение> — ASCII и уникальные, как требует comfy.upload
            applied[key] = comfy.upload(path)
        return comfy.apply_inputs(_workflow(rel), applied)

    return _run(build, Path(out), name=name or "image_edit", need_mib=need,
                timeout_s=timeout_s, kind="edit", model=model, notice=notice,
                license_=_LICENSES[license_id], seed=seed,
                originals={"instruction": instruction, "source": source.name,
                           "reference": reference.name if reference else None})


# --------------------------------------------------------------------- звук
def _headroom(graph: dict, gain_db=-6) -> dict:
    """Attenuate floating point samples before FLAC encoding, never after clipping."""
    encoder, = (n["inputs"] for n in graph.values() if n["class_type"].startswith("SaveAudio"))
    graph["level"] = dict(class_type="AudioAdjustVolume", inputs=dict(audio=encoder["audio"],
                                                                     volume=gain_db))
    encoder["audio"] = ["level", 0]
    return graph


def music(prompt, out, *, seconds=30, lyrics="", seed=None, name=None,
          bpm=None, keyscale=None, timesignature=None, language=None, full_span=True) -> dict:
    """Фоновая музыка или трек — ACE-Step 1.5 (MUS-01). Промпт — теги стиля
    по-английски; lyrics пустые = инструментал, с метками [Verse]/[Chorus] — песня.
    Оговорка модели: на коротких формах музыка может закончиться раньше —
    хвост добивается тишиной, лупы подрезать по факту."""
    prompt = _text(prompt, "промпт (теги стиля)")
    seconds = _seconds(seconds, "music")
    lyrics = _lyrics(lyrics)
    seed = _seed(seed)
    if not 0 <= seed < 2**64:
        raise ValueError("seed вне диапазона ACE-Step")
    from .ace import controls
    settings = controls(prompt, lyrics=lyrics, bpm=bpm, keyscale=keyscale,
                        timesignature=timesignature, language=language)
    if type(full_span) is not bool:
        raise ValueError("full_span — логическое значение")
    instrumental = not lyrics.strip()
    tags = prompt
    if instrumental and full_span:
        tags = f"Continuous music throughout all {seconds:g} seconds with final resolution at the end. " + prompt
    inputs = {"Теги и параметры песни.tags": tags,
              "Теги и параметры песни.lyrics": "[Instrumental]" if instrumental else lyrics,
              "Теги и параметры песни.duration": seconds,
              "Теги и параметры песни.seed": seed,
              "Длительность (секунды).seconds": seconds,  # одни и те же секунды в двух узлах
              "Шаги и сид.seed": seed}  # без своего сида шаблон даёт одну и ту же музыку

    inputs.update({f"Теги и параметры песни.{k}": value for k, value in settings.items()})

    def build() -> dict:
        return _headroom(comfy.apply_inputs(_workflow("music/ace_step_15_api.json"), inputs))

    # замер: 20 с трека — 20 с, 120 с — 176 с; потолок растёт с длиной
    return _run(build, Path(out), name=name or "music_gen", need_mib=NEED_MIB["music"],
                timeout_s=max(_timeout(), int(120 + 1.6 * seconds)), kind="music",
                model="ACE-Step 1.5", notice="Сгенерировано ИИ: ACE-Step 1.5",
                license_=_LICENSES["mit"], seed=seed,
                originals={"prompt": prompt, "duration": seconds, "lyrics": lyrics,
                           "settings": settings, "gain_db": -6, "instrumental": instrumental,
                           "full_span": full_span, "tags": tags}) | {"settings": settings}


def song(description, out, *, lyrics="", seconds=120, seed=None, name=None) -> dict:
    """Песня с вокалом по описанию — ACE Music V1 Flash (MUS-02). Описание —
    по-английски (жанр, голос, структура); lyrics можно по-русски, с метками
    [Verse]/[Chorus]. Длительность — максимум: песня может кончиться раньше,
    с коротким тихим хвостом."""
    description = _text(description, "описание песни")
    seconds = _seconds(seconds, "song")
    lyrics = _lyrics(lyrics)
    seed = _seed(seed)
    inputs = {"Описание песни.caption": description,
              "Описание песни.lyrics": lyrics,
              "Описание песни.duration": seconds,
              "Описание песни.seed": seed,
              "Шаги и сид.seed": seed}

    def build() -> dict:
        return comfy.apply_inputs(_workflow("music/ace_music_flash_api.json"), inputs)

    # замер: 60 с песни — 23 с; потолок растёт с длиной
    return _run(build, Path(out), name=name or "song_gen", need_mib=NEED_MIB["song"],
                timeout_s=max(_timeout(), int(90 + 1.2 * seconds)), kind="song",
                model="ACE Music V1 Flash",
                notice="Сгенерировано ИИ: ACE Music V1 Flash · ACE Music",
                license_=_LICENSES["ace-music"], seed=seed,
                originals={"prompt": description, "duration": seconds, "lyrics": lyrics})


def sfx(prompt, out, *, seconds=4, seed=None, name=None) -> dict:
    """Звуковой эффект или атмосфера — Stable Audio 3 small (AUD-01).
    Промпт — английское описание звука: источник, материал, движение, характер."""
    prompt = _text(prompt, "промпт")
    seconds = _seconds(seconds, "sfx")
    seed = _seed(seed)
    if not 0 <= seed < 2**64:
        raise ValueError("Сид должен быть от 0 до 2⁶⁴−1")
    # The installed post-trained small-sfx needs 8/1. The 50/7 preset belongs
    # to the base checkpoint. Override the local snapshot even after re-sync.
    settings = dict(steps=8, cfg=1.0, sampler_name="lcm", scheduler="simple")
    inputs = {"Промпт": prompt, "Длительность (секунды).seconds": seconds,
              "Шаги и сид.seed": seed, **{"Шаги и сид." + k: v for k, v in settings.items()}}

    def build() -> dict:
        return _headroom(comfy.apply_inputs(_workflow("audio/stable_audio_3_api.json"), inputs))

    return _run(build, Path(out), name=name or "sfx_gen", need_mib=NEED_MIB["sfx"],
                timeout_s=_timeout(), kind="sfx", model="Stable Audio 3 small",
                notice="Сгенерировано ИИ: Stable Audio 3 · Powered by Stability AI",
                license_=_LICENSES["stability"], seed=seed,
                originals={"prompt": prompt, "duration": seconds, "settings": settings, "gain_db": -6})
