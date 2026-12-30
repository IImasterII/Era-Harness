"""Per-turn evidence for safe screen retries and renewable work budgets."""
from __future__ import annotations

import hashlib
import json
import re
import secrets
from collections import deque

from era import screen_flow

INSPECT = {"ui_read", "screen", "ui_wait", "desktop_checkpoint"}
INPUT = {"ui_click", "ui_key", "ui_type", "ui_batch", "ui_files", "ui_drag", "mouse", "ui_scroll"}
SCREEN = INSPECT | INPUT
_COMMIT = re.compile(r"\b(?:сохранить|отправить|подтвердить|опубликовать|применить|оплатить|"
                     r"save|send|submit|post|publish|apply|confirm|pay)\b", re.I)
_SUCCESS = re.compile(r"\b(?:успешно|готово|сохран[её]н[аыо]?|отправлен[оаы]?|записан[оаы]?|"
                      r"создан[оаы]?|опубликован[оаы]?|подтвержд[её]н[оаы]?|принят[аыо]?|"
                      r"применен[аыо]?|saved|sent|posted|confirmed|submitted|successfully)\b", re.I)
_DENIAL = re.compile(r"\b(?:нет доступа|доступ запрещ[её]н|отклонен\w*|отклонён\w*|ошибк\w*|"
                     r"не удалось|не\s+(?:был[оиа]?\s+)?(?:сохран|создан|отправ|принят|записан)\w*|"
                     r"не заполнен\w*|занят[оаы]?|отказано|not |failed|denied|rejected|error)\b", re.I)
_COORD = re.compile(r"^\(-?\d+,\s*-?\d+\)\s*")


def structured(raw):
    if not isinstance(raw, str) or not raw.lstrip().startswith("{"):
        return {}
    try:
        value = json.loads(raw)
        return value if isinstance(value, dict) else {}
    except (ValueError, RecursionError):
        return {}


