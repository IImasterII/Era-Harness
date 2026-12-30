"""Контракт управления рабочим столом: наблюдение → действие → новое наблюдение.

Семантические ui_* сами находят цель. Сырая mouse обязана ссылаться на
свежее наблюдение с реальной целью, а не на придуманные моделью координаты.
Один межпроцессный замок исключает борьбу worker и голосового хода за экран.
"""
from contextlib import contextmanager
from dataclasses import dataclass, replace
from contextvars import ContextVar
import threading
import time
import uuid
from pathlib import Path

import numpy as np

from era.runtime import checkpoint, model_slot


TOOLS = frozenset({"screen", "ui_read", "ui_click", "ui_type", "ui_wait",
                   "ui_key", "ui_scroll", "mouse", "open_url", "open_app",
                   "launch_app", "run_app", "windows_action", "youtube_play", "ui_batch", "ui_files", "ui_drag"})
READ_TOOLS = frozenset({"screen", "ui_read"})


@dataclass(frozen=True)
class Observation:
    id: str
    at: float
    hwnd: int
    region: tuple[int, int, int, int]
    rgb: np.ndarray
    targets: tuple[tuple[int, int, int, int], ...]
    revision: str
    elements: tuple[dict, ...] = ()


_lock = threading.RLock()
_observation: Observation | None = None
_lease = ContextVar("era_desktop_lease", default=False)


def _revision_path():
    from era import config
    return Path(config.path_in_data("state", "desktop.revision"))


def _revision():
    try:
        return _revision_path().read_text(encoding="ascii")
    except FileNotFoundError:
        return ""


def _targets(items):
    # UIA table cells can span a whole paragraph with several unrelated links.
    # Only actual controls or an independent visual observation authorise input.
    return tuple((t["x0"], t["y0"], t["x1"], t["y1"]) for t in items if not t.get("ячейка"))


def observe(hwnd, region, rgb, targets) -> str:
    global _observation
    observation_id = uuid.uuid4().hex[:12]
    # One opaque reference carries its snapshot identity. The caller need not
    # reproduce a second argument, and e22 from two reads cannot alias.
    elements = tuple(dict(t, ref=f"e{i+1}@{observation_id}") for i, t in enumerate(targets))
    observation = Observation(observation_id, time.monotonic(), hwnd,
                              tuple(region), rgb.copy(),
                              _targets(elements),
                              _revision(), elements)
    with _lock:
        _observation = observation
    return observation.id


def crop_text(hwnd, region, rgb, limit=1150):
    """Visible UIA labels from exactly this crop. Never field values or hidden UI."""
    with _lock:
        frame = _observation
    if not hwnd or not frame or frame.hwnd != hwnd or frame.revision != _revision():
        return []
    x, y, width, height = region
    left, top, w, h = frame.region
    rx, ry = x - left, y - top
    if (rx < 0 or ry < 0 or rx+width > w or ry+height > h or
            not np.array_equal(rgb, frame.rgb[ry:ry+height, rx:rx+width])):
        return []
    labels = []
    for row in sorted(frame.elements, key=lambda v: (v["y0"], v["x0"])):
        if row.get("тип") not in {"Hyperlink", "Button", "CheckBox", "Static", "Text",
                                  "MenuItem", "ListItem", "RadioButton"}:
            continue
        if (row.get("защищено") or row.get("имя_обрезано") or not
                (x <= row["x0"] < row["x1"] <= x+width and y <= row["y0"] < row["y1"] <= y+height)):
            continue
        label = " ".join(str(row.get("text") or "").split())
        if not label or label in labels or len(label) > min(130, limit):
            continue
        labels.append(label)
        limit -= len(label) + 3
        if limit <= 0 or len(labels) >= 50:
            break
    return labels


def observe_vision(hwnd, region, rgb, targets):
    """Looking at the same picture must not orphan UIA buttons.

    Keep a handle only when the crop, the complete original frame and the
    foreground window agree, with no intervening desktop action. A visual
    point outside that frame always needs its own new observation.
    """
    global _observation
    with _lock:
        frame = _observation
    if frame and hwnd and frame.hwnd == hwnd and frame.elements:
        x, y, width, height = region
        left, top, w, h = frame.region
        rx, ry = x - left, y - top
        if (rx >= 0 and ry >= 0 and rx+width <= w and ry+height <= h
                and np.array_equal(rgb, frame.rgb[ry:ry+height, rx:rx+width])
                and unchanged(frame.id, hwnd)):
            boxes = tuple((v["x0"], v["y0"], v["x1"], v["y1"]) for v in targets
                          if x <= v["x0"] < v["x1"] <= x + width
                          and y <= v["y0"] < v["y1"] <= y + height)
            with _lock:
                if frame is _observation and frame.revision == _revision():
                    _observation = replace(frame, targets=_targets(frame.elements) + boxes)
                    return frame.id, True
    return observe(hwnd, region, rgb, targets), False


