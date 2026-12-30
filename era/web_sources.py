"""Общий поиск по вебу. Неудачный источник не блокирует остальные."""
from __future__ import annotations

from concurrent.futures import FIRST_COMPLETED, ThreadPoolExecutor, wait
from contextvars import copy_context
import time
from urllib.parse import urlencode, urljoin, urlsplit

from bs4 import BeautifulSoup

from era.runtime import Cancelled, checkpoint


def collect(jobs, seconds: float, *, workers=8):
    """Общий срок на группу. Сохраняем приоритеты источников при любом порядке ответов."""
    if not jobs:
        return {}
    checkpoint()
    end = time.monotonic() + seconds
    pool = ThreadPoolExecutor(max_workers=min(workers, len(jobs)), thread_name_prefix="era-web")
    results = {}
    try:
        # У каждого задания своя копия контекста с сигналом отмены хода.
        active = {pool.submit(copy_context().run, job): key for key, job in jobs.items()}
        while active:
            checkpoint()
            left = end - time.monotonic()
            if left <= 0:
                break
            done, _ = wait(active, timeout=min(.15, left), return_when=FIRST_COMPLETED)
            for future in done:
                key = active.pop(future)
                try:
                    results[key] = future.result()
                except Cancelled:
                    raise
                except Exception:  # Отказ, таймаут или изменение формата внешнего ответа.
                    continue
    finally:
        # Текущие сетевые запросы дополнительно ограничены таймаутом HTTP.
        pool.shutdown(wait=False, cancel_futures=True)
    checkpoint()
    return {k: results[k] for k in jobs if k in results}


def yahoo(query, limit):
    from era import search
    from era.web import _fetch_limited

    url = "https://search.yahoo.co.jp/search?" + urlencode({"p": query})
    response = _fetch_limited(url, timeout=6)
    soup = BeautifulSoup(response.text, "html.parser")
    hits = []
    for card in soup.select(".sw-Card.Algo"):
        a = card.select_one("a.sw-Card__titleInner[href]")
        if not a:
            continue
        link = search.direct_url(a["href"])
        if not link or search.domain(link).endswith("yahoo.co.jp"):
            continue
        heading = a.select_one("h3, h2")
        desc = card.select_one(".sw-Card__summary")
        if not heading:
            continue
        title = " ".join(heading.get_text().split())
        snippet = " ".join(desc.get_text().split()) if desc else ""
        if title:
            hits.append(search.Hit(title[:280], link, snippet[:700], "Yahoo! JAPAN"))
        if len(hits) >= limit:
            break
    return hits


def site_index(request):
    """Для явного site: читаем ссылки самого сайта и его предметный указатель."""
    from era import search
    from era.web import _fetch_limited

    def local(url):
        p = urlsplit(url)
        return (p.scheme == "https" and search.domain(url) == request.index_site
                and not p.username and not p.password and not p.query and p.port in (443, None))

    def links(url):
        if not local(url):
            return []
        response = _fetch_limited(url, timeout=3)
        base = str(response.url)
        if not local(base):
            return []
        page = BeautifulSoup(response.text, "html.parser")
        rows = []
        for a in page.find_all("a", href=True, limit=5000):
            label = " ".join(a.get_text(" ", strip=True).split())[:280]
            if not label or a["href"].startswith("#"):
                continue
            try:
                target = urljoin(base, a["href"])
                if local(target):
                    rows.append((label, target, ""))
            except ValueError:
                continue
        return rows

    rows = links("https://" + request.index_site + (request.path or "/"))
    # У Sphinx общий индекс бывает разделён по начальной букве имени.
    # Только опубликованные ссылки. Не угадываем пути к разделам.
    index = next((url for _, url, _ in rows if urlsplit(url).path.endswith("/genindex.html")), None)
    if index:
        entries = links(index)
        rows.extend(entries)
        initials = list(dict.fromkeys(w[0].upper() for w in reversed(request.terms)))[:2]
        branches = {url: lambda u=url: links(u) for title, url, _ in entries
                    if title in initials and urlsplit(url).path.endswith("/genindex-" + title + ".html")}
        for group in collect(branches, 3, workers=2).values():
            rows.extend(group)
    return request.ranked(rows)[:20]
