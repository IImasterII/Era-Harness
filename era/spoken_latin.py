"""Read Latin words in a Russian voice track, after product and number expansion."""
import unicodedata

import regex as re


_LETTERS = dict(zip("abcdefghijklmnopqrstuvwxyz", (
    "эй", "би", "си", "ди", "и", "эф", "джи", "эйч", "ай", "джей", "кей", "эл", "эм",
    "эн", "оу", "пи", "кью", "эр", "эс", "ти", "ю", "ви", "дабл ю", "икс", "уай", "зет",
)))

# Keep these as single words so a pronunciation supplied for a neighbouring word
# (e.g. Google in Google DeepMind) still wins when the phrase is processed in parts.
_WORDS = {
    "techspot": "тэкспот", "reuters": "ройтерс", "humanoid": "хьюманойд",
    "schaeffler": "шеффлер", "rabbit": "рэббит", "verge": "вёрдж",
    "nature": "нейчер", "chemical": "кэ́микал", "engineering": "инжиниринг", "the": "зэ",
    "research": "рисёрч", "search": "сёрч", "speech": "спич",
    "technology": "тэкнолоджи", "technologies": "тэкнолоджиз",
    "test": "тэст", "tech": "тэк", "chatbot": "чатбот",
    "era": "эра", "quasar": "квазар", "json": "джейсон", "docx": "док икс",
    "powershell": "пауэр шелл", "vscode": "ви эс код", "webview": "веб вью",
    "llamacpp": "лама си плюс плюс", "cuda": "куда", "onnx": "оникс",
    "gigaam": "гига эй эм", "teratts": "тера ти ти эс",
    "openai": "оупен эй ай", "chatgpt": "чат джи пи ти", "gpt": "джи пи ти",
    "skydive": "скайдайв", "google": "гугл", "deepmind": "дипмайнд", "lyria": "лирия",
    "thinking": "синкинг", "machines": "машинз", "lab": "лэб", "labs": "лэбс",
    "inkling": "инклинг", "interaction": "интеракшн", "deepseek": "дипсик",
    "claude": "клод", "anthropic": "антропик", "gemini": "джемини", "grok": "грок",
    "xai": "икс эй ай", "mistral": "мистраль", "llama": "лама", "meta": "мета",
    "copilot": "копайлот", "codex": "кодекс", "perplexity": "перплексити",
    "hugging": "хаггинг", "face": "фейс", "midjourney": "миджорни",
    "stable": "стейбл", "diffusion": "диффьюжн", "sora": "сора", "veo": "вео",
    "whisper": "уиспер", "sonnet": "сонет", "opus": "опус", "haiku": "хайку",
    "nano": "нано", "banana": "банана", "flash": "флэш", "turbo": "турбо",
    "microsoft": "майкрософт", "azure": "ажур", "amazon": "амазон", "alphabet": "алфабет",
    "mac": "мак", "macos": "мак ос", "ios": "ай оу эс", "air": "эйр", "watch": "вотч",
    "pixel": "пиксель", "samsung": "самсунг", "galaxy": "гэлэкси", "qualcomm": "квалком",
    "xiaomi": "сяоми", "huawei": "хуавей", "honor": "хонор", "oneplus": "ван плас",
    "sony": "сони", "asus": "асус", "gigabyte": "гигабайт", "lenovo": "леново",
    "pro": "про", "max": "макс", "mini": "мини", "ultra": "ультра", "plus": "плюс",
    "lite": "лайт", "spacex": "спейс икс", "tesla": "тесла", "youtube": "ютуб",
    "tiktok": "тикток", "github": "гитхаб", "telegram": "телеграм", "discord": "дискорд",
    "python": "пайтон", "linux": "линукс", "chrome": "хром", "firefox": "файрфокс",
    "api": "эй пи ай", "llm": "эл эл эм", "ui": "ю ай", "ux": "ю икс",
    "open": "оупен", "source": "сорс", "chat": "чат", "code": "код", "voice": "войс",
    "deep": "дип", "mind": "майнд", "seek": "сик", "machine": "машин", "learning": "лёрнинг",
    "data": "дата", "cloud": "клауд", "studio": "студио", "video": "видео", "image": "имидж",
    "live": "лайв", "new": "нью", "news": "ньюс", "light": "лайт",
    "smart": "смарт", "phone": "фон", "power": "пауэр", "game": "гейм", "gaming": "гейминг",
    "ray": "рей", "tracing": "трейсинг", "boost": "буст", "full": "фул", "sync": "синк",
    "blue": "блю", "black": "блэк", "white": "уайт", "green": "грин", "red": "ред",
    "future": "фьючер", "quantum": "квантум", "one": "ван", "two": "ту", "three": "три",
    "pilot": "пайлот", "space": "спейс", "world": "уорлд", "next": "некст", "gen": "джен",
    "wi": "вай", "fi": "фай", "vmware": "ви эм вэр", "edge": "эдж",
}

