"""Ударения только для устной реплики. Автоматические пометки делает RUAccent."""
import re
import unicodedata


_ACUTE = "\u0301"
_VOWELS = "аеёиоуыэюя"
_WORD = re.compile(r"[а-яё\u0301]+", re.I)
_MODEL_WORD = re.compile(r"[а-яё+]+", re.I)
_MARK = re.compile(rf"([{_VOWELS}]){_ACUTE}", re.I)

# Tera accepts graphemes and stress, not phonemes. Restrict respelling to
# unambiguous forms in the speech channel. Never replace a letter globally.
_FORMS = (
    (re.compile(r"помощни(к(?:а|у|ом|е|и|ов|ам|ами|ах)?|ц(?:а|ы|е|у|ей|ею|ам|ами|ах)?)"), r"помо́шни\1"),
    (re.compile(r"скучно"), "ску́шно"),
    (re.compile(r"тест(ы|ов|ам|ами|ах)?"), r"тэ́ст\1"),
    (re.compile(r"тембр(а|у|е|ом|ы|ов|ам|ами|ах)?"), r"тэ́мбр\1"),
    (re.compile(r"темп(а|у|е|ом|ы|ов|ам|ами|ах)?"), r"тэ́мп\1"),
    (re.compile(r"шоссе"), "шоссэ́"),
)


def spellings(entries) -> dict[str, str]:
    """One Russian word → one spoken spelling, never arbitrary markup."""
    if not isinstance(entries, dict):
        return {}
    valid = {}
    for key, value in entries.items():
        if not isinstance(key, str) or not isinstance(value, str):
            continue
        key = key.strip().casefold()
        value = normalize_marks(value.strip().casefold())
        if (re.fullmatch("[а-яё]{1,48}", key) and _WORD.fullmatch(value) and len(value) <= 49
                and value.count(_ACUTE) <= 1 and re.search(r"[аеёиоуыэюя]", value)):
            valid[key] = value
    return valid


def diction(text: str, overrides: dict[str, str]) -> str:
    def apply(m):
        source = m[0]
        if _ACUTE in source:
            return source
        word = source.lower()
        result = overrides.get(word)
        if not result:
            for pattern, replacement in _FORMS:
                if found := pattern.fullmatch(word):
                    result = found.expand(replacement)
                    break
        if not result:
            return source
        return result.capitalize() if source[0].isupper() else result

    return _WORD.sub(apply, text)


def normalize_marks(text: str) -> str:
    """Сохраняем ударную гласную при повторной подготовке текста и фильтрации знаков."""
    # В словах Tera принимает + перед гласной. Арифметический плюс не трогаем.
    def manual(m):
        # Для одиночных букв и чисел этот знак по-прежнему означает сложение.
        if len(m[0]) < 4 or re.fullmatch(r"од(?:ин|на|но|иннадцать)", m[2] + m[3], re.I):
            return m[0]
        return m[1] + m[2] + _ACUTE + m[3]

    text = re.sub(rf"(?<!\w)([а-яё]*)\+([{_VOWELS}])([а-яё]*)(?!\w)", manual, text, flags=re.I)
    text = re.sub(rf"(?<![{_VOWELS}]){_ACUTE}", "", text, flags=re.I)
    return text


def pronunciations(entries) -> dict[str, str]:
    """Словарь может менять ударение и ё, но не само слово."""
    result = {}
    if not isinstance(entries, dict):
        return result
    for key, value in entries.items():
        if not isinstance(key, str) or not isinstance(value, str):
            continue
        key = key.lower().strip()
        value = unicodedata.normalize("NFC", value).lower().strip()
        value = re.sub(rf"\+([{_VOWELS}])", rf"\1{_ACUTE}", value)
        if value.count("ё") == 1 and _ACUTE not in value:
            value = value.replace("ё", "ё" + _ACUTE)
        if (_WORD.fullmatch(value) and _MARK.search(value) and value.count(_ACUTE) == 1
                and value.replace(_ACUTE, "").replace("ё", "е") == key.replace("ё", "е")):
            result[key] = value
    return result


def _context(match: re.Match) -> str:
    word = match[0].lower()
    if word == "банты":
        return "ба́нты"
    if word not in ("веса", "статьи"):
        return ""
    before = match.string[:match.start()].rstrip().lower()
    after = match.string[match.end():].lstrip().lower()
    at_start = not before or before[-1] in ".!?…"
    if word == "статьи" and at_start and re.match(r"(?:на|о|об|по|из|про|для)\b", after):
        return "ста́тьи"
    if word == "статьи" and re.search(r"\b[а-яё]+ые$", before):
        return "ста́тьи"
    if word == "веса" and re.match(r"(?:модел|нейросет)", after):
        if at_start or re.search(r"\b(?:скач|загруз|обнов|установ|сохран|скопир)[а-яё]*$", before):
            return "веса́"
    return ""


def mark(text: str, lexicon: dict[str, str]) -> str:
    """Явное ударение важнее словаря, контекстная поправка идёт последней."""
    def apply(m):
        source = m[0]
        if _ACUTE in source:
            return source
        chosen = lexicon.get(source.lower()) or _context(m)
        if not chosen:
            return source
        if source.isupper():
            return chosen.upper()
        return chosen.capitalize() if source[0].isupper() else chosen

    return _WORD.sub(apply, text)


def tagged(text: str, model) -> str:
    """Смешать ударения диктора и модели перед одним вызовом синтеза."""
    def wrap(value):
        return f"<ru>{value}</ru>"

    if _ACUTE not in text:
        return wrap(text)
    # Наличие даже одного '+' отключает RUAccent для целого блока <ru>.
    # Сначала запрашиваем разметку всей фразы, сохраняя контекст омографов.
    words = _WORD.findall(text)
    automatic = []
    normalize = getattr(model, "normalize_text", None)
    if normalize is not None:
        plain = wrap(text.replace(_ACUTE, ""))
        annotated = unicodedata.normalize("NFC", normalize(plain))
        automatic = _MODEL_WORD.findall(annotated)
    if len(automatic) != len(words):
        # A normaliser may split one abbreviation or skip an unknown token.
        # Keep stress for the matching spans, but never insert/drop spoken words.
        from difflib import SequenceMatcher

        def plain_token(s):
            return s.replace("+", "").replace(_ACUTE, "").lower().replace("ё", "е")

        aligned = words.copy()
        if automatic:
            matcher = SequenceMatcher(None, list(map(plain_token, words)),
                                      list(map(plain_token, automatic)), autojunk=False)
            for i, j, length in matcher.get_matching_blocks():
                aligned[i:i+length] = automatic[j:j+length]
        automatic = aligned
    pairs = iter(automatic)

    def combine(m):
        proposed = next(pairs)
        if _ACUTE in m[0]:
            return _MARK.sub(r"+\1", m[0])
        # Нормализатор может восстановить ё или изменить регистр. При несовпадении
        # самих слов лучше оставить оригинал, чем озвучить сдвинутую разметку.
        if proposed.replace("+", "").lower().replace("ё", "е") == m[0].lower().replace("ё", "е"):
            return proposed
        return m[0]

    return wrap(_WORD.sub(combine, text))
