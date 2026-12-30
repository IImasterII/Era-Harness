"""Датированные материалы из RSS и Atom с проверкой исходных страниц."""
from __future__ import annotations

import json
import re
import time
from collections import Counter
from datetime import date, timedelta
from functools import partial
from time import monotonic
from urllib.parse import urlsplit

from bs4 import BeautifulSoup

from era import search, web_sources
from era.runtime import Cancelled, checkpoint


_FEED_SECONDS = 6.5
_PAGE_SECONDS = 8.0  # на все партии, включая резервные страницы


_FEEDS = {
    "ru": {
        "Компьютерра": "https://www.computerra.ru/feed/",
        "Ведомости": "https://www.vedomosti.ru/rss/rubric/technology",
        "iXBT": "https://www.ixbt.com/export/news.rss",
        "Хабр": "https://habr.com/ru/rss/hubs/artificial_intelligence/all/?fl=ru",
        "CNews": "https://www.cnews.ru/inc/rss/news.xml",
        "Хабр Новости": "https://habr.com/ru/rss/news/?fl=ru",
        "Tproger": "https://tproger.ru/feed/",
        "3DNews": "https://3dnews.ru/news/rss/",
    },
    "en": {
        "OpenAI": "https://openai.com/news/rss.xml",
        "Google DeepMind": "https://deepmind.google/blog/rss.xml",
        "Mistral AI": "https://mistral.ai/rss.xml",
        "TechCrunch": "https://techcrunch.com/feed/",
        "TechCrunch AI": "https://techcrunch.com/category/artificial-intelligence/feed/",
        "The Verge": "https://www.theverge.com/rss/ai-artificial-intelligence/index.xml",
        "The Decoder": "https://www.the-decoder.com/feed/",
        "MIT Technology Review": "https://www.technologyreview.com/topic/artificial-intelligence/feed",
        "Hugging Face": "https://huggingface.co/blog/feed.xml",
        "WIRED": "https://www.wired.com/feed/tag/ai/latest/rss",
        "Google": "https://blog.google/rss/",
        "Microsoft Research": "https://www.microsoft.com/en-us/research/feed/",
        "MIT News": "https://news.mit.edu/rss/topic/artificial-intelligence2",
        "NVIDIA": "https://blogs.nvidia.com/feed/",
        "Cloudflare": "https://blog.cloudflare.com/rss/",
        "IEEE Spectrum": "https://spectrum.ieee.org/feeds/feed.rss",
        "Ars Technica": "https://feeds.arstechnica.com/arstechnica/index",
        "BBC Technology": "https://feeds.bbci.co.uk/news/technology/rss.xml",
        "TechSpot": "https://www.techspot.com/backend.xml",
        "Tom’s Hardware": "https://www.tomshardware.com/feeds/all",
        "Engadget": "https://www.engadget.com/rss.xml",
        "ScienceDaily": "https://www.sciencedaily.com/rss/computers_math/artificial_intelligence.xml",
        "ESA": "https://www.esa.int/rssfeed/Our_Activities/Space_Science",
        "Space.com": "https://www.space.com/feeds/all",
    },
}
_GENERAL_FEEDS = {
    "ru": {
        "ТАСС": "https://tass.ru/rss/v2.xml",
        "РИА": "https://ria.ru/export/rss2/archive/index.xml",
        "Коммерсантъ": "https://www.kommersant.ru/RSS/news.xml",
        "Интерфакс": "https://www.interfax.ru/rss.asp",
        "N + 1": "https://nplus1.ru/rss",
    },
    "en": {
        "Axios": "https://www.axios.com/feeds/feed.rss",
        "NPR": "https://feeds.npr.org/1001/rss.xml",
        "BBC": "https://feeds.bbci.co.uk/news/world/rss.xml",
        "Space.com": "https://www.space.com/feeds/all",
    },
}

