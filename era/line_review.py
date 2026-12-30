"""Evidence for literal quotations from horizontally clipped desktop documents."""
from __future__ import annotations

import re


_EXACT = re.compile(r"\b(?:точн\w+|дослов\w*|целиком|без изменений|скопируй|буквально|"
                    r"цитат\w*|полност\w*|exact(?:ly)?|verbatim)\b", re.I)
_CAVEAT = re.compile(r"\b(?:неполная строка|фрагмент строки|не удалось (?:прочитать|проверить) "
                     r"(?:строку|окончание)|окончание (?:скрыто|не видно))\b", re.I)


class LineReview:
    """A warning alone can be ignored. A partial copy is blocked before the file changes."""
    def __init__(self, intent):
        self.enabled = bool(_EXACT.search(intent))
        self.lines = {}
        self.refs = {}
        self.retried = False

    def observe(self, view):
        if not self.enabled or not view.get("observation_id") or view.get("прежние_ref_актуальны"):
            return
        self.refs.clear()
        source = (view.get("окно"), view.get("видимый_адрес"))
        remaining = []
        for row in view.get("широкие_строки", []):
            value = row["текст"].strip()
            if not value or row.get("обрезано") or " … " in value:
                continue
            if not row["слева"] and row["справа"] and len(value) >= 24:
                key = (source, value)
                self.refs[key] = row["ref"]
                if len(self.lines) < 90:
                    self.lines.setdefault(key, None)
                if self.lines.get(key):
                    row["проверено_до_края"] = True
                else:
                    remaining.append(row["ref"])
                continue
            if not row["справа"]:
                for key in self.lines:
                    if source == key[0] and value.startswith(key[1]):
                        self.lines[key] = value
                        row["проверено_до_края"] = True
        if remaining:
            view["точность"] = ("До цитирования надо дочитать блоки вправо через ui_scroll с dx, "
                                "по очереди со свежим ref. Сейчас видны " + ", ".join(remaining))

    def issue(self, content):
        if (not self.lines or not isinstance(content, str) or _CAVEAT.search(content)):
            return ""
        for key, full in self.lines.items():
            if key[1] not in content or full and full in content:
                continue
            if full:
                return ("Цитата короче строки, уже проверенной до правого края. "
                        "Сверь её с широкие_строки последней горизонтальной прокрутки.")
            slot = self.refs.get(key)
            return ("Цитата начинается с видимой части широкой строки. Правый край ещё не проверен. "
                    + (f"Прокрути именно строку с ref {slot} вправо через ui_scroll с положительным dx. "
                       if slot else "Вернись к строке, получи свежий ref и прокрути её вправо через ui_scroll с dx. ")
                    + "Сверь широкие_строки до конца. Если край недоступен, отметь фрагмент строки явно.")
        return ""

    def check_write(self, tool, args):
        if tool not in {"fs_write", "fs_append", "fs_edit", "desktop_files", "doc_create"} or not self.lines:
            return ""
        for field in ("content", "text", "new", "new_text", "body", "markdown"):
            if reason := self.issue(args.get(field)):
                return "Файл не изменён. " + reason
        return ""
