"""Русское произношение для синтеза. Разметка и текст в чате не меняются."""
import re
import unicodedata

from num2words import num2words


_TERMS = {
    "nvidia": "энвидиа", "geforce": "джифорс", "amd": "эй эм ди", "radeon": "радеон",
    "intel": "интел", "ryzen": "райзен", "core": "кор", "rtx": "эр ти икс",
    "gtx": "джи ти икс", "rx": "эр икс", "ti": "ти ай", "super": "супер",
    "gpu": "джи пи ю", "cpu": "си пи ю", "vram": "ви рам", "ram": "рэм",
    "ssd": "эс эс ди", "hdd": "эйч ди ди", "nvme": "эн ви эм и",
    "dlss": "ди эл эс эс", "fsr": "эф эс эр", "fps": "эф пи эс",
    "ddr": "ди ди эр", "gddr": "джи ди ди эр", "pcie": "пи си ай экспресс",
    "usb": "ю эс би", "usb-c": "ю эс би си", "hdmi": "эйч ди эм ай",
    "displayport": "дисплей порт", "wi-fi": "вай фай", "wi‑fi": "вай фай", "bluetooth": "блютуз",
    "full hd": "фул эйч ди", "hd": "эйч ди", "hdr": "эйч ди эр", "oled": "олед",
    "ips": "ай пи эс", "amoled": "амолед", "4k": "четыре ка", "8k": "восемь ка",
    "2k": "два ка", "3d": "три дэ", "5g": "пять джи", "4g": "четыре джи",
    "iphone": "айфон", "ipad": "айпад", "macbook": "макбук", "apple": "эппл",
    "android": "андроид", "windows": "виндоус", "snapdragon": "снэпдрагон",
    "tdp": "ти ди пи", "usb‑c": "ю эс би си", "wifi": "вай фай",
    "qwen": "кьювен", "ideogram": "идеограм", "tts": "ти ти эс", "ai": "эй ай",
    "excel": "эксель", "word": "ворд", "csv": "си эс ви", "pdf": "пэ дэ эф",
    "strata": "страта", "harness": "харнес", "mistral": "мистраль",
}
# Отдельное «о» перед «эс» диктор редуцирует как предлог.
_RUSSIAN = {"ПК":"пэ ка", "ОЗУ":"о зэ у", "ПЗУ":"пэ зэ у", "ОС":"о́эс"}

# Keep bytes and bits distinct. The first three forms are for one, two and five.
_UNITS = {}
for aliases, root in (
    ("Гц Hz", "герц"), ("кГц kHz", "килогерц"), ("МГц MHz", "мегагерц"),
    ("ГГц GHz", "гигагерц"), ("Вт W", "ватт"), ("кВт kW", "киловатт"), ("В V", "вольт"),
    ("А A", "ампер"), ("мА mA", "миллиампер"),
    ("КБ KB", "килобайт"), ("МБ MB", "мегабайт"), ("ГБ GB", "гигабайт"),
    ("ТБ TB", "терабайт"), ("Мбит Mbit", "мегабит"), ("Гбит Gbit", "гигабит"),
):
    for alias in aliases.split():
        _UNITS[alias] = (root, root+"а", root, "")
        if root.endswith(("байт", "бит")):
            _UNITS[alias+("/s" if alias.isascii() else "/с")] = (root, root+"а", root, " в секунду")
