"""Plan a visual language once, then draw independent editable scenes."""
from __future__ import annotations

import re

from . import video_film, video_layers, video_writer, videomake as vm


_PLAN = (
    "Придумай режиссуру всего ролика по заданию автора. В поле art кратко опиши "
    "единый художественный замысел, палитру, типографику и характер движения. "
    "Доступны сплошные заливки, текст, прямоугольники, круги и отрезки. "
    "Элементы можно перемещать и проявлять. Не пиши координаты и код. "
)
_SCENES = (
    "В массиве scenes дай для каждой сцены concept — её смысловой образ, композицию "
    "и движение в одном предложении, text — короткие надписи с точным написанием "
    "имён и чисел или пустую строку, если надписи не нужны. "
)
_DRAW = (
    "Поставь анимацию одной сцены в рамках общего замысла. Верни только background "
    "(цвет фона) и layers (до 12 слоёв от заднего плана к переднему). Придумай "
    "выразительную композицию и движение по смыслу реплики. Соблюдай контраст, "
    "оставь поля, избегай пересечения надписей. Сохрани смысл и оговорки. "
    "Не добавляй посторонних слов или цифр. Цвета в формате #RRGGBB. "
    "Слой содержит color, x, y, w. Отсчёт от верхнего левого угла. "
    "x, w в процентах ширины кадра, y, h, size в процентах его высоты. "
    "Для надписи задай text, size, align (left, center, right), bold (логическое), "
    "font (sans, narrow, serif, mono). x — точка выравнивания, y — верх, w — доступная ширина. "
    "Для фигуры задай shape (rect, circle, line) и h. x,y — левый верхний угол. "
    "У круга достаточно w. У линии w,h — смещения до конца, size — толщина. "
    "Для движения укажи начальные координаты from_x, from_y. delay — задержка, "
    "move — длительность в секундах. Без смещения move задаёт плавное появление. "
    "opacity означает конечную видимость слоя. Для непрозрачного слоя опусти opacity. "
    "Не добавляй параметры, которые не нужны слою. Верни компактный JSON."
)
_NUMBERS = {"x", "y", "w", "h", "size", "from_x", "from_y", "delay", "move", "opacity"}
_DRAWING = _NUMBERS | {"text", "shape", "font", "bold", "align", "color"}


def _text(value, key, limit):
    if not isinstance(value, str) or not value.strip() or len(value) > limit:
        raise ValueError(f"Нужна непустая строка {key} до {limit} знаков")
    return value


def _lines(tl, brain, roots):
    """Keep cut points of a list, a recorded track or an existing edit."""
    rows = tl.get("scenes") or []
    if rows and any(not isinstance(row, dict) or row.get("graphic") or row.get("host") for row in rows):
        raise vm.VideoError("Для layers передай реплики в scenes с voice или в script")
    source = tl.get("script") or tl.get("voice")
    if isinstance(source, list) and not (tl.get("narration") or tl.get("source_text")):
        lines = source
    elif source or tl.get("narration") or tl.get("source_text"):
        lines = video_film._lines(tl, brain, roots)
    elif rows:
        lines = [row.get("voice") for row in rows]
    elif tl.get("facts") or tl.get("topic") or tl.get("brief"):
        return []
    else:
        raise vm.VideoError("Передай готовый script, реплики voice или исходный материал")
    if not 1 <= len(lines) <= vm.MAX_SCENES or (rows and len(rows) != len(lines)):
        raise vm.VideoError(f"Нужно от 1 до {vm.MAX_SCENES} реплик, по одной на сцену")
    if not all(isinstance(s, str) and s.strip() and (tl.get("narration") or len(s) <= 300) for s in lines):
        raise vm.VideoError("Каждая реплика должна содержать от 1 до 300 знаков")
    return lines


def _plan(brain, tl, lines, size):
    material = {key: tl[key] for key in ("brief", "topic", "facts", "audience", "length") if tl.get(key)}
    material["размер"] = size
    role = _PLAN
    # With long scripts the first response should still fit a single small call.
    brief_only = len(lines) > 12
    if lines:
        material["реплики"] = lines
        role += "Реплики окончательны. Не переписывай их. "
        role += ("Верни только art." if brief_only else
                 _SCENES + f"Нужно ровно {len(lines)} сцен по порядку реплик, по одной на каждую.")
    else:
        role += (_SCENES + "Сам придумай сюжет и деление на кадры по материалу. Для каждой "
                 "сцены напиши voice — реплику диктора до 300 знаков без ремарок. Следуй "
                 "фактам и заданной длительности length в секундах. Пиши естественно для "
                 "устного произнесения, числа и сокращения в речи расшифруй словами.")

    def validate(data):
        art = _text(data.get("art"), "art", 3500)
        if brief_only:
            return art, [{"voice": line} for line in lines]
        scenes = data.get("scenes")
        if not isinstance(scenes, list) or not 1 <= len(scenes) <= vm.MAX_SCENES:
            raise ValueError(f"В scenes нужен массив от 1 до {vm.MAX_SCENES} сцен")
        if lines and len(scenes) != len(lines):
            raise ValueError(f"Нужно ровно {len(lines)} сцен, получено {len(scenes)}")
        plan = []
        for i, scene in enumerate(scenes):
            if not isinstance(scene, dict) or not isinstance(scene.get("text", ""), str):
                raise ValueError(f"Сцена {i+1} должна быть объектом с полями concept и text")
            plan.append({"concept": _text(scene.get("concept"), "concept", 1800),
                         "text": scene.get("text", ""),
                         "voice": lines[i] if lines else _text(scene.get("voice"), "voice", 300)})
        return art, plan

    return video_writer._ask(brain, role, material, 4800, validate)


