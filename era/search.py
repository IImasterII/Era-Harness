"""Параллельный опрос поисковых систем, профильных API и RSS-лент.

Каналы:
- web     Yahoo! JAPAN, дополнительные источники подключает web.py
- news    Bing News RSS, Lenta.ru, РИА, 3DNews — свежие новости
- tech    Hacker News (Algolia) — статьи и обсуждения
- science arXiv — научные работы
- code    Stack Exchange — вопросы по коду
- wiki    Википедия API — факты (если сеть пускает; при 403 канал молчит)

Ранжирование: перекрытие слов запроса с заголовком/описанием, при равенстве —
свежесть. Запросы без конкретных слов («что нового») отдают самые свежие
новостные записи.
"""
from __future__ import annotations

import re
import time
from dataclasses import dataclass
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
from urllib.parse import parse_qs, quote_plus, urlencode, urlsplit, urlunsplit

import httpx
from bs4 import BeautifulSoup

from era.web_query import WebQuery
from era import web_sources

_UA_BROWSER = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
               "(KHTML, like Gecko) Chrome/131.0 Safari/537.36")
_UA_HONEST = "EraAssistant/1.0 (local personal voice assistant)"
_TIMEOUT = 4
_STOP = {"это", "как", "что", "или", "для", "про", "кто", "где", "когда", "почему",
         "какой", "какая", "the", "and", "for", "what", "how", "why", "новое",
         "новости", "новостей", "новостям", "новость", "новинка", "расскажи", "найди", "скажи",
         "последние", "последних", "прошлую", "неделю", "недели", "дней", "сегодня", "вчера",
         "news", "latest", "last", "week", "days", "today", "yesterday"}


@dataclass
class Hit:
    title: str
    url: str
    snippet: str
    source: str      # человекочитаемое имя канала
    ts: float = 0.0  # epoch публикации; 0 = неизвестно
    day: str = ""    # календарный день в часовой зоне издателя


def _terms(query: str) -> list[str]:
    return list(dict.fromkeys(w for w in re.findall(r"\w+", query.lower())
                              if w not in _STOP and (len(w) >= 4 or w in {"ии", "ai", "llm", "gpt"})))


def _proxy() -> str | None:
    """web.proxy из config (см. era/web.py): фоновый HTTP через локальный прокси."""
    try:
        from era import config

        return config.load().get("web", {}).get("proxy") or None
    except Exception:  # noqa: BLE001
        return None


def _score(title: str, snippet: str, terms: list[str]) -> int:
    t, s = title.lower(), snippet.lower()
    def match(word: str, text: str) -> bool:
        return word in text if len(word) >= 4 else bool(re.search(rf"\b{re.escape(word)}\b", text))
    return sum(3 for w in terms if match(w, t)) + sum(1 for w in terms if match(w, s))


def publication(ts: str | float | int | None) -> datetime | None:
    """Даты RSS и Atom. Дата обновления не заменяет дату публикации."""
    if ts is None:
        return None
    try:
        if isinstance(ts, (int, float)):
            return datetime.fromtimestamp(ts, timezone.utc)
        raw = str(ts).strip()
        try:
            stamp = datetime.fromisoformat(raw)
        except ValueError:
            stamp = parsedate_to_datetime(raw)
        return stamp if stamp.tzinfo else stamp.replace(tzinfo=timezone.utc)
    except (TypeError, ValueError, OverflowError, OSError):
        return None


def _pub(ts: str | float | int | None) -> float:
    stamp = publication(ts)
    return stamp.timestamp() if stamp else 0.0


# ---------- кэш RSS-лент: лента качается целиком раз в 10 минут ----------
_FEED_CACHE: dict[str, tuple[float, list[Hit]]] = {}


def direct_url(raw: str) -> str:
    """Прямая ссылка на материал, без перенаправлений поисковика и рекламных меток."""
    try:
        p = urlsplit(_unwrap_bing_news(raw.strip()))
        if (p.scheme not in ("http", "https") or not p.hostname or p.username is not None
                or p.hostname == "news.google.com"
                or re.search(r"(?:^|\.)(?:bing|duckduckgo)\.com$", p.hostname)
                or re.search(r"[\s\\]", raw)):
            return ""
        query = "&".join(part for part in p.query.split("&")
                         if not re.match(r"(?i)(?:utm_\w+|fbclid|gclid|srsltid)=", part))
        return urlunsplit((p.scheme, p.netloc, p.path, query, ""))
    except ValueError:
        return ""


