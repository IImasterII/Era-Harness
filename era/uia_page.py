"""Read the visible part of the active Chromium document in the UIA helper.

A cache request batches cross-process property reads for one observation only.
Control identity under the pointer is checked independently; the action path
still validates the current window, element and pixels immediately before input.
"""
from __future__ import annotations

import re
import time


def _aria(raw):
    """Forward strictly enumerated states. ARIA strings are untrusted document data."""
    if not isinstance(raw, str):
        return {}
    attrs = {}
    for part in re.split(r"(?<!\\);", raw[:2048]):
        key, _, value = part.strip().lower().partition("=")
        if key in {"checked", "selected", "pressed", "expanded", "busy"} and value in {"true", "false"}:
            prop = {"expanded": "раскрыто", "busy": "загрузка"}.get(key, "выбрано")
            attrs[prop] = value == "true"
        elif key == "haspopup" and value in {"true", "menu", "listbox", "tree", "grid", "dialog"}:
            attrs["открывает"] = "меню" if value in {"true", "menu"} else value
        elif key == "sort" and value in {"ascending", "descending"}:
            attrs["сортировка"] = "по возрастанию" if value == "ascending" else "по убыванию"
    return attrs


def _pane_percent(width, percent, size):
    """Chromium rounds scroll ranges and viewport widths independently.

    Accept a subpixel remainder at a visited edge. A wide table still needs
    every real column even if the reported percentage exceeds 99.
    """
    extent = width * (100.0 / size - 1)
    if percent > 50 and (100 - percent) * extent / 100 <= 1.25:
        return 100.0
    if percent < 50 and percent * extent / 100 <= 1.25:
        return 0.0
    return round(percent, 3)


def _caption(link, label, rect):
    """A card's accessible name may contain only the subtitle.

    Retain the visible title as separate evidence, never as a new click
    target or a substitute for the original name on the verified link.
    """
    if (not link or link.get("тип") != "Hyperlink" or link.get("заголовок")
            or link["y1"] - link["y0"] < 36 or not 2 <= len(label) <= 160
            or label.casefold() in link["text"].casefold() or "\n" in label):
        return False
    if (link["x0"] <= rect.left < rect.right <= link["x1"]
            and link["y0"] <= rect.top < rect.bottom <= link["y1"]
            and rect.top+rect.bottom <= link["y0"]+link["y1"]+2):
        link["заголовок"] = label
        link["зона_заголовка"] = [rect.left, rect.top, rect.right, rect.bottom]
        return True
    return False


def popup_at(hwnd, x, y):
    """Find a *separate*, owned Chromium popup above this screen point."""
    if not hwnd:
        return None
    try:
        import win32gui
        import win32process

        window = win32gui.WindowFromPoint((x, y))
        popup = win32gui.GetAncestor(window, 2)  # GA_ROOT
        if (not popup or popup == hwnd or win32gui.GetForegroundWindow() != hwnd
                or win32gui.GetWindow(popup, 4) != hwnd  # GW_OWNER
                or not win32gui.IsWindowVisible(popup)
                or not win32gui.GetClassName(popup).startswith("Chrome_WidgetWin_")
                or win32process.GetWindowThreadProcessId(popup)[1] !=
                   win32process.GetWindowThreadProcessId(hwnd)[1]):
            return None
        return popup, tuple(win32gui.GetWindowRect(popup))
    except Exception:
        return None


