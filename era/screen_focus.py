"""Rank visible controls using the current user request, before truncation."""
from __future__ import annotations

import re
from contextlib import contextmanager
from contextvars import ContextVar


_goal = ContextVar("era_window_goal", default=frozenset())
_phrases = ContextVar("era_window_phrases", default=frozenset())
_rows = ContextVar("era_window_rows", default=())
_keep_filters = ContextVar("era_keep_filters", default=None)
_STATE_FILTER = re.compile(
    r"\b(?:(?:среди|из|спис(?:ок|ке)|фильтр\w*)\s+(открыт|закрыт)(?:ых|ые)\b|"
    r"(открыт|закрыт)\w*\s+(?:задач|обращени|запрос|проблем|заяв|тикет|вопрос|issues?|баг|ошибк)\w*\b|"
    r"(?:is|state|status):(open|closed)\b)", re.I)
_RETAIN = re.compile(r"\b(?:(?:сохрани\w*|остав\w*|с сохранением|не (?:удал|меня|сбр|трога|стира)\w*|"
                     r"без (?:сброса|смены|удаления))\b.{0,44}?\b(?:фильтр|услови|ограничени)\w*|"
                     r"(?:фильтр|услови)\w*\b.{0,24}?\bне (?:удал|меня|сбр|трога|стира)\w*)", re.I)
_QUALIFIER = re.compile(r'(?<!\S)(-?[a-zA-Zа-яА-Я_][-а-яА-Я\w]{0,25}:(?:"[^"\r\n]{1,90}"|[^\s"\\/]{1,90}))(?=\s|$)')
_IGNORED = frozenset("открой найди через экран экране chrome браузер браузере окно окна "
                     "кнопку нажми странице сайта сайте есть нужно только которое какой какой-то скажи "
                     "назови текущей ссылку текст поле введи напиши список списке первый первую".split())


_RANK = re.compile(
    r"(?ix)(?<![\w./-])(?:№\s*|\#|(?:мест\w*|позици\w*|строк\w*|ранг\w*|rank|row)\s*"
    r"(?:номер\s*|№\s*|\#)?)(\d{1,6})(?![\w/-]|\.\d)|"
    r"(?<![\w./-])(\d{1,6})(?:-?(?:м|е|я|й|ю|го|ом|ой|ая|ое|st|nd|rd|th))?"
    r"\s+(?:мест\w*|позици\w*|строк\w*|ранг\w*|rank|row)\b")

def rank_terms(text):
    """Keep only short literal row identifiers. Version and URL numbers do not count."""
    cleaned = re.sub(r"https?://\S+", "", text or "", flags=re.I)
    return tuple(dict.fromkeys(m[0] for m in _RANK.finditer(cleaned)))[:6]


def rank_numbers(text):
    return tuple(next(group for group in match.groups() if group)
                 for term in rank_terms(text) if (match := _RANK.fullmatch(term)))


_MONTH_NAMES = (
    r"январ[ьяе]|jan(?:uary)?", r"феврал[ьяе]|feb(?:ruary)?", r"март[ае]?|mar(?:ch)?",
    r"апрел[ьяе]|apr(?:il)?", r"ма[йея]|may", r"июн[ьяе]|jun(?:e)?", r"июл[ьяе]|jul(?:y)?",
    r"август[ае]?|aug(?:ust)?", r"сентябр[ьяе]|sep(?:tember)?", r"октябр[ьяе]|oct(?:ober)?",
    r"ноябр[ьяе]|nov(?:ember)?", r"декабр[ьяе]|dec(?:ember)?")
_MONTH = "(?:" + "|".join(_MONTH_NAMES) + ")"
_PERIOD = re.compile(rf"\b({_MONTH})(?:\s+(?:и|and)\s+({_MONTH}))?\s+((?:19|20)\d\d)\b", re.I)


def period_labels(text):
    """Only an owner-specified month AND year may match an equivalent numeric label."""
    labels = set()
    for a, b, year in _PERIOD.findall(re.sub(r"https?://\S+", "", text or "", flags=re.I)):
        for word in (a, b):
            if word:
                month = next(i for i, pat in enumerate(_MONTH_NAMES, 1) if re.fullmatch(pat, word, re.I))
                labels.update((f"{month:02}/{year}", f"{month:02}.{year}", f"{year}-{month:02}"))
        if len(labels) >= 18:
            break
    return labels