def _drawing(data, index, spec):
    """Accept only drawing properties. Try real layout before committing the scene."""
    color = r"#[0-9a-fA-F]{6}"
    background = data.get("background")
    if not re.fullmatch(color, str(background)):
        raise ValueError("Цвет background обязателен в формате #RRGGBB")
    rows = data.get("layers")
    if not isinstance(rows, list) or not 1 <= len(rows) <= 24:
        raise ValueError("Нужен непустой массив layers, сократи до 12 слоёв")
    layers = []
    for i, row in enumerate(rows, 1):
        if not isinstance(row, dict) or not {"x", "y", "w"} <= row.keys():
            raise ValueError(f"Слою {i} нужны x, y, w")
        layer = {k: row[k] for k in row if k in _DRAWING}
        if not re.fullmatch(color, str(layer.get("color"))):
            raise ValueError(f"Слою {i} нужен color в формате #RRGGBB")
        for key in _NUMBERS.intersection(layer):
            value = layer[key]
            if type(value) not in (int, float) or not -10000 <= value <= 10000:
                raise ValueError(f"В слое {i} поле {key} должно быть конечным числом")
        if not 0 <= layer.get("opacity", 1) <= 1 or min(layer.get("delay", 0), layer.get("move", 0)) < 0:
            raise ValueError(f"В слое {i} opacity от 0 до 1, delay и move неотрицательные")
        if "text" in layer:
            _text(layer["text"], "text", 600)
            layer.pop("shape", None)
            if layer.get("font", "sans") not in ("sans", "narrow", "serif", "mono"):
                raise ValueError(f"В слое {i} выбери шрифт sans, narrow, serif или mono")
            if "bold" in layer and not isinstance(layer["bold"], bool):
                raise ValueError(f"В слое {i} для bold используй true или false")
        elif layer.get("shape") != "circle" and "h" not in layer:
            raise ValueError(f"В слое {i} фигуре нужна высота h")
        layers.append(layer)
    # Some models use zero as the *initial* opacity of every animated layer.
    # Only repair freshly generated plans. An editor may deliberately hide a layer.
    if all(layer.get("opacity") == 0 for layer in layers):
        for layer in layers:
            layer.pop("opacity")
    drawing = {"background": background, "layers": layers}
    canvas = video_layers.Canvas(dict(drawing, index=index), spec)
    if canvas.settled <= 0:
        raise ValueError("Сцена неподвижна. Задай движение или проявление слоёв через move")
    ranges = canvas.frame(canvas.settled).getextrema()
    if all(hi - lo < 8 for lo, hi in ranges[:3]):
        raise ValueError("В кадре виден только фон. Проверь порядок и видимость слоёв, их цвет и координаты.")
    return drawing


def compose(brain, timeline, roots):
    """Convert text or source notes to a normal, self-contained layered timeline."""
    tl = video_layers.prepare(timeline)
    spec = vm.PRESETS.get(tl["preset"])
    if not spec:
        raise vm.VideoError("Неизвестный формат ролика")
    lines = _lines(tl, brain, roots)
    size = [spec["w"], spec["h"]]
    stage = "Общий замысел"
    try:
        art, plan = _plan(brain, tl, lines, size)
        result = []
        for index, item in enumerate(plan, 1):
            stage = f"Сцена {index} из {len(plan)}"
            row = dict(tl["scenes"][index-1]) if tl.get("scenes") else {}
            if tl.get("narration"):
                row["at"] = tl["cues"][index-1][0] if index > 1 else 0
            else:
                row["voice"] = item["voice"]
            material = {"art": art, "размер": size, "номер": index, "всего": len(plan), "сцена": item}
            drawing = video_writer._ask(brain, stage + ". " + _DRAW, material, 3800,
                                        lambda data: _drawing(data, index, spec))
            result.append({**row, **drawing})
    except (ValueError, vm.VideoError) as exc:
        raise vm.VideoError(f"{stage}. {exc}") from exc
    tl.pop("voice", None)
    return dict(tl, scenes=result, art=art)