_AI = re.compile(r"\b(?:ии|ai|llms?|artificial intelligence|искусственн\w* интеллект\w*|"
                 r"языков\w* модел\w*|language models?|нейросет\w*|нейронн\w* сет\w*|"
                 r"машинн\w* обучени\w*|machine learning|deep learning|нейронк\w*|"
                 r"openai|anthropic|chatgpt|gpt|claude|deepseek|gemini|grok|qwen\d*|mistral)\b", re.I)
_TECH = re.compile(r"\b(?:технологи\w*|техноновост\w*|техно|tech|technology|technologies|"
                   r"(?-i:IT)|it(?=[- ]news)|ит)\b", re.I)
# Тема определяется по заголовку, при необходимости по анонсу. В общем обзоре
# не требуем буквального наличия слова «технологии» или русского окончания.
_TOPICS = {
    "ai": _AI,
    "robotics": re.compile(r"\b(?:робот\w*|дрон\w*|беспилот\w*|robot\w*|humanoids?|drones?)\b", re.I),
    "chips": re.compile(r"\b(?:чип\w*|видеокарт\w*|процессор\w*|полупроводник\w*|микросхем\w*|"
                        r"chips?|chipsets?|semiconductors?|processors?|[gc]pus?|dram|ddr\d|tsmc)\b", re.I),
    "space": re.compile(r"\b(?:космос\w*|космич\w*|ракет\w*|спутник\w*|орбит\w*|rockets?|space|"
                        r"satellites?|spacecraft|spacex|orbit\w*|nasa)\b", re.I),
    "science": re.compile(r"\b(?:квантов\w*|батаре\w*|аккумулятор\w*|лазер\w*|термояд\w*|"
                          r"quantum|batter(?:y|ies)|lasers?|fusion|photonics?)\b", re.I),
    "devices": re.compile(r"\b(?:смартфон\w*|ноутбук\w*|гаджет\w*|планшет\w*|электромобил\w*|"
                          r"smartphones?|laptops?|gadgets?|evs?|iphone\w*|android|wearables?)\b", re.I),
    "software": re.compile(r"\b(?:софт\w*|программн\w*|приложени\w*|браузер\w*|облачн\w*|"
                           r"software|browsers?|windows|linux|cloud|apps?|open.source)\b", re.I),
}
_GENERIC = re.compile(r"^(?:свеж\w*|главн\w*|миров\w*|новы\w*|новост\w*|нового|мире|важн\w*|"
                      r"последн\w*|прошл\w*|прошедш\w*|предыдущ\w*|полн\w*|текущ\w*|недел\w*|семь|этой|года|"
                      r"период\w*|дат[ыау]|обзор\w*|публикаци\w*|ссылк\w*|источник\w*|"
                      r"пожалуйста|найдите|собери(?:те)?|покажи(?:те)?|подготовь(?:те)?|сделай(?:те)?|"
                      r"составь(?:те)?|расскажите|произошло|случилось|кратк\w*|подробн\w*|"
                      r"теме|событи\w*|итоги|русск\w*|английск\w*|языке|"
                      r"област[ьи]|сфер\w*|индустрии|интересн\w*|крупн\w*|прорыв\w*|подборк\w*|"
                      r"сегодняшн\w*|новинк\w*|тренд\w*|дайджест\w*|значим\w*|мира|миру|"
                      r"latest|recent|this|from|after|before|with|about|past|previous|world|global|roundup|"
                      r"please|summarize|happened|today|week|weekly|english|russian|headlines|sources?|articles?|\d+)$")
_AI_TOPIC = re.compile(r"^(?:нейросет\w*|искусственн\w*|интеллект\w*|языков\w*|модел\w*|"
                       r"машинн\w*|обучени\w*|нейронн\w*|нейронк\w*|сетей|сети|machine|learning|deep|"
                       r"больш\w*|large|ai|ии|llms?|artificial|intelligence|language|models?)$")
_MODEL = re.compile(r"\b(?:llms?|модел\w*|models?|chatgpt|gpt|claude|deepseek|gemini|grok|"
                    r"qwen\d*|mistral)\b", re.I)
_PRIMARY = {"OpenAI", "Mistral AI", "Google DeepMind", "Hugging Face", "Microsoft Research",
            "Google", "MIT News", "Cloudflare", "ESA", "NVIDIA"}
