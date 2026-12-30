"""Озвучка текста клонированным голосом (Qwen3-TTS) — тонкий клиент студии.

Эра сама модель не грузит: задание уходит файлом в свой сценарий-исполнитель
voice_job.py, тот работает в среде студии (torch + qwen_tts) и пишет wav.
Свой исполнитель вместо студийного tts_generate.py: тот генерирует первое
предложение дважды (замер «время до первой фразы») и меряет nvidia-smi —
озвучке Эры это не нужно. Базовые модели умеют только клонирование, поэтому
нужен образец 3–12 секунд чистой речи и его точная расшифровка — из галереи
студии (voices/gallery.json) или своего файла.

Потребность видеокарты по замерам: 4900 МиБ (1.7B) или 2700 МиБ (0.6B) — через
очередь gpu.slot; с загруженной языковой моделью 0.6B помещается параллельно.
"""
from __future__ import annotations

import json
import os
import re
import subprocess
import tempfile
from contextlib import ExitStack
from datetime import datetime
from pathlib import Path

from era import runtime
from . import assets

# (папка модели в models\voice, потребность МиБ) и имя для людей — замеры калибровки
_MODELS = {"1.7b": ("Qwen3-TTS-1.7B-Base", 4900), "0.6b": ("Qwen3-TTS-0.6B-Base", 2700)}
# языки модели — ключи codec_language_id её config.json; имена и коды приводим к ним
_LANGS = ("chinese", "english", "german", "italian", "portuguese", "spanish", "japanese",
          "korean", "french", "russian")
_LANG_CODES = {"zh": "chinese", "cn": "chinese", "en": "english", "de": "german", "it": "italian",
               "pt": "portuguese", "es": "spanish", "ja": "japanese", "ko": "korean",
               "fr": "french", "ru": "russian"}


def language(value) -> str:
    """Язык речи для модели: имя («russian», «English») или код («ru», «en-US»).

    Модель знает только десять языков и с другим падает после загрузки весов:
    в живом прогоне модель Эры передала «ru» — озвучка сорвалась, а повтор
    с «russian» прошёл. Проверяем здесь, до видеокарты."""
    raw = str(value or "").strip().lower()
    if not raw:
        return "russian"
    name = _LANG_CODES.get(re.split(r"[-_]", raw)[0], raw)
    if name not in _LANGS:
        raise ValueError(f"lang={value!r}: модель озвучки знает только "
                         f"{', '.join(_LANGS)} (можно кодом: ru, en, zh …)")
    return name
_TITLES = {"1.7b": "Qwen3-TTS 1.7B", "0.6b": "Qwen3-TTS 0.6B"}
_TEXT_MAX = 3000                 # знаков на вызов: дольше — делить на части
_REF_MIN_S, _REF_MAX_S = 3.0, 12.0  # границы образца голоса (требование модели)
_SAMPLE_RATE = 24000             # частота итогового wav
_TIMEOUT_PER_CHAR = 0.25         # секунд на знак текста (живой замер 13.12.2026: 150 знаков ≈ 49 с
                                 # вместе с загрузкой модели; запас лишним не бывает — таймаут рвёт озвучку)
_TIMEOUT_BASE = 60.0             # запас на загрузку модели с диска
_TIMEOUT_MAX = 1800.0            # потолок одного вызова


def _kill_tree(proc: subprocess.Popen) -> None:
    """Остановить процесс озвучки вместе с детьми: python.exe среды — запускалка,
    настоящий интерпретатор (он один держит модель на карте) работает её ребёнком."""
    import psutil

    try:
        parent = psutil.Process(proc.pid)
        for child in parent.children(recursive=True):
            child.kill()
        parent.kill()
    except psutil.NoSuchProcess:
        proc.kill()


def _gpu_slot(name: str, need_mib: int):
    """Единая точка входа в очередь на видеокарту — в тестах подменяется."""
    from era.studio import gpu

    return gpu.slot(name, need_mib)


def _studio():
    from era import studio

    return studio


def _root() -> Path:
    return _studio().root()


def _gallery_path() -> Path:
    return _root() / "voices" / "gallery.json"


def _venv_python() -> Path:
    """Интерпретатор среды озвучки (runtime — ссылка на C:\\hyperai-runtime)."""
    return _root() / "runtime" / "venvs" / "voice" / "Scripts" / "python.exe"


def _job_script() -> Path:
    """Свой сценарий-исполнитель — рядом с этим модулем, Эру он не импортирует."""
    return Path(__file__).with_name("voice_job.py")


def _timeout_s(chars: int) -> float:
    """Таймаут вызова: загрузка модели + ~0,12 с на знак, с потолком."""
    return min(_TIMEOUT_BASE + _TIMEOUT_PER_CHAR * chars, _TIMEOUT_MAX)