def requested_rows():
    return _rows.get()


def words(text):
    return {s for s in re.findall(r"[a-zа-я0-9]{3,}", str(text).casefold().replace("ё", "е"))
            if s not in _IGNORED}


def _labels(request):
    """Owner terms, row numbers and equivalent month/year labels only."""
    tokens = re.findall(r"[\w]+(?:[-.:][\w]+)*", request.replace("ё", "е").casefold())[:110]
    parts = set(rank_numbers(request)) | period_labels(request)
    for i, term in enumerate(tokens):
        if re.fullmatch(r"\d{1,6}(?:\.\d{1,6}){2,5}", term):
            parts.add(term)
        if term in _IGNORED or not any(c.isalpha() for c in term):
            continue
        for end in range(i+1, min(i+5, len(tokens))+1):
            name = " ".join(tokens[i:end])
            if 3 <= len(name) <= 72 and not re.search(r"\d{7,}|[\w-]{35,}", name):
                parts.add(name)
    return frozenset(parts)


def page_terms():
    return _phrases.get()


@contextmanager
def goal(text):
    request = str(text).split("\n[прикреплённые файлы:", 1)[0][:3500]
    token = _goal.set(words(request))
    phrases = _phrases.set(_labels(request))
    rows = _rows.set(rank_terms(request))
    states = {eng or ("open" if (a or b) == "открыт" else "closed")
              for a, b, eng in _STATE_FILTER.findall(request.casefold())}
    policy = _keep_filters.set((bool(_RETAIN.search(request)), states))
    try:
        yield
    finally:
        _goal.reset(token)
        _phrases.reset(phrases)
        _rows.reset(rows)
        _keep_filters.reset(policy)


def filter_warning(field, text, replace):
    """Do not silently drop existing search qualifiers, or rewrite the model's query."""
    if (not field or field.get("область") != "страница" or field.get("защищено")
            or not re.search("поиск|искать|фильтр|search|filter", field.get("text", ""), re.I)):
        return ""
    old = str(field.get("значение") or "")
    if not old.strip():
        return ""
    must_keep, states = _keep_filters.get() or (False, set())
    expected = {m.casefold() for m in _QUALIFIER.findall(old)}
    if not must_keep:
        if len(states) != 1:
            return ""
        expected = {item for item in expected if item.partition(":")[0] in {"is", "state", "status"}
                    and item.partition(":")[2] in states}
    wanted = {m.casefold() for m in _QUALIFIER.findall(text)}
    if expected and (not replace or expected - wanted):
        return ("Запрос потеряет нужный фильтр. Возьми имеющиеся условия из значения поля "
                "и отправь полный запрос одним ui_type с replace=true. После ввода сверь поле.")
    return ""


def current():
    return _goal.get()


def ocr_language(controls):
    """Choose one installed Windows language from visible document text only."""
    text = " ".join(i.get("text", "") for i in controls
                    if i.get("область") == "страница" and i.get("тип") in ("Text", "Hyperlink"))
    latin = len(re.findall("[A-Za-z]", text))
    if latin > 48 and latin > 3 * len(re.findall("[а-яёА-ЯЁ]", text)):
        return "en-US"
    return "ru"


def location(items):
    """Use the visible address. Only a standalone numeric page may survive the query."""
    for item in items:
        if (item.get("область") != "окно" or item.get("тип") not in {"Edit", "ComboBox"}
                or item.get("фокус") or item.get("защищено") or item.get("значение_обрезано")
                or not re.search(r"адресн\w+ строк|address (?:and search|bar)", item.get("text", ""), re.I)):
            continue
        raw = str(item.get("значение", "")).partition("#")[0]
        value, _, query = raw.partition("?")
        if re.fullmatch(r"(?:https?://)?(?:[a-z0-9-]+\.)+[a-z]{2,24}(?:/[\w./~+-]*)?", value, re.I):
            if len(value) <= 240 and not re.search(r"[A-Za-z0-9_-]{36,}|/(?:tokens?|invite|reset)/", value, re.I):
                return value + ("?" + query if re.fullmatch(r"page=[1-9][0-9]{0,5}", query) else "")
    return ""