_NEWS = re.compile(r"\b(?:новост\w*|техноновост\w*|что нового|news|headlines|свежие публикации)\b", re.I)
_WEEK = re.compile(r"\b(?:(?:за )?(?:прошл\w+ |прошедш\w+ |предыдущ\w+ |последн\w+ |эту )"
                   r"(?:полн\w+ )?недел\w+|за неделю|"
                   r"на этой неделе|(?:this|last|past|previous) week)\b", re.I)
_DAYS = re.compile(r"\b(?:за (?:последн\w+ )?|(?:last|past) )(\d{1,3}) (?:дн\w+|день|days?)\b", re.I)
_CALENDAR = re.compile(r"\b(?:\d{4}-\d\d-\d\d|\d{1,2}\.\d{1,2}\.\d{4})\b")
_MONTHS = {name: i for i, name in enumerate(
    "января февраля марта апреля мая июня июля августа сентября октября ноября декабря".split(), 1)}
for _i, _name in enumerate(
        "january february march april may june july august september october november december".split(), 1):
    _MONTHS[_name] = _MONTHS[_name[:3]] = _i
_MONTH = r"(?:" + "|".join(_MONTHS) + r")"
_SEP = r"\s*(?:-|–|—|по|до|to|\.\.)\s*"
_NAMED_DATES = re.compile(
    rf"\b(?:(\d\d?){_SEP})?(\d\d?)\s+({_MONTH})(?:,?\s+(\d{{4}}))?\b")
_US_DATES = re.compile(
    rf"\b({_MONTH})\s+(\d\d?)(?:{_SEP}(\d\d?))?(?:,?\s+(\d{{4}}))?\b")
_SHORT_DATES = re.compile(
    rf"\b(\d\d?)(?:\.(\d\d?))?{_SEP}(\d\d?)\.(\d\d?)(?:\.(\d{{4}}))?\b")

# Одинаковые параметры у инструментов поиска и у режима «Исследователь».
NEWS_PROPERTIES = {
    "news": {"type": "boolean", "description": "Датированные публикации с проверкой страниц."},
    "date_from": {"type": "string", "description": "Дата начала включительно, ГГГГ-ММ-ДД."},
    "date_to": {"type": "string", "description": "Дата окончания включительно, ГГГГ-ММ-ДД."},
    "days": {"type": "integer", "minimum": 1, "maximum": 366,
             "description": "Число календарных дней до даты окончания включительно."},
    "language": {"type": "string", "enum": ["any", "ru", "en"],
                 "description": "Язык публикаций."},
}


def date_range(date_from="", date_to="", days=7) -> tuple[str, str]:
    if not str(days).isdigit() or not 1 <= int(days) <= 366:
        raise ValueError("Число дней должно быть от 1 до 366.")
    try:
        end = date.fromisoformat(date_to) if date_to else date.today()
        start = date.fromisoformat(date_from) if date_from else end - timedelta(days=int(days) - 1)
    except (ValueError, TypeError, OverflowError) as exc:
        raise ValueError("Для дат нужен формат ГГГГ-ММ-ДД.") from exc
    if start > end:
        raise ValueError("Начало периода позже конца.")
    return start.isoformat(), end.isoformat()