def _options(entry, row, region, request, uia, aria_id, deadline):
    """Chromium draws a native popup, but UIA hit tests can see the page *behind* it."""
    import win32gui

    hwnd = win32gui.GetForegroundWindow()
    if not hwnd or row.get("защищено"):
        return []
    client = uia.ui_automation_client
    nodes = entry.FindAllBuildCache(client.TreeScope_Children, uia.iuia.ControlViewCondition, request)
    l, t, w, h = region
    items = []
    for i in range(min(nodes.Length, 1500)):
        if time.monotonic() >= deadline:
            break
        node = nodes.GetElement(i)
        if (node.CachedIsOffscreen or not node.CachedIsEnabled or node.CachedIsPassword or
                uia.known_control_type_ids.get(node.CachedControlType) != "ListItem"):
            continue
        box = node.CachedBoundingRectangle
        x, y = (box.left + box.right)//2, (box.top + box.bottom)//2
        if not (l <= x < l+w and t <= y < t+h and box.right > box.left and box.bottom > box.top):
            continue
        popup = popup_at(hwnd, x, y)
        if not popup:
            continue
        handle, (a, b, c, d) = popup
        if (not (a <= x < c and b <= y < d) or row["x1"] < a or row["x0"] > c or
                row["y1"] < b-12 or row["y0"] > d+12):
            continue
        name = str(node.CachedName or "").strip()
        identity = list(node.GetCachedPropertyValue(client.UIA_RuntimeIdPropertyId) or ())
        if not name or not identity:
            continue
        selected = _aria(node.GetCachedPropertyValue(aria_id)).get("выбрано") if aria_id else None
        items.append(dict(text=name[:160], тип="MenuItem", область="страница",
                          имя_обрезано=len(name) > 160, поле_списка=row["text"],
                          **({"прежний_выбор": row["значение"]} if row.get("значение") and
                             len(row["значение"]) <= 160 and not row.get("значение_обрезано") else {}),
                          x0=max(box.left, a), y0=max(box.top, b),
                          x1=min(box.right, c), y1=min(box.bottom, d),
                          runtime_id=identity, popup=[handle, a, b, c, d],
                          combo=[row["runtime_id"], (row["x0"]+row["x1"])//2, (row["y0"]+row["y1"])//2],
                          **({"выбрано": selected} if selected is not None else {})))
    return items


def disclosure_name(name):
    """Group a visible, repeated button with or without a numeric counter."""
    if not isinstance(name, str) or not 2 <= len(name) <= 72:
        return ""
    return re.sub(r"\s+[\[(]?\d[\d .,+]*[\])]?\s*$", "", " ".join(name.casefold().split()))


def _term(name, terms):
    """Counts only for labels supplied by the owner. Ignore counters on a short control."""
    if not isinstance(name, str) or len(name) > 90:
        return ""
    raw = " ".join(name.casefold().replace("ё", "е").split())
    if raw in terms:
        return raw
    value = re.sub(r"\s+[\[(]?\d[\d .,+]*[\])]?\s*$", "", raw)
    return value if value in terms else ""


def collect(document, desktop, region, deadline, terms=()):
    from pywinauto.uia_defines import IUIA

    from era.accessibility import _INTERACTIVE, _hit_runtime
    from era.ui_seek import cell_role, section_label
    from era.desktop import control_point

    uia = IUIA()
    client = uia.ui_automation_client
    api = uia.iuia
    request = api.CreateCacheRequest()
    for key in ("BoundingRectangle", "RuntimeId", "ControlType", "IsOffscreen", "Name",
                "HasKeyboardFocus", "IsEnabled", "IsPassword", "NativeWindowHandle", "AriaRole"):
        request.AddProperty(getattr(client, "UIA_" + key + "PropertyId"))
    heading_id = getattr(client, "UIA_HeadingLevelPropertyId", None) if terms else None
    if heading_id:
        try:
            request.AddProperty(heading_id)
        except Exception:
            heading_id = None
    aria_id = getattr(client, "UIA_AriaPropertiesPropertyId", None)
    if aria_id:
        try:
            request.AddProperty(aria_id)
        except Exception:
            aria_id = None
    scroll_ids = []
    try:
        for part in ("HorizontallyScrollable", "HorizontalScrollPercent", "HorizontalViewSize"):
            prop = getattr(client, "UIA_Scroll" + part + "PropertyId")
            request.AddProperty(prop)
            scroll_ids.append(prop)
    except Exception:
        scroll_ids.clear()
    hit_request = api.CreateCacheRequest()
    hit_request.AddProperty(client.UIA_RuntimeIdPropertyId)
    rows = document.element_info.element.FindAllBuildCache(
        client.TreeScope_Descendants, api.ControlViewCondition, request)
    l, t, w, h = region
    bounds = document.rectangle()
    viewport = (max(l, bounds.left), max(t, bounds.top), min(l+w, bounds.right), min(t+h, bounds.bottom))
    seen = set()
    panes = []
    links = {}
    menus = {}
    popup_boxes = set()
    out = []
    terms = set(terms)
    matches, first, sections = {}, {}, {}
    groups, positions, buttons = {}, {}, {}
    stack = []
    row_index = None
    matched_cell = None
    for index in range(min(rows.Length, 15000)):
        if len(out) >= 360 or time.monotonic() >= deadline:
            break
        try:
            entry = rows.GetElement(index)
            kind = uia.known_control_type_ids.get(entry.CachedControlType)
            if (terms and kind == "Group" and not entry.CachedIsPassword and entry.CachedIsEnabled
                    and (label := section_label(entry.CachedName, terms))):
                groups.setdefault(label, []).append(entry)
            if scroll_ids and kind in {"Group", "Pane", "Table", "DataGrid", "List", "Custom"}:
                if not entry.CachedIsOffscreen and entry.GetCachedPropertyValue(scroll_ids[0]):
                    box = entry.CachedBoundingRectangle
                    if box.left < l+w and box.top < t+h and box.right > l and box.bottom > t:
                        percent, size = (float(entry.GetCachedPropertyValue(k)) for k in scroll_ids[1:])
                        if 0 <= percent <= 100 and 0 < size < 100:
                            amount = _pane_percent(box.right-box.left, percent, size)
                            panes.append((box.left, box.top, box.right, box.bottom, amount, round(size, 1)))
                continue
            if kind == "DataItem" and entry.GetCachedPropertyValue(client.UIA_AriaRolePropertyId) == "row":
                row_index = index
                continue
            cell = cell_role(entry, client) if kind == "DataItem" else ""
            if cell:
                kind = "Text"
            passive = kind in {"Text", "ProgressBar"}
            if not passive and kind not in _INTERACTIVE:
                continue
            if not entry.CachedIsEnabled:
                continue
            if heading_id and kind in {"Text", "Hyperlink"} and not entry.CachedIsPassword:
                level = entry.GetCachedPropertyValue(heading_id)
                if isinstance(level, int) and level > getattr(client, "HeadingLevel_None", 80050):
                    while stack and stack[-1][0] >= level:
                        stack.pop()
                    heading = _term(entry.CachedName, terms)
                    if heading:
                        stack.append((level, heading))
            if (terms and kind == "Button" and not entry.CachedIsPassword
                    and (button := disclosure_name(entry.CachedName)) and button not in terms):
                buttons.setdefault(button, []).append(index)
            if (terms and (cell or kind in {"Hyperlink", "Button", "TabItem", "CheckBox", "RadioButton", "ComboBox"})
                    and not entry.CachedIsPassword and (term := _term(entry.CachedName, terms))):
                box = entry.CachedBoundingRectangle
                nested = (matched_cell and not cell and term == matched_cell[0] and
                          matched_cell[1] <= box.left < matched_cell[3] and
                          matched_cell[2] <= box.top < matched_cell[4])
                if not nested and box.right > box.left and box.bottom > box.top:
                    if cell:
                        matched_cell = (term, box.left, box.top, box.right, box.bottom)
                    first.setdefault(term, index)
                    info = matches.setdefault(term, [0, 0, 0])
                    info[0] += 1
                    if groups:
                        rid = entry.GetCachedPropertyValue(client.UIA_RuntimeIdPropertyId)
                        if rid:
                            positions.setdefault(term, []).append((tuple(rid), info[0]))
                    if stack and term != stack[-1][1]:
                        sections.setdefault(term, []).append((stack[-1][1], info[0]))
                    if box.bottom <= viewport[1] or cell and box.top < viewport[1]:
                        info[1] += 1
                    if box.top >= viewport[3] or cell and box.bottom > viewport[3]:
                        info[2] += 1
            if entry.CachedIsOffscreen:
                continue
            rect = entry.CachedBoundingRectangle
            if cell and not (viewport[0] <= rect.left and rect.right <= viewport[2]
                             and viewport[1] <= rect.top and rect.bottom <= viewport[3]):
                continue  # A tall cell may have its centre on screen and its entire label above the toolbar.
            x, y = (rect.left + rect.right)//2, (rect.top + rect.bottom)//2
            if (rect.left >= rect.right or rect.top >= rect.bottom
                    or not (l <= x < l + w and t <= y < t + h)):
                continue
            raw_name = entry.CachedName or ""
            name = raw_name.strip()
            if not name and kind not in {"Edit", "Image", "ComboBox"}:
                continue
            if not name and kind == "Image":
                name = "[Изображение]"
            x, y = control_point(dict(тип=kind, text=name, x0=rect.left, y0=rect.top,
                                      x1=rect.right, y1=rect.bottom))
            if not (l <= x < l + w and t <= y < t + h):
                continue
            if menus and any(a <= x < b and c <= y < d
                             for _, a, c, b, d in popup_boxes):
                continue
            identity = (name, x, y)
            if identity in seen:
                continue
            runtime = tuple(entry.GetCachedPropertyValue(client.UIA_RuntimeIdPropertyId) or ())
            if not runtime:
                continue
            found = api.ElementFromPointBuildCache(client.tagPOINT(x, y), hit_request)
            hit = tuple(found.GetCachedPropertyValue(client.UIA_RuntimeIdPropertyId) or ())
            if hit != runtime:
                if kind == "Text" and not entry.CachedIsPassword:
                    _caption(links.get(hit), name, rect)
                if passive or _hit_runtime(desktop, x, y) != runtime:
                    continue
            row = dict(text=name[:160], тип=kind, x0=rect.left, y0=rect.top,
                       x1=rect.right, y1=rect.bottom, runtime_id=list(runtime),
                       фокус=bool(entry.CachedHasKeyboardFocus), область="страница",
                       handle=int(entry.CachedNativeWindowHandle or 0))
            if cell:
                row["ячейка"] = cell
                row["номер_ряда"] = row_index
            elif kind == "Text" and panes and len(raw_name) <= 600 and "\n" not in raw_name:
                row["фрагмент"] = raw_name
            if len(name) > 160:
                row["имя_обрезано"] = True
            if aria_id and not passive:
                try:
                    states = _aria(entry.GetCachedPropertyValue(aria_id))
                    if states.get("раскрыто") is False and kind not in {"Button", "ComboBox", "MenuItem"}:
                        states.pop("раскрыто")
                    row.update(states)
                except Exception:
                    pass
            if kind in {"Edit", "ComboBox"}:
                if entry.CachedIsPassword:
                    row["защищено"] = True
                else:
                    try:
                        pat = entry.GetCurrentPattern(client.UIA_ValuePatternId)
                        field = pat.QueryInterface(client.IUIAutomationValuePattern)
                        if not entry.CurrentIsPassword:
                            val = str(field.CurrentValue)
                            row.update(значение=val[:4096], значение_обрезано=len(val) > 4096,
                                       только_чтение=bool(field.CurrentIsReadOnly))
                        else:
                            row["защищено"] = True
                    except Exception:
                        pass  # Read-only contenteditable or missing ValuePattern.
            if kind == "ComboBox" and row.get("раскрыто"):
                try:
                    for item in _options(entry, row, region, request, uia, aria_id, deadline):
                        menus[tuple(item["runtime_id"])] = item
                        popup_boxes.add(tuple(item["popup"]))
                except Exception:
                    pass  # The popup may have closed between checking the list and reading a child.
            if kind in {"CheckBox", "RadioButton"}:
                try:
                    key = (client.UIA_ToggleToggleStatePropertyId if kind == "CheckBox"
                           else client.UIA_SelectionItemIsSelectedPropertyId)
                    selected = entry.GetCurrentPropertyValue(key)
                    if isinstance(selected, (int, bool)):
                        row["выбрано"] = selected == 1
                except Exception:
                    pass
            seen.add(identity)
            out.append(row)
            if kind == "Hyperlink":
                links[runtime] = row
                # Some browsers return the same nested header for both
                # points. Its actual enclosing link was just hit-tested.
                if hit:
                    links[hit] = row
        except Exception:
            continue  # Dynamic DOM element disappeared in the middle of this snapshot.
    if menus:
        out = list(menus.values()) + [r for r in out if tuple(r["runtime_id"]) not in menus]
    if panes:
        for row in out:
            x, y = control_point(row)
            for pane in reversed(panes):
                if pane[0] <= x < pane[2] and pane[1] <= y < pane[3]:
                    row["панель_x"] = list(pane)
                    break
    if out and groups and buttons and not menus and not any(v.get("защищено") for v in out):
        # Many requests name a section without knowing the site's UI language.
        # Only consider a button once the exact disclosure is visible on screen.
        for v in out:
            if v.get("тип") != "Button" or "раскрыто" not in v:
                continue
            name = disclosure_name(v.get("text"))
            indices = buttons.get(name, ())
            if not 2 <= len(indices) <= 100 or name in matches:
                continue
            hits = []
            for i in indices:
                try:
                    rid = rows.GetElement(i).GetCachedPropertyValue(client.UIA_RuntimeIdPropertyId)
                    if rid:
                        hits.append((tuple(rid), len(hits)+1))
                except Exception:
                    break
            if len(hits) == len(indices):
                matches[name] = [len(hits), 0, 0]
                positions[name] = hits
    if out and matches and not menus:
        out[0]["совпадения_запроса"] = {k: v for k, v in matches.items() if v[1] or v[2]}
        visible = {_term(row.get("text"), terms) for row in out if not row.get("защищено")}
        anchors = {key for key, (n, _, _) in matches.items() if n == 1 and key in visible}
        if groups and positions:
            from era.ui_seek import members

            by_group, matched = {}, {}
            for label, nodes in list(groups.items())[:3]:
                if len(nodes) != 1 or time.monotonic() >= deadline:
                    continue
                try:
                    ids = members(nodes[0], api, client)
                except Exception:
                    continue
                for term, entries in positions.items():
                    if term != label and matches[term][0] > 1:
                        for rid, number in entries:
                            if rid in ids:
                                by_group.setdefault(term, []).append((label, number))
                                matched[term] = rid
            sections.update(by_group)
            for item in out:
                term = _term(item.get("text"), terms) or disclosure_name(item.get("text"))
                if (len(by_group.get(term, [])) != 1 or not item.get("runtime_id")
                        or item.get("тип") != "Button" or "раскрыто" not in item or item.get("защищено")):
                    continue
                label, _ = by_group[term][0]
                if tuple(item["runtime_id"]) == matched[term]:
                    item["раздел"] = label
                else:
                    item["вне_раздела"] = label
                    item["цель_раздела"] = term
        out[0]["внутри_раздела"] = {
            k: values[0] for k, values in sections.items() if len(values) == 1 and matches[k][0] > 1
        }
        out[0]["метки_разделов"] = {
            key: max((k for k in anchors if first[k] < first[key]), key=first.get, default="")
            for key, (n, _, below) in matches.items() if n > 1 and below == n
        }
    return out


def translation_offer(hwnd):
    """Identify only the browser's own translation bubble. Never return its text."""
    import win32con
    import win32gui
    import win32process
    from pywinauto import Desktop

    if (win32gui.GetForegroundWindow() != hwnd
            or not win32gui.GetClassName(hwnd).startswith("Chrome_WidgetWin_")):
        return []
    pid = win32process.GetWindowThreadProcessId(hwnd)[1]
    current = hwnd
    for _ in range(80):
        current = win32gui.GetWindow(current, win32con.GW_HWNDPREV)
        if not current:
            break
        if (not win32gui.IsWindowVisible(current) or win32gui.IsIconic(current)
                or win32gui.GetWindow(current, win32con.GW_OWNER) != hwnd
                or not win32gui.GetClassName(current).startswith("Chrome_WidgetWin_")
                or win32process.GetWindowThreadProcessId(current)[1] != pid):
            continue
        panel = Desktop(backend="uia").window(handle=current)
        controls = [(el.element_info.control_type, el.element_info.name.casefold().strip())
                    for el in panel.descendants()[:32] if el.element_info.control_type in {"Text", "Button"}]
        if (any(k == "Text" and v in {"перевести эту страницу?", "translate this page?"} for k, v in controls)
                and any(k == "Button" and v in {"параметры перевода", "translation options",
                                                "more translation options"} for k, v in controls)
                and win32gui.GetForegroundWindow() == hwnd and win32gui.IsWindowVisible(current)):
            return ["translation", current]
    return []