def tab_strip(items):
    """Return visible tab handles only for a requested cross-tab operation."""
    if not any(w.startswith(("вклад", "переключ", "tabs")) for w in current()):
        return []
    tabs = sorted((i for i in items if i.get("тип") == "TabItem"
                   and i.get("область") == "окно"), key=lambda t: (t["y0"], t["x0"]))
    if not tabs:
        return []
    return [f'{t["ref"]} {t["text"][:100]}' for t in tabs if t["y0"] < tabs[0]["y0"] + 20][:18]


def wide_lines(items):
    """Read contiguous visible text runs, preserving original delimiters in code."""
    rows = {}
    for item in items:
        panel = item.get("панель_x")
        if panel and "фрагмент" in item:
            rows.setdefault((tuple(panel), item["y0"]), []).append(item)
    lines = []
    for (panel, _), tokens in rows.items():
        tokens.sort(key=lambda item: item["x0"])
        right = None
        line = ""
        for item in tokens:
            if right is not None and (item["x0"] - right > 4 or item["x0"] < right - 3):
                line += " … "
            line += item["фрагмент"]
            right = item["x1"]
        lines.append(dict(ref=tokens[0]["ref"], текст=line[:600],
                          слева=panel[4] > 0, справа=panel[4] < 100, обрезано=len(line) > 600))
        if len(lines) >= 8:
            break
    return lines


def adjacent(matches, items):
    """Short visible values beside a label, for a targeted read of a dense page."""
    if not 1 <= len(matches) <= 4:
        return []
    output = []
    for row in matches:
        if row.get("тип") not in {"Text", "ListItem"} or row.get("защищено") or row.get("ячейка"):
            continue
        near = []
        for item in items:
            if (item is row or item.get("защищено") or item.get("тип") not in {"Text", "ListItem", None}
                    or item.get("область", "страница") != "страница"):
                continue
            value = item.get("text", "").strip()
            if len(value) > 80 or not re.search(r"\d", value) or value == row.get("text"):
                continue
            below = item["y0"] - row["y1"]
            after = item["x0"] - row["x1"]
            distance = abs(item["x0"] - row["x0"])
            if -4 <= below <= 26 and distance < 55:
                near.append((below+distance, "под", value))
            elif -3 <= after < 100 and abs(row["y0"]-item["y0"]) < 6:
                near.append((after, "правее", value))
        if near:
            _, where, value = min(near)
            output.append({where: row.get("text", "")[:80], "текст": value})
    return output


_MEASURE = re.compile(
    r"[\d]+(?:[.,\u00a0 ]\d+)*\s*(?:[кмгтпkmgtp]?[iи]?[bб](?:айт\w*)?|%|₽|€|\$|"
    r"(?:к|м|с|мк)?(?:м|г|с|л)|km|kg|mm|cm|ms|hz|px|fps|°[cс])", re.I)
_DIGEST = re.compile(r"(?:sha-?\d{1,3}|md5)[: ]+[a-f0-9]{24,}", re.I)


def grid_rows(selected, visible):
    """Only group visible cells from one UIA row with matching vertical bounds."""
    groups = {}
    selected_ids = {v["ref"] for v in selected if v.get("ref")}
    for cell in visible:
        if (not cell.get("ячейка") or cell.get("номер_ряда") is None or cell.get("защищено")
                or cell.get("область") != "страница"):
            continue
        key = cell["y0"], cell["y1"], cell["номер_ряда"]
        groups.setdefault(key, []).append(cell)
    lines = []
    for key in sorted(groups):
        cells = sorted(groups[key], key=lambda cell: cell["x0"])
        if len(cells) < 2 or not any(c.get("ref") in selected_ids for c in cells):
            continue
        right = None
        line = []
        for cell in cells:
            if right is not None:
                if cell["x0"] < right - 2:
                    break
                if cell["x0"] > right + 3:
                    line.append("…")
            line.append(" ".join(cell["text"].split()) + ("…" if cell.get("имя_обрезано") else ""))
            right = cell["x1"]
        else:
            lines.append(line)
    return lines[:14]


