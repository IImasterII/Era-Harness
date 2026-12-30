"""Отбор обычной веб-выдачи. Для датированных новостей действуют отдельные правила."""
from __future__ import annotations

import re
from urllib.parse import unquote, urlsplit


_SITE = re.compile(r"(?i)(?<!\S)site:(?:https?://)?(?:www\.)?([\w.-]+)(/[^\s]*)?")
_HOST_HINT = re.compile(
    r"(?i)(?<!\S)(?:https?://)?(?:www\.)?((?:[a-z0-9][a-z0-9-]*\.)+"
    r"(?:org|com|net|ru|рф|edu|gov|io|dev|info|ai|co\.uk))/?(?=\s|$)")
_QUOTES = re.compile(r'["«“]([^"»”\n]+)["»”]')
_TITLE = re.compile(r"\b[A-Z][\w'’\-]*(?:\s+(?:of |the |and )?[A-Z][\w'’\-]*){1,5}\b")
_HOW = re.compile(r"\b(?:как|пошагов\w*|гайд|инструкци\w*|руководств\w*|how to|guide|tutorial|walkthrough)\b", re.I)
_EXPLAIN = re.compile(r"\b(?:почему|зачем|откуда|что такое|как (?:устроен|работа|возника|"
                      r"появля|образу|происход|получается)|what is\b|why\b|how (?:do|does|is)\b)", re.I)
_REASON = re.compile(r"\b(?:причин\w*|возника\w*|объясн\w*|образу\w*|в результате|потому что|"
                     r"because|caused by|due to|causes)\b", re.I)
_COMMON = set((
    "a an at by for from how i in is it of on or the to what when where which why with and "
    "can do does get new guide guides wiki please в на с из или и про по для от как почему "
    "найти найди можно мне получить где что это такое такой такая такие кто какой расскажи пожалуйста новый игру игра гайд "
    "инструкция пошаговая пошагово руководство steps tutorial step walkthrough full official"
).split())


def normalize(text: str) -> str:
    text = re.sub(r"(?<=\w)['’‘\x60](?=\w)", "", text.casefold().replace("ё", "е"))
    return " ".join(re.findall(r"[^\W_]+", text))


def _forms(word: str) -> str:
    # Сравнение по словам, включая простые формы множественного числа.
    if len(word) > 3 and word.endswith("s") and not word.endswith(("ss", "us", "is")):
        return word[:-1]
    if len(word) >= 5 and re.fullmatch(r"[а-я]+", word):
        # Консервативно соединяем падежи. Не ищем совпадения подстрок.
        return re.sub(r"(?<=.{3})(?:ого|его|ому|ему|ых|их|ая|ое|ые|ый|ий|ую|ой)$|(?<=.{4})(?:ами|ями|"
                      r"ей|ам|ям|ах|ях|ом|ем|ов|а|ы|я|и|у|ю|е|ь)$", "", word)
    return word


def _phrase(text: str) -> str:
    return " ".join(map(_forms, normalize(text).split()))


