"""Read numbers left after the device and unit rules, before Latin transliteration."""
import re
from datetime import date
from unicodedata import digit

from num2words import num2words


_DIGITS = "ноль один два три четыре пять шесть семь восемь девять".split()


def _spell(token):
    return " ".join(_DIGITS[int(ch)] for ch in token)


def _words(token, case="n", gender="m", *, ordinal=False):
    # Serial numbers must retain all zeros. Avoid int() on unbounded input.
    if len(token) > 15 or len(token) > 1 and token.startswith("0"):
        return _spell(token)
    word = num2words(int(token), lang="ru", case=case, gender=gender, animate=False,
                     to="ordinal" if ordinal else "cardinal")
    return word.replace("одна тысяча", "тысяча").replace("одну тысячу", "тысячу")


def _before(m):
    return m.string[max(0, m.start()-32):m.start()].lower().rstrip()


_MONTHS = "января февраля марта апреля мая июня июля августа сентября октября ноября декабря".split()
_DATE = re.compile(
    r"(?<![\w.])(?:(\d{1,2})\.(\d{1,2})\.(\d{4})|(\d{4})-(\d\d)-(\d\d))(?!\w|\.\d)")
_DAY = re.compile(
    rf"\b(?:([0-3]?\d) *(?:[-–—]|по|до) *)?([0-3]?\d) +({'|'.join(_MONTHS)})\b"
    r"(?: +(\d{4})\b(?: +(года\b|г\.(?!\w)))?)?", re.I)
_YEAR = re.compile(r"\b([12]\d{3}) +(года|году|годом|год)\b|\b([12]\d{3}) +г\.(?!\w)", re.I)
_TIME = re.compile(r"(?<![\d:])([01]?\d|2[0-3]):([0-5]\d)(?::([0-5]\d))?(?![\d:])")


def _date(m):
    if m[1] and _PRODUCT.search(_before(m)):
        return m[0]
    day, month, year = m.groups()[:3] if m[1] else m.groups()[3:][::-1]
    try:
        date(int(year), int(month), int(day))
    except ValueError:  # Not a calendar date, leave to the version / number rules.
        return m[0]
    return f"{int(day)} {_MONTHS[int(month)-1]} {year}"


def _day(m):
    first, last, month, year, _ = m.groups()
    before = _before(m)
    start = ""
    if first:
        prefix = "" if re.search(r"\b(?:с|от)$", before) else "с "
        if re.search(r"\bза$", before):
            prefix = "период с "
        end_preposition = " до " if re.search(r"\bдо\b", m[0], re.I) else " по "
        start = prefix + _words(str(int(first)), "g", ordinal=True) + end_preposition
    if start.endswith(" по ") or not first and re.search(r"\b(?:по|на|за|сегодня|завтра)$", before):
        day = _words(str(int(last)), "n", "n", ordinal=True)
    else:
        day = _words(str(int(last)), "d" if re.search(r"\bк$", before) else "g", ordinal=True)
    end = " " + _words(year, "g", ordinal=True) + " года" if year else ""
    return f"{start}{day} {month}{end}"


def _year(m):
    form = m[2].lower() if m[2] else "года"
    if m[3] and re.search(r"\b(?:в|к)$", _before(m)):
        form = "году"
    case = {"год": "n", "года": "g", "годом": "i", "году": "p"}[form]
    if form == "году" and re.search(r"\bк$", _before(m)):
        case = "d"
    return _words(m[1] or m[3], case, ordinal=True) + " " + form


_ORDINALS = {"й": "nm", "ый": "nm", "ой": "nm", "я": "nf", "ая": "nf", "е": "nn",
             "го": "gm", "му": "dm", "м": "pm", "ом": "pm", "ю": "af", "х": "gp"}
_ORDINAL = re.compile(rf"\b(\d+)[‑-]({'|'.join(_ORDINALS)})\b", re.I)


def _oblique(noun, case, singular):
    """Dative, instrumental and prepositional endings for the small unit vocabulary."""
    if noun == "евро":
        return noun
    if noun == "рубль":
        stem, endings = "рубл", ("ю", "ём", "е") if singular else ("ям", "ями", "ях")
    elif noun.endswith("а"):
        stem = noun[:-1]
        endings = ("е", "ей" if noun == "тысяча" else "ой", "е") if singular else ("ам", "ами", "ах")
    else:
        stem, endings = noun, ("у", "ом", "е") if singular else ("ам", "ами", "ах")
    return stem + endings["dip".index(case)]