_UNITS.update({
    "%": ("процент", "процента", "процентов", ""),
    "дБ": ("децибел", "децибела", "децибел", ""),
    "мс": ("миллисекунда", "миллисекунды", "миллисекунд", ""),
    "мм": ("миллиметр", "миллиметра", "миллиметров", ""),
    "см": ("сантиметр", "сантиметра", "сантиметров", ""),
    "мАч": ("миллиампер-час", "миллиампер-часа", "миллиампер-часов", ""),
    "°C": ("градус", "градуса", "градусов", " Цельсия"),
    "fps": ("кадр", "кадра", "кадров", " в секунду"),
    "км/ч": ("километр", "километра", "километров", " в час"),
    "м/с": ("метр", "метра", "метров", " в секунду"),
    "км": ("километр", "километра", "километров", ""),
    "Мп": ("мегапиксель", "мегапикселя", "мегапикселей", ""),
})
for _key, _aliases in {
    "Мп": ("МП", "Мпикс", "MP"), "км/ч": ("km/h",), "м/с": ("m/s",),
    "Гбит": ("Gb", "GBit", "GBits"), "Мбит": ("Mb", "MBit", "MBits"),
    "Гц": ("гц", "hz"), "ГГц": ("ггц", "ghz"), "МГц": ("мгц", "mhz"),
    "ГБ": ("гб", "gb"), "МБ": ("мб", "mb"), "ТБ": ("тб", "tb"),
    "Вт": ("вт",), "мАч": ("мач",),
}.items():
    for _alias in _aliases:
        _UNITS[_alias] = _UNITS[_key]
_UNITS.update({"FPS": _UNITS["fps"], "кадр/с": _UNITS["fps"],
               "к/с": _UNITS["fps"], "ms": _UNITS["мс"], "dB": _UNITS["дБ"],
               "мА·ч": _UNITS["мАч"], "mAh": _UNITS["мАч"], "°С": _UNITS["°C"],
               "Mbps": _UNITS["Мбит/с"], "Gbps": _UNITS["Гбит/с"]})


def _options(names):
    return "|".join(re.escape(w) for w in sorted(names, key=len, reverse=True))


def _words(n, case="n", gender="m"):
    word = num2words(n, lang="ru", case=case, gender=gender, animate=False)
    return word.replace("одна тысяча", "тысяча").replace("одну тысячу", "тысячу")


def _number(token, case="n", gender="m"):
    whole, _, fraction = token.replace(" ", "").replace(",", ".").partition(".")
    n = int(whole)
    fraction = fraction.rstrip("0")
    if not fraction:
        word = _words(n, case, gender)
        if 11 <= n % 100 <= 14:
            form = 2
        elif n % 10 == 1:
            form = 0
        else:
            form = 1 if n % 10 in (2,3,4) else 2
    elif fraction == "5" and n:
        if n == 1:
            word = "полутора" if case != "n" else "полторы" if gender == "f" else "полтора"
            form = 1
        else:
            word, form = _number(whole, case, gender)
            word += " с половиной"
    else:
        word = _words(f"{whole}.{fraction}")
        form = None  # fractional quantities always take the genitive singular
    return word, form


_VALUE = r"(?:\d{1,3}(?: \d{3}){1,2}|\d{1,7})(?:[.,]\d{1,3})?"
_QUANTITY = re.compile(
    rf"(?<!\w)(?<!\d[.,])(?:(?P<first>{_VALUE}) *(?:до|[–—-]) *|(?P<sign>[+±−-]))?"
    rf"(?P<value>{_VALUE}) *(?P<unit>{_options(_UNITS)})(?![\w/])")


def _quantity(match):
    forms = _UNITS[match["unit"]]
    gender = "f" if forms[0].endswith("а") else "m"
    before = match.string[max(0,match.start()-16):match.start()].lower()
    after = match.string[match.end():match.end()+5].lower()
    if match["first"] or re.search(r"\b(?:от|до|из|после|для|около|без|свыше|менее|более|вместо)\s+$", before):
        case = "g"
    elif re.search(r"\b(?:с|со)\s+$", before):
        case = "g" if re.match(r" +до\b", after) else "i"
    elif re.search(r"\bпри\s+$", before):
        case = "p"
    else:
        case = "n"
    word, form = _number(match["value"], case, gender)
    if match["first"]:
        first = _number(match["first"], case, gender)[0]
        start = "" if re.search(r"\b(?:от|с|со) +$", before) else "от "
        word = start + first + " до " + word
    elif match["sign"]:
        signs = {"+":"плюс", "-":"минус", "−":"минус", "±":"плюс-минус"}
        word = signs[match["sign"]] + " " + word
    if form is None:
        unit = forms[1]
    elif case == "g":
        unit = forms[1] if form == 0 else forms[2]
    elif case in ("i", "p"):
        singular = ("ой" if gender == "f" else "ом") if case == "i" else "е"
        plural = "ами" if case == "i" else "ах"
        if forms[0].endswith("ь"):
            singular, plural = ("ем", "ями") if case == "i" else ("е", "ях")
        unit = forms[0].removesuffix("а").removesuffix("ь") + (singular if form == 0 else plural)
    else:
        unit = forms[form]
    return f"{word} {unit}{forms[3]}"