def domain(url: str) -> str:
    """Сайт результата. Адрес агрегатора не считается отдельной редакцией."""
    return (urlsplit(url).hostname or "").removeprefix("www.")


def link_key(url: str) -> tuple[str, str, str]:
    """Ключ сравнения, не замена ссылки. Регистр пути и значения параметров значимы."""
    p = urlsplit(url)
    return domain(url), p.path.rstrip("/"), p.query


def title_key(title: str) -> str:
    return " ".join(re.findall(r"\w+", title.casefold().replace("ё", "е")))


def diverse_links(links: list[tuple[str, str, str]], limit: int) -> list[tuple[str, str, str]]:
    """По одному документу с сайта за круг. Порядок релевантности внутри круга сохраняется."""
    seen, titles, counts, ranked = set(), set(), {}, []
    for title, raw, snippet in links:
        url = direct_url(raw)
        if not url:
            continue
        key, heading = link_key(url), title_key(title)
        if key in seen or (len(heading) >= 24 and heading in titles):
            continue
        seen.add(key)
        titles.add(heading)
        count = counts.get(key[0], 0)
        ranked.append((count, (title, url, snippet)))
        counts[key[0]] = count + 1
    return [link for _, link in sorted(ranked, key=lambda row: row[0])[:limit]]


def _rss(data: bytes, source: str, limit: int) -> list[Hit]:
    soup = BeautifulSoup(data, "xml")
    out = []
    for item in soup.find_all(["item", "entry"], limit=limit):
        link = next((n for n in item.find_all("link")
                     if n.get("rel", "alternate") == "alternate"), None)
        if not link or not item.title:
            continue
        url = direct_url(link.get("href") or link.get_text(strip=True))
        title = " ".join(item.title.get_text(" ", strip=True).split())
        if not url or not title:
            continue
        desc = item.find(["description", "summary", "content"])
        text = desc.get_text(" ", strip=True) if desc else ""
        if "<" in text:
            text = BeautifulSoup(text, "html.parser").get_text(" ", strip=True)
        tag = item.find(["pubDate", "published", "date"])
        stamp = publication(tag.get_text(strip=True) if tag else None)
        out.append(Hit(title, url, " ".join(text.split())[:900], source,
                       stamp.timestamp() if stamp else 0.0, stamp.date().isoformat() if stamp else ""))
    return out


def _feed(url: str, source: str, max_items: int = 60) -> list[Hit]:
    from era.web import _fetch_limited

    cached = _FEED_CACHE.get(url)
    if cached and time.monotonic() - cached[0] < 600:
        return cached[1][:max_items]
    out = _rss(_fetch_limited(url, timeout=6).content, source, max(200, max_items))
    if out:
        _FEED_CACHE[url] = (time.monotonic(), out)
    return out[:max_items]


def _feed_channel(url: str, source: str, query: str, terms: list[str], limit: int) -> list[Hit]:
    items = _feed(url, source)
    if terms:  # лента общая, запрос конкретный — фильтруем по словам
        hits = [it for it in items if _score(it.title, it.snippet, terms)]
        return sorted(hits, key=lambda h: (_score(h.title, h.snippet, terms), h.ts),
                      reverse=True)[:limit]
    return sorted(items, key=lambda h: h.ts, reverse=True)[:limit]  # «что нового» — свежее сверху


def _unwrap_bing_news(url: str) -> str:
    """Bing News прячет статью в apiclick.aspx?...&url=https%3a%2f%2f... — разворачиваем."""
    if "apiclick.aspx" not in url:
        return url
    p = urlsplit(url)
    if p.hostname in ("bing.com", "www.bing.com") and p.path.endswith("/apiclick.aspx"):
        return parse_qs(p.query).get("url", [""])[0]
    return url


