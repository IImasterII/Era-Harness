"""A failed lookup is not evidence of absence. Count model rounds, not calls."""
from __future__ import annotations

import json


_LOOKUPS = {"list_files", "doc_read", "fs_read", "fs_list", "fs_glob", "fs_grep"}
_CHANGES = {"fs_write", "fs_edit", "fs_append", "fs_copy_lines", "doc_create", "doc_fill"}
_MESSAGES = {
    "protected": "Не удалось изменить защищённый оригинал. Укажи новое имя для отдельной копии.",
    "missing": "Не удалось найти исходный файл по проверенным путям. Прикрепи его или уточни папку.",
    "inaccessible": "Не удалось прочитать файл или папку. Прикрепи файл или укажи другой доступный путь.",
    "exists": "Рабочая копия с таким именем уже существует. Укажи другое имя для новой версии.",
    "destination": "Не удалось выбрать место для копии. Уточни имя файла и папку назначения.",
    "invalid": "Не удалось выполнить операцию с файлом. Уточни путь и требуемое изменение.",
    "read": "Проверить источник не удалось. Прикрепи нужный файл или укажи его точный путь.",
}


def _object(text):
    try:
        data = json.loads(text)
        return data if isinstance(data, dict) else {}
    except (TypeError, ValueError):
        return {}


def add_hint(text, hint):
    """Preserve structured diagnostics, including existing tool-specific advice."""
    data = _object(text)
    if data.get("ok") is False:
        data["next"] = (str(data.get("next") or "") + " " + hint).strip()
        return json.dumps(data, ensure_ascii=False)
    return text + "\n" + hint


class FileRecovery:
    def __init__(self):
        self.rounds = 0
        self.reason = ""
        self.read = False
        self._listings = set()

    def observe(self, results):
        """Return a specific blocker only after four unproductive rounds."""
        issue = ""
        progress = False
        for name, _, args, result, _ in results:
            desktop = name == "desktop_files"
            if not desktop and name not in _LOOKUPS | _CHANGES:
                continue
            action = args.get("action") if desktop else name
            if result.error:
                if desktop:
                    data = _object(result.text)
                    code = data.get("code")
                    if data.get("ok") is False and isinstance(code, str) and code in _MESSAGES:
                        issue = code
                elif name in _LOOKUPS and not issue:
                    issue = "read"
            elif action in {"list", "list_files", "fs_list", "fs_glob", "fs_grep"}:
                if desktop:
                    items = _object(result.text).get("items")
                    if not items:
                        continue
                elif ("совпадений: 0." in result.text or "ничего не найдено" in result.text
                      or not result.text.strip()):
                    continue
                signature = (name, hash(result.text))
                progress |= signature not in self._listings
                self._listings.add(signature)
            elif action != "mkdir":
                self.read |= action in {"read", "doc_read", "fs_read"}
                progress = True
        if progress:
            self.rounds, self.reason = 0, ""
        elif issue:
            self.rounds += 1
            self.reason = _MESSAGES[issue]
            if self.rounds >= 4:
                return self.reason
            if self.rounds >= 2:
                for name, _, _, res, _ in results:
                    if res.error and (name == "desktop_files" or name in _LOOKUPS):
                        res.text = add_hint(res.text, "Повторные проверки не дали результата. "
                                            "Ошибка доступа не означает, что файла нет. "
                                            "Используй новый источник или уточни путь у владельца.")
        return None