def voices() -> list[dict]:
    """Галерея голосов студии; файла нет — галереи нет (голоса только свои)."""
    path = _gallery_path()
    try:
        raw = path.read_text(encoding="utf-8")
    except FileNotFoundError:
        return []
    except OSError as e:
        raise _studio().StudioError(f"Не читается галерея голосов {path}: {e}") from e
    try:
        gallery = json.loads(raw)
    except json.JSONDecodeError as e:
        raise _studio().StudioError(
            f"Галерея голосов {path} повреждена (ошибка JSON: {e}) — "
            "исправь файл по образцу из voices/README.md") from e
    if not isinstance(gallery, list):
        raise _studio().StudioError(
            f"Галерея голосов {path} должна быть списком записей, "
            f"а не {type(gallery).__name__}")
    return [row for row in gallery if isinstance(row, dict)]


def _ref_audio_duration(path: Path) -> float:
    import soundfile as sf

    return float(sf.info(str(path)).duration)


def default_narrator() -> str:
    from era import config
    return str(config.load()["studio"].get("narrator") or "muzhskoj-2").strip()


def utterance(text, lang="russian", *, verbatim=False):
    """Prepare the spoken form only. The transcript and title text stay intact."""
    if type(verbatim) is not bool:
        raise ValueError("Для verbatim нужно логическое значение.")
    if not isinstance(text,str) or not text.strip():
        raise ValueError("Каждая реплика должна быть непустой строкой.")
    text = text.strip()
    if not verbatim and language(lang) == "russian":
        from era.spoken import prepare
        text = prepare(text)
        if not text:
            raise ValueError("После подготовки русской речи не осталось слов. Проверь язык и текст.")
    return text


def voice(text: str, out: Path, *, voice: str | None = None, model: str = "1.7b",
          lang: str = "russian", reference: Path | None = None,
          reference_text: str = "") -> dict:
    """Озвучить текст (1–3000 знаков) клонированным голосом, записать wav 24 кГц.

    Голос — запись галереи по id (ref_audio разворачивается от корня студии);
    reference + reference_text (только вместе) подменяют галерею своим образцом.
    Рядом с out появляется <имя>.gen.json — происхождение файла для пометки
    «Сгенерировано ИИ». Бросает StudioBusy, если видеокарта не дождалась очереди.
    """
    return voice_batch([(text, out)], voice=voice, model=model, lang=lang,
                       reference=reference, reference_text=reference_text)[0]


