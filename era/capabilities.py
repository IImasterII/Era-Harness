"""On-demand installation report for the CLI and paired devices. No prompt or model loads."""
from __future__ import annotations

import os
import re
import shutil
import subprocess
import threading
from pathlib import Path
from urllib.parse import urlsplit

from . import backends, config, strata, studio
from .studio import diagnose, gpu

_STAGE = {
    "skipped": "Сверка с сервером выключена",
    "checked": "Узлы и входы сверены с ComfyUI",
    "offline": "ComfyUI не ответил. Для сверки запусти его на ПК и повтори проверку",
    "invalid": "ComfyUI не вернул читаемый список узлов",
    "restricted": "Сверка доступна только для локального ComfyUI на этом ПК",
    "off": "Студия выключена в настройках",
}
_LOCK = threading.Lock()


def _row(key, label, status, note="", *, issues=(), mib=None):
    return dict(id=key, label=label, state="missing" if issues else status, note=note,
                issues=list(issues), mib=mib)


def _model(brain):
    key = brain["backend"]
    profile = backends.PROFILES.get(key, {})
    api = key == "api"
    local = urlsplit(brain.get("base_url") or "").hostname in ("localhost", "127.0.0.1", "::1")
    if api:
        label = "Подключение по API"
        note = "Ключ и работу сервера проверь в настройках API."
    else:
        label = profile.get("title") or "Модель диалога"
        note = "Запуск профиля и вызов инструментов проверяются в чате."
    if not local:
        boundary = "Содержимое запросов и результаты инструментов могут уходить на внешний сервер."
    elif api:
        boundary = "Адрес API на этом ПК. Дальнейшая передача зависит от настроек сервера."
    else:
        boundary = "Модель на этом ПК. Интернет-поиск передаёт запросы поисковым системам."
    vision = bool(brain.get("vision")) if api else bool(profile.get("vision"))
    issues = []
    if key == "qwen4" and not strata.cli():
        issues.append("Нет команды Strata для автозапуска. Можно подключить уже работающий сервер.")
    if key == "mistral" and not Path(brain["model"]).is_file():
        issues.append("Нет локальной модели chonk.cpp")
    return dict(backend=key if key in backends.PROFILES else "other", label=label, note=note,
                vision=vision, boundary=boundary, local=local, issues=issues)


def _ffmpeg():
    """Verify the encoders and filters the timeline actually uses, without writing a movie."""
    issues = []
    flags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
    for program, flag, features in (
        ("ffprobe", "-version", ("ffprobe",)),
        ("ffmpeg", "-encoders", ("libx264", "aac")),
        ("ffmpeg", "-filters", ("alimiter", "loudnorm", "aresample", "overlay", "xfade")),
    ):
        path = shutil.which(program)
        if not path:
            issues.append("нет " + program)
            continue
        try:
            proc = subprocess.run([path, "-hide_banner", flag], stdin=subprocess.DEVNULL,
                                  capture_output=True, timeout=4, creationflags=flags)
            if proc.returncode:
                issues.append("не запускается " + program)
                continue
            tokens = set(re.findall(r"[a-zA-Z0-9_]+", proc.stdout.decode("utf-8", "ignore")))
            issues.extend("нет " + f for f in features if f not in tokens)
        except (OSError, subprocess.SubprocessError):
            issues.append("не запускается " + program)
    return _row("edit_video", "Монтаж · H.264 и AAC", "checked",
                "FFmpeg, FFprobe, кодеки и фильтры", issues=dict.fromkeys(issues))


def _snapshot(repo, revision):
    """Only inspect known cache directories. Never download or import a model."""
    if not re.fullmatch(r"[\w.-]+/[\w.-]+", repo) or not re.fullmatch(r"[\w.-]+", revision):
        return None
    base = Path.home() / ".cache/huggingface/hub"
    for cache in {base, Path(os.getenv("HF_HUB_CACHE") or Path(
            os.getenv("HF_HOME") or base.parent) / "hub")}:
        directory = cache / ("models--" + repo.replace("/", "--"))
        ref = directory / "refs" / revision
        try:
            commit = ref.read_text("ascii").strip() if ref.is_file() else revision
            if re.fullmatch(r"[a-f0-9]{40}", commit):
                folder = directory / "snapshots" / commit
                if folder.is_dir():
                    return folder
        except (OSError, UnicodeError):
            pass
    return None


def _files(folder, names):
    return bool(folder) and all((folder / name).is_file() for name in names)


