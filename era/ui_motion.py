"""Coordinate source and destination from one fresh observation before dragging."""
import json

from era.runtime import Cancelled, checkpoint


def run(args):
    from era import desktop, geometry, mouse, screen
    try:
        source, target = args.get("source"), args.get("target")
        if not isinstance(source, str) or not source.strip() or not isinstance(target, str) or not target.strip():
            raise ValueError("нужны source и target — реальные названия источника и места назначения")
        with desktop.access("ui_drag"):
            window_region = screen._prepare_window(args.get("window"))
            area = geometry.region(args.get("region"), window_region)
            hwnd = screen._active_window_id()
            rgb, w, h, (_path, ox, oy, _version, _key) = screen._snapshot_full(area, max_age=0)
            lines = screen._uia_lines(area)
            a, b = screen._match_target(source, lines), screen._match_target(target, lines)
            if not a or not b:
                lines += screen._drop_own(screen.ocr_lines(area))
                # Prefer named Accessibility elements over larger OCR lines.
                a = a or screen._match_target(source, lines)
                b = b or screen._match_target(target, lines)
            if not a or not b:
                raise ValueError("источник или место назначения не найдены; перетаскивание не выполнялось")
            if a[0] == b[0]:
                raise ValueError("источник совпал с местом назначения")
            token = desktop.observe(hwnd, (ox,oy,w,h), rgb, lines)
            fresh, fw, fh, (_path, fx, fy, _ver, _key) = screen._snapshot_full(area, max_age=0)
            for point in (a[0], b[0]):
                desktop.validate(token, screen._active_window_id(), *point, "click", fresh, (fx,fy,fw,fh))
            if screen._active_region() != window_region:
                raise ValueError("геометрия окна изменилась перед перемещением")
            checkpoint()
            with mouse._action_lock:
                moved = mouse.drag(*mouse.to_screen_xy(*a[0]), *mouse.to_screen_xy(*b[0]))
            screen._invalidate()
            if args.get("expect"):
                result = json.loads(screen.ui_wait(args["expect"], timeout=None, scroll=False))
                result.update(выполнено=True, подтверждено=result["ок"], перемещение=moved)
            else:
                result = {"ок":True,"выполнено":True,"подтверждено":None,"перемещение":moved,
                          "сообщение":"Перемещение выполнено; задай expect для проверки результата."}
            return json.dumps(result, ensure_ascii=False)
    except Cancelled:
        raise
    except Exception as exc:
        return json.dumps({"ок":False,"сообщение":str(exc)[:400]}, ensure_ascii=False)


def tool():
    from era.brain import Tool
    return Tool("ui_drag", "Перетащить source на target в одном видимом окне. Оба элемента "
                "находятся из одного свежего наблюдения. expect — текст подтверждения. "
                "Для файлов между папками используй ui_files, а не догадки о координатах окон.",
        {"type":"object","properties":{
            **{key:{"type":"string"} for key in ("source","target","window","expect")},
            "region":{"type":"array","items":{"type":"integer"},"minItems":4,"maxItems":4},
            "timeout":{"type":"number"}},"required":["source","target"]}, run, timeout_s=None, exclusive=True)