def archive(raw, limit):
    """Keep browser evidence when discarding stale, no longer usable controls."""
    from era.reasoning import excerpt
    info = structured(raw)
    if "страница" in info and ("элементы" in info or "надписи" in info):
        parts = {k: info[k] for k in ("ок", "tab", "страница", "заголовок", "статусы",
                                     "ссылка_на_раздел", "значения_на_странице", "видно") if info.get(k)}
        parts["выдержка"] = excerpt(info.get("раздел") or info.get("текст") or "", limit//2)
        return excerpt(json.dumps(parts, ensure_ascii=False, separators=(",", ":")), limit)
    state = info.get("состояние", info)
    if isinstance(state, dict) and state.get("observation_id") and state.get("элементы"):
        # Older handles can no longer be clicked. Keep receipts, facts and action outcomes.
        parts = {k: info[k] for k in ("ок", "сообщение", "нашла_по", "выполнено", "подтверждено",
                                    "новое_на_экране", "уведомление", "проверка", "изменение_поля")
                 if k in info}
        parts.update({k: state[k] for k in ("окно", "видимый_адрес") if state.get(k)})
        if state.get("строки_таблицы"):
            parts["строки_таблицы"] = state["строки_таблицы"]
        if state.get("текст"):
            parts["выдержка"] = excerpt(state["текст"], limit//2)
        return excerpt(json.dumps(parts, ensure_ascii=False, separators=(",", ":")), limit)
    return excerpt(raw, limit)


def pause_chain(name, result):
    """Native models can return several tool calls in a single response."""
    if name not in SCREEN:
        return False
    info = structured(result.text)
    return (result.error or info.get("статус") == "нужна_проверка"
            or info.get("подтверждено") is False or info.get("выполнено") is False
            or info.get("условие_выполнено") is False or info.get("повтор_заблокирован"))


def _key(*parts):
    return hashlib.sha256(json.dumps(parts, ensure_ascii=False, sort_keys=True).encode()).hexdigest()[:32]


def _labels(state):
    """Ignore element IDs, controls and input values as proof of submission."""
    items = [v for v in state.get("элементы") or [] if isinstance(v, dict)]
    controls = {str(v.get(k, "")).strip().casefold() for v in items
                if v.get("тип") not in {"Text", "OCR", "ProgressBar"}
                for k in ("имя", "значение")}
    lines = [v.get("имя") for v in items if v.get("тип") in {"Text", "OCR"}]
    lines.extend(_COORD.sub("", line) for line in str(state.get("текст") or "").splitlines())
    return tuple(dict.fromkeys(s for line in lines if (s := str(line or "").strip()[:240])
                               and s.casefold() not in controls and not s.startswith("(только ")))


_ACCESS = re.compile(r"\b(?:доступ (?:запрещ[её]н|ограничен|отклон[её]н)|(?:нет|нужен|нужны|требуется|"
                     r"недостаточно|не хватает|отсутствуют|необходим)\s+(?:прав[а]?|доступ[а]?|разрешени[ея])|"
                     r"только для чтения|запросите доступ|access denied|permission denied|"
                     r"request access|no permission|insufficient permissions|read.only)\b", re.I)


def commit_probe(hwnd, label):
    """Save the pre-click status and key a retry by form contents, not refs."""
    if not _COMMIT.search(label):
        return None, None
    before = screen_flow.observe(publish=False)
    fields = before.get("поля_состояние") or [
        (v.get("имя"), v.get("значение")) for v in before.get("элементы", [])
        if v.get("тип") in {"Edit", "ComboBox"} and not v.get("защищено")]
    key = "commit:" + _key(hwnd, label.casefold(), fields)
    return before, key


def commit_review(result, before, key, hwnd):
    if not key:
        return
    from era import screen

    cache = screen_flow.replay_cache.get()
    if cache is not None:
        cache[key] = True
    result["подтверждаемое_действие"] = True
    state = result.get("состояние") or {}
    if not before.get("ок") or not state.get("ок") or screen._active_window_id() != hwnd:
        return
    old = {s.casefold() for s in _labels(before)}
    added = [s for s in _labels(state) if s.casefold() not in old]
    denied = next((s for s in added if _ACCESS.search(s)), "")
    problem = next((s for s in added if _DENIAL.search(s)), "")
    receipt = next((s for s in added if _SUCCESS.search(s)), "")
    if denied or problem:
        result.update(статус="нужна_проверка", подтверждено=False, условие_выполнено=False,
                      сообщение=denied or problem, отказ_в_доступе=bool(denied))
    elif receipt:
        result.update(уведомление=receipt)
    else:
        # Absence of an error is not a receipt.
        result["без_уведомления"] = True


class ScreenRefs:
    """Expose short handles only for the last frame. Never reuse a slot during a turn."""

    def __init__(self):
        self.number = secrets.randbelow(80000) + 10000
        self.aliases = {}

    def map_view(self, view, rows):
        self.aliases.clear()
        lookup = {}
        snapshot = view.get("observation_id")
        if not snapshot:
            return

        def name(ref):
            if not isinstance(ref, str) or not re.fullmatch(r"e[1-9][0-9]*@" + re.escape(str(snapshot)), ref):
                return ref
            if ref not in lookup:
                self.number += 1
                lookup[ref] = token = f"u{self.number}"
                self.aliases[token] = ref
            return lookup[ref]

        for row in rows:
            if "ref" in row:
                row["ref"] = name(row["ref"])
        if "широкие_строки" in view:
            view["широкие_строки"] = [dict(row, ref=name(row["ref"])) for row in view["широкие_строки"]]
        for group in ("вкладки", "другие_кнопки"):
            if group in view:
                view[group] = [name(head) + " " + title for head, _, title in
                               (line.partition(" ") for line in view[group] if isinstance(line, str))]

    def restore(self, tool, args):
        if tool == "ui_batch" and isinstance(args.get("steps"), list):
            return {**args, "steps": [self.restore("ui_" + str(step.get("op")), step)
                                      if isinstance(step, dict) else step for step in args["steps"]]}
        if tool not in {"ui_type", "ui_click", "ui_scroll"}:
            return args
        slot = "into" if tool == "ui_type" else "target"
        token = str(args.get("ref") or args.get(slot) or "").strip()
        if not re.fullmatch("u[0-9]{5,}", token):
            return args
        # Unrecognised aliases go through the stale-ref path, never fuzzy OCR.
        result = dict(args, ref=self.aliases.get(token, token))
        if args.get(slot) == token:
            result.pop(slot)
        return result


def _compact(state, refs=None):
    """Keep actionable references. Drop internal fingerprints and duplicate OCR."""
    view = {k: v for k, v in state.items() if k not in {"поля_состояние", "примечание"}}
    raw = list(view.get("элементы") or [])
    rows = []
    if not raw and refs is not None and not view.get("прежние_ref_актуальны"):
        refs.map_view(view, [])
    if raw and all(isinstance(v, dict) for v in raw):
        labels = {str(item.get(k, "")).strip().casefold()
                  for item in raw if item.get("тип") != "OCR" for k in ("имя", "значение")}
        grouped = {text for line in view.get("строки_таблицы", []) for text in line}
        if grouped and view.get("текст"):
            view["текст"] = "\n".join(
                line for line in str(view["текст"]).splitlines()
                if _COORD.sub("", line).strip().casefold() not in labels)
        for item in raw:
            if item.get("ячейка") and " ".join(item.get("имя", "").split()) in grouped:
                continue
            if item.get("тип") == "OCR" and str(item.get("имя", "")).strip().casefold() in labels:
                continue
            row = dict(item)
            if row.get("защищено"):
                row.pop("значение", None)
            rows.append(row)
        if refs is not None:
            refs.map_view(view, rows)
        if any(row.get("горизонталь") and row.get("ref") for row in rows):
            view["широкий_блок"] = ("Часть блока за краем. Проверь продолжение через ui_scroll с ref строки "
                                   "и dx, прежде чем цитировать её целиком.")
        if len(rows) > 20:
            # One reference per line keeps dense web pages intelligible to Qwen.
            # Values and checked state stay attached to their own controls.
            lines, cards = [], []
            split_cards = (view.get("область") == "page" and not view.get("фильтр")
                           and sum(bool(v.get("заголовок")) for v in rows) >= 3)
            wide = {line["ref"] for line in view.get("широкие_строки", [])}
            for row in rows:
                if wide and row.get("тип") == "Text" and row.get("горизонталь") and row.get("ref") not in wide:
                    # The grouped line is the unit of scrolling, not punctuation.
                    if any(v.get("горизонталь") == row["горизонталь"] and v.get("ref") in wide and
                           v["центр"][1] == row["центр"][1] for v in rows):
                        continue
                label = " ".join(str(row.get("имя", "")).split())
                if row.get("заголовок"):
                    label = " ".join(row["заголовок"].split()) + " — " + label
                bits = [str(row.get("ref", "")), str(row.get("тип", "")), label]
                if row.get("фокус"):
                    bits.append("[фокус]")
                if row.get("защищено"):
                    bits.append("[защищено]")
                elif "значение" in row:
                    bits.append("=" + json.dumps(row["значение"], ensure_ascii=False))
                    if row.get("значение_обрезано"):
                        bits.append("…")
                if "выбрано" in row:
                    bits.append("[вкл]" if row["выбрано"] else "[выкл]")
                if row.get("открывает"):
                    bits.append("[" + row["открывает"] + "]")
                if row.get("раздел"):
                    bits.append("[раздел " + row["раздел"] + "]")
                elif row.get("вне_раздела"):
                    bits.append("[вне раздела " + row["вне_раздела"] + "]")
                if row.get("раскрыто"):
                    bits.append("[раскрыто]")
                if row.get("имя_обрезано"):
                    bits.append("[часть текста]")
                if row.get("горизонталь"):
                    pct = row["горизонталь"][4]
                    bits.append("[скрыто " + ("справа" if pct <= 0 else "слева" if pct >= 100 else "с обеих сторон") + "]")
                if row.get("сортировка"):
                    bits.append("[" + row["сортировка"] + "]")
                if split_cards and row.get("заголовок"):
                    cards.append((row["центр"][1], row["центр"][0], " ".join(bits)))
                else:
                    lines.append(" ".join(bits))
            if cards:
                view["карточки_сверху_вниз"] = [v for _, _, v in sorted(cards)]
            view["элементы"] = lines
            if view.get("область") == "page" and view.get("текст"):
                names = {str(row.get("имя") or "").casefold() for row in rows}
                text = [s for s in str(view["текст"]).splitlines()
                        if _COORD.sub("", s).strip().casefold() not in names]
                view["текст"] = "\n".join(text)[:2200]
        else:
            view["элементы"] = rows
    if view.get("область") == "page" and not any(v.get("защищено") for v in raw if isinstance(v, dict)):
        hints = view.get("метки_за_краем") or {}
        targets = [v["переход_через_ui_scroll"] for v in hints.values() if v.get("переход_через_ui_scroll")]
        if len(targets) == 1:
            goal = targets[0]
            current = [row["ref"] for row in rows if row.get("раздел") == goal["after"] and row.get("ref")]
            if len(current) == 1:
                view["переход"] = "Нужный раздел виден, кнопка " + current[0] + ". Сверь её состояние."
                view = {"кнопка_раздела": current[0], **view}
            else:
                view = {"найдено_в_разделе": {"ui_scroll": goal}, **view}
    return view


class Progress:
    """Novel effects buy another work interval. Re-reading one frame never does."""

    def __init__(self, intent=""):
        from era.line_review import LineReview
        from era.number_review import CountReview
        self.quotations = LineReview(intent or "")
        self.counts = CountReview(intent or "")
        self.refs = ScreenRefs()
        self.seen = set()
        self.recent = deque(maxlen=12)
        self.frames = deque(maxlen=8)
        self.labels = ()
        self.controls = set()
        self.last_window = ""
        self.pending = ""
        self.denial = ""
        self.receipt = ""
        self.stalled = ""
        self.problem = False
        self.navigation_retry = False
        self.observed = False
        self.corrected = False
        self.extensions = 0
        self.browser_stale = 0
        self.browser_frames = set()
        self.active_screen = False
        self.table_visible = False
        self.looks = deque(maxlen=4)
        self.last_read = ""

    def _event(self, fingerprint):
        fresh = fingerprint is not None and fingerprint not in self.seen
        if fresh:
            self.seen.add(fingerprint)
        self.recent.append(fresh)
        return fresh

    def renew(self, budget):
        # An explicit small limit is used for bounded one-shot requests.
        if (not budget or budget < 4 or self.stalled or sum(self.recent) < 2
                or not any(list(self.recent)[-4:])):
            return False
        self.recent.clear()
        self.extensions += 1
        return True

    def _browser(self, args, result):
        data = structured(result.text)
        page = data.get("состояние") or data
        if not isinstance(page, dict):
            page = {}
        if not result.error and page.get("ок"):
            self.counts.observe(page.get("значения_на_странице") or [])
        action = str(args.get("action") or "")
        # The browser remints references and strips URL parameters. The content
        # and destination, not tab numbers, tokens or counters, are the evidence.
        items = [re.sub(r"^b\d+(?:@[a-f0-9]+)? ", "", str(s)) for s in page.get("элементы") or []]
        frame = _key(page.get("страница"), page.get("заголовок"), page.get("текст"), page.get("раздел"),
                     page.get("значения_на_странице"), page.get("первые_строки"), items)
        evidence = (not result.error and page.get("ок") and page.get("страница")
                    and (items or page.get("текст")))
        fresh = bool(evidence and frame not in self.browser_frames)
        if fresh:
            self.browser_frames.add(frame)
            self.table_visible = bool(page.get("первые_строки") or page.get("значения_на_странице"))
        self._event(frame if fresh else None)
        if fresh or action in {"tabs", "close", "shot", "select", "back"} and not result.error:
            self.browser_stale = 0
            self.problem = False
        else:
            self.browser_stale += 1
            self.problem = bool(result.error or self.browser_stale >= 2)
        if self.browser_stale >= 3 and data:
            data["восстановление"] = ("Страница не дала новых данных. Проверь вкладку и заголовок, "
                                     "найди нужное через read с точным фрагментом или прочти "
                                     "другой общедоступный источник. Не угадывай результат.")
        if self.browser_stale >= 5:
            self.last_read = "Источники в браузере не меняются."
        return json.dumps(data, ensure_ascii=False, separators=(",", ":")) if data else result.text

    def observe(self, name, args, result, digest=""):
        self.navigation_retry = False
        self.table_visible = False
        if name == "browser":
            return self._browser(args, result)
        if name not in SCREEN:
            if name not in {"switch_route", "tool_search"}:
                mark = None
                if not result.error:
                    if digest:
                        mark = _key("write", digest)
                    elif name in {"doc_read", "fs_read", "read_page", "read_pages", "web_search",
                                  "research", "desktop_files", "fs_grep", "fs_list"}:
                        raw = result.text.strip()
                        if len(raw) >= 40:
                            mark = _key("read", raw)
                self._event(mark)
            return result.text
        self.active_screen = True
        data = structured(result.text)
        if name in INPUT and not result.error and data.get("выполнено") is not False:
            self.looks.clear()
        elif name == "screen" and args.get("question"):
            from era.screen_focus import words
            question = words(args["question"])
            similar = sum(len(question & seen) >= max(2, min(len(question), len(seen)) * .32)
                          for seen in self.looks)
            self.looks.append(question)
            if similar and data:
                data["проверка"] = ("Сходный вопрос уже проверен. Ориентируйся на фактически видимые "
                                    "слова, не добивайся заранее придуманного ответа. Назови, "
                                    "что видно и что нельзя подтвердить.")
            if similar >= 2:
                self.last_read = "Сходный вопрос о снимке задан несколько раз."

        state = data.get("состояние") or (data if name in INSPECT else {})
        state = state if isinstance(state, dict) and state.get("ок") else {}
        mark = None
        wants_review = pause_chain(name, result)
        self.problem = bool(wants_review)
        if (name == "ui_click" and data.get("переход_к_разделу") is True
                and state and not self.pending and not self.denial):
            self.problem = False
        self.observed |= bool(state)
        latest = _labels(state) if state else ()
        window = str(state.get("окно") or "")
        new = [text for text in latest if text not in self.labels]
        if state:
            if ((data.get("страница_сменилась") or window and self.last_window and self.last_window != window)
                    and name == "ui_click"
                    and not result.error and data.get("выполнено") is True and not self.pending
                    and not data.get("подтверждаемое_действие")):
                self.problem = False
            if self.labels and self.last_window == window and new:
                data["новое_на_экране"] = new[:8]
            if state.get("область") == "page" and not state.get("фильтр"):
                controls = [(v.get("тип"), v["имя"], v.get("выбрано"), v.get("раскрыто"))
                            for v in state.get("элементы", ())
                            if v.get("тип") in {"MenuItem", "Button", "CheckBox", "RadioButton",
                                                "ComboBox", "TabItem"} and v.get("имя")]
                if window and self.last_window == window and self.controls and name in INPUT:
                    added = [v[1] for v in controls if v not in self.controls]
                    if added:
                        data["изменившиеся_кнопки"] = list(dict.fromkeys(added))[:12]
                self.controls = set(controls)
            self.table_visible = bool(
                state.get("область") == "page" and name in {"ui_scroll", "ui_click", "ui_read", "screen"}
                and (state.get("строки_таблицы") or state.get("строки_на_экране"))
                and not (self.pending or self.denial or self.stalled or data.get("подтверждаемое_действие")))
            view = _compact(state, self.refs)
            self.quotations.observe(view)
            if name in INSPECT and state is data:
                data = view
            else:
                data["состояние"] = view

        # Evaluate a committing click by the response it caused. A button label,
        # an old success toast or a field containing the user's text is not one.
        raw_steps = args.get("steps") if name == "ui_batch" else None
        steps = [s for s in raw_steps if isinstance(s, dict)] if isinstance(raw_steps, list) else []
        outcomes = [v for v in data.get("результаты") or [] if isinstance(v, dict)]
        last = steps[len(outcomes)-1] if 0 < len(outcomes) <= len(steps) else args
        detail = (outcomes[-1].get("результат") or {}) if outcomes else data
        if not isinstance(detail, dict):
            detail = {}
        clicked = " ".join(str(v or "") for v in (last.get("target"), detail.get("нашла_по")))
        if (name in {"ui_click", "ui_batch"} and (_COMMIT.search(clicked)
                                                 or detail.get("подтверждаемое_действие"))
                and not detail.get("повтор_заблокирован") and detail.get("выполнено") is not False
                and not data.get("до_выполнения")):
            self.pending = clicked[:100]
            self.denial = self.receipt = ""
        if self.pending and state:
            refusal = next((s for s in new if _DENIAL.search(s) or _ACCESS.search(s)), "")
            receipt = detail.get("уведомление") or next(
                (s for s in new if _SUCCESS.search(s) and not _DENIAL.search(s)), "")
            if detail.get("отказ_в_доступе") or (refusal and _ACCESS.search(refusal)):
                self.stalled = ("Приложение отказало в доступе. Остановился сразу после отказа. "
                                "Проверь права на изменение или выбери доступную копию.")
            if refusal:
                self.denial = refusal
                self.problem = True
                data["проверка"] = "Форма вернула отказ. Исправь только причину, если это разрешено."
            elif receipt and (detail.get("уведомление") or
                              (self.labels and window == self.last_window and not detail.get("без_уведомления"))):
                self.receipt = receipt
                self.denial = self.pending = ""
                self.problem = False
                data["уведомление"] = receipt
            elif detail.get("подтверждено") is True and not self.denial and not detail.get("без_уведомления"):
                self.pending = ""
        if state.get("прежние_ref_актуальны"):
            # A visual close-up is an answer, not a different app frame or a receipt.
            state = {}
        if state:
            frame = _key(window, screen_flow.signature(state), latest)
            busy = screen_flow.loading(state)
            if not busy:
                if name in INPUT and not result.error and data.get("выполнено") is not False:
                    if self.frames and frame != self.frames[-1]:
                        mark = _key("transition", frame)
                self.frames.append(frame)
            self.labels, self.last_window = latest, window
        if not result.error and name in INPUT and not data.get("повтор_заблокирован"):
            if (name == "ui_type" and data.get("подтверждено") is True
                    and data.get("изменено") is not False):
                mark = _key("type", args.get("into"), args.get("text"))
            elif (name == "ui_batch" and data.get("выполнено_шагов") and
                  any(isinstance(r.get("результат"), dict) and r["результат"].get("подтверждено") is True
                        for r in outcomes)):
                mark = _key("batch", [(s.get("op"), s.get("into"), s.get("text")) for s in steps],
                            self.labels)
        if self._event(mark):
            # A verified disclosure/scroll is ordinary reading. Keep the review
            # status (and pause chained actions) even when quick reasoning is safe.
            if (state and state.get("область") == "page" and data.get("выполнено") is True
                    and data.get("подтверждено") is not False and data.get("условие_выполнено") is not False
                    and not (self.pending or self.denial or self.stalled or data.get("подтверждаемое_действие"))
                    and (name == "ui_scroll" or (name == "ui_click" and any(
                        v.get("раскрыто") is True and v.get("имя") in data.get("изменившиеся_кнопки", ())
                        for v in state.get("элементы", ()) if isinstance(v, dict))))):
                self.problem = False
            self.frames.clear()
            if state:
                self.frames.append(frame)
        if state and not busy and len(self.frames) >= 3 and len(set(list(self.frames)[-3:])) == 1:
            data["восстановление"] = ("Состояние не меняется. Проверь цель и окно другим способом, "
                                       "не повторяй действие. Если мешает доступ, укажи конкретный шаг.")
            self.problem = True
        if not self.stalled and state and not busy and len(self.frames) >= 6 and len(set(self.frames)) <= 2:
            self.stalled = "Экран не меняется. Повторные действия остановлены, результат не подтверждён."
        if not data:
            if (name == "ui_scroll" and result.error and args.get("query") and
                    any(args.get(k) for k in ("dx", "dy", "ref", "region")) and
                    not (self.pending or self.denial or self.stalled)):
                self.navigation_retry = True
            return result.text
        if (self.problem and state and state.get("область") == "page"
                and not (self.pending or self.denial or self.stalled or data.get("подтверждаемое_действие")
                         or data.get("повтор_заблокирован") or data.get("условие_выполнено") is False)):
            self.navigation_retry = (name in {"ui_scroll", "ui_read"} or (
                name == "ui_click" and (data.get("выполнено") is False or any(
                    row.get("раскрыто") is True and row.get("имя") in data.get("изменившиеся_кнопки", ())
                    for row in state.get("элементы", ()) if isinstance(row, dict)))))
        if data.get("выполнено") is False and state:
            data["восстановление"] = ("Нового ввода не было. Используй только актуальные ref из состояния. "
                                       "Не повторяй подтверждённые шаги.")
        return json.dumps(data, ensure_ascii=False, separators=(",", ":"))