def _bing_news(query: str, terms: list[str], limit: int, language: str = "any") -> list[Hit]:
    from era.web import _fetch_limited

    lang = language if language != "any" else ("ru" if re.search(r"[а-яё]", query, re.I) else "en")
    market = "ru-RU" if lang == "ru" else "en-US"
    params = urlencode(dict(q=query, format="rss", mkt=market, setlang=lang, cc=market[3:]))
    r = _fetch_limited(f"https://www.bing.com/news/search?{params}", timeout=5)
    return _rss(r.content, "Bing News", limit * 2)[:limit]


def _hn(query: str, terms: list[str], limit: int) -> list[Hit]:
    r = httpx.get("https://hn.algolia.com/api/v1/search",
                  params={"query": query, "hitsPerPage": limit},
                  headers={"User-Agent": _UA_HONEST}, timeout=_TIMEOUT, proxy=_proxy())
    r.raise_for_status()
    out: list[Hit] = []
    for h in r.json().get("hits", [])[:limit]:
        title = h.get("title") or h.get("story_title") or ""
        if not title:
            continue
        url = h.get("url") or f"https://news.ycombinator.com/item?id={h.get('objectID')}"
        pts = h.get("points") or 0
        out.append(Hit(title, url, f"обсуждение на Hacker News, {pts} баллов",
                       "Hacker News", float(h.get("created_at_i") or 0)))
    return out


def _arxiv(query: str, terms: list[str], limit: int) -> list[Hit]:
    r = httpx.get("https://export.arxiv.org/api/query",
                  params={"search_query": f"all:{query}", "max_results": limit,
                          "sortBy": "relevance"},
                  headers={"User-Agent": _UA_HONEST}, timeout=_TIMEOUT, proxy=_proxy())
    r.raise_for_status()
    soup = BeautifulSoup(r.text, "xml")
    out: list[Hit] = []
    for e in soup.find_all("entry")[:limit]:
        title = re.sub(r"\s+", " ", e.title.get_text(strip=True)) if e.title else ""
        link = e.id.get_text(strip=True) if e.id else ""
        if not title or not link:
            continue
        summary = re.sub(r"\s+", " ", e.summary.get_text(" ", strip=True))[:220] if e.summary else ""
        published = e.published.get_text(strip=True) if e.published else None
        out.append(Hit(title, link, summary, "arXiv", _pub(published)))
    return out


def _so(query: str, terms: list[str], limit: int) -> list[Hit]:
    r = httpx.get("https://api.stackexchange.com/2.3/search/advanced",
                  params={"q": query, "site": "stackoverflow", "pagesize": limit,
                          "sort": "relevance"},
                  headers={"User-Agent": _UA_HONEST}, timeout=_TIMEOUT, proxy=_proxy())
    r.raise_for_status()
    out: list[Hit] = []
    for it in r.json().get("items", [])[:limit]:
        title = it.get("title", "")
        link = it.get("link", "")
        if not title or not link:
            continue
        out.append(Hit(title, link, f"Stack Overflow, ответов: {it.get('answer_count', 0)}, "
                                      f"рейтинг: {it.get('score', 0)}", "StackOverflow",
                       float(it.get("creation_date") or 0)))
    return out


def _wiki(query: str, terms: list[str], limit: int, language: str = "any") -> list[Hit]:
    out: list[Hit] = []
    preferred = WebQuery(query, language).language
    for lang in (preferred, "ru" if preferred == "en" else "en"):
        try:
            r = httpx.get(f"https://{lang}.wikipedia.org/w/api.php",
                          params={"action": "query", "list": "search", "srsearch": query,
                                  "srlimit": limit, "format": "json"},
                          headers={"User-Agent": _UA_HONEST}, timeout=_TIMEOUT, proxy=_proxy())
            if r.status_code != 200:
                continue  # 403 и прочее — канал молча пропускается
            for it in r.json().get("query", {}).get("search", [])[:limit]:
                snip = re.sub(r"<[^>]+>", "", it.get("snippet", ""))
                out.append(Hit(it.get("title", ""), f"https://{lang}.wikipedia.org/wiki/"
                               + quote_plus(str(it.get("title", "")).replace(" ", "_")),
                               snip, f"Википедия ({lang})"))
        except Exception:  # noqa: BLE001 — один язык не отвечает, пробуем другой
            continue
    return out


