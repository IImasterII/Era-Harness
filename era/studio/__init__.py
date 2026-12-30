"""Студия генерации: локальные модели видео, картинок, музыки, звука и голоса.

Путь к студии задаётся параметром studio.root. В отдельной папке лежат
модели, сервер ComfyUI, среды запуска и образцы голосов. Эра — тонкий клиент:

  gpu      очередь на видеокарту: лёгкое идёт параллельно, тяжёлое — по очереди,
           на время тяжёлой работы языковая модель отдаёт память;
  comfy    разговор с сервером ComfyUI и подстановка значений в воркфлоу;
  generate видео H3, картинки, музыка, песня, эффекты;
  voice    озвучка клонированным голосом (отдельная программа в среде студии);
  tools    то же самое — инструментами для модели в режимах работы.

Сами настройки — секция «studio» в config.yaml; без неё работают значения по умолчанию.
"""
from __future__ import annotations

from pathlib import Path


class StudioError(RuntimeError):
    """Студия не установлена, не настроена или ответила ошибкой."""


class StudioBusy(StudioError):
    """Видеокарта занята, и своей очереди не дождались."""


def settings() -> dict:
    """Секция «studio» из конфига (с дефолтами) — копия: менять её безопасно."""
    from era import config

    return config.load().get("studio") or {}


def root() -> Path:
    return Path(str(settings().get("root") or "C:/hyperai"))


def available() -> bool:
    """Студия на месте: есть папка и скрипт запуска ComfyUI. Без них инструменты
    честно отвечают, что генерация недоступна, а не падают внутри."""
    if not settings().get("enabled", True):
        return False
    try:
        base = root()
        return base.is_dir() and (base / "workflows" / "comfyui-start.cmd").is_file()
    except OSError:
        return False
