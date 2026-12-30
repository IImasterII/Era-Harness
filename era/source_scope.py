"""An owner's explicit list of pages for a research stage. Never parsed from web content."""
from __future__ import annotations

import re

import httpx

from .source_evidence import safe_url


_ONLY = re.compile(
    r"(?ix)\b(?:только|исключительно|строго)\s+(?:(?:по|из|с|на)\s+)?"
    r"(?:(?:эти[хм]?|этим|этого|указанн\w+|официальн\w+|следующ\w+|"
    r"перечисленн\w+|данн\w+|приведённ\w+|приведенн\w+|[0-9]{1,2})\s+){0,3}"
    r"(?:ссылк\w*|списк\w*|страниц\w*|документ\w*|адрес\w*|материал\w*|источник\w*)"
    r"(?:\s+из\s+списк\w*|\s+ниже|\s+по\s+ссылкам)?\b"
    r"|\bза\s+пределы\s+списка\s+не\s+выход\w+"
    r"|\bonly\s+(?:(?:use|the|these|listed|provided|following)\s+){0,3}(?:urls?|links?|pages?|sources?)\b")
_URL = re.compile(r"""https?://[^\s<>"'«»`\[\]{}]+""",re.I)


def _links(text):
    for found in _URL.finditer(text):
        link = found.group().rstrip(".,!?…:;")
        while link.endswith(")") and link.count(")") > link.count("("):
            link = link[:-1]
        yield link


def pages(task):
    """None means open research. An empty list never means open research."""
    rule=_ONLY.search(task)
    if not rule or re.search(r"(?i)\b(?:не|not)\s*$",task[:rule.start()]) or not _URL.search(task):
        return None
    return list(dict.fromkeys(u for link in _links(task) if (u := safe_url(link))))


def allowed(job):
    return (job or {}).get("meta",{}).get("project_run",{}).get("source_urls")


def _canonical(url):
    address = safe_url(url)
    if not address:
        return ""
    try:
        return str(httpx.URL(address).copy_with(fragment=None))
    except (ValueError, httpx.InvalidURL):
        return ""


def contains(urls, url):
    target = _canonical(url)
    return bool(target) and any(target == _canonical(item) for item in urls)


def check_files(urls, entries, summary):
    """Also check manually written text reports. Report the location, never echo a rejected URL."""
    def check(text, name):
        for url in _links(text):
            if not contains(urls,url) and not contains(urls,url.replace("%28","(").replace("%29",")")):
                raise ValueError(f"В {name} есть адрес вне списка владельца. Используй только выбранные страницы.")

    check(str(summary),"итоге")
    for _,path in entries:
        if path.suffix.lower() not in {".md",".json",".txt",".csv",".tsv",".html",".srt",".vtt"}:
            continue
        try:
            with path.open(encoding="utf-8-sig") as stream:
                for line in stream:
                    if path.suffix.lower()==".json":
                        line=line.replace(r"\/","/")
                    check(line,path.name)
        except UnicodeError as exc:
            raise ValueError(f"Для сверки списка источников сохрани {path.name} в UTF-8.") from exc
