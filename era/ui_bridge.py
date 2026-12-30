"""HTML-панель Эры на pywebview (WebView2, без рамки, поверх окон).

Публичный API совпадает с era/overlay_tk.Overlay, поэтому voice.py не знает,
какая из панелей работает. События Python→UI: очередь + evaluate_js.
UI→Python: js_api-методы (send_text, stop_speech, toggle_collapse, quit_app).
"""
from __future__ import annotations

import ctypes
import json
import queue
import threading
import time

_UI_DIR = __import__("os").path.join(
    __import__("os").path.dirname(__file__), "ui"
)


def _ui_path(cfg: dict | None) -> str:
    """Какую панель открывать: модернизированную или legacy-бэкап
    (ui.legacy: true в config.yaml — откат одним ключом)."""
    import os

    name = "index_legacy.html" if (cfg or {}).get("legacy") else "index.html"
    return os.path.join(_UI_DIR, name)


class _Api:
    """Методы, доступные JavaScript-у (window.pywebview.api.*)."""

    def __init__(self, ui: "EraUI") -> None:
        self._ui = ui

    def ui_ready(self) -> None:
        self._ui._ready.set()

    def send_text(self, text: str, attachments=None) -> None:
        text = (text or "").strip()
        if not text:
            return
        if not self._ui._on_text:
            raise RuntimeError("Эра пока не готова принять сообщение")
        atts = None
        if attachments is not None:
            paths = json.loads(attachments) if isinstance(attachments, str) else attachments
            if not isinstance(paths, list) or not all(isinstance(p, str) and p.strip() for p in paths):
                raise ValueError("Ожидался список путей к вложениям")
            if paths and not self._ui._selected_files.issuperset(paths):
                raise ValueError("Выбери файлы кнопкой вложения или перетащи их на окно Эры")
            atts = paths or None
        self._ui._on_text(text, atts)
        if atts:
            self._ui._selected_files.difference_update(atts)

    def remove_attachment(self, path: str) -> None:
        self._ui._selected_files.discard(path)

    def pick_file(self) -> None:
        """📎 в композере: нативный диалог выбора → чипы вложений в панели."""
        import webview

        win = self._ui._win
        if win is None:
            return
        try:
            res = win.create_file_dialog(
                webview.FileDialog.OPEN, allow_multiple=True,
                file_types=("Частые (*.docx;*.doc;*.pdf;*.txt;*.md;*.csv;"
                            "*.xlsx;*.xlsm;*.png;*.jpg;*.jpeg;*.webp;*.html;*.py)",
                            "Все файлы (*.*)"),
            )
        except Exception:  # noqa: BLE001 — диалог не открылся
            return
        if res:
            self._ui._offer_files([str(p) for p in res])

    def open_parent(self, path: str) -> None:
        """Открыть папку с выделенным файлом (кнопка на карточке)."""
        import os

        try:
            os.startfile(os.path.dirname(str(path)))  # noqa: S606
        except Exception:  # noqa: BLE001
            pass

    def stop_speech(self) -> None:
        if self._ui._on_stop:
            self._ui._on_stop()

    def tap(self) -> None:
        if self._ui._on_tap:
            self._ui._on_tap()

    def toggle_listen(self) -> None:
        if self._ui._on_listen_toggle:
            self._ui._on_listen_toggle()

    def toggle_collapse(self) -> None:
        self._ui._toggle_collapse()

    def open_mobile(self) -> str:
        """Open the owner-only Windows controls. No browser or model endpoint is exposed."""
        import os
        import subprocess
        import sys
        from pathlib import Path
        from era import config

        executable = Path(sys.executable).with_name("pythonw.exe")
        if os.name != "nt" or not executable.is_file():
            return "Открой start_mobile.bat на компьютере с Windows."
        try:
            subprocess.Popen([str(executable), "-B", "-m", "era.mobile"], cwd=config.BASE,
                             creationflags=subprocess.CREATE_NO_WINDOW)
        except OSError:
            return "Проверь установку через start_mobile.bat."
        return "ок"

    def open_image(self, path: str) -> None:
        self.open_path(path)

    def open_path(self, target: str) -> None:
        """Клик по карточке в чате: открыть файл/папку/ссылку."""
        try:
            import os

            os.startfile(str(target))  # noqa: S606 — браузер/просмотрщик по умолчанию
        except Exception:  # noqa: BLE001
            pass

    def resize_window(self, width, height) -> None:
        """Растянуть окно за уголок в левом верхнем углу; правый и нижний края
        закреплены. Только применить размер — конфиг пишет save_window_size
        один раз, в конце перетаскивания (иначе запись файла на каждое
        движение мыши)."""
        try:
            w = max(EraUI.MIN_W, min(EraUI.MAX_W, int(width)))
            h = max(EraUI.MIN_H, min(EraUI.MAX_H, int(height)))
        except (TypeError, ValueError):
            return
        self._ui._apply_size(w, h)

    def save_window_size(self) -> None:
        """Запомнить последний размер окна (вызов из JS на pointerup)."""
        try:  # размер запоминаем точечно — комментарии в конфиге живы
            from era import config

            config.save_values({"ui.width": self._ui.W, "ui.height": self._ui.H})
        except Exception:  # noqa: BLE001 — некритично
            pass

    def toggle_expand(self) -> None:
        """Развернуть окно примерно на четверть экрана (половина ширины и
        высоты) и обратно. Обычный размер помнится, config не трогаем."""
        ui = self._ui
        if ui._win is None:
            return
        if getattr(ui, "expanded", False):
            ui.expanded = False
            w, h = ui._restore
            ui._apply_size(w, h)
            return
        sw, sh = ui._screen_size()
        w, h = sw // 2, sh // 2  # четверть площади экрана
        ui._restore = (ui.W, ui.H)
        ui.expanded = True
        ui._apply_size(w, h)

    def get_theme(self) -> str:
        """Светлая палитра панели из конфига: ice | copper | emerald."""
        return str((self._ui._ui_cfg or {}).get("theme") or "ice")

    def get_style(self) -> str:
        """Прежние настройки палитры относятся к «Квазару» и не задают стиль."""
        return "quasar" if self._ui._ui_cfg.get("style") == "quasar" else "era"

    def get_profile(self) -> dict:
        """Имя для оформления окна, отдельно от памяти и голосового профиля."""
        import getpass

        custom = str(self._ui._ui_cfg.get("display_name") or "").strip()[:40]
        try:
            name = custom or getpass.getuser()
        except (OSError, KeyError, ImportError):
            name = ""
        # The Windows account can be named after either voice. Only an
        # explicitly saved personal name should address the owner that way.
        if not custom and name.strip().casefold() in {"квазар", "quasar", "эра", "era"}:
            name = ""
        return {"name": name, "custom": custom}

    def set_display_name(self, name: str) -> dict:
        from era import config

        if not isinstance(name, str) or len(name.strip()) > 40 or not name.isprintable():
            raise ValueError("Введите имя длиной до 40 знаков")
        config.save_values({"ui.display_name": name.strip()})
        self._ui._ui_cfg["display_name"] = name.strip()
        return self.get_profile()

    def set_style(self, style: str) -> str:
        from era import config

        if style not in ("era", "quasar"):
            raise ValueError("Неизвестный стиль панели")
        config.save_values({"ui.style": style})
        self._ui._ui_cfg["style"] = style
        return style

    def get_appearance(self) -> dict:
        """Настройка оформления, сохранённая в config.yaml."""
        import json

        raw = (self._ui._ui_cfg or {}).get("palette")
        try:
            value = json.loads(raw) if isinstance(raw, str) else raw
        except (ValueError, TypeError):
            value = None
        return value if isinstance(value, dict) else {}

    def set_appearance(self, appearance: dict) -> dict:
        """Проверить цвета и записать выбранный пресет или свою палитру."""
        import json
        import re

        if not isinstance(appearance, dict):
            raise ValueError("Некорректные настройки цветов")
        preset = appearance.get("preset")
        if preset not in ("ice", "copper", "emerald", "custom"):
            raise ValueError("Неизвестный пресет")
        colors = appearance.get("colors")
        keys = ("background", "surface", "text", "accent")
        if (not isinstance(colors, dict) or set(colors) != set(keys)
                or any(not isinstance(colors[key], str)
                       or not re.fullmatch(r"#[0-9a-fA-F]{6}", colors[key])
                       for key in keys)):
            raise ValueError("Укажите четыре цвета в формате #RRGGBB")
        cleaned = {"preset": preset,
                   "colors": {key: colors[key].lower() for key in keys}}
        from era import config

        config.save_values({"ui.palette": json.dumps(cleaned, ensure_ascii=False)})
        self._ui._ui_cfg["palette"] = json.dumps(cleaned, ensure_ascii=False)
        return cleaned

    def get_motion(self) -> bool:
        return self._ui._ui_cfg.get("motion", True) is not False

    def set_motion(self, enabled: bool) -> None:
        from era import config

        if not isinstance(enabled, bool):
            raise ValueError("Ожидалось логическое значение")
        config.save_values({"ui.motion": enabled})
        self._ui._ui_cfg["motion"] = enabled

    def get_settings(self) -> dict:
        """Текущие настройки для окошка настроек (даёт голосовой цикл)."""
        return dict(self._ui._get_settings()) if self._ui._get_settings else {}

    def check_capabilities(self) -> dict:
        from era import capabilities
        try:
            return capabilities.report(nodes=True)
        except Exception:
            # Configuration errors may contain keys, private names and paths.
            return {"error": "Проверь конфигурацию и доступ к файлам студии на ПК."}

    def model_api(self, action: str, payload: dict) -> dict:
        """Проверка подключения не меняет активный профиль. Не возвращать ключи в JS."""
        from era import model_api

        if not isinstance(payload, dict):
            return dict(ok=False, message="Проверьте поля подключения.")
        try:
            if action in ("models", "test"):
                return model_api.probe(action, payload)
            if action == "clear_key":
                model_api.clear_key(payload)
                message = "Сохранённый ключ удалён."
            elif action == "save":
                if not self._ui._on_setting:
                    return dict(ok=False, message="Настройки диалога недоступны.")
                result = self._ui._on_setting("model_api", payload)
                if result != "ок":
                    return dict(ok=False, message=result)
                message = "Настройки сохранены. Выбран API."
            else:
                return dict(ok=False, message="Неизвестное действие с API.")
            return dict(ok=True, message=message, api_config=model_api.public())
        except model_api.ApiError as exc:
            return dict(ok=False, message=str(exc))
        except Exception:
            return dict(ok=False, message="Ошибка работы с API. Проверьте настройки и доступ к файлам.")

    def list_jobs(self) -> list[dict]:
        from era import jobs

        from era import jobqueue
        store = jobs.store()
        current = store.list(limit=40, roots_only=True)
        seen = {j["id"] for j in current}
        for status in ("queued","waiting_user","running"):
            for row in store.list(limit=500,status=status,roots_only=True):
                if row["id"] not in seen:
                    current.append(row)
                    seen.add(row["id"])
        pending = jobqueue.describe(store,current)
        return [
            {"id": j["id"], "status": j["status"],
             "label": jobs._STATUS_RU[j["status"]], "prompt": j["prompt"][:1500],
             "progress": j["progress"], "result": j["result"], "error": j["error"],
             "cwd": j["cwd"], "plan": j["plan"], "limits": jobs.shift_limits(j),
             "expired": jobs.shift_expired(j), "queue": pending.get(j["id"]),
             "delivery":j["meta"].get("delivery") if j["status"] in jobs._TERMINAL else None,
             "source":j["meta"].get("handover",{}).get("id",""),
             "projectRun":j["meta"].get("project_run",{}).get("run",""),
             "decision":j["meta"].get("owner_decision","") if j["status"] in jobs._TERMINAL else "",
             "kind":j["kind"], "created": j["created_at"], "started":j["started_at"],
             "finished":j["finished_at"]}
            for j in current
        ]

    def job_action(self, action: str, job_id: str = "", text: str = "",
                   minimum=None, maximum=None, queue_settings=None) -> dict:
        import os
        import sqlite3

        from era import jobs

        try:
            store = jobs.store()
            from era import jobqueue
            if action in ("hold","release","priority","detach","due_now"):
                jobqueue.change(store, job_id, action)
                return {"ok":True,"id":job_id}
            if action in ("enqueue","enqueue_shift"):
                dispatch = jobqueue.options(store,queue_settings)
                if action == "enqueue_shift":
                    job = jobs.launch_shift_hours(text,minimum,maximum,dispatch=dispatch)
                else:
                    job = jobs.launch(text,meta={"dispatch":dispatch})
                return {"ok":True,"id":job["id"]}
            if action == "start":
                return {"ok": True, "id": jobs.launch(text)["id"]}
            if action == "shift":
                job = jobs.launch_shift(text, 0 if minimum is None else minimum,
                                        60 if maximum is None else maximum)
                return {"ok": True, "id": job["id"]}
            if action == "shift_hours":
                job = jobs.launch_shift_hours(text, minimum, maximum)
                return {"ok": True, "id": job["id"]}
            if action == "cancel":
                if not store.request_cancel(job_id):
                    return {"ok": False, "error": "Задача уже завершена."}
            elif action == "resume":
                store.resume(job_id)
            elif action == "resume_unlimited":
                store.resume(job_id, without_deadline=True)
            elif action == "answer":
                store.answer(job_id, text)
            elif action == "folder":
                item = store.get(job_id)
                folder = item["meta"].get("export_folder") if item["kind"]=="render" else None
                path = jobs.normalize_cwd(folder or item["cwd"])
                if not os.path.isdir(path):
                    raise ValueError("Папка задачи не найдена")
                os.startfile(path)
            else:
                return {"ok": False, "error": "Неизвестная команда."}
        except (KeyError, ValueError, OSError, sqlite3.Error) as exc:
            return {"ok": False, "error": str(exc)}
        return {"ok": True, "id": job_id}

    def queue_pause(self, value=None) -> dict:
        from era import jobs, jobqueue
        return {"paused":jobqueue.pause(jobs.store(),value)}

    def archive_action(self, action: str, payload=None) -> dict:
        from era import recovery
        data=payload or {}
        try:
            if action=="list":
                return dict(ok=True,items=recovery.archives(),folder=str(recovery.vault()))
            if action=="recover":
                return dict(ok=True,**recovery.recover(data.get("name","")))
            if action=="create":
                return dict(ok=True,**recovery.create(code=bool(data.get("code")),
                    memory=bool(data.get("memory")),job_id=str(data.get("job") or "")))
            return dict(ok=False,error="Неизвестная команда")
        except Exception as exc:
            return dict(ok=False,error=str(exc)[:500])

    def job_presets(self, action: str, payload=None) -> dict:
        from era import job_results
        try:
            return dict(ok=True,items=job_results.presets(action,payload or {}))
        except Exception as exc:
            return {"ok":False,"error":str(exc)[:500]}

    def job_results(self, action: str, job_id: str, payload=None) -> dict:
        from era import job_results
        try:
            return dict(ok=True, **job_results.act(action,job_id,payload or {}))
        except Exception as exc:
            return {"ok":False,"error":str(exc)[:500]}

    def job_activity(self, job_id: str, after=None, before=None) -> dict:
        from era import job_activity

        return job_activity.read(job_id, after=int(after) if after is not None else None,
                                 before=int(before) if before is not None else None)

    def set_setting(self, key: str, value) -> str:
        if self._ui._on_setting:
            return str(self._ui._on_setting(key, value) or "ок")
        return "голосовой цикл недоступен" if key == "clear_dialog" else "ок"

    def video_editor(self, action: str, data: dict) -> dict:
        from era.video_export import editor
        try:
            return editor(action, data)
        except Exception as exc:
            return {"error": str(exc)[:280]}

    def project_run(self,action: str,payload=None) -> dict:
        from era import project_runs
        try:
            return dict(ok=True,**project_runs.act(action,payload or {}))
        except Exception as exc:
            return {"ok":False,"error":str(exc)[:480]}

    def project_space(self,action: str,payload=None) -> dict:
        from era import project_space
        try:
            return dict(ok=True,**project_space.act(action,payload or {}))
        except Exception as exc:
            return {"ok":False,"error":str(exc)[:480]}

    def work_state(self) -> dict:
        """Вкладка «Работа»: режимы с их проектами и текущий режим."""
        from era import workmode

        return workmode.snapshot()

    def work_action(self, action: str, value: str = "") -> str:
        """Из панели: включить или выключить режим, начать или продолжить проект."""
        from era import workmode

        return workmode.ui_action(action, value)

    def quit_app(self) -> None:
        if self._ui._on_exit:
            self._ui._on_exit()