def news_options(query: str, args: dict | None = None, *, today: date | None = None) -> dict | None:
    """Выделить период для новостей. Обычные запросы остаются в общем поиске."""
    args = args or {}
    today = today or date.today()
    q = " ".join(query.lower().split())
    days = _DAYS.search(q)
    week = _WEEK.search(q)
    dates = _CALENDAR.findall(q)
    named = _NAMED_DATES.findall(q)
    us = _US_DATES.search(q)
    short = _SHORT_DATES.search(q)
    explicit = args.get("date_from") or args.get("date_to") or args.get("days") is not None
    if not (explicit or args.get("news") or _NEWS.search(q) or days or week or len(dates) == 2
            or (named and named[0][0]) or (us and us[3]) or short):
        return None
    start, end = args.get("date_from"), args.get("date_to") or today.isoformat()
    span = args.get("days", 7)
    if not explicit:
        if short and len(dates) < 2:
            year = int(short[5] or today.year)
            start = date(year, int(short[2] or short[4]), int(short[1])).isoformat()
            end = date(year, int(short[4]), int(short[3])).isoformat()
        elif dates:
            def iso(d):
                if "." in d:
                    day, month, year = map(int, d.split("."))
                    return date(year, month, day).isoformat()
                return date.fromisoformat(d).isoformat()
            start, end = iso(dates[0]), iso(dates[-1])
        elif named:
            first, last = named[0], named[-1]
            year = int(last[3] or today.year)
            start = date(int(first[3] or year), _MONTHS[first[2]], int(first[0] or first[1])).isoformat()
            end = date(year, _MONTHS[last[2]], int(last[1])).isoformat()
        elif us:
            year, month = int(us[4] or today.year), _MONTHS[us[1]]
            start = date(year, month, int(us[2])).isoformat()
            end = date(year, month, int(us[3] or us[2])).isoformat()
        elif days:
            span = int(days[1])
        elif week and re.search(r"прошл|прошедш|предыдущ|полн|last|previous", week[0]):
            end = (today - timedelta(days=today.weekday() + 1)).isoformat()
        elif week and re.search(r"эту|этой|this", week[0]):
            span = today.weekday() + 1
        elif re.search(r"\b(?:вчера|yesterday)\b", q):
            start = end = (today - timedelta(days=1)).isoformat()
        elif re.search(r"\b(?:сегодня|today)\b", q):
            start = end
    start, end = date_range(start, end, span)
    return dict(date_from=start, date_to=end, language=args.get("language", "any"))


