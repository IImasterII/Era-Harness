"""Check visible integer totals against rounded catalogue abbreviations."""
from __future__ import annotations

import re


_ASK = re.compile(r"\b(?:сколько|точн\w+|числ[оаеу]|количеств\w*|показател\w*|how many|exact\w*|count)\b", re.I)
_APPROX = re.compile(r"\b(?:примерн\w*|ориентировочн\w*|округл\w*|приблизит\w*|round\w*)\b", re.I)
_FULL = re.compile(r"(?:[1-9]\d{5,14}|[1-9]\d{0,2}([, \u202f\xa0])\d{3}(?:\1\d{3}){1,3})")
_NUMBER = re.compile(
    r"(?<![\w.,])(\d{1,3}(?:[, \u202f\xa0]\d{3}){1,4}|\d{5,15}|\d{1,4}(?:[.,]\d{1,3})?)"
    r"(?:\s*(k|m|b|тыс|млн|млрд|миллион\w*))?(?!\w|[.,]\d)", re.I)
_POWER = {"k": 3, "m": 6, "b": 9, "тыс": 3, "млн": 6, "млрд": 9}


def _digits(value):
    return re.sub(r"\D", "", value)


class CountReview:
    def __init__(self, request):
        self.enabled = _ASK.search(request) and not _APPROX.search(request)
        self.values = set()
        self.retried = False

    def observe(self, pairs):
        if not self.enabled:
            return
        for _, value in pairs:
            if len(self.values) < 30 and _FULL.fullmatch(value):
                self.values.add(int(_digits(value)))

    def issue(self, content):
        if not self.values or not isinstance(content, str):
            return ""
        numbers = _NUMBER.findall(content)
        reported = {int(_digits(s)) for s, unit in numbers if not unit and _FULL.fullmatch(s)}
        for value in self.values - reported:
            for s, unit in numbers:
                if unit:
                    power = _POWER.get(unit.casefold(), 6)
                    decimals = len(re.split(r"[.,]", s)[1]) if re.search(r"[.,]", s) else 0
                    if decimals > power:
                        continue
                    scale = 10 ** (power - decimals)
                    rounded = int(_digits(s)) * scale
                    if not 0 < abs(rounded - value) <= min(scale / 2, value * .03):
                        continue
                else:
                    rounded = int(_digits(s))
                    if not (rounded % 1000 == 0 and 0 < abs(rounded - value) <= min(5000, value * .003)):
                        continue
                return ("Возможно, число из списка округлено. На открытой странице есть точное "
                        f"значение {value}. Сверь метку и источник в значениях страницы. "
                        "Если это тот же показатель, передай его полностью. "
                        "Отдели расчёты и приближённые оценки от фактического значения.")
        return ""