_GRAPHICS = re.compile(r"\b(RTX|GTX|RX)[ -]?(\d{4})(?:[ -]?(Ti|XT|XTX))?\b", re.I)
_CPU = re.compile(r"\b(Ryzen +|Core +i)([3579])(?:[ -](\d{4,5})(X3D|X|KF|K|F|H|U)?)?\b",re.I)


def _gpu(m, terms):
    brand, digits, suffix = m.groups()
    if brand.lower() != "rx" and digits[-2:] != "00":
        model = _words(int(digits[:2]))+" "+_words(int(digits[2:]))
    else:
        model = _words(int(digits))
    ending = {"ti": " "+terms["ti"], "xt": " икс ти", "xtx": " икс ти икс", "": ""}
    return terms[brand.lower()]+" "+model+ending[(suffix or "").lower()]


def _cpu(m, terms):
    brand, family, model, extra = m.groups()
    name = terms["ryzen"]+" " if brand.lower().startswith("ryzen") else terms["core"]+" ай "
    suffix = {"x3d":" икс три дэ", "x":" икс", "kf":" ка эф", "k":" ка",
              "f":" эф", "h":" эйч", "u":" ю", "":""}
    line = name + _words(int(family))
    if model:
        line += ", " + _words(int(model)) + suffix[(extra or "").lower()]
    return line


_PRODUCT = re.compile(
    r"\b(USB|PCIe|HDMI|Wi[-‑]?Fi|Bluetooth|G?DDR|DLSS|FSR|Qwen|Ideogram|iPhone|iPad|Windows|Android)"
    r"[ -]?(\d{1,2})(?:\.(\d{1,2}))?(?!\w|\.\d|\s+млрд\b)",re.I)
_WORD = re.compile(rf"(?<!\w)((?ai:{_options(_TERMS)}))(?!\w)")
_SIZE = re.compile(r"\b(\d{3,4})\s*[xх×]\s*(\d{3,4})\b",re.I)


def _product(m, terms):
    name, version, minor = m.groups()
    result = terms[name.lower().replace("‑","-")]+" "+_words(int(version))
    if minor is not None:
        spoken = _words(int(minor)) if minor[0] != "0" else " ".join(_words(int(ch)) for ch in minor)
        result += " точка "+spoken
    return result


def _ai_compound(m):
    # В сложном существительном падеж уже выражен второй частью слова.
    head = m[1]
    if re.match(r"исследован|разработ|проект|эксперимент|специалист|эксперт|стартап|лаборатор|компан|рын(?:ок|к)|отрасл", head, re.I):
        return head + " в области искусственного интеллекта"
    if re.match(r"модел|алгоритм|систем|агент|технолог|архитектур|сервис", head, re.I):
        return head + " искусственного интеллекта"
    return head + " с искусственным интеллектом"