# Unit forms: nominative, genitive singular, genitive plural, accusative singular.
_UNITS = {}
for aliases, forms in (
    ("сек", "секунда секунды секунд секунду"),
    ("мин", "минута минуты минут минуту"),
    ("ч", "час часа часов час"),
    ("₽ руб RUB", "рубль рубля рублей рубль"),
    ("$ USD", "доллар доллара долларов доллар"),
    ("€ EUR", "евро евро евро евро"),
    ("коп", "копейка копейки копеек копейку"),
    ("%", "процент процента процентов процент"),
    ("тыс", "тысяча тысячи тысяч тысячу"),
    ("млн", "миллион миллиона миллионов миллион"),
    ("млрд", "миллиард миллиарда миллиардов миллиард"),
):
    values = forms.split()
    for alias in aliases.lower().split() + values:
        _UNITS[alias] = values
    for case in "dip":
        for singular in (True, False):
            _UNITS[_oblique(values[0], case, singular)] = values
_UNITS["с"] = _UNITS["сек"]
_CENTS = {"рубль": "копейка копейки копеек копейку".split(), "доллар": "цент цента центов цент".split()}
_CENTS["евро"] = _CENTS["доллар"]

_SIGNS = {"+": "плюс", "-": "минус", "−": "минус", "±": "плюс-минус"}
_VALUE = r"(?:\d{1,3}(?:[ \u00a0\u202f]\d{3}(?!\d))+|\d+)(?:[.,]\d+)?"
_SCALES = "|".join(k for k, v in _UNITS.items() if v[0] in ("тысяча", "миллион", "миллиард"))
_ALIASES = "|".join(re.escape(a) for a in sorted(_UNITS.keys()-{"с"}, key=len, reverse=True))
_NUMBER = re.compile(
    rf"(?:(?P<sign>[+−±-]) *)?(?:(?P<currency>[$€₽]) *)?(?P<first>{_VALUE})"
    rf"(?: *(?:[-–—]|до) *(?P<last>{_VALUE}))?"
    # A detached с before another word is usually a preposition, e.g. Windows 11 с ИИ.
    rf"(?: *(?:(?P<scale>{_SCALES}) *(?P<suffix>[$€₽])|(?P<unit>{_ALIASES}|с(?! +\w))(?!\w)))?", re.I)
_VERSION = re.compile(r"(?<!\d)\d+(?:\.\d+)+")
_PRODUCT = re.compile(r"(?:[a-z]|верси[а-я]+|релиз|сборка|модель|идеограм|джи пи ти|джемини|клод)$")
_ACTION = re.compile(
    r"\b(?:(?:проверк|обработк|загрузк|выгрузк|сверк|отправк|подготовк|передач)(?:[аиуе]|ой)"
    r"|(?:анализ|поиск|импорт|экспорт)(?:[ауе]|ом)?"
    r"|(?:чтени|сравнени|копировани|удалени|сохранени)(?:[еяию]|ем))$")

# Only change the numeral. Leave the original noun, modifiers and spelling
# intact, including nouns whose nominative and accusative look identical.
_FEMININE = frozenset((
    "задача задачи задачу задач заявка заявки заявку заявок запись записи записей "
    "строка строки строку строк ошибка ошибки ошибку ошибок ссылка ссылки ссылку ссылок "
    "папка папки папку папок копия копии копию копий статья статьи статью статей "
    "страница страницы страницу страниц модель модели моделей таблица таблицы таблицу таблиц "
    "программа программы программу программ картинка картинки картинку картинок "
    "встреча встречи встречу встреч версия версии версию версий "
    "операция операции операцию операций проверка проверки проверку проверок "
    "новость новости новостей команда команды команду команд попытка попытки попытку попыток "
    "деталь детали деталей фотография фотографии фотографию фотографий "
    "позиция позиции позицию позиций неделя недели неделю недель штука штуки штуку штук "
    "часть части частей дорожка дорожки дорожку дорожек сцена сцены сцену сцен "
    "вкладка вкладки вкладку вкладок кнопка кнопки кнопку кнопок "
    "дата даты дату дат цифра цифры цифру цифр "
    "поставка поставки поставку поставок единица единицы единицу единиц "
    "опечатка опечатки опечатку опечаток "
    "поправка поправки поправку поправок"
).split())
_NEUTER = {
    "окно", "видео", "фото", "письмо", "изображение", "поле", "задание", "слово",
    "сообщение", "событие", "обновление", "приложение", "место", "устройство",
    "уведомление", "напоминание", "действие", "решение", "предложение", "вложение",
}
_GENITIVE = re.compile(
    r"\b(?:от|до|около|без|свыше|менее|более|вместо|после|из|для|порядка|кроме|возле|"
    r"среди|против|вокруг|насчёт|насчет|не\s+хватает|нет)$")
