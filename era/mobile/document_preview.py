"""Bounded plain-text previews of validated Office packages, without launching Office."""
from __future__ import annotations

import csv
import io
import re
import zipfile
from xml.parsers import expat

from . import uploads
from .core import UPLOAD, Problem

_LIMIT = 100_000
_CELLS = 2000
_COLS = 64


def delimited(text, ext):
    """Only unambiguous, rectangular CSV/TSV. Fall back to the original source."""
    if not text or len(text) > _LIMIT:
        return None
    candidate = None
    for delimiter in (("\t",) if ext == ".tsv" else (";", ",", "\t")):
        rows = []
        try:
            for row in csv.reader(io.StringIO(text, newline=""), delimiter=delimiter, strict=True):
                if not row:
                    continue
                if (not 2 <= len(row) <= _COLS or (rows and len(row) != len(rows[0]))
                        or (len(rows) + 1) * len(row) > _CELLS):
                    break
                rows.append(row)
            else:
                if len(rows) > 1:
                    if candidate is not None:
                        return None
                    candidate = [{"rows": rows}]
        except csv.Error:
            continue
    return candidate


class _Tables:
    """Keep cell boundaries from the same filtered event stream as the text view."""
    def __init__(self):
        self.cells = 0
        self.word = []
        self.sheets = []
        self.inside = False

    def boundary(self, event, tag, offset):
        if self.cells > _CELLS:
            return
        if event == "open" and tag == "tbl":
            if self.inside or len(self.word) >= 100:
                self.cells = _CELLS + 1
                return
            self.inside = True
            self.word.append((offset, []))
        elif self.inside:
            rows = self.word[-1][1]
            if event == "open" and tag in {"gridSpan", "vMerge", "hMerge"}:
                self.cells = _CELLS + 1  # refuse to imply alignment across merged cells
            elif event == "open" and tag == "tr":
                rows.append([])
                self.cells += 1
            elif event == "close" and tag == "tc" and rows:
                rows[-1].append(offset)
                self.cells += 1
            elif event == "close" and tag == "tbl":
                self.inside = False

    def blocks(self, source):
        if self.cells > _CELLS or self.inside:
            return None
        if self.sheets:
            return self.sheets
        blocks, cursor = [], 0
        for start, data in self.word:
            if not data or not 1 <= len(data[0]) <= _COLS or any(len(r) != len(data[0]) for r in data):
                return None
            if intro := source[cursor:start].strip():
                blocks.append({"text": intro})
            cursor = start
            rows = []
            for offsets in data:
                row = []
                for end in offsets:
                    row.append(source[cursor:end].strip("\n\t"))
                    cursor = end
                rows.append(row)
            blocks.append({"rows": rows})
        if not blocks:
            return None
        if rest := source[cursor:].strip():
            blocks.append({"text": rest})
        return blocks

    def sheet(self, title, sparse):
        if self.cells > _CELLS or not sparse:
            return
        columns = sorted({pos for _, row in sparse for pos in row})
        self.cells += (len(columns) + 1) * (len(sparse) + 1)
        if len(columns) >= _COLS or self.cells > _CELLS:
            self.cells = _CELLS + 1
            return
        def letter(n):
            value = ""
            while n:
                n, digit = divmod(n - 1, 26)
                value = chr(65 + digit) + value
            return value
        header = ["№", *(letter(i) for i in columns)]
        rows = [[idx, *(row.get(i, "") for i in columns)] for idx, row in sparse]
        self.sheets.extend(({"text": f"Лист «{title}»"}, {"rows": [header, *rows]}))


class _Full(Exception):
    pass


class _Text:
    def __init__(self):
        self.buffer = io.StringIO()
        self.separator = ""

    def write(self, value):
        if not value:
            return
        remaining = _LIMIT - self.buffer.tell()
        chunk = self.separator + value
        self.separator = ""
        self.buffer.write(chunk[:remaining])
        if len(chunk) > remaining:
            raise _Full