def _speak(text, terms):
    text = re.sub(r"[ \t\u00a0\u202f]+"," ",text)
    text = _SIZE.sub(lambda m: _words(int(m[1])) + " на " + _words(int(m[2]),"a"),text)
    text = re.sub(r"\b(480|720|1080|1440|2160|4320)[pP]\b",lambda m: _words(int(m[1]))+" пи",text)
    text = re.sub(r"\b([248])[Кк]\b",lambda m: _words(int(m[1]))+" ка",text)
    text = _GRAPHICS.sub(lambda m: _gpu(m,terms),text)
    text = _CPU.sub(lambda m: _cpu(m,terms),text)
    text = re.sub(r"\b(G?DDR\d)-(\d{4,5})\b",lambda m: m[1]+", "+_words(int(m[2])),text,flags=re.I)
    text = re.sub(r"\b([248]) *[×xх] *(?=\d+ *(?:ГБ|GB)\b)",lambda m: _words(int(m[1]))+" по ",text)
    text = re.sub(r"\b(Qwen\d?)-TTS\b",r"\1 TTS",text,flags=re.I)
    text = re.sub(r"\bИИ[-‑‐–]([а-яёА-ЯЁ]+(?:-[а-яёА-ЯЁ]+)*)", _ai_compound, text)
    text = re.sub(r"\b(по|к) +ИИ\b",r"\1 искусственному интеллекту",text,flags=re.I)
    text = re.sub(r"\b([оО]) +ИИ\b",r"\1б искусственном интеллекте",text)
    text = re.sub(r"\b(об|в) +ИИ\b",r"\1 искусственном интеллекте",text,flags=re.I)
    text = re.sub(r"\b(с|перед) +ИИ\b",r"\1 искусственным интеллектом",text,flags=re.I)
    text = re.sub(r"\b(новости|новостей|новостями|новостях) +ИИ\b",
                  r"\1 об искусственном интеллекте",text,flags=re.I)
    text = re.sub(r"\b(от|для|без|помощью|базе|области|развитие|возможности|"
                  r"модел(?:ь|и|ей|ям|ями|ях|ью)|технологии|сфере) +ИИ\b",
                  r"\1 искусственного интеллекта",text,flags=re.I)
    text = re.sub(r"\bИИ\b","искусственный интеллект",text)
    text = re.sub(r"\b([248][KК])/ *(?=\d+ *(?:fps|кадр/с|к/с)\b)",r"\1, ",text,flags=re.I)
    text = _QUANTITY.sub(_quantity,text)
    text = _PRODUCT.sub(lambda m: _product(m,terms),text)
    text = re.sub(rf"\b({_options(_RUSSIAN)})(?=\d)", r"\1 ", text)
    text = re.sub(rf"\b({_options(_RUSSIAN)})\b",lambda m: _RUSSIAN[m[1]],text)
    text = _WORD.sub(lambda m: terms[m[1].lower()],text)
    return text


_PARAMETERS = re.compile(
    r"(?<!\w)(?<!\d\.)(\d+(?:[.,]\d+)?)([ \t]*)([BbВ])\b"
    r"(?:\s+((?:активн[а-я]+\s+)?параметр[а-я]*|parameters?))?")
_ELECTRICAL = re.compile(r"напряжени|вольт|питан|аккумулятор|батаре|заряд|электр|розетк|ток\b|кабел|адаптер|в сети\b", re.I)
_NETWORK = re.compile(r"модел|нейро|параметр|llm|qwen|mistral|llama|gpt", re.I)


def _parameters(m):
    amount, space, unit, params = m.groups()
    # Вольты отличаем и по пробелу, и по смыслу ближайшей части предложения.
    left = re.split(r"[!?;\n]|\.\s|,\s", m.string[max(0, m.start()-64):m.start()])[-1]
    right = re.split(r"[!?;\n]|\.\s|,\s", m.string[m.end():m.end()+36])[0]
    if unit == "В" and not params:
        if _ELECTRICAL.search(left) or (space and not _NETWORK.search(left + right)):
            return m[0]
        if _ELECTRICAL.search(right) and not _NETWORK.search(left):
            return m[0]
    if unit == "B" and not params and re.search(r"байт|файл|объ[её]м данных", left, re.I):
        return amount + " байт"
    description = " активных параметров" if (params or "").startswith("активн") else " параметров"
    return amount.replace(".", ",") + " млрд" + description


