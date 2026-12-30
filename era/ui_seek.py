"""Scroll only the active browser document. No invocation, typing or hidden click targets."""
from __future__ import annotations

import bisect
import re
import time


def arguments(args):
    def caption(key):
        value = args.get(key, "")
        if not isinstance(value, str) or len(value) > 160 or any(ord(c) < 32 for c in value):
            raise ValueError("Нужна короткая надпись в одну строку.")
        return value.strip()

    query, after = caption("query"), caption("after")
    if not query or any(args.get(name) for name in ("dx", "dy", "ref", "region")):
        raise ValueError("укажи query для всей страницы без dx, dy, ref и region.")
    occurrence = args.get("occurrence")
    if occurrence is not None and (type(occurrence) is not int or not 1 <= occurrence <= 1000):
        raise ValueError("occurrence должен быть номером совпадения от 1 до 1000.")
    return query, after, occurrence


def cell_role(entry, client):
    """DataItem also represents rows, tree nodes and arbitrary app data."""
    if entry.CachedIsPassword or not entry.CachedIsEnabled:
        return ""
    role = entry.GetCachedPropertyValue(client.UIA_AriaRolePropertyId)
    return role if role in {"gridcell", "cell", "columnheader", "rowheader"} else ""


def _clean(text):
    return " ".join((text or "").casefold().split())


_VERSION = re.compile(r"(?<![\w.-])(v?\d{1,6}(?:\.\d{1,6}){2,5})(?![\w.-])")


def section_label(name, terms):
    """Only echo an owner-supplied, exact heading or an entire version token."""
    caption = _clean(name)
    if caption in terms:
        return caption
    if len(caption) > 92:
        return ""
    found = _VERSION.findall(caption)
    if len(found) == 1:
        for key in (found[0], found[0].removeprefix("v")):
            if key in terms:
                return key
    return ""


def select(rows, query, after="", occurrence=None, *, headings=None):
    """Choose by document order. An anchor labels the first following matching item."""
    query, after = _clean(query), _clean(after)
    if not query or len(query) > 160 or len(after) > 160:
        raise ValueError("Укажи короткую дословную надпись на странице.")
    if occurrence is not None and (type(occurrence) is not int or not 1 <= occurrence <= 1000):
        raise ValueError("Номер совпадения occurrence отсчитывается с единицы.")
    headings = headings or {}
    exact = []
    matches = []
    anchors = []
    for pos, caption in rows:
        name = _clean(caption)
        if after and after in name:
            anchors.append((pos, name == after))
        if query in name:
            matches.append(pos)
            if query == name:
                exact.append(pos)
    if after:
        if not anchors:
            raise ValueError("Надпись after не найдена в активной вкладке. Уточни раздел или номер совпадения.")
        if any(is_exact for _, is_exact in anchors):
            anchors = [v for v in anchors if v[1]]
        # A table of contents often duplicates a section title. Prefer the actual
        # heading, and never pick an item from a following section of the same level.
        sections = [pos for pos, _ in anchors if pos in headings]
        if sections:
            if len(sections) != 1:
                raise ValueError("Подходят несколько заголовков. Уточни after или номер без after.")
            start = sections[0]
            end = min((k for k, v in headings.items() if k > start and v <= headings[start]),
                      default=float("inf"))
            matches = [i for i in matches if start < i < end]
        else:
            starts = {bisect.bisect_right(matches, pos) for pos, _ in anchors}
            starts.discard(len(matches))
            if len(starts) > 1:
                raise ValueError("После такой надписи есть разные разделы. Уточни after или задай occurrence без after.")
            matches = matches[next(iter(starts), len(matches)):]
    if not matches:
        raise ValueError("Надпись не найдена в загруженной части страницы. Проверь вкладку или раскрыто ли меню.")
    if occurrence is None and not after:
        if len(exact) == 1:
            return exact[0]
        # The same exact title can appear in a persistent table of contents,
        # the content heading and its child link. Prefer the unique heading.
        named = [i for i in exact if i in headings]
        if len(named) == 1:
            return named[0]
        if len(matches) != 1:
            raise ValueError(f"Совпадений на странице {len(matches)}. Укажи after или номер occurrence, начиная с 1.")
    index = (occurrence or 1) - 1
    if index >= len(matches):
        raise ValueError(f"В этой части страницы только {len(matches)} совпадений. Уточни номер.")
    return matches[index]


def members(group, api, client):
    """Runtime ids from one named group. Sibling headings can share a level inside it."""
    request = api.CreateCacheRequest()
    request.AddProperty(client.UIA_RuntimeIdPropertyId)
    descendants = group.FindAllBuildCache(client.TreeScope_Descendants, api.ControlViewCondition, request)
    if descendants.Length > 4000:
        raise ValueError("Раздел слишком большой. Сузь поиск или прокрути страницу через dy.")
    result = set()
    for i in range(descendants.Length):
        identity = descendants.GetElement(i).GetCachedPropertyValue(client.UIA_RuntimeIdPropertyId)
        if identity:
            result.add(tuple(identity))
    return result


