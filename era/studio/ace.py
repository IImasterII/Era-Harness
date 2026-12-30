"""Musical controls understood by ComfyUI's TextEncodeAceStepAudio1.5 node."""
from __future__ import annotations

import re

NOTES = "C C# Db D D# Eb E F F# Gb G G# Ab A A# Bb B".split()
LANGUAGES = frozenset(("ar az bg bn ca cs da de el en es fa fi fr he hi hr ht hu id is it ja ko la "
                       "lt ms ne nl no pa pl pt ro ru sa sk sr sv sw ta te th tl tr uk ur vi yue zh unknown").split())
_KEY = re.compile(r"(?<!\w)([a-g])([#b♭♯]?)\s+(major|minor|мажор|минор)\b", re.I)
_BPM = re.compile(r"(?<![\w.])([0-9]{1,4})\s*(?:bpm|уд(?:аров)?[./ ]+(?:в )?мин)\b"
                  r"|\bbpm\s*[:=]?\s*([0-9]{1,4})(?![\w.])", re.I)
_METERS = {"2": "2", "3": "3", "4": "4", "6": "6", "2/4": "2", "3/4": "3", "4/4": "4", "6/8": "6"}


def _key(m):
    note = m[1].upper() + m[2].lower().replace("♭", "b").replace("♯", "#")
    if note not in NOTES:
        raise ValueError("Такую тонику ACE-Step не принимает, укажи энгармонический эквивалент")
    return note + (" major" if m[3].lower() in ("major", "мажор") else " minor")


def _pick(name, explicit, tags, default):
    if explicit is not None:
        if tags and explicit not in tags:
            raise ValueError(f"{name} расходится с описанием. Укажи одно согласованное значение.")
        return explicit
    if len(tags) > 1:
        raise ValueError(f"Для ACE-Step нужен один основной {name}. Укажи его отдельным полем.")
    return next(iter(tags), default)


def controls(prompt, *, lyrics="", bpm=None, keyscale=None, timesignature=None, language=None):
    """Explicit fields first, then unambiguous tags, then the legacy graph defaults."""
    tempi = {int(a or b) for a, b in _BPM.findall(prompt)}
    bpm = _pick("bpm", bpm, tempi, 85)
    if type(bpm) is not int or not 10 <= bpm <= 300:
        raise ValueError("bpm — целое число от 10 до 300")
    keys = {_key(m) for m in _KEY.finditer(prompt)}
    if keyscale is not None:
        match = _KEY.fullmatch(str(keyscale).strip())
        if not match:
            raise ValueError("keyscale — латинская нота, при необходимости знак альтерации, затем major или minor")
        keyscale = _key(match)
    keyscale = _pick("keyscale", keyscale, keys, "C major")
    meters = {_METERS[x] for x in re.findall(r"(?<![\w/])([234]/4|6/8)(?![\w/])", prompt)}
    if timesignature is not None:
        timesignature = _METERS.get(str(timesignature).strip())
        if not timesignature:
            raise ValueError("timesignature — размер 2/4, 3/4, 4/4 или 6/8")
    timesignature = _pick("timesignature", timesignature, meters, "4")
    lang = "ru" if re.search("[А-Яа-яЁё]", lyrics) else "en"
    if language is not None:
        lang = str(language).lower().strip()
    if lang not in LANGUAGES:
        raise ValueError("Язык вокала не поддерживается ACE-Step")
    return dict(bpm=bpm, keyscale=keyscale, timesignature=timesignature, language=lang)