class WebQuery:
    def __init__(self, query: str, language: str = "any"):
        self.query = query
        self.language = language if language in ("ru", "en") else (
            "ru" if re.search(r"[а-яё]", query, re.I) else "en")
        site = _SITE.search(query)
        self.site = site[1].lower().rstrip(".") if site else ""
        self.path = (site[2] or "") if site else ""
        # Домен без оператора — подсказка, а не запрет остальных источников.
        hint = _HOST_HINT.search(query) if not site else None
        self.index_site = self.site or (hint[1].lower() if hint else "")
        bare = _SITE.sub("", query)
        if hint and _HOST_HINT.sub("", bare).strip():
            bare = _HOST_HINT.sub("", bare)
        quotes = _QUOTES.findall(bare)
        title = _TITLE.search(bare)
        name = quotes[0] if quotes else (title[0] if title else "")
        name = re.sub(r"(?i)^(?:how|what|where|guide|game|wiki) +| +(?:wiki|guide|guides|game)$", "", name)
        self.name = name.strip()
        self.how = bool(_HOW.search(bare))
        self.explain = bool(_EXPLAIN.search(bare))
        self._name_phrase = _phrase(self.name)
        self._name_host = normalize(self.name).replace(" ", "")
        self.phrases = tuple(_phrase(q) for q in quotes if _phrase(q))
        # Только явные кавычки задают обязательную фразу. Несколько слов
        # с прописными буквами могут относиться и к названию, и к детали вопроса.
        self.terms = tuple(dict.fromkeys(_forms(w) for w in normalize(bare).split()
                                         if w not in _COMMON and len(w) > 1))
        if not self.terms and not self.site:
            self.terms = tuple(_phrase(bare).split())
        self.focus = [t for t in self.terms if t not in self._name_phrase.split()]
        self._named = set(self.terms) - set(self.focus)
        # Одно слово длинного названия вместе с общими словами вопроса
        # не идентифицирует предмет. Допускаем дополнительное имя за названием.
        proper = _phrase(title[0]).split() if title else []
        self._pairs = tuple(zip(proper, proper[1:])) if len(proper) >= 3 else ()

    def coverage(self, text: str):
        words = _phrase(text).split()
        matches = set(self.terms).intersection(words)
        pairs = set(zip(words, words[1:]))
        return len(matches), sum(pair in pairs for pair in zip(self.terms, self.terms[1:]))

    def intent(self, title: str, snippet: str = "") -> int:
        if self.explain:
            return 24 * bool(_EXPLAIN.search(title)) + 12 * bool(_REASON.search(snippet))
        return 9 * bool(self.how and _HOW.search(title))

    def score(self, title: str, url: str, snippet: str = "") -> int:
        try:
            parts = urlsplit(url)
            host = (parts.hostname or "").removeprefix("www.")
        except ValueError:
            return 0
        if self.site and (not (host == self.site or host.endswith("." + self.site))
                          or not parts.path.startswith(self.path)):
            return 0
        head, desc = _phrase(title), _phrase(snippet)
        path = _phrase(host + " " + unquote(parts.path))
        fields = (head, desc, path)
        if self._pairs and not any(
                f" {a} {b} " in f" {field} " for a, b in self._pairs for field in fields):
            return 0
        if any(not any(f" {phrase} " in f" {field} " for field in fields)
               and not (phrase == self._name_phrase and self._name_host in host.split("."))
               for phrase in self.phrases):
            return 0
        if not self.terms:
            return int(bool(self.phrases or self.site))
        headings, descriptions, paths = (set(f.split()) for f in fields)
        matches = set(self.terms) & (headings | descriptions | paths)
        if not self.phrases and len(matches) < min(3 if len(self.terms) >= 6 else 2, len(self.terms)):
            return 0
        named = matches & self._named
        if len(self._named) >= 2 and not named:
            return 0
        if self.focus and self._named and not matches.intersection(self.focus):
            # Не потерять материал с полным названием и объектом из запроса,
            # если часть дополнительных предположений модели неверна.
            if len(named) < 4 or len(named) != len(self._named):
                return 0
        adjacent = sum(f" {a} {b} " in f" {field} " for field in fields
                       for a, b in zip(self.terms, self.terms[1:]))
        guide = self.intent(title, snippet)
        exact = 20 if self.explain and head == " ".join(self.terms) else 0
        return 1 + exact + guide + 7 * adjacent + 14 * len(matches) + sum(
            (5 if w in headings else 0) + (2 if w in descriptions else 0)
            + (1 if w in paths else 0) for w in matches)

    def ranked(self, links, *, semantic=False):
        scored = [(self.score(*link), link) for link in links]
        results = [link for score, link in sorted(scored, key=lambda row: -row[0]) if score]
        if semantic and len(results) > 1 and len(self.terms) > 1:
            from era import embeddings

            # Учитываем смысл заголовков только после проверки темы и адреса.
            # Не задерживаем запрос на загрузку необязательной модели.
            if embeddings.loaded():
                top = results[:40]
                order = embeddings.rank(self.query, [t[:180] for t, _, _ in top], len(top))
                if order:
                    def coverage(i):
                        count, pairs = self.coverage(top[i][0] + " " + top[i][2])
                        return count, self.intent(top[i][0], top[i][2]), pairs
                    results[:len(top)] = [top[i] for i in sorted(order, key=coverage, reverse=True)]
        return results
