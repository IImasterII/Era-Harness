"""Observe → wait for rendering → inspect. No elapsed-time failure or action replay."""
import json
import re
import hashlib
import time
from contextvars import ContextVar

replay_cache = ContextVar("era_screen_replay_cache",default=None)

from era.runtime import checkpoint, sleep

_BUSY = re.compile(r"^(загрузка|загружается|подождите|отправка|uploading|loading)"
                   r"(?:[\s.…:%\d]*|\s+(?:фото|файла|изображения|данных|file|image)[\s.…%\d]*)$",re.I)


def signature(state):
    text = re.sub(r"\(-?\d+,-?\d+\)","",state.get("текст", ""))
    elements = [(item.get("имя"),item.get("заголовок"),item.get("тип"),item.get("фокус",False),item.get("выбрано"),
                 item.get("раскрыто"), item.get("сортировка"), (item.get("горизонталь") or [None]*6)[4])
                for item in state.get("элементы",[]) if item.get("тип") != "OCR"]
    # OCR carets/antialiasing can change forever on an otherwise ready form.
    return json.dumps(["" if elements else text,elements,state.get("поля_состояние",[])],ensure_ascii=False)


def composer_attachments(state):
    """Find a chat composer even after its accessible name becomes draft text.

    VK replaces the Edit name "Сообщение" with the entire draft, including
    U+FFFC object markers for attached images. Thumbnail links may instead be
    separate controls above it. Neither signal carries a reliable filename.
    """
    from era import desktop
    token = state.get("observation_id")
    if not token:
        return {"число": 0, "сигналы": [], "поле_сообщения": False}
    try:
        items = desktop.elements(token)
    except ValueError:
        return {"число": 0, "сигналы": [], "поле_сообщения": False}
    bounds = state.get("регион") or [0, 0,
                                     max((item["x1"] for item in items), default=0),
                                     max((item["y1"] for item in items), default=0) + 20]
    bottom = bounds[1] + bounds[3]
    lower_half = bounds[1] + bounds[3] * (0.30 if bounds[1] else 0.55)
    fields = [item for item in items if item.get("тип") == "Edit"
              and item["x1"] - item["x0"] >= 180
              and item["y0"] >= lower_half
              and item["y1"] <= bottom + 8
              and not re.match(r"^(?:имя файла|file name|поиск|search|адрес|address)\b",
                               item.get("text", "").casefold().strip())]
    if not fields:
        return {"число": 0, "сигналы": [], "поле_сообщения": False}
    field = max(fields, key=lambda item: (item["y1"], item["x1"] - item["x0"]))
    embedded = max(field.get("text", "").count("\ufffc"),
                   field.get("значение", "").count("\ufffc"))
    found = []
    for item in items:
        if item.get("тип") not in {"Image", "Hyperlink"}:
            continue
        name = item.get("text", "").casefold().strip()
        if item.get("тип") == "Hyperlink" and name not in {"открыть", "open"}:
            continue
        if (field["y0"] - 150 <= item["y1"] <= field["y0"] - 8
                and field["x0"] - 16 <= (item["x0"] + item["x1"]) // 2 <= field["x1"] + 16
                and item["x1"] - item["x0"] <= 180):
            found.append({"имя": item.get("text", ""), "тип": item["тип"],
                          "центр": [(item["x0"]+item["x1"])//2,
                                     (item["y0"]+item["y1"])//2]})
    if embedded:
        found.append({"имя": "встроенные вложения", "тип": "EditObject", "число": embedded})
    return {"число": max(len(found) - bool(embedded), embedded), "сигналы": found,
            "поле_сообщения": True}


def loading(state):
    if state.get("загрузка"):
        return True
    labels = [item.get("имя","") for item in state.get("элементы",[])]
    labels += [re.sub(r"^\(-?\d+,-?\d+\)\s*","",line)
               for line in state.get("текст", "").splitlines()]
    navigation = {"остановить загрузку","остановить загрузку страницы","stop loading","stop loading this page"}
    return any(_BUSY.fullmatch(label.strip()) or label.strip().casefold() in navigation for label in labels)


def replay_arguments(value):
    """Snapshot tokens change on reads; the identity of an action does not."""
    from era import desktop
    if isinstance(value, list):
        return [replay_arguments(item) for item in value]
    if not isinstance(value, dict):
        return value
    result = {key: replay_arguments(item) for key, item in value.items()
              if key not in {"timeout", "observation_id", "expect", "read_after"}}
    ref = value.get("ref")
    if isinstance(ref, str):
        snapshot = ref.partition("@")[2] or value.get("observation_id")
        try:
            item = next(item for item in desktop.elements(snapshot)
                        if item["ref"] == ref or item["ref"].partition("@")[0] == ref)
            result["ref"] = {"имя": item.get("text"), "тип": item.get("тип"),
                             "рамка": [item[key] for key in ("x0", "y0", "x1", "y1")],
                             "runtime_id": item.get("runtime_id")}
        except (ValueError, StopIteration):
            pass  # The normal reference resolver will return a fresh state.
    return result


def observe(area=None, *, publish=True):
    from era import screen,desktop
    if not publish:
        with desktop.preserving_observation():
            state = observe(area)
        # Probe-only references are not published and must not escape to callers.
        state.pop("observation_id", None)
        state.pop("вкладки", None)
        for item in state.get("элементы", []):
            item.pop("ref", None)
        return state
    # A new sample really captures the current screen, bypassing the 4s cache.
    screen._invalidate()
    state = json.loads(screen.read_window(area=area))
    if state.get("observation_id"):
        state["поля_состояние"] = [(item.get("text",""),hashlib.sha256(item["значение"].encode()).hexdigest())
            for item in desktop.elements(state["observation_id"]) if "значение" in item]
    return state


def visible_text_matches(current, expected):
    """Compare visible labels/values, never OCR coordinates or UI metadata."""
    def clean(value):
        return " ".join(str("" if value is None else value).casefold().replace("ё", "е").split())

    wanted = clean(expected)
    if not wanted:
        return False
    items = current.get("элементы", [])
    numeric = bool(re.fullmatch(r"[+\-−]?\d+(?:[.,]\d+)?", wanted))
    # On a numeric keypad the digit printed on a button cannot prove the result.
    buttons = {clean(i.get("имя")) for i in items if i.get("тип") == "Button"} if numeric else set()
    values = []
    for line in current.get("текст", "").splitlines():
        value = clean(re.sub(r"^\(-?\d+,\s*-?\d+\)\s+", "", line))
        if value not in buttons:
            values.append(value)
    for item in items:
        if item.get("защищено") or (numeric and item.get("тип") == "Button"):
            continue
        name = clean(item.get("имя"))
        if item.get("заголовок"):
            values.append(clean(item["заголовок"]))
        if item.get("тип") != "OCR" or name not in buttons:
            values.append(name)
        if not item.get("значение_обрезано"):
            values.append(clean(item.get("значение")))
    # The beginning of a pagination range, a month or a thousands group
    # cannot confirm that an individual result has appeared.
    pattern = re.compile((r"(?<![\w+\-−])(?<!\d[.,/–—:])" + re.escape(wanted) +
                          r"(?!\w|[.,/:\-−–—]\d|\s*[\-–—]\s*\d)")
                         if numeric else re.escape(wanted))
    # An affirmative fragment inside a negative status is not evidence of success.
    denied=re.compile(r"(?:^|[\s,.(])(?:не|нет|not|never)(?:\s+(?:был[аои]?|удалось|was|been|yet))?\s*$")
    for value in values:
        for match in pattern.finditer(value):
            prefix = value[:match.start()]
            if numeric and (re.search(r"\d\s*[-–—]\s*$", prefix)
                            or re.search(r"\d $", prefix) and re.fullmatch(r"\d{3}", wanted)
                            or re.match(r" \d{3}\b", value[match.end():]) and len(wanted) <= 3):
                continue
            if not denied.search(prefix):
                return True
    return False


def _switch_word(word):
    word = (word or "").strip(" .").casefold().replace("ё", "е")
    if re.fullmatch(r"вкл(?:ючен[аоы]?)?|on|enabled|checked|true", word):
        return True
    if re.fullmatch(r"выкл(?:ючен[аоы]?)?|отключен[аоы]?|off|disabled|unchecked|false", word):
        return False
    return None


def _setting(item):
    if (not item or item.get("защищено") or item.get("имя_обрезано")
            or not item.get("runtime_id") or item.get("область") != "страница"):
        return ""
    if item.get("combo") and item.get("popup") and item.get("поле_списка"):
        return "option"
    if (item.get("тип") in {"Button", "CheckBox", "RadioButton"}
            and type(item.get("выбрано")) is bool):
        return "switch"
    return ""


def matches_setting(control, expect):
    """Decide whether the expected result is a state of the clicked control."""
    kind = _setting(control)
    if kind == "switch":
        return _switch_word(expect) is not None
    return kind == "option" and (expect or "").strip().casefold() == control["text"].casefold()


def already_on_target(control, expect):
    return (_setting(control) == "switch" and _switch_word(expect) is control["выбрано"])


def setting_receipt(control, expect, items):
    """Prove the resulting value on the identical, visible control, never by matching the menu text."""
    kind = _setting(control)
    if not kind:
        return None
    key = control["combo"][0] if kind == "option" else control["runtime_id"]
    found = [v for v in items if v.get("runtime_id") == key and not v.get("защищено")
             and not v.get("имя_обрезано") and v.get("область") == "страница"]
    if len(found) != 1 or any(v.get("popup") for v in items):
        return None
    field = found[0]
    if kind == "switch":
        if (field.get("text") != control["text"] or field.get("тип") != control["тип"]
                or type(field.get("выбрано")) is not bool):
            return None
        old, new = control["выбрано"], field["выбрано"]
        if old == new or (expect and new is not _switch_word(expect)):
            return None
    else:
        if (field.get("тип") != "ComboBox" or field.get("раскрыто") or field.get("значение_обрезано")
                or field.get("text") != control["поле_списка"] or field.get("значение") != control["text"]):
            return None
        old, new = control.get("прежний_выбор"), field["значение"]
        if not old or old == new:
            return None
    return dict(поле=field["text"], было=old, стало=new)


def verify_setting(result, control, expect, hwnd):
    from era import desktop, screen
    if not _setting(control) or (expect and not matches_setting(control, expect)):
        return
    state = result.get("состояние") or {}
    if not state.get("ок") or not state.get("observation_id") or screen._active_window_id() != hwnd:
        return
    try:
        items = desktop.elements(state["observation_id"], hwnd=hwnd)
    except ValueError:
        return
    if change := setting_receipt(control, expect, items):
        result.update(условие_выполнено=True, подтверждено=True, статус="готово",
                      изменение_поля=change, сообщение="Новое значение проверено в том же элементе.")
    elif expect:
        result.update(условие_выполнено=False, подтверждено=False, статус="нужна_проверка",
                      сообщение="Проверь текущее значение поля. Не повторяй нажатие без проверки.")


def already_visible(expect):
    if not expect:
        return False
    state=observe(publish=False)
    return not state.get("ок") or visible_text_matches(state,expect)


def require_transition(result, present, original_window):
    from era import screen
    if screen._active_window_id()!=original_window:
        reason="Поменялось окно."
    elif present and result.get("подтверждено"):
        reason="Ожидаемая надпись уже была видна до действия."
    else:
        return
    result.update(статус="нужна_проверка",подтверждено=False,условие_выполнено=False,
                  сообщение=reason+" Проверь результат без повторного ввода.")


def _page_settled(previous, current):
    """Focus, hover tooltips and a live counter should not stall a large page."""
    if (not previous or previous.get("область") != "page" or current.get("область") != "page"
            or previous.get("окно") != current.get("окно")
            or previous.get("видимый_адрес") != current.get("видимый_адрес")
            or previous.get("загрузка") != current.get("загрузка")
            or previous.get("поля_состояние") != current.get("поля_состояние")):
        return False

    def items(view):
        return {(v.get("тип"), v.get("имя"), v.get("заголовок"), v.get("выбрано"), v.get("раскрыто"))
                for v in view.get("элементы", ()) if v.get("тип") != "OCR"}

    a, b = items(previous), items(current)
    return min(len(a), len(b)) >= 20 and len(a & b) >= .92 * len(a | b)


def check_wait(state, any_of):
    if (state not in ("text", "ready", "stable") or (any_of is not None and not (
            isinstance(any_of, list) and 1 <= len(any_of) <= 20 and
            all(isinstance(item, str) and item.strip() for item in any_of)))):
        raise ValueError("Проверь state и список непустых строк any_of.")


def wait(text="", *, appear=True, state="text", any_of=None, area=None, following=None):
    """Yield a useful observation instead of holding the desktop lock forever.

    A missing label on a stable page is a common bad prediction. While an
    application really is loading, keep polling at a lower rate. A long render
    yields control back to the agent; neither case repeats the input or ends
    the task.
    """
    from era import screen
    check_wait(state, any_of)
    hwnd = screen._active_window_id()
    previous = None
    current = {}
    stable = misses = unavailable = 0
    started = time.monotonic()
    wanted = list(any_of or ([] if not text else [text]))

    def release(message):
        return {"ок": True, "статус": "нужна_проверка", "условие_выполнено": False,
                "ожидание": True, "сообщение": message, "состояние": current}

    while True:
        checkpoint()
        if screen._active_window_id() != hwnd:
            current = observe()
            return {"ок":True,"статус":"нужна_проверка","условие_выполнено":False,
                    "сообщение":"Окно сменилось. Осмотри фактическое состояние, не повторяй действие.",
                    "состояние":current}
        from era import desktop
        same_page = (state in {"ready", "stable"} and current.get("ок")
                     and current.get("область") == "page" and not loading(current)
                     and desktop.unchanged(current.get("observation_id"), hwnd))
        previous_frame = current
        if not same_page:
            current = observe(area)
        if not current.get("ок"):
            unavailable += 1
            if unavailable >= 3 or time.monotonic() - started >= 12:
                return release("Окно не удалось прочитать. Уточни окно через ui_read, не повторяй ввод.")
            sleep(0.25)
            continue
        unavailable = 0
        key = signature(current)
        stable = stable + 1 if key == previous or _page_settled(previous_frame, current) else 0
        previous = key
        hit = any(visible_text_matches(current, word) for word in wanted)
        misses = misses + 1 if not hit else 0
        matched = hit if appear else misses >= 2
        busy = loading(current)
        large_page = current.get("область") == "page" and time.monotonic() - started > .65
        ready = stable >= (1 if large_page else 2) and not busy
        if (ready and following and current.get("область") == "page"
                and time.monotonic() - started < 2.45 and current.get("окно") == following[1]
                and any(v.get("тип") == "Hyperlink" and v.get("имя") == following[0]
                        for v in current.get("элементы", ()))):
            # A client-rendered destination may still show the old list while fetching.
            # Wait only for the old link and only briefly. Never issue a second click.
            sleep(.16)
            continue
        if ready and ((state == "text" and matched) or state in {"ready","stable"}):
            return {"ок":True,"статус":"готово" if not wanted or matched else "нужна_проверка",
                    "условие_выполнено":matched if wanted else True,
                    "сообщение":"Экран осмотрен после отрисовки. Проверь фактический результат; не повторяй уже выполненное.",
                    "состояние":current}
        if ready and (stable >= 6 or (large_page and stable >= 2)) and not matched:
            return release("Окно стабильно, условие не выполнено. Сверь реальную надпись, "
                           "ошибки и доступные действия. Не повторяй ввод.")
        if time.monotonic() - started >= 12:
            return release("Окно ещё обновляется. Для долгой операции продолжи наблюдение "
                           "через ui_wait без повторного запуска действия.")
        sleep(min(0.8, 0.18 + stable * 0.07) if busy else (0.12 if stable < 2 else 0.28))


def after_action(expect=None, area=None, *, following=None):
    result = wait(expect or "", state="ready", area=area, **({"following": following} if following else {}))
    result.update(выполнено=True,подтверждено=result["условие_выполнено"] if expect else None)
    if not expect:
        result["статус"] = "нужна_проверка"
    return result


def key_once(key, expect=None):
    from era import screen, mouse
    current_window=screen._active_window_id()
    files = []
    before_count = 0
    if key.strip().lower().replace(" ", "") in {"ctrl+v", "control+v"}:
        from era import clipboard, file_transfer
        try:
            files = clipboard.files()
        except ValueError:
            files = []  # Ordinary text/image clipboard is not a CF_HDROP file list.
        if files:
            state = observe()
            composer = composer_attachments(state)
            if composer["поле_сообщения"]:
                guarded = file_transfer.pending_review(files, state=state, block_any=True)
                if guarded is not None:
                    return guarded
                before_count = composer["число"]
            elif not file_transfer.is_explorer_window():
                return {"ок": True, "выполнено": False,
                        "повтор_заблокирован": True, "статус": "нужна_проверка",
                        "сообщение": "Буфер содержит файлы, но поле сообщения не опознано. "
                                    "Вставка не выполнялась; сначала проверь окно и вложения.",
                        "состояние": state}
            else:
                files = []  # Explorer paste is a file transfer, not a chat attachment.
    cache = replay_cache.get()
    signature_key = f"keyboard:{screen._active_window_id()}:{key.strip().lower()}"
    if cache is not None and signature_key in cache:
        state = observe()
        if signature(state) == cache[signature_key]:
            return {"ок":True,"выполнено":False,"статус":"нужна_проверка",
                    "повтор_заблокирован":True,"состояние":state,
                    "сообщение":"Это сочетание уже выполнено при том же состоянии. Повтор не нажимался; проверь результат."}
    present=already_visible(expect)
    if current_window!=screen._active_window_id():
        return {"ок":False,"выполнено":False,"статус":"нужна_проверка","сообщение":"Окно сменилось до нажатия."}
    pressed = mouse.press(key,expected_hwnd=current_window)
    if str(pressed).startswith("ошибка"):
        return {"ок":False,"выполнено":False,"сообщение":pressed}
    screen._invalidate()
    result = after_action(expect)
    require_transition(result,present,current_window)
    result["клавиша"] = pressed
    if files:
        visible = composer_attachments(result.get("состояние") or {})["число"] > before_count
        file_transfer.record_selection(files, visible=visible)
        result["вложения_у_поля"] = composer_attachments(result.get("состояние") or {})
        if visible:
            result.update(готово_к_отправке=True, вложение_подтверждено=True,
                          подтверждено=True, статус="готово")
            result["сообщение"] = "Файл вставлен и предпросмотр появился у поля сообщения. Проверь получателя и отправь один раз."
    if cache is not None:
        cache[signature_key] = signature(result["состояние"])
    return result