def _run_channels(query: str, terms: list[str], limit: int,
                  language: str = "any") -> list[tuple[str, list[Hit]]]:
    jobs = {
        "Yahoo! JAPAN": lambda: web_sources.yahoo(query, limit),
        "Bing News": lambda: _bing_news(query, terms, limit, language),
        "Lenta": lambda: _feed_channel("https://lenta.ru/rss/news", "Lenta", query, terms, limit),
        "РИА": lambda: _feed_channel("https://ria.ru/export/rss2/archive/index.xml", "РИА",
                                     query, terms, limit),
        "3DNews": lambda: _feed_channel("https://3dnews.ru/news/rss/", "3DNews", query, terms, limit),
        "Коммерсантъ": lambda: _feed_channel("https://www.kommersant.ru/RSS/news.xml",
                                             "Коммерсантъ", query, terms, limit),
        "Интерфакс": lambda: _feed_channel("https://www.interfax.ru/rss.asp", "Интерфакс",
                                           query, terms, limit),
        "ТАСС": lambda: _feed_channel("https://tass.ru/rss/v2.xml", "ТАСС", query, terms, limit),
        "Hacker News": lambda: _hn(query, terms, limit),
        "arXiv": lambda: _arxiv(query, terms, limit),
        "StackOverflow": lambda: _so(query, terms, limit),
        "Википедия": lambda: _wiki(query, terms, limit, language),
    }
    request = WebQuery(query, language)
    # Ленты последних заголовков не помогают с инструкциями и оттесняют
    # объяснения темы случайными упоминаниями из новостей.
    if request.language == "en" or request.how or request.explain or request.site:
        jobs = {k: v for k, v in jobs.items()
                if k in ("Yahoo! JAPAN", "Bing News", "Hacker News", "arXiv", "StackOverflow", "Википедия")}
    results = web_sources.collect(jobs, 6.5, workers=len(jobs))
    return [(name, hits) for name, hits in results.items() if hits]


def search(query: str, limit: int = 8, language: str = "any") -> tuple[list[Hit], dict[str, int]]:
    """Главный вход: (отранжированные результаты, счётчик по каналам)."""
    query = str(query or "").strip()
    if not query:
        return [], {}
    from era.web_news import news_options, news_search

    options = news_options(query)
    if options:
        rows = news_search(query, limit=limit, **options)
        hits = [Hit(r["title"], r["url"], r["text"], r["source"], _pub(r["date"]), r["date"])
                for r in rows]
        counts = {}
        for hit in hits:
            counts[hit.source] = counts.get(hit.source, 0) + 1
        return hits, counts
    request = WebQuery(query, language)
    channels = _run_channels(query, list(request.terms), max(limit * 3, 12), request.language)

    scored: list[Hit] = []
    counts: dict[str, int] = {}
    for _name, hits in channels:
        counts[_name] = len(hits)
        for h in hits:
            key = direct_url(h.url)
            if not key or not request.score(h.title, key, h.snippet):
                continue
            # Обрезаем описание только при выдаче модели. Иначе второй этап
            # отбросит совпадение, расположенное в конце описания.
            scored.append(Hit(h.title, key, h.snippet or "", h.source, h.ts, h.day))
    scored.sort(key=lambda h: (request.score(h.title, h.url, h.snippet), h.ts), reverse=True)
    by_url = {h.url: h for h in reversed(scored)}
    links = diverse_links([(h.title, h.url, h.snippet) for h in scored], limit)
    return [by_url[url] for _, url, _ in links], counts


def search_links(query: str, limit: int = 6, language: str = "any") -> list[tuple[str, str, str]]:
    """Совместимость с web.py: [(title, url, snippet)]."""
    hits, _counts = search(query, limit, language)
    return [(h.title, h.url, f"{h.day} · {h.snippet}" if h.day else h.snippet) for h in hits]