_NEXT_NOUN = re.compile(
    r"\s+(?P<adj>(?:[а-яё]+(?:ую|юю|ая|яя|ое|ее|ые|ие|ых|их|ой|ей)\s+){0,2})(?P<noun>[а-яё]+)\b", re.I)
_ACCUSATIVE = re.compile(
    r"\b(?:наш[её]л|нашла|(?:созда|добави|сохрани|откры|закры|провери|удали|получи|"
    r"отправи|восстанови|скача|загрузи|обработа|выбра|прочита|сравни|подключи|"
    r"использова|заказа|запусти|состави|записа|установи)л[аи]?|[а-яё]+(?:ать|ять|ить|еть|уть)|"
    r"открыть|закрыть|прочесть)$")


def _count(m, before, case):
    """Select gender and case where the adjacent Russian words disambiguate them."""
    tail = m.string[m.end():m.end()+80].lower()
    match = _NEXT_NOUN.match(tail)
    if not match or "." in m["first"] or "," in m["first"]:
        return case, "m"
    noun, modifier = match["noun"], match["adj"].rstrip()
    # -ие and -ей can end both adjectives and nouns.
    initial = modifier.split()[0] if modifier else ""
    if initial in _FEMININE or initial in _NEUTER:
        noun, modifier = initial, ""
    if noun == "и" and re.match(r"\s+и\s+(?:ту|та|той)\s+же\b", tail):
        return case, "f"
    if noun in {"из", "или"}:
        more = re.match(r"\s+(?:из|или)\s+\d+\s+([а-яё]+)\b", tail)
        if more:
            noun = more[1]
        elif re.match(r"\s+из них (?:не )?[а-яё]+(?:лась|ла|на)\b", tail):
            return case, "f"
    if noun in {"из", "по", "до", "на", "и", "а", "но", "или", "за"}:
        return case, "m"
    if re.search(r"\b(?:с|со)$", before) and noun in {"утра", "дня", "вечера", "ночи"}:
        return "g", "m"
    gender = "m"
    if noun in _FEMININE or modifier.endswith(("ая", "яя", "ую", "юю")):
        gender = "f"
    elif noun in _NEUTER or modifier.endswith(("ое", "ее")):
        gender = "n"
    # Reuse the governing verb over a compact list of objects only.
    governing = before
    if noun.endswith("ь") and before.endswith((" и", ",")):
        context = m.string[max(0, m.start()-96):m.start()].lower().rstrip()
        governing = re.sub(r"(?:\s+\d+\s+[а-яё]+(?:,|\s+и))+$", "", context)
    if _ACTION.search(before) and (noun in _FEMININE or re.fullmatch(
            r"(?:документ|файл|отч[её]т|заказ|проект|результат)(?:а|ов)|писем|окон|изображений", noun)):
        case = "g"
    elif re.search(r"\b(?:с|со|между)$", before) and noun.endswith(("ами", "ями")):
        case = "i"
    elif re.search(r"\b(?:в|на|об|о)$", before) and noun.endswith(("ах", "ях")):
        case = "p"
    elif gender == "f" and case == "n" and (
            noun.endswith(("у", "ю")) or modifier.endswith(("ую", "юю"))
            or noun.endswith("ь") and _ACCUSATIVE.search(governing)):
        case = "a"
    return case, gender


def _time(m):
    hour, minute, second = m.groups()
    before = _before(m)
    # A media timestamp also has seconds. Keep the three fields distinct.
    if second is not None:
        return " ".join(_words(n) for n in (str(int(hour)), minute, second))
    hour = str(int(hour))
    case = ("g" if re.search(r"\b(?:с|со|от|до|после|около)$", before)
            else "d" if re.search(r"\b(?:к|ко)$", before) else "n")
    if minute == "00" and hour == "0":
        if case == "g" or case == "d":
            return "полуночи"
        return "полночь"
    if minute == "00" or case != "n":
        result = _value(hour, case, _UNITS["ч"])
        if minute != "00":
            result += " " + _value(str(int(minute)), case, _UNITS["мин"])
        return result
    return _words(hour) + " " + _words(minute)


