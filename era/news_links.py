"""Reconcile dates in links copied from this turn’s news results."""
import re


_DATED_SOURCE = re.compile(
    r"^\d{4}-\d\d-\d\d · [^\n]+\n(https?://[^\s?#]+/(\d{4})/(\d\d)/(\d\d)/[^\s?#]+)$",
    re.M)
_ADDRESS = re.compile(r"""https?://[^\s<>"'«»]+""")


class NewsLinks:
    """Keep publisher URLs for one turn. Never guess a domain, date or article slug."""
    def __init__(self, request: str):
        self._aliases: dict[str, str] = {}
        self._original = set(_ADDRESS.findall(request))

    def remember(self, digest: str) -> None:
        if "Публикации за " not in digest[:180]:
            return
        self._original.update(_ADDRESS.findall(digest))
        for url, year, month, day in _DATED_SOURCE.findall(digest):
            variant = url.replace(f"/{year}/{month}/{day}/", f"/{year}-{month}-{day}/", 1)
            self._aliases[variant] = url

    def restore(self, tool: str, args: dict) -> dict:
        key = {"read_page": "url", "read_pages": "urls",
               "doc_create": "text", "office_publish": "sections"}.get(tool)
        if not self._aliases or key not in args:
            return args

        def fix(match):
            raw = match.group()
            url = raw.rstrip(".,;:!?)")
            if url in self._original or url not in self._aliases:
                return raw
            return self._aliases[url] + raw[len(url):]

        def visit(data):
            if isinstance(data, str):
                return _ADDRESS.sub(fix, data)
            if isinstance(data, list):
                return [visit(v) for v in data]
            if isinstance(data, dict):
                return {k: visit(v) for k, v in data.items()}
            return data

        return {**args, key: visit(args[key])}