_LATIN = re.compile(r"(?:\p{Latin}\p{M}*)+")
_CAMEL = re.compile(r"(?<=[a-z])(?=[A-Z])|(?<=[A-Z])(?=[A-Z][a-z])")
_SPECIAL = str.maketrans({"æ": "ae", "œ": "oe", "ø": "o", "ł": "l", "ı": "i",
                          "đ": "d", "ð": "d", "þ": "th", "ŋ": "ng"})

# Approximate unfamiliar names. Consume the longest spelling first, without
# reprocessing the Cyrillic sounds produced by earlier replacements.
_SOUNDS = {
    "tion": "шн", "sion": "жн", "ight": "айт", "tch": "ч", "dge": "дж",
    "sh": "ш", "ch": "ч", "th": "т", "ph": "ф", "ck": "к", "qu": "кв", "wh": "у",
    "ee": "и", "ea": "и", "oo": "у", "ai": "эй", "ay": "эй", "ey": "ей",
    "ou": "ау", "oi": "ой", "oy": "ой", "oa": "оу", "au": "о", "ow": "оу",
    "a": "а", "b": "б", "c": "к", "d": "д", "e": "е", "f": "ф", "g": "г", "h": "х",
    "i": "и", "j": "дж", "k": "к", "l": "л", "m": "м", "n": "н", "o": "о", "p": "п",
    "q": "к", "r": "р", "s": "с", "t": "т", "u": "а", "v": "в", "w": "у", "x": "кс",
    "y": "и", "z": "з",
}
_SOUND = re.compile("|".join(_SOUNDS) + "|.")


def _transcribe(word: str) -> str:
    word = re.sub(r"^kn", "n", word)
    word = re.sub(r"^wr", "r", word)
    word = re.sub(r"^y(?=[aeiou])", "й", word)
    word = re.sub(r"^e(?![aey])", "э", word)
    word = re.sub(r"c(?=[eiy])", "с", word)
    word = re.sub(r"(?<!d)g(?=[eiy])", "дж", word)
    word = re.sub(r"(?<=[^aeiou])y$", "ай" if len(word) <= 3 else "и", word)
    if len(word) > 3 and word.endswith("e") and not word.endswith(("ee", "dge")):
        word = re.sub(r"(?<=[^aeiou])a(?=[^aeiou]e$)", "эй", word)
        word = re.sub(r"(?<=[^aeiou])i(?=[^aeiou]e$)", "ай", word)
        word = re.sub(r"(?<=[^aeiou])e$", "", word)
    return _SOUND.sub(lambda m: _SOUNDS.get(m[0], m[0]), word)


def _read(token: str, terms: dict[str, str]) -> str:
    word = token.casefold().translate(_SPECIAL)
    if word in terms:
        return terms[word]
    if word in _WORDS:
        return _WORDS[word]
    parts = _CAMEL.split(token)
    if len(parts) > 1:
        return " ".join(_read(part, terms) for part in parts)
    if token.isupper() or len(word) == 1:
        return " ".join(_LETTERS.get(ch, "э") for ch in word)
    return _transcribe(re.sub("[^a-z]", "э", word))


def expand(text: str) -> str:
    """Render only Latin runs. Do not touch Cyrillic stress marks or punctuation."""
    from .spoken import _TERMS

    def replace(match):
        token = unicodedata.normalize("NFKD", match[0])
        spoken = _read(re.sub(r"\p{M}", "", token), _TERMS)
        left, right = match.span()
        if left and (text[left - 1].isalnum() or text[left - 1] == "\u0301"):
            spoken = " " + spoken
        if right < len(text) and text[right].isalnum():
            spoken += " "
        return spoken

    return _LATIN.sub(replace, text)