def _candidates(query, start, end, language, stats):
    broad = bool(_TECH.search(query))
    topics = {key: pattern for key, pattern in _TOPICS.items() if pattern.search(query)}
    ai = "ai" in topics
    models = ai and bool(re.search(r"\b(?:llms?|модел\w*|models?)\b", query, re.I))
    # Даты и название отрасли не должны обнулять отбор. Имена, бренды и
    # география остаются обязательным фильтром даже в тематической выдаче.
    terms = [t for t in search._terms(query)
             if not _GENERIC.match(t) and t not in _MONTHS and not _TECH.fullmatch(t)
             and not (ai and _AI_TOPIC.match(t))
             and not (broad and (t.startswith("высок") or t in ("наука", "науки", "науке",
                                                               "science", "техники", "high")))
             and not any(key != "ai" and p.fullmatch(t) for key, p in topics.items())]
    thematic = bool(broad or topics)
    groups = [_FEEDS] if thematic else ([_GENERAL_FEEDS, _FEEDS] if terms else [_GENERAL_FEEDS])
    feeds = list(dict.fromkeys((lang, name, url) for group in groups for lang, sources in group.items()
                              if language in ("any", lang) for name, url in sources.items()))
    if thematic or terms:
        # Поисковая лента позволяет выйти за пределы фиксированного набора изданий.
        feeds += [(lang, "Bing News", "") for lang in ("ru", "en") if language in ("any", lang)]
    stats.update(feeds_total=len(feeds), feeds_read=0)

    def load(channel):
        lang, name, url = channel
        if name == "Bing News":
            request = " ".join(terms) or query
            if broad and not terms:
                request = "новости технологий" if lang == "ru" else "technology news"
            elif set(topics) == {"ai"} and not terms:
                request = "искусственный интеллект" if lang == "ru" else "artificial intelligence"
            return [(lang, item) for item in search._bing_news(request, terms, 20, lang)
                    if bool(re.search(r"[а-яё]", item.title, re.I)) == (lang == "ru")]
        return [(lang, item) for item in search._feed(url, name, 200)]

    ranked = []
    patterns = _TOPICS if broad else topics
    jobs = {feed: partial(load, feed) for feed in feeds}
    for batch in web_sources.collect(jobs, _FEED_SECONDS, workers=14).values():
        checkpoint()
        stats["feeds_read"] += bool(batch)
        for lang, item in batch:
            if not start <= item.day <= end or item.ts > time.time():
                continue
            score = search._score(item.title, item.snippet, terms)
            if terms and not score:
                continue
            heading = next((key for key, p in patterns.items() if p.search(item.title)), "")
            topic = heading or next((key for key, p in patterns.items() if p.search(item.snippet)), "")
            if thematic and not topic:
                continue
            if models and not _MODEL.search(item.title + " " + item.snippet):
                continue
            # Заявление автора разработки ценнее упоминания в анонсе.
            score = score * 5 + 2 * bool(heading) + 2 * (item.source in _PRIMARY)
            if re.search(r"(?i)\b(?:скидк\w*|распродаж\w*|deals?|discount|black friday|купить)\b",
                         item.title):
                score -= 5
            ranked.append((score, lang, item, topic))
    ranked.sort(key=lambda row: (row[0], row[2].ts), reverse=True)
    # Первый проход — по одному материалу с домена, включая ссылки Bing и
    # несколько RSS одной редакции. Внутри прохода чередуем темы.
    counts, subjects = Counter(), Counter()
    candidates, seen, titles = [], set(), set()
    for _, lang, item, topic in ranked:
        key, title = search.link_key(item.url), search.title_key(item.title)
        if key in seen or title in titles:
            continue
        seen.add(key)
        titles.add(title)
        count = counts[key[0]]
        share = 3 if broad and topic in topics else 1
        candidates.append(((count, subjects[count, topic] // share), lang, item))
        counts[key[0]] += 1
        subjects[count, topic] += 1
    return sorted(candidates, key=lambda row: row[0])


def _page_date(soup):
    """Ищем именно дату публикации самой статьи, без правок и списков соседних новостей."""
    for tag in soup.select('meta[property="article:published_time"], meta[itemprop="datePublished"], '
                           'meta[name="datePublished"], time[itemprop="datePublished"]'):
        stamp = search.publication(tag.get("content") or tag.get("datetime"))
        if stamp:
            return stamp
    for script in soup.select('script[type="application/ld+json"]'):
        try:
            data = json.loads(script.string or "")
        except (ValueError, RecursionError):
            continue
        nodes = data.get("@graph", [data]) if isinstance(data, dict) else data
        if not isinstance(nodes, list):
            continue
        for node in nodes:
            if isinstance(node, dict) and re.search(r"Article|BlogPosting|WebPage", str(node.get("@type"))):
                stamp = search.publication(node.get("datePublished"))
                if stamp:
                    return stamp
    return None


def _material(candidate, start, end, include_body):
    from era.web import _fetch_limited

    _, lang, item = candidate
    response = _fetch_limited(item.url, timeout=5)
    url = search.direct_url(str(response.url))
    if not url or not urlsplit(url).path.strip("/"):
        return None
    soup = BeautifulSoup(response.text, "html.parser")
    # Заглушки, редиректы на главную и несовпадающие заголовки исключаем.
    names = [n.get_text(" ", strip=True) for n in soup.select("title, h1")[:4]]
    names.extend(n.get("content", "") for n in soup.select('meta[property="og:title"]'))
    words = set(re.findall(r"\w{3,}", item.title.lower()))
    if not words or not any(len(words.intersection(re.findall(r"\w{3,}", name.lower()))) >=
                            len(words) * .45 for name in names):
        return None
    published = _page_date(soup)
    # Поисковик может датировать старую статью временем переиндексации.
    from_search = item.source == "Bing News"
    if from_search and not published:
        return None
    day = published.date().isoformat() if published else item.day
    if not start <= day <= end or (published and published.timestamp() > time.time()):
        return None
    body = soup.select_one("article") or soup.select_one("main") or soup
    for n in body.select("nav, header, footer, aside, form, script, style, [role=navigation]"):
        n.decompose()
    paragraphs = [" ".join(p.get_text(" ", strip=True).split()) for p in body.find_all("p")]
    text = "\n".join(dict.fromkeys(p for p in paragraphs if len(p) >= 65 and not re.search(
        r"(?i)cookies?|подписывайтесь|подпишитесь|subscribe|sign up|newsletter|privacy policy|"
        r"^images for download on .+? are made available", p)))
    from_feed = not from_search and len(text) < 90 and len(item.snippet) > len(text)
    if from_feed:
        text = item.snippet
    if len(text) < 65:
        return None
    excerpt = text.replace("\n", " ")
    if len(excerpt) > 500:
        excerpt = excerpt[:499].rsplit(" ", 1)[0] + "…"
    source = search.domain(url) if from_search else item.source
    row = dict(title=item.title, date=day, url=url, text=excerpt, source=source, language=lang)
    if include_body:
        row.update(body=text[:180000], kind="rss" if from_feed else "article")
    return row


def _unique(rows: list[dict]) -> list[dict]:
    """Снимаем копии после редиректов. У независимых публикаций об одном событии
    сохраняем разные тексты, даже если повторяются имена и термины."""
    found, seen, leads, titles, names, counts = [], set(), set(), [], [], Counter()
    for row in rows:
        key = search.link_key(row["url"])
        title = set(search.title_key(row["title"]).split())
        lead = search.title_key(row["text"])[:320]
        if (key in seen or (len(lead) >= 280 and lead in leads)
                or (len(title) >= 6 and any(len(title & t) >= .85 * len(title | t) for t in titles))):
            continue
        seen.add(key)
        titles.append(title)
        leads.add(lead)
        # Несколько общих имён в заголовках — возможный пересказ. Сохраняем
        # его для сверки, но сначала показываем остальные события.
        entities = set(re.findall(r"\b(?:[A-ZА-ЯЁ][\w-]{3,}|[a-z]+[A-Z]\w+)\b", row["title"]))
        duplicate = any(len(entities & other) >= 3 for other in names)
        names.append(entities)
        found.append(((counts[key[0]], duplicate), row))
        counts[key[0]] += 1
    return [row for _, row in sorted(found, key=lambda pair: pair[0])]


def news_search(query: str, date_from: str = "", date_to: str = "", *,
                limit: int = 8, language: str = "any", days: int = 7,
                include_body: bool = False, stats: dict | None = None) -> list[dict]:
    """Публикации за указанные календарные даты включительно. Без модели и браузера.
    stats, если передан, получит охват лент, запросов страниц и итоговой выборки."""
    if language not in ("any", "ru", "en"):
        raise ValueError("Поддерживаются языки ru, en, any.")
    if not (date_from or date_to) and days == 7:
        options = news_options(query, {"news": True})
        date_from, date_to = options["date_from"], options["date_to"]
    start, end = date_range(date_from, date_to, days)
    limit = min(30, max(1, int(limit)))
    if stats is None:
        stats = {}
    candidates = _candidates(query, start, end, language, stats)

    def read(item):
        try:
            return _material(item, start, end, include_body)
        except Cancelled:
            raise
        except Exception:  # недоступная или повреждённая статья
            return None

    pages, rows, domains = [], [], set()
    checked = 0
    batch_size = min(10, limit + 2)
    budget = min(3 * limit + 8, len(candidates))
    deadline = monotonic() + _PAGE_SECONDS
    for offset in range(0, budget, batch_size):
        checkpoint()
        remaining = deadline - monotonic()
        if remaining <= 0:
            break
        batch = candidates[offset:min(offset + batch_size, budget)]
        jobs = {i: partial(read, item) for i, item in enumerate(batch)}
        completed = web_sources.collect(jobs, min(5.5, remaining), workers=batch_size)
        pages.extend(row for row in completed.values() if row)
        # Незавершённые на момент возврата страницы не считаем проверенными.
        domains.update(search.domain(batch[i][2].url) for i in completed)
        checked += len(completed)
        rows = _unique(pages)[:limit]
        if len(rows) == limit:
            break
    checkpoint()
    stats.update(pages_checked=checked, domains_checked=len(domains),
                 pages_returned=len(rows), domains_returned=len({search.domain(r["url"]) for r in rows}))
    return rows