def _voice(cfg):
    t, s = cfg["tts"], cfg["stt"]
    folder = _snapshot(str(t.get("model", "")), str(t.get("snapshot") or "main"))
    sampler = "teacher" if t.get("sampler", "teacher") == "teacher" else "distilled_cfg3"
    style = str(t.get("voice", "ru_f1"))
    tts = (t.get("engine") == "teratts_v2" and re.fullmatch(r"[\w-]+", style)
           and _files(folder, ("config.json", "modeling_teratts.py", "models/text_encoder.onnx",
                               "models/vocoder.onnx", "models/duration_predictor.onnx",
                               f"models/sampler_{sampler}_8step.onnx", f"styles/{style}/style_dp.npy",
                               f"styles/{style}/style_ttl.npy")))
    yield _row("tts", "Чтение вслух", "files" if tts else "unknown",
               "TeraTTS и выбранный голос" if tts else "Проверь снимок TeraTTS и выбранный голос.")
    engine = str(s.get("engine", "gigaam")).lower()
    candidates = []
    if engine == "gigaam-v4":
        candidates.append(("GigaAM v4", studio.root() / "models/aux/GigaAM-v4", "model.safetensors"))
    if engine in ("gigaam-v4", "gigaam-v3", "gigaam"):
        g = s.get("gigaam") or s
        folder = _snapshot(str(g.get("model", "ai-sage/GigaAM-v3")), str(g.get("revision", "e2e_rnnt")))
        candidates.append(("GigaAM", folder, "model.safetensors"))
    whisper = str((s.get("whisper") or s).get("model", "small"))
    repo = "Systran/faster-whisper-" + whisper if "/" not in whisper else whisper
    candidates.append(("Whisper", _snapshot(repo, "main"), "model.bin"))
    engine_name = next((title for title, folder, file in candidates
                        if _files(folder, ("config.json", file))), None)
    yield _row("stt", "Распознавание речи", "files" if engine_name else "unknown",
               engine_name or "Локальная модель не найдена в стандартном кэше. Проверь настройки речи.")
    from .mobile.audio_engine import encoder_available
    yield _row("speakers", "Разделение голосов", "files",
               "ECAPA · без определения личности",
               issues=[] if encoder_available() else ["Нет локального комплекта ECAPA в кэше Эры"])


def _report(nodes):
    cfg = config.load()
    ram = gpu.measure()
    rows = [_ffmpeg(), *_voice(cfg)]
    motion_issues = []
    if rows[0]["issues"]:
        motion_issues.append("Проверь FFmpeg и FFprobe")
    try:
        import cv2
        if not all(hasattr(cv2, key) for key in ("goodFeaturesToTrack", "calcOpticalFlowPyrLK",
                                                  "estimateAffinePartial2D")):
            motion_issues.append("Установленная версия OpenCV не поддерживает оптический поток")
    except (OSError, ImportError):
        motion_issues.append("Проверь opencv-python-headless в среде Эры")
    rows.append(_row("flow", "Анализ движения в кадре", "checked",
                     "На процессоре · один план до 16 с", issues=motion_issues))
    model = _model(cfg["brain"])
    notes_ok = model["local"] and model["backend"] in {"qwen4", "mistral"}
    rows.append(_row("notes", "Конспект расшифровки", "configured" if notes_ok else "off",
                     "Нужна загруженная локальная Qwen4 или Mistral"))
    enabled = bool(cfg["studio"].get("enabled", True))
    installed = enabled and studio.available()
    catalog, stage = None, "skipped" if enabled else "off"
    if nodes and enabled:
        catalog, stage = diagnose.local_nodes()
    if enabled:
        rows.append(_row("studio", "Запуск студии", "files", "Локальный пакет моделей",
                         issues=[] if installed else ["Проверь studio.root и workflows/comfyui-start.cmd"]))
        for key, label, need, problems in diagnose.inspect_graphs(catalog):
            if not installed:
                problems.append("нет запуска студии")
            if key.startswith("video_") and rows[0]["issues"]:
                problems.append("проверь FFmpeg и FFprobe")
            rows.append(_row(key, label, "checked" if catalog is not None else "files",
                             issues=problems, mib=need))
        for key, label, need, problems in diagnose.inspect_voices():
            rows.append(_row(key, label, "files", issues=problems, mib=need))
    return dict(model=model, video_memory_mib=dict(total=ram[0], free=ram[1]) if ram else None,
                studio=dict(enabled=enabled, stage=stage, message=_STAGE[stage]),
                rows=rows, scope="Проверка без запуска моделей. МиБ — ориентир для видеопамяти. "
                                 "Качество и реальное время видны после выполнения задачи.")


def report(*, nodes=False):
    if not _LOCK.acquire(blocking=False):
        return {"error": "Проверка уже идёт. Повтори через несколько секунд."}
    try:
        return _report(nodes)
    finally:
        _LOCK.release()
