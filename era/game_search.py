"""Публичные объявления издателей и руководства Steam по точному названию игры."""
from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from functools import lru_cache
import re
import time
from urllib.parse import quote_plus, urljoin, urlsplit

import httpx
from bs4 import BeautifulSoup

from era.web_query import WebQuery, _forms, normalize


_GAME = re.compile(r"\b(?:игр[аыеу]|steam|game|гейм\w*|гайд|прохождение|квест\w*|"
                   r"quest|gameplay|walkthrough|guide|wiki|fandom|mission|dlc)\b", re.I)
_HELP = re.compile(r"\b(?:how to|как получить|как вырастить|инструкци\w*)\b", re.I)
_NAME = re.compile(r"\b[A-Z][\w'-]*(?:\s+(?:(?:of|the|and) )?(?:[A-Z\d][\w'-]*)){1,7}\b")
_QUOTES = re.compile(r'["«“]([^"»”\n]+)["»”]')
_POSSESSIVE = re.compile(r"\b([a-z0-9-]+ [a-z0-9-]+'s [a-z0-9-]+)\b", re.I)
_META = set(("the how what who from about where this that with into guide guides walkthrough "
             "official tips requirements instructions update updates wiki fandom game steam "
             "get obtain unlock find full steps step gameplay mission quest latest как для где или это мне "
             "игре игра гайд инструкция инструкцию получить заполучить найти сделать").split())
_NETWORK_ERRORS = (ValueError, TypeError, KeyError, httpx.HTTPError)


def _names(query):
    """Кандидаты для каталога, не доказательство существования игры."""
    raw = re.sub(r"[‘’\x60]", "'", query.query)
    if query.site or len(raw) > 280 or re.search(r"[@/\\]|://", raw):
        return []
    quotes = _QUOTES.findall(raw)
    titles = _NAME.findall(raw)
    possessive = _POSSESSIVE.findall(raw)
    # Два названия в кавычках или длинная группа имён с короткими словами
    # часто обозначают название игры вместе с предметом или заданием.
    composite = any(len(t.split()) >= 4 and min(map(len, t.split())) <= 2 for t in titles)
    if not (_GAME.search(raw) or composite
            or (possessive and (quotes or re.search(r"[а-яё]", raw, re.I)
                                or (raw.startswith(possessive[0]) and len(raw.split()) >= 5)))
            or (_HELP.search(raw) and (titles or possessive))):
        return []
    groups = [*possessive, *sorted(quotes, key=len, reverse=True), *titles]
    if not groups and _GAME.search(raw):
        groups = re.findall(r"[a-z0-9'-]+(?: +[a-z0-9'-]+){1,5}", _GAME.sub(" ", raw), re.I)
    names = []
    for group in groups:
        words = group.split()
        while words and words[-1].lower() in _META:
            words.pop()
        if not words or (len(words) == 1 and not _GAME.search(raw)):
            continue
        for n in dict.fromkeys((len(words), 3, 2) if len(words) >= 4 else (len(words),)):
            candidate = " ".join(words[:n])
            if not re.fullmatch(r"[\w '\-]{2,80}", candidate):
                continue
            names.append(candidate)
            if n == 3 and words[2].lower().endswith("s"):
                # Распознавание иногда переносит английское 's на следующее слово.
                names.append(f"{words[0]} {words[1]}'s {words[2][:-1]}")
    return list(dict.fromkeys(names))[:4]


def _topic(query, name):
    """Не требуем от модели правильного порядка названия и уточнения."""
    title = set(normalize(name).split())
    title.update(t[:-1] for t in list(title) if t.endswith("s"))
    return list(dict.fromkeys(t for t in normalize(query.query).split() if len(t) >= 3
                              and t not in _META and t not in title and t.removesuffix("s") not in title))


def _passage(text, terms, limit=370):
    """Выбираем фрагменты с условиями и шагами, сохраняя порядок оригинала."""
    sentences = [s.strip() for s in re.split(r"\n+|(?<=[.!?])\s+", text) if len(s.strip()) >= 24]
    wanted = set(map(_forms, terms))

    def score(s):
        matches = len(wanted.intersection(map(_forms, normalize(s).split())))
        action = bool(re.search(r"\b(?:should|must|visit|unlock|complete|missions?|quests?|start)\b", s, re.I))
        return matches * 3 + int(action)

    best = sorted(range(len(sentences)), key=lambda i: -score(sentences[i]))[:3]
    return " ".join(sentences[i] for i in sorted(best))[:limit] or text[:limit]


@lru_cache(maxsize=24)
def _find_game(name: str, window: int):
    from era.web import _fetch_limited

    # Название сверяем по английскому каталогу. Без параметра страны
    # storesearch иногда возвращает успешный ответ с пустым списком.
    url = "https://store.steampowered.com/api/storesearch/?l=english&cc=US&term=" + quote_plus(name)
    for game in _fetch_limited(url, timeout=4).json().get("items", []):
        if (game.get("type") in (None, "app") and str(game.get("id")).isdigit()
                and normalize(game["name"]) == normalize(name)):
            return int(game["id"]), game["name"]
    return None


@lru_cache(maxsize=4)
def _announcements(app: int, window: int):
    from era.web import _fetch_limited

    url = ("https://api.steampowered.com/ISteamNews/GetNewsForApp/v2/"
           f"?appid={app}&count=250&maxlength=5500&feeds=steam_community_announcements")
    return _fetch_limited(url, timeout=5).json()["appnews"]["newsitems"]


