"""Картинки пользователю: сжать в JPEG и отправить картинкой в чат панели.

Панель (EraUI) рендерит base64 прямо в ленте; без панели (CLI, tk-фолбэк)
возвращается путь к сохранённому файлу — инструмент никогда не падает.
"""
from __future__ import annotations


def shrink_jpeg_b64(path: str, max_w: int = 400, quality: int = 72) -> str:
    """JPEG-base64 картинки, ужатой по ширине: полноэкранные PNG тянут на
    мегабайты, а панели хватит 400 px (~40–80 КБ после сжатия)."""
    import base64
    import io

    from PIL import Image

    im = Image.open(path)
    if im.width > max_w:
        im = im.resize((max_w, max(1, round(im.height * max_w / im.width))))
    im = im.convert("RGB")
    buf = io.BytesIO()
    im.save(buf, "JPEG", quality=quality)
    return base64.b64encode(buf.getvalue()).decode("ascii")


def link_kind(target: str) -> str:
    """Тип карточки-ссылки: что за цель — сайт, видео, папка, документ, код.

    Python проверяет существование/расширение (JS этого не может) и передаёт
    готовый kind в панель: сайт 🌐, видео ▶, папка 📁, документ 📄,
    картинка 🖼, код 📜, файл 🔗.
    """
    import os
    from urllib.parse import urlparse

    t = str(target)
    if t.startswith(("http://", "https://")):
        host = urlparse(t).netloc.lower()
        return "video" if ("youtube.com" in host or "youtu.be" in host) else "site"
    if os.path.isdir(t):
        return "folder"
    ext = os.path.splitext(t)[1].lower()
    if ext in (".docx", ".doc", ".pdf", ".odt", ".rtf", ".txt", ".md",
               ".xlsx", ".xls", ".csv"):
        return "doc"
    if ext in (".png", ".jpg", ".jpeg", ".gif", ".webp", ".bmp"):
        return "image"
    if ext in (".py", ".js", ".cjs", ".bat", ".ps1", ".json", ".html",
               ".htm", ".css", ".sh"):
        return "code"
    return "file"


def link(title: str, target: str, ui_getter, kind: str | None = None) -> None:
    """Карточка-ссылка в чат: файл, папка или сайт (клик — открыть).

    Без панели тихо пропускаем: путь/адрес и так звучит в ответе инструмента.
    kind не задан — выводим из цели (сайт/видео/папка/док/код).
    """
    try:
        ui = ui_getter() if ui_getter else None
        if ui is not None:
            ui.log_link(title, target,
                        kind or link_kind(target))
    except Exception:  # noqa: BLE001 — чат не критичен для результата действия
        pass


_USEFUL_EXTS = (".html", ".htm", ".docx", ".pdf", ".png", ".jpg", ".jpeg",
                ".py", ".js", ".css", ".txt", ".md", ".csv", ".xlsx", ".json",
                ".gif", ".webp", ".bat", ".ps1")


def paths_from_text(text: str, limit: int = 4) -> list[str]:
    """Существующие файлы, упомянутые в тексте пути (карточки-ссылки в ленте).

    Регэксп ловит win/unix пути; мусор и выдуманные пути отсеиваются
    проверкой os.path.isfile и списком расширений. Без дублей, до limit.
    """
    import os
    import re

    found: list[str] = []
    for m in re.finditer(
            r"[A-Za-z]:\\[^\s\"'<>|]+\.[A-Za-z0-9]{2,5}"
            r"|/[A-Za-z0-9_.\-][^\s\"'<>]*\.[A-Za-z0-9]{2,5}", str(text or "")):
        p = m.group(0).rstrip(".,;:)")
        if p in found:
            continue
        if os.path.splitext(p)[1].lower() not in _USEFUL_EXTS:
            continue
        if not os.path.isfile(p):
            continue
        found.append(p)
        if len(found) >= limit:
            break
    return found


def send(path: str, caption: str, ui_getter) -> str:
    """Показать картинку: в панель как сообщение-картинку, иначе вернуть путь.

    ui_getter — ленивая ссылка на панель (может не быть вовсе, как в CLI);
    любой сбой деградирует в «сохранила файл: путь».
    """
    ui = None
    try:
        ui = ui_getter() if ui_getter else None
    except Exception:  # noqa: BLE001 — панели нет: отдаём путь
        ui = None
    if ui is not None:
        try:
            ui.log_image(path, caption)
            return f"картинку отправила пользователю в чат ({caption})".strip()
        except Exception:  # noqa: BLE001
            pass
    return f"картинку сохранила в файл: {path}"