def table_values(selected, visible):
    """Pair a short measurement with its unique, visible row. No new action targets."""
    def midpoint(item):
        return (item["y0"] + item["y1"]) // 2

    labels = [v for v in visible if v.get("область") == "страница"
              and v.get("тип") in {"Hyperlink", "ListItem"} and v.get("text")
              and v.get("y1", 0) - v.get("y0", 0) in range(8, 74)]
    if not labels:
        return []
    chosen = {v["ref"] for v in selected if "ref" in v}
    pairs = []
    seen = set()
    for value in visible:
        if value.get("тип") not in {"Text", "OCR", None} or value.get("область", "страница") != "страница":
            continue
        text = (value.get("text") or "").strip()
        if not (1 < len(text) < 30 and _MEASURE.fullmatch(text) and "y0" in value):
            continue
        same = [v for v in labels if abs(midpoint(v) - midpoint(value)) <= 5 and v["x0"] < value["x0"]]
        links = [v for v in same if v["тип"] == "Hyperlink" and v["x1"] <= value["x0"]]
        possible = links or [v for v in same if v["тип"] == "ListItem" and text in v["text"]]
        if len(possible) != 1 or possible[0].get("ref") not in chosen:
            continue
        name = _DIGEST.split(possible[0]["text"], maxsplit=1)[0].strip()
        if not name or len(name) > 150 or name == text or (name, text) in seen:
            continue
        seen.add((name, text))
        source = "UIA" if value.get("тип") == "Text" else "OCR"
        if source == "OCR" and any(
                row["тип"] == "ListItem" and row["text"].startswith(name) and text in row["text"][len(name):]
                for row in same):
            source = "UIA + OCR"
        pairs.append(dict(строка=name, справа=text, чтение=source))
    return pairs[:12]