@lru_cache(maxsize=8)
def _release_links(app, name, window):
    """Только подтверждённый сайт игры и его собственное оглавление обновлений."""
    from era.web import _fetch_limited

    url = f"https://store.steampowered.com/api/appdetails?appids={app}&filters=basic"
    data = _fetch_limited(url, timeout=4).json()[str(app)]["data"]
    home = data.get("website") or ""
    domain = normalize(name).replace(" ", "")
    if (data.get("steam_appid") != app or normalize(data["name"]) != normalize(name)
            or not re.fullmatch(r"https://(?:www\.)?" + re.escape(domain) + r"\.[a-z]{2,14}/?", home, re.I)):
        return ()

    def links(page):
        r = _fetch_limited(page, timeout=4)
        if urlsplit(str(r.url)).netloc != urlsplit(home).netloc:
            return
        for a in BeautifulSoup(r.text, "html.parser").select("a[href]"):
            u = urljoin(page, a["href"])
            p = urlsplit(u)
            if (p.scheme != "https" or p.netloc != urlsplit(home).netloc or p.query or p.fragment
                    or not re.fullmatch(r"/[\w/-]{2,120}", p.path)):
                continue
            label = (a.find(["h1", "h2", "h3"]) or a).get_text(" ", strip=True)
            if 3 <= len(label) <= 120:
                yield label, u

    direct = list(links(home))
    index = next((url for label, url in direct if re.fullmatch(
        r"release (?:log|notes)|updates|patch notes|changelog|обновления", label, re.I)), None)
    return tuple(direct + list(links(index)) if index else direct)


def _official(app, name, terms, window):
    from era.web import _page

    candidates = []
    for label, url in _release_links(app, name, window):
        words = normalize(label).split()
        matched = set(words).intersection(terms)
        if matched:
            candidates.append((len(matched), -len(words), url))
    if not candidates:
        return []
    _, _, url = max(candidates)
    title, text = _page(url, ttl=12, timeout=5)
    if not set(normalize(text).split()).intersection(terms):
        return []
    return [(title if normalize(name) in normalize(title) else name + " — " + title,
             url, _passage(text, terms, 490))]


def _publisher(app, name, terms, window):
    from era.web import _cache_put

    rows = []
    posts = _announcements(app, window)
    for item in posts:
        if item.get("appid", app) != app:
            continue
        title, url = item["title"], item["url"]
        # Храним текст только по ссылке на это объявление. Не позволяем
        # внешним ссылкам из ленты подменять кэш других сайтов.
        if not re.fullmatch(r"https://steamstore-a\.akamaihd\.net/news/externalpost/"
                            r"steam_community_announcements/\d+", url):
            continue
        if normalize(name) not in normalize(title):
            title = f"{name} — {title}"
        text = re.sub(r"\{STEAM_CLAN_IMAGE\}/\S+", "", item.get("contents", "")).strip()
        if len(text) < 80:
            continue
        heading = set(normalize(title).split()).intersection(terms)
        content = set(normalize(text).split()).intersection(terms)
        if heading or len(content) >= min(len(terms), 2):
            rows.append((4 * len(heading) + len(content), title, url, text))
    hits = []
    best = max([score for score, *_ in rows], default=0)
    for score, title, url, text in sorted(rows, key=lambda r: -r[0])[:4]:
        if score * 2 < best:
            break
        _cache_put("page", url, {"title": title, "body": text})
        hits.append((title, url, _passage(text, terms)))
    if hits and any(item.get("appid") == app for item in posts):
        try:
            hits = _official(app, name, terms, window) + hits
        except _NETWORK_ERRORS:
            pass
    return hits


def _guides(app, name, query, terms):
    from era.web import _fetch_limited

    lang = "russian" if query.language == "ru" else "english"
    same_language = [word for word in terms if bool(re.search(r"[а-яё]", word)) == (lang == "russian")]
    keywords = (same_language or terms)[:2]
    term = next((t for t in reversed(keywords) if not t.endswith(("ой", "ый", "ая", "ое"))), keywords[-1])
    url = (f"https://steamcommunity.com/app/{app}/guides/?searchText={quote_plus(term)}"
           f"&browsefilter=trend&requiredtags%5B%5D={lang}")
    soup = BeautifulSoup(_fetch_limited(url, timeout=5).text, "html.parser")
    rows = []
    for item in soup.select("a.workshopItemCollection[data-publishedfileid]"):
        if item.get("data-appid") != str(app):
            continue
        ident = item["data-publishedfileid"]
        title = item.select_one(".workshopItemTitle")
        if not ident.isdigit() or not title:
            continue
        desc = item.select_one(".workshopItemShortDesc")
        title = title.get_text(" ", strip=True)
        desc = desc.get_text(" ", strip=True)[:240] if desc else ""
        if not set(map(_forms, terms)).intersection(map(_forms, normalize(title + " " + desc).split())):
            continue
        rows.append((name + " — " + title,
                     "https://steamcommunity.com/sharedfiles/filedetails/?id=" + ident,
                     desc))
    return rows


def game_links(query: WebQuery):
    """Обращаемся к каталогу только для запросов с явными признаками игры."""
    window = int(time.time() // 900)
    for candidate in _names(query):
        try:
            game = _find_game(candidate, window)
        except _NETWORK_ERRORS:
            return []
        if game:
            break
    else:
        return []
    app, name = game
    terms = _topic(query, name)
    if not terms:
        return []
    rows = []
    with ThreadPoolExecutor(max_workers=2) as pool:
        for job in (pool.submit(_publisher, app, name, terms, window),
                    pool.submit(_guides, app, name, query, terms)):
            try:
                rows.extend(job.result())
            except _NETWORK_ERRORS:
                continue
    return rows