def elements(observation_id, *, hwnd=None):
    with _lock:
        observation = _observation
    if observation is None or observation.id != observation_id:
        raise ValueError("наблюдение устарело; вызови ui_read")
    if hwnd is not None and (observation.hwnd != hwnd or observation.revision != _revision()):
        raise ValueError("Окно или наблюдение изменилось, вызови ui_read")
    return [dict(item) for item in observation.elements]


def control_point(item):
    """Aim at the first text line, not the gap of a wrapped hyperlink.

    UI Automation reports the union of all line boxes for links. Its midpoint
    can belong to a non-interactive parent. Validate this point again at input.
    """
    x = (item["x0"] + item["x1"]) // 2
    height = item["y1"] - item["y0"]
    if (item.get("тип") == "Hyperlink" and height >= 30
            and item["x1"] - item["x0"] >= 140 and len(item.get("text", "")) >= 24):
        return x, item["y0"] + min(12, height // 3)
    return x, item["y0"] + height // 2


def resolve(ref, observation_id=None, *, editable=False):
    from era import screen

    ordinal, separator, embedded_id = ref.partition("@")
    if separator:
        if observation_id and observation_id != embedded_id:
            raise ValueError("ref и observation_id относятся к разным наблюдениям")
        observation_id = embedded_id
    with _lock:
        observation = _observation
    if observation is None or observation.id != observation_id:
        raise ValueError("наблюдение устарело; вызови ui_read")
    # Legacy eN + explicit observation_id remains supported.
    matches = [item for item in observation.elements
               if item["ref"] == ref or (not separator and item["ref"].partition("@")[0] == ordinal)]
    if not matches:
        raise ValueError("неизвестный ref; возьми ref из ui_read")
    item = matches[0]
    if item.get("ячейка"):
        raise ValueError("Ячейка только для чтения. Выбери ссылку или кнопку внутри неё.")
    if editable and item.get("защищено"):
        raise ValueError("Защищённое поле требует ручного ввода")
    if editable and item.get("тип") not in {None, "Edit", "ComboBox"}:
        raise ValueError("выбранный элемент не является полем ввода")
    x, y = control_point(item)
    rgb, w, h, (_path, ox, oy, _ver, _key) = screen._snapshot_full(observation.region, max_age=0)
    validate(observation_id, screen._active_window_id(), x, y, "click", rgb, (ox, oy, w, h))
    if item.get("зона_заголовка"):
        a, b, c, d = item["зона_заголовка"]
        ys, xs = slice(max(0, b-oy), d-oy), slice(max(0, a-ox), c-ox)
        prev, now = observation.rgb[ys, xs], rgb[ys, xs]
        if not prev.size or np.count_nonzero(
                np.abs(now.astype(np.int16) - prev.astype(np.int16)) > 38) > 12:
            raise ValueError("Заголовок карточки изменился. Прочитай новый список и выбери заново.")
    return x, y, "элемент «" + item.get("text", "")[:80] + "»"


def unchanged(observation_id, hwnd):
    """Cheap stability probe. Never reuse targets for input based on this check."""
    from era import screen

    with _lock:
        frame = _observation
    if (not frame or frame.id != observation_id or frame.hwnd != hwnd
            or frame.revision != _revision()):
        return False
    try:
        rgb, w, h, (_, x, y, _, _) = screen._snapshot_full(frame.region, max_age=0)
        return ((x, y, w, h) == frame.region and screen._active_window_id() == hwnd
                and np.array_equal(rgb, frame.rgb))
    except (OSError, ValueError):
        return False


def invalidate():
    global _observation
    with _lock:
        _observation = None


@contextmanager
def preserving_observation():
    """A read-only internal probe must not consume the caller's reference."""
    global _observation
    with _lock:
        previous = _observation
    try:
        yield
    finally:
        with _lock:
            _observation = previous


def validate_mouse(args):
    from era import screen

    with _lock:
        observation = _observation
    if observation is None or args.get("observation_id") != observation.id:
        raise ValueError("нужен observation_id из свежего screen read/look или ui_read")
    x, y = int(args["x"]), int(args["y"])
    rgb, w, h, (_path, ox, oy, _ver, _key) = screen._snapshot_full(
        observation.region, max_age=0)
    validate(args.get("observation_id"), screen._active_window_id(), x, y,
             args.get("action", "click"), rgb, (ox, oy, w, h))
    if args.get("action") == "drag":
        l, t, w, h = observation.region
        if not (l <= int(args["to_x"]) < l + w and t <= int(args["to_y"]) < t + h):
            raise ValueError("конец перетаскивания вне наблюдения; сначала screen read")


def validate(observation_id, hwnd, x, y, action, fresh_rgb, fresh_region):
    """Отказ до физического ввода: старое окно, нет цели или цель сдвинулась."""
    checkpoint()
    with _lock:
        observation = _observation
    if observation is None or not observation_id or observation_id != observation.id:
        raise ValueError("нужен observation_id из свежего screen read/look или ui_read")
    if observation.revision != _revision():
        raise ValueError("другой исполнитель изменил экран; прочитай экран заново")
    if hwnd != observation.hwnd:
        raise ValueError("активное окно сменилось; прочитай экран заново")
    l, t, w, h = observation.region
    if not (l <= x < l + w and t <= y < t + h):
        raise ValueError("координаты вне наблюдавшейся области")
    if action not in {"scroll", "move"} and not any(
            a - 4 <= x <= c + 4 and b - 4 <= y <= d + 4
            for a, b, c, d in observation.targets):
        raise ValueError("в этих координатах нет наблюдавшейся цели; используй ui_click")
    if tuple(fresh_region) != observation.region or fresh_rgb.shape != observation.rgb.shape:
        raise ValueError("геометрия экрана изменилась; прочитай экран заново")
    if action not in {"scroll", "move"}:
        menus = [r for r in observation.elements if r.get("popup")]
        if menus:
            from era.uia_page import popup_at
            selected = next((r for r in menus if r["x0"] <= x < r["x1"] and r["y0"] <= y < r["y1"]), None)
            current = popup_at(hwnd, x, y)
            if not selected or not current or [current[0], *current[1]] != selected["popup"]:
                raise ValueError("Список закрыт или пункт изменился. Прочитай окно заново.")
    # Динамические часы/видео в другом месте не делают неподвижную цель устаревшей.
    px, py = int(x - l), int(y - t)
    ys, xs = slice(max(0, py - 24), min(h, py + 25)), slice(max(0, px - 24), min(w, px + 25))
    before, after = observation.rgb[ys, xs], fresh_rgb[ys, xs]
    if float(np.mean(np.abs(before.astype(np.int16) - after.astype(np.int16)))) > 6:
        raise ValueError("цель на экране изменилась; прочитай экран заново")


@contextmanager
def access(tool_name):
    global _observation
    from era import config

    if _lease.get():
        checkpoint()
        yield
        return

    def cancelled():
        checkpoint()
        return False

    path = config.path_in_data("state", "desktop.lock")
    with model_slot(path, None, cancelled, resource="экран"):
        token = _lease.set(True)
        started = time.monotonic()
        succeeded = False
        try:
            if tool_name not in READ_TOOLS:
                # Mark ownership before input, including when a worker crashes.
                previous = _revision()
                revision = uuid.uuid4().hex
                _revision_path().write_text(revision, encoding="ascii")
                with _lock:
                    if _observation is not None:
                        _observation = (replace(_observation, revision=revision)
                                        if _observation.revision == previous else None)
            yield
            succeeded = True
        finally:
            try:
                if tool_name not in READ_TOOLS:
                    revision = uuid.uuid4().hex
                    _revision_path().write_text(revision, encoding="ascii")
                    # A final read after the action is useful to the next turn.
                    with _lock:
                        fresh = succeeded and _observation is not None and _observation.at >= started
                        if fresh:
                            _observation = replace(_observation, revision=revision)
                    from era.screen import _invalidate
                    _invalidate(keep_observation=fresh)
            finally:
                _lease.reset(token)

def observed_window(observation_id, hwnd, bounds):
    """Copy only the verified active-window portion of the original observation."""
    with _lock:
        frame = _observation
        if (not frame or not hwnd or frame.hwnd != hwnd or frame.id != observation_id
                or frame.revision != _revision() or time.monotonic() - frame.at > 8):
            return None
        x, y, width, height = frame.region
        left, top, w, h = bounds
        right, bottom = min(x+width, left+w), min(y+height, top+h)
        left, top = max(x, left), max(y, top)
        if right-left < 80 or bottom-top < 60:
            return None
        return frame.rgb[top-y:bottom-y, left-x:right-x].copy()