_SIGNS = str.maketrans({
    "+": " плюс ", "−": " минус ", "±": " плюс-минус ", "=": " равно ",
    "×": " умножить на ", "÷": " разделить на ", "/": " или ", "&": " и ", "№": " номер ",
    "%": " процентов ", "°": " градусов ", "@": " собака ", "#": " решётка ",
    "₽": " рублей ", "$": " долларов ", "€": " евро ", "<": " меньше ", ">": " больше ",
})


def _brand_pronunciation(text: str) -> str:
    """Одна форма для латиницы и транскрипции, которую уже написал диктор."""
    # Слитные слоги и дефисы внутри аббревиатуры у Tera иногда теряют букву.
    text = re.sub(r"\bоу?п[еэ]н[ ‐‑-]*эй[ ‐‑-]*ай\b", "Оупен Эй Ай", text, flags=re.I)
    text = re.sub(r"\b(чат[ ‐‑-]*)?джи[ ‐‑-]*пи[ ‐‑-]*ти\b",
                  lambda m: ("Чат " if m[1] else "") + "Джи Пи Ти", text, flags=re.I)
    text = re.sub(r"\b(?:г|дж)емини\b", "Джемини", text, flags=re.I)
    # Короткая пауза отделяет номер версии от названия варианта модели.
    text = re.sub(r"\b(мистраль|кьювен|джемини|джи пи ти)[ ‐‑-]+"
                  r"(один|два|три|четыре|пять|шесть|семь|восемь|девять|десять)"
                  r"[ ‐‑-]+(?=нано\b|фл[еэ]ш\b|мини\b|лайв\b)",
                  r"\1 \2, ", text, flags=re.I)
    return text


def prepare(text: str) -> str:
    """Полная реплика для русского синтезатора, без сокращения содержания."""
    from . import spoken_latin, spoken_numbers, spoken_stress

    text = re.sub(r"[^⁰¹²³⁴⁵⁶⁷⁸⁹№]+", lambda m: unicodedata.normalize("NFKC", m[0]), text)
    text = re.sub(r"\[([^\]\n]+)\]\(https?://[^)\s]*\)", r"\1", text, flags=re.I)
    text = re.sub(r"</?[A-Za-z][^<>\n]*>", " ", text)
    text = re.sub(r"https?://\S+", "ссылка", text)
    text = re.sub(r"(?<=\d)[Bb]-[Aa](\d+(?:[.,]\d+)?)[Bb]\b",
                  r"B, активных \1B", text)
    text = spoken_stress.normalize_marks(text)
    text = re.sub(r"(?<=\d)\s+(мин|сек|ч)\.\s+(?=\d+\s*(?:мин|сек|с)\b)", r" \1 ", text)
    text = re.sub(r"(?<=\d)\s*с(?=\s+(?:и|до|после|на|за|при|для)\b)", " сек", text)
    text = _PARAMETERS.sub(_parameters, text)
    text = _speak(text, _TERMS)
    text = re.sub(r"(?<=\d)\s*−\s*(?=\d)", " минус ", text)
    text = re.sub(r"(?<=\d)\s+\-\s+(?=\d)", " минус ", text)
    # A compact arithmetic expression must not turn into a range or an alternative.
    text = re.sub(r"(?<=\d)-(?=\d+(?:[.,]\d+)?\s*=)", " минус ", text)
    text = re.sub(r"(?<=\d)\s*/\s*(?=\d+(?:[.,]\d+)?\s*=)", " разделить на ", text)
    text = re.sub(r"\b(\d+)\s*/\s*(\d+)(?=\s+(?:задач|заяв|файл|запис|документ|страниц|ссыл|шаг|операци|стат|строк))",
                  r"\1 из \2", text, flags=re.I)
    text = spoken_numbers.expand(text)
    text = spoken_latin.expand(text).translate(_SIGNS)
    text = _brand_pronunciation(text)
    text = re.sub(r"[^А-Яа-яЁё\u0301\s.,!?:;…'«»()—–‑-]+", " ", text)
    text = re.sub(r"\s+([.,!?:;…])", r"\1", text)
    text = re.sub(r"\s+", " ", text).strip()
    return text if re.search("[а-яёА-ЯЁ]", text) else ""