def select(items, query=None, *, scope="auto", offset=0, meta=None):
    if scope not in ("auto", "page", "window", "all"):
        raise ValueError("Выбери область page, window, all или auto.")
    if type(offset) is not int or not 0 <= offset <= 4000:
        raise ValueError("offset должен быть неотрицательным целым числом до 4000.")
    page = any(item.get("область") == "страница" for item in items)
    original = items
    needle = " ".join(str(query or "").casefold().split())
    if page and scope == "auto":
        scope = "all" if needle else "page"
    if page and scope != "window" and meta is not None:
        if any(v.get("область") == "окно" and v.get("тип") == "Button"
               and v.get("text", "").strip().casefold() in {
                   "остановить загрузку", "остановить загрузку страницы", "stop loading", "stop loading this page"
               } for v in items):
            meta["загрузка"] = True
        found = next((v["совпадения_запроса"] for v in items if v.get("совпадения_запроса")), {})
        if found and not offset and not any(v.get("защищено") or v.get("popup") for v in items):
            matches = {word: {"всего": n, "выше": above, "ниже": below}
                       for word, (n, above, below) in found.items() if word in page_terms()}
            if matches:
                anchors = next((v["метки_разделов"] for v in items if v.get("метки_разделов")), {})
                for term, item in matches.items():
                    if anchors.get(term) in page_terms():
                        item["ближайшая_метка_перед_ними"] = anchors[term]
                targets = next((v["внутри_раздела"] for v in items if v.get("внутри_раздела")), {})
                for word, (title, pos) in targets.items():
                    if word in matches and title in page_terms():
                        matches[word]["номер_на_странице"] = pos
                        matches[word]["переход_через_ui_scroll"] = {"query": word, "after": title}
                        matches[word].pop("ближайшая_метка_перед_ними", None)
                keys = [word for word in matches if re.fullmatch(r"\d{1,6}|\d\d[./]\d{4}|\d{4}-\d\d", word)]
                order = list(dict.fromkeys(keys + list(matches)))
                meta["метки_за_краем"] = {word: matches[word] for word in order[:6]}
                if any("переход_через_ui_scroll" in d for d in matches.values()):
                    meta["переход"] = ("Найдена повторяющаяся надпись именно в указанном разделе. "
                                       "Для перехода используй указанные query и after в ui_scroll. "
                                       "Одноимённые кнопки рядом могут относиться к другой части страницы.")
                else:
                    meta["переход"] = ("Используй ui_scroll с query и, при повторах, "
                                       "меткой раздела в after или номером occurrence.")
        if tabs := tab_strip(items):
            meta["вкладки"] = tabs
        if addr := location(items):
            meta["видимый_адрес"] = addr
    if scope != "window" and any(v.get("popup") for v in items):
        # While a native dropdown is open, page links are not usable.
        items = [v for v in items if v.get("popup") or
                 (v.get("тип") == "ComboBox" and v.get("раскрыто"))]
        original = items
        if meta is not None:
            meta["меню"] = "Выбери видимый пункт или закрой список клавишей Esc."
    if scope == "page":
        items = [it for it in items if it.get("область") == "страница"]
    elif scope == "window":
        items = [it for it in items if it.get("область") != "страница" and it.get("тип")]
    if page:
        # A list row advertises the same label as its link. The centre of the
        # whole row can be a blank area or a completely different action.
        controls = {v.get("text") for v in items if v.get("тип") in {"Hyperlink", "Button"}}
        items = [v for v in items if not (v.get("тип") == "Text" and v.get("text") in controls
                 and any(u.get("тип") in {"Hyperlink", "Button"} and u.get("text") == v["text"]
                         and u["y0"] - 3 <= v["y0"] < u["y1"] for u in items))]
        links = [v for v in items if v.get("тип") == "Hyperlink" and len(v.get("text", "")) > 12]
        items = [v for v in items if v.get("тип") != "ListItem" or not any(
            v.get("text", "").startswith(link["text"]) and v["y0"] <= link["y0"] < v["y1"]
            for link in links)]
    if needle:
        if meta is not None:
            meta["фильтр"] = True
        matches = [it for it in items if any(needle in " ".join(str(it.get(key, "")).casefold().split())
                                           for key in ("text", "заголовок"))]
        if (page and meta is not None and scope != "window" and not offset and
                not any(it.get("защищено") for it in original)):
            nearby = adjacent([v for v in matches if v.get("область") == "страница"], original)
            if nearby:
                meta["рядом_на_экране"] = nearby
        if not matches and meta is not None and page and scope != "window" and not offset:
            menus = [it for it in items if it.get("область") == "страница" and it.get("text")
                     and (it.get("открывает") or "раскрыто" in it
                          or it.get("тип") in ("MenuItem", "ComboBox"))]
            if not menus:
                menus = [it for it in items if it.get("область") == "страница"
                         and it.get("тип") == "Button" and it.get("text")]
            if menus:
                meta["другие_кнопки"] = [it["ref"] + " " + it["text"][:80] for it in menus[:12]]
            meta["совпадений"] = 0
            meta["поиск_по_странице"] = ("В окне совпадений нет. Для перехода к надписи по всей "
                                          "странице используй ui_scroll с query и при необходимости after.")
        items = matches
    requested = _goal.get()

    def rank(item):
        name = str(item.get("text", "")) + " " + str(item.get("заголовок", ""))
        hits = len(requested.intersection(words(name))) if requested else 0
        return (not item.get("фокус", False), not item.get("тип"), -hits,
                not (item.get("раскрыто") or item.get("тип") == "MenuItem"),
                item.get("тип") not in {"Edit", "ComboBox"},
                item.get("y0", 0) // 12, item.get("x0", 0))

    items.sort(key=rank)
    if meta is not None:
        if page:
            meta["область"] = scope
        if len(items) > 80 or offset:
            meta["всего_элементов"] = len(items)
            if offset + 80 < len(items):
                meta["дальше"] = offset + 80
    selected = items[offset:offset+80]
    if page and scope == "page":
        # Rank before cutting the viewport, then keep the physical order of list rows.
        selected.sort(key=lambda i: (i.get("y0", 0) // 10, i.get("x0", 0)))
    if (page and scope != "window" and meta is not None
            and not any(v.get("защищено") or v.get("popup") for v in original)):
        if pairs := table_values(selected, original):
            meta["строки_на_экране"] = pairs
        if grid := grid_rows(selected, original):
            meta["строки_таблицы"] = grid
    if meta is not None and (lines := wide_lines(selected)):
        meta["широкие_строки"] = lines
    return selected