def _document(hwnd, desktop, region):
    import win32gui
    if (win32gui.GetForegroundWindow() != hwnd or
            not win32gui.GetClassName(hwnd).startswith(("Chrome_WidgetWin_", "MozillaWindowClass"))):
        return None
    x, y, w, h = region
    point = (x + w // 2, y + h // 2)
    if win32gui.GetAncestor(win32gui.WindowFromPoint(point), 2) != hwnd:
        return None
    item = desktop.from_point(*point)
    for _ in range(24):
        if item is None or item.element_info.control_type == "Window":
            return None
        if item.element_info.control_type == "Document":
            return item.element_info
        item = item.parent()
    return None


def seek(hwnd, region, query, after, occurrence):
    """Only a matching runtime id goes back to the host for a fresh, visible hit test."""
    import win32gui
    from pywinauto import Desktop
    from pywinauto.uia_defines import IUIA

    desktop = Desktop(backend="uia")
    document = _document(hwnd, desktop, region)
    if document is None or not (origin := tuple(document.runtime_id or ())):
        raise ValueError("Поиск с прокруткой доступен в активной вкладке браузера. Для панели используй dy.")
    uia = IUIA()
    client, api = uia.ui_automation_client, uia.iuia
    request = api.CreateCacheRequest()
    for key in ("Name", "ControlType", "IsEnabled", "IsPassword", "BoundingRectangle", "RuntimeId", "AriaRole"):
        request.AddProperty(getattr(client, "UIA_" + key + "PropertyId"))
    heading_id = getattr(client, "UIA_HeadingLevelPropertyId", None)
    if heading_id:
        try:
            request.AddProperty(heading_id)
        except Exception:
            heading_id = None
    nodes = document.element.FindAllBuildCache(client.TreeScope_Descendants, api.ControlViewCondition, request)
    if nodes.Length > 30000:
        raise ValueError("Слишком длинная страница. Сузь список фильтром или прокрути через dy.")
    rows, headings, groups = [], {}, []
    anchor, needle = _clean(after), _clean(query)
    deadline = time.monotonic() + 2
    last = cell = None
    for i in range(nodes.Length):
        if i % 64 == 0 and time.monotonic() >= deadline:
            raise ValueError("Не удалось проверить порядок элементов. Прокрути страницу через dy.")
        entry = nodes.GetElement(i)
        kind = uia.known_control_type_ids.get(entry.CachedControlType)
        if (anchor and kind == "Group" and not entry.CachedIsPassword
                and entry.CachedIsEnabled and section_label(entry.CachedName, {anchor})):
            groups.append(entry)
        if kind == "DataItem" and cell_role(entry, client):
            # A cell often repeats the names of all its links. For partial matches,
            # keep the leaf links as separate, unambiguous destinations.
            if _clean(entry.CachedName) not in {anchor, needle}:
                continue
        elif kind not in {"Button", "Hyperlink", "Text", "CheckBox", "RadioButton", "TabItem", "ComboBox"}:
            continue
        if entry.CachedIsPassword or not entry.CachedIsEnabled:
            continue
        caption = (entry.CachedName or "").strip()
        if not caption:
            continue
        box = entry.CachedBoundingRectangle
        if box.right <= box.left or box.bottom <= box.top:
            continue
        if heading_id:
            level = entry.GetCachedPropertyValue(heading_id)
            if isinstance(level, int) and level > getattr(client, "HeadingLevel_None", 80050):
                headings[i] = level
        if i not in headings and kind == "Text" and last and caption == last[0] and last[1] <= box.top < last[2]:
            continue
        if cell and rows and rows[-1][0] == cell[0] and cell[1] == caption and (
                cell[2] <= box.left < cell[3] and cell[4] <= box.top < cell[5]) and kind != "DataItem":
            rows.pop()  # prefer the inner link to the identically named cell
        cell = (i, caption, box.left, box.right, box.top, box.bottom) if kind == "DataItem" else None
        last = (caption, box.top, box.bottom) if kind != "Text" else None
        rows.append((i, caption))
    if len(groups) > 1:
        raise ValueError("Несколько групп с таким названием. Уточни раздел или задай occurrence без after.")
    if groups:
        ids = members(groups[0], api, client)
        rows = [(i, name) for i, name in rows if _clean(query) in _clean(name)
                and tuple(nodes.GetElement(i).GetCachedPropertyValue(client.UIA_RuntimeIdPropertyId) or ()) in ids]
        after = ""
    pos = select(rows, query, after, occurrence, headings=headings)
    entry = nodes.GetElement(pos)
    identity = list(entry.GetCachedPropertyValue(client.UIA_RuntimeIdPropertyId) or ())
    live = _document(hwnd, desktop, region)
    if (not identity or live is None or tuple(live.runtime_id or ()) != origin
            or entry.CurrentIsPassword or not entry.CurrentIsEnabled
            or _clean(entry.CurrentName) != _clean(entry.CachedName)):
        raise ValueError("Активная страница изменилась, перечитай окно.")
    pattern = entry.GetCurrentPattern(client.UIA_ScrollItemPatternId)
    if not pattern:
        raise ValueError("Элемент не поддерживает переход. Используй dy.")
    scroll = pattern.QueryInterface(client.IUIAutomationScrollItemPattern)
    if win32gui.GetForegroundWindow() != hwnd:
        raise ValueError("Активное окно сменилось.")
    scroll.ScrollIntoView()
    # Chromium returns before smooth scrolling has ended. The cache still holds
    # the old position, so wait for the live rect inside this document only.
    x, y, w, h = region
    deadline = time.monotonic() + 2.6
    last_point = None
    since = None
    while time.monotonic() < deadline:
        if win32gui.GetForegroundWindow() != hwnd:
            raise ValueError("Активное окно сменилось во время прокрутки.")
        rect = entry.CurrentBoundingRectangle
        point = ((rect.left + rect.right) // 2, (rect.top + rect.bottom) // 2)
        if (x <= point[0] < x + w and y <= point[1] < y + h and not entry.CurrentIsOffscreen):
            if point != last_point or since is None:
                since = time.monotonic()
            elif time.monotonic() - since >= .37:
                break
        else:
            since = None
        last_point = point
        time.sleep(.055)
    return [{"runtime_id": identity}]
