"""Расшифровка аудио- и видеофайлов любой длины (faster-whisper, CPU).

Файл может быть роликом, подкастом или аудиокнигой: звук декодируется ffmpeg
в 16 кГц mono float32, расшифровка идёт на процессоре — видеокарта не нужна
и очередь студии не занимается. Результат — <имя>.srt с таймкодами и
<имя>.json с сегментами; полная расшифровка лежит в файлах, в ответе —
первые 1200 знаков.
"""
from __future__ import annotations

import json
import os
import shutil
import subprocess
from pathlib import Path

import numpy as np

_SR = 16000            # частота, на которой работает whisper
_TEXT_LIMIT = 1200     # знаков в ответе transcribe() — полная версия в файлах
_DECODE_TIMEOUT = 900  # секунд на декодирование: звук любого разумного файла уложится
# локальная копия модели в студии — когда модели нет в кэше Эры и качать нечего
_STUDIO_MODEL = ("models", "aux", "faster-whisper-large-v3-turbo")


def _ffmpeg() -> str:
    """Путь к ffmpeg по имени из PATH — как в era/professions/audio.py."""
    found = shutil.which("ffmpeg")
    if not found:
        raise RuntimeError("ffmpeg не найден в PATH — без него нельзя извлечь "
                           "звук из файла. Установи ffmpeg или добавь в PATH.")
    return found


def _decode(path: Path) -> np.ndarray:
    """Извлечь любую звуковую дорожку (аудио/видео) в 16 кГц mono float32."""
    proc = subprocess.run(
        [_ffmpeg(), "-v", "error", "-nostdin", "-vn", "-i", str(path),
         "-ar", str(_SR), "-ac", "1", "-f", "f32le", "-"],
        capture_output=True, timeout=_DECODE_TIMEOUT,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    if proc.returncode != 0:
        detail = proc.stderr.decode("utf-8", "replace").strip()[-400:]
        raise RuntimeError(f"Не удалось декодировать звук из {path}: ffmpeg "
                           f"завершился с ошибкой. {detail}")
    audio = np.frombuffer(proc.stdout, dtype="<f4").astype(np.float32, copy=False)
    if not audio.size:
        raise RuntimeError(f"В {path.name} нет звуковой дорожки или она пуста — "
                           "расшифровывать нечего")
    return audio


def _whisper_cfg() -> dict:
    """Настройки фолбэка Эры — тот же источник, что у WhisperSTT.from_config."""
    from era import config

    return (config.load().get("stt") or {}).get("whisper") or {}


def _load_model() -> tuple[object, str]:
    """Модель расшифровки: из кэша Эры, иначе локальная копия студии.

    Без скачивания: расшифровка — офлайн-операция. Возврат — (модель, имя для отчёта).
    """
    from faster_whisper import WhisperModel

    cfg = _whisper_cfg()
    name = str(cfg.get("model") or "small")
    device = str(cfg.get("device") or "cpu")
    compute = str(cfg.get("compute_type") or "int8")
    try:
        return WhisperModel(name, device=device, compute_type=compute,
                            local_files_only=True), name
    except Exception:
        pass  # модели нет в кэше Эры (или кэш битый) — берём копию из студии

    from era.studio import root

    local = root().joinpath(*_STUDIO_MODEL)
    if not local.is_dir():
        raise RuntimeError(
            f"Модель расшифровки «{name}» не найдена в кэше Эры, а локальной копии "
            f"в студии нет ({local}). Проверь studio.root в config.yaml или положи "
            "faster-whisper-large-v3-turbo в models\\aux студии.")
    try:
        return WhisperModel(str(local), device=device, compute_type=compute,
                            local_files_only=True), "large-v3-turbo"
    except Exception as e:
        raise RuntimeError(f"Не поднялась ни одна модель расшифровки: «{name}» "
                           f"из кэша Эры и копия студии {local}. {e}") from e


def _srt_time(seconds: float) -> str:
    """Секунды в формат таймкода SRT: 00:01:23,450."""
    ms = max(0, int(round(seconds * 1000)))
    h, rest = divmod(ms, 3_600_000)
    m, rest = divmod(rest, 60_000)
    s, ms = divmod(rest, 1000)
    return f"{h:02d}:{m:02d}:{s:02d},{ms:03d}"


def transcribe(path: Path, out_dir: Path, *, language: str | None = "ru") -> dict:
    """Расшифровать аудио/видео файл: <имя>.srt и <имя>.json в out_dir.

    language — код языка («ru»); None — faster-whisper определит сам.
    Возврат: путь srt, путь json, первые 1200 знаков текста, число сегментов,
    длительность звука и имя движка.
    """
    path = Path(path)
    if not path.is_file():
        raise FileNotFoundError(f"Файл не найден: {path}")
    out_dir = Path(out_dir)
    os.makedirs(str(out_dir), exist_ok=True)

    audio = _decode(path)
    model, model_name = _load_model()
    engine = f"faster-whisper {model_name}"
    segments, info = model.transcribe(
        audio,
        language=language,
        beam_size=int(_whisper_cfg().get("beam_size", 5)),
        vad_filter=True,                   # тишину пропускаем — меньше галлюцинаций
        condition_on_previous_text=False,  # ошибка в одном сегменте не тянет за собой следующие
        no_speech_threshold=0.6,           # паузы — в пустоту, не в выдуманные фразы
        log_prob_threshold=-1.0,
        compression_ratio_threshold=2.4,
    )
    rows = [{"start": round(float(s.start), 3), "end": round(float(s.end), 3),
             "text": str(s.text).strip()} for s in segments]
    rows = [r for r in rows if r["text"]]  # пустой сегмент — только лишний номер в srt
    if not rows:
        raise RuntimeError(
            "Речь в записи не найдена: расшифровка пуста. Проверь, что в файле "
            "есть разборчивая речь, и попробуй другой язык (language=None — "
            "автоопределение).")

    seconds = round(len(audio) / _SR, 3)
    srt_path = out_dir / f"{path.stem}.srt"
    blocks = [f"{i}\n{_srt_time(r['start'])} --> {_srt_time(r['end'])}\n{r['text']}\n"
              for i, r in enumerate(rows, 1)]
    srt_path.write_text("\n".join(blocks), encoding="utf-8")
    json_path = out_dir / f"{path.stem}.json"
    payload = {"file": str(path), "language": getattr(info, "language", language),
               "seconds": seconds, "engine": engine, "segments": rows}
    json_path.write_text(json.dumps(payload, ensure_ascii=False, indent=1),
                         encoding="utf-8")
    text = " ".join(r["text"] for r in rows)
    return {"path": str(srt_path), "json": str(json_path),
            "text": text[:_TEXT_LIMIT], "segments": len(rows),
            "seconds": seconds, "engine": engine}