def _events(package, part):
    """One block of SAX events at a time, with no element tree or entity expansion."""
    def reject(*_):
        raise ValueError

    parser = expat.ParserCreate(namespace_separator="}")
    parser.StartDoctypeDeclHandler = parser.ExternalEntityRefHandler = reject
    events, path = [], []
    elements = 0
    parser.StartElementHandler = lambda tag, attrs: events.append(("open", tag.rsplit("}", 1)[-1], attrs))
    parser.EndElementHandler = lambda tag: events.append(("close", None, None))
    parser.CharacterDataHandler = lambda text: events.append(("text", None, text))
    with package.open(part) as stream:
        while True:
            block = stream.read(16384)
            parser.Parse(block, not block)
            for event, tag, data in events:
                if event == "open":
                    elements += 1
                    if elements > 300_000:
                        raise _Full
                    if len(path) >= 128 or len(data) > 256:
                        reject()
                    path.append(tag)
                if path:
                    yield event, path, data
                if event == "close":
                    path.pop()
            events.clear()
            if not block:
                break


def _ordered(package, ext):
    """Resolve workbook and presentation order only via ordinary local part names."""
    excel = ext == ".xlsx"
    main = uploads.OFFICE[ext][0]
    base, filename = main.split("/")
    folder, tag, parent = ("worksheets", "sheet", "sheets") if excel else ("slides", "sldId", "sldIdLst")
    targets = {}
    for event, path, attrs in _events(package, f"{base}/_rels/{filename}.rels"):
        if event != "open" or path[-1] != "Relationship" or attrs.get("TargetMode", "").lower() == "external":
            continue
        name = attrs.get("Target", "").removeprefix(f"/{base}/")
        if re.fullmatch(folder + r"/[\w.-]{1,120}\.xml", name):
            targets[attrs["Id"]] = f"{base}/{name}"
        if len(targets) > 2048:
            raise ValueError
    used = set()
    for event, path, attrs in _events(package, main):
        if event != "open" or path[-2:] != [parent, tag] or attrs.get("state", "visible") != "visible":
            continue
        if len(used) >= (64 if excel else 120):
            raise _Full
        rid = next((v for k, v in attrs.items() if k.endswith("}id")), None)
        name = targets[rid]
        if name in used:
            raise ValueError
        used.add(name)
        yield name, attrs.get("name", "")[:255]


def _paragraphs(package, part, out, heading="", tables=None):
    # Keep run boundaries invisible. Drop revisions, field instructions,
    # image metadata and slide notes, preserving visible link captions only.
    started = hidden_run = False
    for event, path, data in _events(package, part):
        tag = path[-1]
        if event == "open" and tag == "sld" and data.get("show", "1") in {"0", "false"}:
            return
        if event == "open" and tag == "vanish" and "r" in path:
            hidden_run = not any(k.rsplit("}", 1)[-1] == "val" and v in {"0", "false", "off"}
                                 for k, v in data.items())
        if event == "close" and tag == "r":
            hidden_run = False
        if hidden_run:
            continue
        if any(skip in path for skip in ("del", "moveFrom", "drawing", "pict", "pic", "object")):
            continue
        if tables is not None:
            tables.boundary(event, tag, out.buffer.tell())
        if event == "text" and tag == "t" and "p" in path:
            if not started and not data.strip():
                continue
            if not started and heading:
                out.write(heading + "\n")
            started = True
            out.write(data)
        elif event == "close" and started:
            if tag in {"br", "cr", "tab"}:
                out.write("\t" if tag == "tab" else "\n")
            elif tag in {"p", "tc", "tr"}:
                out.separator = "\t" if tag == "tc" else "\n"
    if started:
        out.separator = "\n\n"


def _shared(package):
    values = []
    if "xl/sharedStrings.xml" not in package.namelist():
        return values
    remaining = 2_000_000
    value = io.StringIO()
    for event, path, data in _events(package, "xl/sharedStrings.xml"):
        if event == "text" and path[-1] == "t" and "si" in path and "rPh" not in path:
            remaining -= len(data)
            if remaining < 0:
                raise ValueError
            value.write(data)
        elif event == "close" and path[-1] == "si":
            if len(values) >= 100_000:
                raise ValueError
            values.append(value.getvalue())
            value = io.StringIO()
    return values


