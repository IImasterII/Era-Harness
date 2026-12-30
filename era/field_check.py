"""Bind a pending screen action to the control found in one window."""
from __future__ import annotations

from . import accessibility, desktop


class Changed(ValueError):
    pass


def reference(ref, observation_id, hwnd):
    if not ref:
        return None
    short,_,token=ref.partition("@")
    items=desktop.elements(token or observation_id,hwnd=hwnd)
    for item in items:
        if item["ref"].partition("@")[0]==short:
            return item
    raise Changed("Ссылка на элемент устарела. Обнови окно.")


def _box(item):
    return tuple(item[key] for key in ("x0","y0","x1","y1"))


def _same(expected, actual):
    return (expected.get("runtime_id")==actual.get("runtime_id")
            and expected.get("popup")==actual.get("popup")
            and expected.get("тип")==actual.get("тип") and _box(expected)==_box(actual))


def at_point(hwnd, item, *, typing=False):
    if not item or not item.get("runtime_id"):
        return
    data=[hwnd, *desktop.control_point(item), item.get("тип") in ("Text","ProgressBar")]
    if item.get("combo"):
        data.append(item["combo"])
    matches=accessibility.reader.read("point",data,timeout=1.5)
    if len(matches)!=1 or not _same(item,matches[0]):
        raise Changed("Элемент изменился или перекрыт. Обнови окно перед действием.")
    actual=matches[0]
    if not typing and item.get("тип")!="Image" and actual.get("text")!=item.get("text"):
        raise Changed("Подпись элемента изменилась. Проверь новое состояние.")
    if typing:
        if not actual.get("фокус"):
            raise Changed("Фокус перешёл в другое поле. Проверь содержимое перед продолжением.")
        if actual.get("защищено") or actual.get("только_чтение"):
            raise Changed("Поле защищено или доступно только для чтения.")


def editable(controls, *, at=None, target=None, replace=False):
    focused=[v for v in controls if v.get("фокус")]
    if any(item.get("защищено") or item.get("только_чтение") for item in focused):
        raise Changed("Поле защищено или доступно только для чтения.")
    fields=[v for v in focused if v.get("тип") in ("Edit","ComboBox")]
    if not fields and not replace and not target and not any(
            v.get("тип") in ("Edit","ComboBox") for v in controls):
        return None
    if len(fields)!=1:
        raise Changed("Не удалось подтвердить фокус одного поля ввода.")
    field=fields[0]
    if at:
        l,t,r,b=_box(field)
        if not (l<=at[0]<=r and t<=at[1]<=b):
            raise Changed("Фокус получил другой элемент. Сверь поле.")
    if target and target.get("runtime_id") and not _same(target,field):
        raise Changed("Выбранное поле сменилось перед вводом.")
    if replace and not field.get("runtime_id"):
        raise Changed("Для замены нужно подтвердить выбранное поле через интерфейс окна.")
    return field


def entered(field, controls, text, replace):
    fields=[v for v in controls if v.get("фокус") and not v.get("защищено")
            and "значение" in v and not v.get("значение_обрезано")]
    if field is None or len(fields)!=1:
        return None
    if not _same(field,fields[0]):
        return False
    after=fields[0]["значение"].replace("\r\n","\n")
    wanted=text.replace("\r\n","\n")
    if replace:
        return after==wanted
    if after==field.get("значение"):
        return None
    return wanted in after