def voice_batch(items, *, voice=None, model="1.7b", lang="russian",
                reference=None, reference_text="") -> list[dict]:
    """Один процесс и одна загрузка весов для всех фраз диктора."""
    studio = _studio()
    items = [(str(text).strip(), Path(out).absolute()) for text, out in items]
    if not items:
        return []
    for text, out in items:
        if not 1 <= len(text) <= _TEXT_MAX:
            raise ValueError(f"Текст озвучки — от 1 до {_TEXT_MAX} знаков на вызов, "
                             f"сейчас {len(text)}: раздели на части")
    chars = sum(len(text) for text, _ in items)
    timeout = _timeout_s(chars) + 10 * (len(items) - 1)
    if model not in _MODELS:
        raise ValueError(f"Неизвестная модель «{model}» — доступны: {', '.join(_MODELS)}")
    lang = language(lang)
    if reference is None and reference_text:
        raise ValueError("reference_text без reference: образец и расшифровка "
                         "передаются только вместе")
    if reference is not None and not str(reference_text).strip():
        raise ValueError("К образцу голоса нужна точная расшифровка: передай "
                         "reference и reference_text вместе")

    model_dir, need_mib = _MODELS[model]
    if reference is not None:
        ref_audio = Path(reference).absolute()
        ref_text = str(reference_text).strip()
        label, source = "свой образец", None
    else:
        voice = voice or default_narrator()
        entry = next((r for r in voices() if r.get("id") == voice), None)
        if entry is None:
            known = ", ".join(str(r.get("id")) for r in voices()) or "галерея пуста"
            raise studio.StudioError(
                f"Голоса «{voice}» нет в галереи студии ({_gallery_path()}). "
                f"Доступны: {known}")
        # ref_audio в gallery.json относительный — от корня студии
        ref_audio = _root() / str(entry.get("ref_audio") or "")
        ref_text = str(entry.get("ref_text") or "").strip()
        label, source = str(voice), entry.get("source")

    if not ref_audio.is_file():
        raise studio.StudioError(f"Образец голоса не найден: {ref_audio}")
    if not ref_text:
        raise studio.StudioError(
            f"У образца {ref_audio.name} нет расшифровки — клонирование без "
            "точного текста образца не работает")
    seconds_ref = _ref_audio_duration(ref_audio)
    if not _REF_MIN_S <= seconds_ref <= _REF_MAX_S:
        raise ValueError(f"Образец голоса длится {seconds_ref:.1f} с, а нужен "
                         f"{_REF_MIN_S:.0f}–{_REF_MAX_S:.0f} с чистой речи без шума")

    python_exe, job_script = _venv_python(), _job_script()
    if not python_exe.is_file():
        raise studio.StudioError(f"Среда озвучки не найдена: {python_exe} — "
                                 "проверь установку студии и studio.root в config.yaml")
    if not job_script.is_file():
        raise studio.StudioError(f"Сценарий-исполнитель озвучки не найден: {job_script}")

    if len({out.with_suffix(".gen.json").resolve() for _, out in items}) != len(items):
        raise ValueError("Каждой реплике нужен свой файл")
    for _, out in items:
        if not assets.vacant(out):
            raise ValueError(f"Файл уже существует. Выбери новое имя для {out.name}")
        os.makedirs(str(out.parent), exist_ok=True)

    with ExitStack() as stack:
        parents = {p.parent for _, p in items}
        folders = {p: Path(stack.enter_context(tempfile.TemporaryDirectory(dir=p, prefix=".tts-")))
                   for p in parents}
        outputs = {out: folders[out.parent] / out.name for _, out in items}
        payload = [{"model": str(_root() / "models" / "voice" / model_dir),
                    "text": text, "ref_audio": str(ref_audio), "ref_text": ref_text,
                    "lang": lang, "out": str(outputs[out]), "sample_rate": _SAMPLE_RATE}
                   for text, out in items]
        durations = _run_job(payload, python_exe, job_script, need_mib, timeout)
        from .audio_quality import measure
        checks = {}
        for _, out in items:
            if not outputs[out].is_file():
                raise studio.StudioError(f"Озвучка отчиталась об успехе, но файл не создан: {out}")
            checks[out] = measure(outputs[out], requested=durations.get(outputs[out]), kind="voice")
        results = []
        for text, out in items:
            runtime.checkpoint()
            assets.publish(outputs[out], out)
            results.append(_receipt(text, out, checks[out], model, label, source))
        return results


def _run_job(payload, python_exe, job_script, need_mib, timeout):
    studio = _studio()
    chars = sum(len(row["text"]) for row in payload)
    runtime.checkpoint()
    with _gpu_slot("voice_over", need_mib):
        # задание — во временный json-файл: кавычки и длину в командную строку не тащим
        with tempfile.TemporaryDirectory(prefix="era-tts-") as tmp:
            job_file = Path(tmp) / "job.json"
            job_file.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")
            cmd = [str(python_exe), "-I", str(job_script), str(job_file)]
            proc = subprocess.Popen(
                cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
            try:
                stdout, err = runtime.communicate(proc, timeout, terminate=_kill_tree)
            except subprocess.TimeoutExpired:
                raise studio.StudioError(
                    f"Озвучка не уложилась в {timeout:.0f} с "
                    f"(текст {chars} знаков) — процесс остановлен. Возьми текст "
                    "короче или модель 0.6b.") from None
    if proc.returncode != 0:
        detail = (err or b"").decode("utf-8", "replace").strip()[-400:]
        raise studio.StudioError(
            "Озвучка не удалась: программа озвучки завершилась с ошибкой. "
            f"{detail}")
    durations = {}
    lines = [line for line in stdout.decode("utf-8", "replace").splitlines()
             if line.strip()]
    if lines:
        try:
            for row in json.loads(lines[-1]):
                durations[Path(str(row.get("out", "")))] = float(row["audio_s"])
        except (json.JSONDecodeError, KeyError, TypeError, ValueError):
            pass  # сводка не разобралась — ниже меряем файл напрямую
    return durations


def _receipt(text, out, check, model, label, source):
    title = _TITLES[model]
    result = {"path": str(out), "seconds": round(check["duration_s"], 3), "audio_check": check,
              "voice": label, "model": title, "notice": f"Сгенерировано ИИ: {title}"}
    # сопроводитель рядом с файлом: откуда взялся звук — карточке чата он нужен
    # без хода модели, license и source — для пометки об авторстве
    license_info: dict = {"id": "apache-2.0", "required": []}
    if source:
        license_info["source"] = str(source)
    sidecar = {**result, "kind": "voice", "text_chars": len(text),
               "made": datetime.now().isoformat(timespec="seconds"),
               "license": license_info}
    assets.receipt(out, sidecar)
    return result