def _separate(m, word):
    prefix = " " if m.start() and m.string[m.start()-1].isalnum() else ""
    suffix = " " if m.string[m.end():m.end()+1].isalpha() else ""
    return prefix + word + suffix


def _version(m):
    if m[0].count(".") == 1 and not _PRODUCT.search(_before(m)):
        return m[0]
    return _separate(m, " точка ".join(_words(n) for n in m[0].split(".")))


def _value(token, case, forms, *, include_unit=True, gender="m"):
    whole, _, fraction = "".join(token.split()).replace(",", ".").partition(".")
    if forms:
        gender = "f" if forms[0].endswith("а") else "m"
    if fraction:
        if forms and forms[0] in _CENTS and len(fraction) <= 2:
            cents = str(int(fraction.ljust(2, "0")))
            price = _value(whole, case, forms)
            return price if cents == "0" else price + " " + _value(cents, case, _CENTS[forms[0]])
        if whole == "1" and fraction == "5":
            word = "полутора" if case not in ("n", "a") else "полторы" if gender == "f" else "полтора"
        # num2words converts very small decimals to scientific notation.
        elif len(fraction) > 6 or len(whole) > 15 or len(whole) > 1 and whole.startswith("0"):
            word = _words(whole) + " запятая " + _spell(fraction)
        else:
            word = num2words(whole + "." + fraction, lang="ru")
        form = 1
    else:
        word = _words(whole, case, gender)
        n = int(whole[-2:])
        if case in "dip" and forms and include_unit:
            return word + " " + _oblique(forms[0], case, n % 10 == 1 and n != 11)
        if 11 <= n <= 14:
            form = 2
        elif n % 10 == 1:
            form = {"g": 1, "a": 3}.get(case, 0)
        else:
            form = 1 if case != "g" and n % 10 in (2, 3, 4) else 2
    return word + (" " + forms[form] if forms and include_unit else "")


def _number(m):
    before = _before(m)
    unit = (m["scale"] or m["unit"] or m["currency"] or "").lower()
    forms = _UNITS.get(unit)
    short_range = m["last"] and re.search(r"\b(?:за|через|на|в)$", before)
    if short_range:
        case = "a"
    elif m["last"] or _GENITIVE.search(before):
        case = "g"
    elif re.search(r"\b(?:за|через|на|в)$", before) or (forms and forms[3] == unit and unit.endswith("у")):
        case = "a"
    elif (re.search(r"\b(?:к|ко)$", before) or
          (before.endswith("по") and re.match(r"\s+[а-яё]+(?:ам|ям)\b", m.string[m.end():], re.I))):
        case = "d"
    elif re.search(r"\bпри$", before):
        case = "p"
    elif forms and re.search(r"\b(?:с|со|между)$", before):
        case = "i"
    else:
        case = "n"
    gender = "m"
    if not unit and not m["sign"]:
        case, gender = _count(m, before, case)
    word = _value(m["first"], case, forms, include_unit=not m["last"], gender=gender)
    if m["last"]:
        end = _value(m["last"], case, forms, gender=gender)
        start = "" if re.search(r"\b(?:от|с|со)$", before) else "от "
        word = word + "-" + end if short_range else start + word + " до " + end
    if m["sign"]:
        word = _SIGNS[m["sign"]] + " " + word
    currency = m["currency"] or m["suffix"]
    if currency and forms[0] in ("тысяча", "миллион", "миллиард"):
        word += " " + _UNITS[currency][2]
    return _separate(m, word)


def expand(text: str) -> str:
    """Keep punctuation, stress marks and Latin words for the subsequent TTS passes."""
    if not any(c.isdigit() for c in text):
        return text
    text = re.sub(r"(?<=\d)[⁰¹²³⁴⁵⁶⁷⁸⁹]+", lambda m: " в степени " + m[0], text)
    text = "".join(str(digit(c)) if c.isdigit() else c for c in text)
    text = _DATE.sub(_date, text)
    text = _DAY.sub(_day, text)
    text = _YEAR.sub(_year, text)
    text = _TIME.sub(_time, text)
    text = _ORDINAL.sub(lambda m: _words(m[1], *_ORDINALS[m[2].lower()], ordinal=True), text)
    text = re.sub(r"(?<=[a-zа-яё])[‑-](?=\d)", " ", text, flags=re.I)
    text = _VERSION.sub(_version, text)
    return _NUMBER.sub(_number, text)
