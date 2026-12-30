"""Phrase boundaries for Russian TeraTTS. Times are before player tempo."""
from __future__ import annotations

import re
from collections.abc import Iterator


_END = re.compile(r'(?<=[.!?…])(?P<quote>[»”"]*)\s+')
_PARAGRAPH = re.compile(r"(?:\r?\n[ \t]*){2,}")
_NUMBER = re.compile(
    r"^(?:ноль|один|одн[аоу]|дв[ае]|три|четыре|пять|шесть|семь|восемь|девять|десять|"
    r"\w+надцать|\w+дцать|\w+десят|сорок|девяносто|сто|двести|триста|четыреста|\w+сот|"
    r"тысяч\w*|миллион\w*|миллиард\w*)$", re.I)
_WEAK = set("а и но да или в во к ко с со у за от до из о об обо при по не ни на под над для "
            "без про перед через что чтобы как если ведь же ли бы".split())


def abbreviations(text: str) -> str:
    """Resolve common internal stops before splitting, preserving dates and decimals."""
    def expand(m):
        tail = m.string[m.end():].lstrip()
        end = "." if not tail or tail.startswith(("«", "»")) or tail[0].isupper() else ""
        return ("и так далее" if m[1] == "д" else "и тому подобное") + end

    text = re.sub(r"\bт\.\s*е\.", "то есть", text)
    text = re.sub(r"\bт\.\s*к\.", "так как", text)
    text = re.sub(r"\bи т\.\s*([дп])\.", expand, text)
    return re.sub(r"\b(мин|сек|руб|тыс|млн|млрд)\.(?=[ \t]+[а-яё\d])", r"\1", text)


def sentences(text: str) -> Iterator[str]:
    for paragraph in _PARAGRAPH.split(text):
        paragraph = abbreviations(paragraph)
        start = 0
        for m in _END.finditer(paragraph):
            # Keep the closing quote with its sentence and leave initials alone.
            if re.search(r"(?:^|\s)[А-ЯЁ]\.$", paragraph[start:m.start()]):
                continue
            piece = paragraph[start:m.end("quote")].strip()
            if piece:
                yield piece
            start = m.end()
        if tail := paragraph[start:].strip():
            yield tail


def _cut(text: str, limit: int) -> int:
    """Break at a clause, then a conjunction. Avoid a preposition or split number."""
    window = text[:limit+1]
    for pattern in (r"[:;]\s+", r",\s+", r"\s+(?=(?:и|или|но|а|чтобы|когда|если|пока|что)\s)"):
        choices = [m.start() for m in re.finditer(pattern, window, re.I)
                   if m.start() >= limit // 4]
        if choices:
            return choices[-1] + (1 if window[choices[-1]] in ",:;" else 0)
    for gap in reversed(list(re.finditer(r"\s+", window))):
        i = gap.start()
        if i < limit // 3:
            break
        left = text[:i].rsplit(None, 1)[-1].lower()
        right = text[i:].split(None, 1)[0].lower().rstrip(".?!,")
        if left not in _WEAK and right not in {"же", "ли", "бы"} and not (
                _NUMBER.fullmatch(left) and _NUMBER.fullmatch(right)):
            return i
    return max(0, window.rfind(" ")) or limit


def parts(text: str, limit: int = 180) -> Iterator[str]:
    """One intonation contour at a time. Pair very short sentences for context."""
    pending = ""
    for sentence in sentences(text):
        if pending:
            pair = pending + " " + sentence
            short_pair = (len(pending.split()) <= 2 and len(sentence.split()) <= 2
                          and len(pair) <= 32 and sentence.endswith(".") and not sentence.endswith("..."))
            # A single short question on its own tends to stretch syllables.
            followup = len(sentence) <= 12 and len(sentence.split()) == 1 and sentence.endswith("?")
            if len(pair) <= limit and (short_pair or followup):
                yield pair
                pending = ""
                continue
            yield pending
            pending = ""
        if len(sentence) <= min(limit, 60) and sentence.endswith(".") and not sentence.endswith("..."):
            pending = sentence
            continue
        while len(sentence) > limit:
            cut = _cut(sentence, limit)
            yield sentence[:cut].strip()
            sentence = sentence[cut:].strip()
        if sentence:
            yield sentence
    if pending:
        yield pending


def _punctuation(text: str) -> str:
    text = re.sub(r"\.{2,}", "…", text)
    # Separate direct speech from its attribution even when the normalizer
    # discards the quotation marks and the colon.
    text = re.sub(r":\s*«", ": — ", text)
    text = re.sub(r"[«»“”']", "", text)
    text = re.sub(r"[,;:]?\s*\(\s*", ", ", text)
    text = re.sub(r"\s*\)(?![.,!?…;:])", ", ", text).replace(")", "")
    text = re.sub(r"[!?]*\?[!?]*", "?", text)
    text = re.sub(r"!{2,}", "!", text)
    text = re.sub(r"([!?…])\.+", r"\1", text)
    text = re.sub(r"[,;:]+\s*(?=[.!?…])", "", text)
    text = re.sub(r"(?<=\w)–(?=\w)", "-", text)
    text = re.sub(r"\s*[,;]?\s*(?:[—–]|\s-\s)\s*", " — ", text)
    text = re.sub(r"([.!?…]) +— +", r"\1 ", text)
    text = re.sub(r"([.!?:;,…])(?=[а-яё])", r"\1 ", text, flags=re.I)
    return re.sub(r"(?:,\s*){2,}", ", ", text).strip(" ,—")


def phrases(text: str) -> Iterator[tuple[str, float]]:
    """Yield text accepted by Tera and the intended gap after it, in seconds."""
    from era.spoken import prepare

    for paragraph in _PARAGRAPH.split(text):
        line = _punctuation(prepare(abbreviations(paragraph)))
        units = []
        for sentence in parts(line):
            # Synthesize both sides of a dash separately, but keep hyphenated
            # compounds intact. RUAccent otherwise drops long dashes and '…'.
            clauses = re.split(r" +— +|(?<=[;…]) +", sentence)
            for pos, part in enumerate(clauses):
                if not re.search(r"[а-яё]", part, re.I):
                    continue
                if part.endswith("…"):
                    gap = .50
                    part = part[:-1].rstrip() + "."
                elif part.endswith(";"):
                    gap = .265
                    part = part[:-1] + ","
                elif pos < len(clauses) - 1:
                    gap = .215
                    if not part.endswith((".", "?", "!", ":", ",")):
                        part += ","
                else:
                    gap = {".": .29, "!": .33, "?": .36, ":": .21, ",": .14}.get(part[-1], .055)
                units.append((part, gap))
        if units:
            units[-1] = (units[-1][0], .59)
            yield from units