def _sheet(package, part, title, shared, out, tables=None):
    # Visit actual cells only. A huge claimed dimension in the worksheet must
    # never turn a sparse range into a large in-memory rectangle.
    started = False
    row = None
    sparse = []
    hidden = bytearray(16385)
    for event, path, data in _events(package, part):
        tag = path[-1]
        if event == "open" and tag == "col" and data.get("hidden") in {"1", "true"}:
            first, last = int(data["min"]), int(data["max"])
            if not 1 <= first <= last < len(hidden):
                raise ValueError
            hidden[first:last + 1] = b"\x01" * (last - first + 1)
        elif event == "open" and tag == "row":
            row = None if data.get("hidden") in {"1", "true"} else data.get("r", "")[:8]
            column = pos = 0
        elif event == "close" and tag == "row":
            row = None
        elif row is None:
            continue
        elif event == "open" and tag == "c":
            value = io.StringIO()
            kind, ref = data.get("t"), data.get("r", "")
            formula = False
            if match := re.fullmatch(r"([A-Z]{1,3})[0-9]{1,7}", ref):
                pos = 0
                for ch in match[1]:
                    pos = 26 * pos + ord(ch) - 64
            else:
                pos += 1
            if not 1 <= pos < len(hidden):
                raise ValueError
        elif event == "open" and tag == "f":
            formula = True  # display a cached value if present, never the expression
        elif event == "text" and (path[-2:] == ["c", "v"] or
                                  (tag == "t" and "is" in path and "rPh" not in path)):
            if value.tell() > _LIMIT:
                raise _Full
            value.write(data)
        elif event == "close" and tag == "c":
            if hidden[pos]:
                continue
            text = value.getvalue()
            if kind == "s" and text:
                if not re.fullmatch("[0-9]{1,6}", text):
                    raise ValueError
                text = shared[int(text)]
            elif kind == "b" and text in {"0", "1"}:
                text = "Да" if text == "1" else "Нет"
            if not text and formula:
                text = "[формула]"
            if not text:
                continue
            if not started:
                out.write(f"Лист «{title}»")
                started = True
            if tables is not None and tables.cells <= _CELLS:
                if not column:
                    sparse.append((row, {}))
                if pos <= column or len(sparse) > _CELLS or len(sparse[-1][1]) >= _COLS:
                    tables.cells = _CELLS + 1
                else:
                    sparse[-1][1][pos] = text
            if not column:
                out.write("\n" + (row + "   " if row else ""))
            else:
                out.write("  |  ")
            if pos > column + 1:
                out.write(ref + "  ")
            out.write(text)
            column = pos
    if started:
        out.separator = "\n\n"
        if tables is not None:
            tables.sheet(title, sparse)


def extract(stream, ext, *, structured=False) -> dict:
    """Read the verified open file. Leave it ready for the caller to stream or close."""
    try:
        ext = str(ext).lower()
        if ext not in uploads.OFFICE:
            raise Problem("Для этого формата доступно скачивание оригинала.")
        try:
            data = stream.read(UPLOAD + 1)
        finally:
            stream.seek(0)
        if len(data) > UPLOAD:
            raise Problem("Текстовый просмотр доступен для документов до 12 МиБ.")
        uploads.office(data, ext)
        out = _Text()
        tables = _Tables() if structured and ext in (".docx", ".xlsx") else None
        truncated = False
        with zipfile.ZipFile(io.BytesIO(data)) as package:
            try:
                if ext == ".docx":
                    _paragraphs(package, "word/document.xml", out, tables=tables)
                elif ext == ".pptx":
                    for i, (part, _) in enumerate(_ordered(package, ext), 1):
                        _paragraphs(package, part, out, f"Слайд {i}")
                else:
                    shared = _shared(package)
                    for part, title in _ordered(package, ext):
                        _sheet(package, part, title, shared, out, tables=tables)
            except _Full:
                truncated = True
        text = out.buffer.getvalue().strip()
        if not text:
            raise Problem("В документе не найден текст для просмотра. Скачай оригинал.")
        result = {"text": text, "truncated": truncated}
        if tables is not None and not truncated and (blocks := tables.blocks(out.buffer.getvalue())):
            result["blocks"] = blocks
        return result
    except Problem:
        raise
    except Exception:
        raise Problem("Не удалось показать текст документа. Скачай оригинал.") from None