class EraUI:
    W, H, PILL = 400, 310, 60
    # границы размера окна: те же числа продублированы в JS уголка
    MIN_W, MIN_H, MAX_W, MAX_H = 360, 300, 1600, 1400

    def __init__(self, on_tap=None, on_text=None, on_exit=None,
                 on_listen_toggle=None, ui_cfg: dict | None = None,
                 on_setting=None, get_settings=None, on_stop=None) -> None:
        cfg = ui_cfg or {}
        self._ui_cfg = cfg  # для выбора панели (ui.legacy) при _run()
        self.W = int(cfg.get("width", self.W))
        self.H = int(cfg.get("height", self.H))
        self._mr = int(cfg.get("margin_right", 16))
        self._mb = int(cfg.get("margin_bottom", 56))
        self._on_tap, self._on_text, self._on_exit = on_tap, on_text, on_exit
        self._selected_files: set[str] = set()
        self._on_stop = on_stop or on_tap
        self._on_listen_toggle = on_listen_toggle
        self._on_setting, self._get_settings = on_setting, get_settings
        self._q: queue.Queue = queue.Queue()
        self._ready = threading.Event()
        self._collapsed = False
        self.expanded = False       # окно развёрнуто на четверть экрана
        self._restore = (self.W, self.H)
        self._win = None
        self._closed = threading.Event()
        self._pos = [0, 0]
        self._lvl_ts = 0.0
        self._lvl_lock = threading.Lock()
        try:  # смена режима или проекта отражается в панели без участия модели
            from era import workmode

            workmode.subscribe(self._on_work)
        except Exception:  # noqa: BLE001 — панель работает и без режимов
            pass
        threading.Thread(target=self._pump, daemon=True, name="era-ui-pump").start()

    def run_mainloop(self) -> str:
        """Блокирует ВЫЗЫВАЮЩИЙ (главный) поток — требование pywebview.
        Возвращает 'ok' (окно пожило) или 'crash' (нативный краш WebView2)."""
        return self._run()

    # ---- публичный API (любой поток) ----
    def close(self) -> None:
        self._closed.set()
        if self._win is not None:
            self._win.destroy()

    def set_mic(self, enabled: bool) -> None:
        self._send({"type": "mic", "enabled": enabled})

    def set_state(self, state: str, text: str = "") -> None:
        ev = {"type": "state", "state": state}
        if text:
            ev["text"] = str(text)[:80]  # живая подпись вместо шаблонной
        self._send(ev)

    def log_user(self, text: str, attachments: list[str] | None = None) -> None:
        ev = {"type": "log", "kind": "user", "text": str(text)}
        if attachments:
            ev["atts"] = [str(a) for a in attachments]
        self._send(ev)

    def log_era(self, text: str) -> None:
        self._send({"type": "log", "kind": "era", "text": str(text)})

    def clear_dialog(self) -> None:
        self._selected_files.clear()
        self._send({"type": "clear-dialog"})

    # ---- растущий markdown-пузырь ответа (один ход = один пузырь) ----
    def log_md_begin(self) -> None:
        self._send({"type": "md-begin"})

    def log_md_append(self, text: str) -> None:
        self._send({"type": "md-append", "text": str(text)})

    def log_md_end(self) -> None:
        self._send({"type": "md-end"})

    def set_theme(self, name: str) -> None:
        """Перекрасить панель на лету (настройки → «Цветовая тема»)."""
        self._send({"type": "theme", "name": str(name)})

    def log_tool(self, text: str, icon: str = "⚙", detail: str = "",
                 cid: str | None = None) -> None:
        ev = {"type": "log", "kind": "tool", "text": str(text),
              "icon": str(icon), "detail": str(detail or "")}
        if cid:
            ev["cid"] = str(cid)  # панель закроет карточку именно этого вызова
        self._send(ev)

    def tool_done(self, cid: str | None = None, status: str = "ok",
                  dur: float = 0.0) -> None:
        """Закрыть карточку инструмента: ok — «✓», err — «✕», skip — «—»."""
        ev = {"type": "tool-done", "status": str(status or "ok"),
              "dur": round(float(dur or 0.0), 1)}
        if cid:
            ev["cid"] = str(cid)
        self._send(ev)

    def tools_finish_all(self) -> None:
        """Закрыть все «работающие» карточки (ход упал — чтобы не висели «…»)."""
        self._send({"type": "tools-finish"})

    def log_image(self, path: str, caption: str = "") -> None:
        """Картинка в чат: ужать до 640 px JPEG и отправить base64 (оффлайн)."""
        try:
            from era.pic import shrink_jpeg_b64

            b64 = shrink_jpeg_b64(path, max_w=640, quality=75)
        except Exception:  # noqa: BLE001 — нет файла/PIL — молча не показываем
            return
        self._send({"type": "img", "b64": b64, "caption": str(caption or ""),
                    "path": str(path)})

    def log_preview(self, payload: dict) -> None:
        """Результат на проверку: карточка в чате — постер или ролик, что
        получилось, факты и «Принимаю / Переделать»."""
        payload = payload or {}
        poster = ""
        if payload.get("poster"):
            try:
                from era.pic import shrink_jpeg_b64

                poster = shrink_jpeg_b64(str(payload["poster"]), max_w=640, quality=78)
            except Exception:  # noqa: BLE001 — без постера карточка остаётся с фактами
                poster = ""
        self._send({"type": "preview", "path": str(payload.get("path") or ""),
                    "title": str(payload.get("title") or ""),
                    "summary": str(payload.get("summary") or "")[:600],
                    "facts": [str(f)[:120] for f in (payload.get("facts") or [])][:12],
                    "kind": str(payload.get("kind") or "file"),
                    "text": str(payload.get("text") or "")[:4000],
                    "version": payload.get("version"), "poster": poster})

    def _on_work(self, snapshot: dict) -> None:
        """Режим или проект сменились: полоса над лентой, вкладка и карточка результата."""
        snapshot = snapshot or {}
        self._send({"type": "work", "active": snapshot.get("active"), "auto": snapshot.get("auto", True),
                    "project": snapshot.get("project")})

    def log_link(self, text: str, target: str, kind: str | None = None) -> None:
        """Карточка-ссылка в чат: файл, папка или сайт (клик — открыть)."""
        ev = {"type": "link", "text": str(text), "target": str(target)}
        if kind:
            ev["kind"] = str(kind)
        self._send(ev)

    def log_hint(self, text: str) -> None:
        """Короткая служебная подсказка в заголовок, рядом с именем."""
        self._send({"type": "hint", "text": str(text)})

    def log_sys(self, text: str) -> None:
        self._send({"type": "log", "kind": "sys", "text": str(text)})

    def log_note(self, text: str) -> None:
        """Ремарка комментатора: только для панели — память и контекст не трогаем."""
        self._send({"type": "note", "text": str(text)[:200]})

    def speed(self, rate: float = 0.0) -> None:
        """Скорость генерации (ток/с) — бейдж у стрим-пузыря ответа."""
        self._send({"type": "speed", "rate": round(float(rate or 0.0), 1)})

    def log_err(self, text: str) -> None:
        self._send({"type": "log", "kind": "err", "text": str(text)})

    def ask_text(self) -> None:
        self._send({"type": "focus-input"})

    def burst(self) -> None:
        """Всплеск волны орба: новое предложение речи начало звучать."""
        self._send({"type": "burst"})

    def level(self, v: float) -> None:
        """Уровень микрофона 0..1 для живого орба. Высокочастотный канал:
        мимо общей очереди и с троттлингом 80 мс — важен только последний."""
        with self._lvl_lock:
            now = time.monotonic()
            if now - self._lvl_ts < 0.08:
                return
            self._lvl_ts = now
        win = self._win
        if win is None or not self._ready.is_set():
            return
        try:
            win.evaluate_js(
                f"eraEvent({{'type':'level','v':{max(0.0, min(1.0, float(v))):.3f}}})")
        except Exception:
            pass  # окно закрывается — уровень не критичен

    # ---- внутреннее ----
    def _offer_files(self, paths: list[str]) -> None:
        """Реальные пути приходят от диалога ОС и перетаскивания, отдельно от текста чата."""
        self._selected_files.update(paths)
        self._send({"type": "attach", "paths": paths})

    def _on_drop(self, event: dict) -> None:
        """Файлы перетащили на окно: полные пути — чипами в композер.

        pywebview кладёт реальные пути в dataTransfer.files[i]['pywebviewFullPath'].
        """
        try:
            files = ((event or {}).get("dataTransfer") or {}).get("files") or []
            paths = [str(f.get("pywebviewFullPath") or "")
                     for f in files if isinstance(f, dict)]
            paths = [p for p in paths if p]
        except Exception:  # noqa: BLE001
            paths = []
        if paths:
            self._offer_files(paths)

    def _send(self, payload: dict) -> None:
        self._q.put(payload)

    def _pump(self) -> None:
        while not self._closed.is_set():
            payload = self._q.get()
            self._ready.wait(30)
            win = self._win
            if win is None:
                if not self._closed.is_set():
                    # окно ещё не поднялось: событие вернём в очередь, а не
                    # выбрасываем — ранняя фраза/ошибка не должны пропадать
                    self._q.put(payload)
                    time.sleep(0.1)
                continue
            js = "eraEvent(" + json.dumps(payload, ensure_ascii=False) + ")"
            try:
                win.evaluate_js(js)
            except Exception:
                pass  # окно закрывается — события не критичны

    def _adopt_window_geometry(self) -> None:
        """Принять вышедшее окно как есть. pywebview задаёт размер, пока у окна
        ещё есть рамка, и убирает её потом — окно выходит меньше заказанного.
        Пока размер и место считались от заказанного окна, пилюля вставала ниже
        его низа, а разворот увеличивал панель."""
        win = self._win
        if win is None:
            return
        try:
            self.W, self.H = int(win.width), int(win.height)
            self._restore = (self.W, self.H)
            self._pos = [int(win.x), int(win.y)]
        except Exception:  # noqa: BLE001 — остаётся заказанная геометрия
            pass

    def _apply_size(self, w: int, h: int) -> None:
        """Сменить размер окна, закрепив правый и нижний края (панель живёт
        у правого низа экрана): двигаться может только левый верхний угол,
        куда смотрит и уголок растягивания."""
        win = self._win
        if win is None:
            self.W, self.H = w, h
            return
        try:
            x, y = win.x, win.y
            # потолок размера — текущие правый и нижний края: за экран не уехать
            max_w = max(self.MIN_W, x + self.W)
            max_h = max(self.MIN_H, y + self.H)
            w = max(self.MIN_W, min(int(w), max_w, self.MAX_W))
            h = max(self.MIN_H, min(int(h), max_h, self.MAX_H))
            new_x, new_y = max(0, x + (self.W - w)), max(0, y + (self.H - h))
            self.W, self.H = w, h
            win.resize(w, h)
            win.move(new_x, new_y)
            self._pos = [new_x, new_y]
        except Exception:  # noqa: BLE001 — окно закрывается
            pass

    def _toggle_collapse(self) -> None:
        self._collapsed = not self._collapsed
        h = self.PILL if self._collapsed else self.H
        try:
            x, y = self._win.x, self._win.y  # учтём перетаскивание заголовка
        except Exception:
            x, y = self._pos
        try:
            # пилюля встаёт к нижнему краю окна и возвращается точно на место —
            # как в overlay_tk: сворачивание сдвигает вниз, разворачивание вверх
            y_shift = (self.H - self.PILL) if self._collapsed else -(self.H - self.PILL)
            self._win.resize(self.W, h)
            self._win.move(x, y + y_shift)
            self._pos = [x, y + y_shift]
        except Exception:
            pass
        self._send({"type": "collapse", "collapsed": self._collapsed})

    def _screen_size(self) -> tuple[int, int]:
        user32 = ctypes.windll.user32
        return user32.GetSystemMetrics(0), user32.GetSystemMetrics(1)

    def _run(self) -> str:
        import os
        import time as _t
        import webview

        sw, sh = self._screen_size()
        self._pos = [sw - self.W - self._mr, sh - self.H - self._mb]
        api = _Api(self)
        light = self._ui_cfg.get("legacy") or api.get_style() == "quasar"
        self._win = webview.create_window(
            "Эра Harness",
            url=_ui_path(self._ui_cfg),
            js_api=api,
            width=self.W,
            height=self.H,
            x=self._pos[0],
            y=self._pos[1],
            frameless=True,
            on_top=True,
            focus=True,
            background_color="#F6F8F8" if light else "#111417",
            # без явного минимума pywebview не даёт окну стать ниже 100 px —
            # и пилюля (60 px) выходит с пустым хвостом
            min_size=(self.MIN_W, self.PILL),
        )
        self._win.events.loaded += self._adopt_window_geometry

        def install_drop() -> None:
            # DOM доступен только после загрузки WebView. Регистрация до
            # webview.start() всегда заканчивалась ошибкой и отключала drop.
            try:
                self._win.dom.body.on("drop", self._on_drop)
            except Exception as e:  # noqa: BLE001 — кнопка 📎 остаётся доступной
                print(f"[ui] drag&drop недоступен: {e}", flush=True)

        self._win.events.loaded += install_drop
        if self._on_exit:
            self._win.events.closed += self._on_exit
        started = _t.perf_counter()
        icon = os.path.join(_UI_DIR, "era.ico")
        webview.start(icon=icon if os.path.isfile(icon) else None)
        lifetime = _t.perf_counter() - started
        # окно, умершее сразу после старта — нативный краш WebView2, а не пользователь
        status = "ok" if self._closed.is_set() or lifetime >= 30 else "crash"
        print(f"[ui] окно закрылось через {lifetime:.0f} с ({status})", flush=True)
        return status
