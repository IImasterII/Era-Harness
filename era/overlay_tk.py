"""Мини-панель Эры: правый нижний угол, поверх окон, структурированный журнал + трей.

Заголовок подкрашивается под состояние; в журнале только содержательное:
фразы пользователя, ответы, работа инструментов, ошибки.
"""
from __future__ import annotations

import queue
import threading
import time

# состояние → (цвет точки, фон заголовка, подпись)
STATES = {
    "idle":      ("#6c858f", "#ffffff", "ждёт"),
    "listening": ("#285f90", "#f1f7fa", "слушаю…"),
    "thinking":  ("#237687", "#eef7f8", "думаю…"),
    "speaking":  ("#197277", "#eff8f5", "говорю"),
    "loading":   ("#6c858f", "#ffffff", "загрузка…"),
    "paused":    ("#b23d43", "#fff4f3", "не слушаю"),
}

BG = "#fbfdfd"
BG_HEADER = "#ffffff"
FG = "#172c36"
FG_DIM = "#627985"

W, H = 400, 270
HEADER_H = 42
MARGIN_R, MARGIN_B = 16, 56


class Overlay:
    def __init__(self, on_tap=None, on_text=None, on_exit=None) -> None:
        from era import config
        from era.voice_profiles import assistant_name

        self._assistant = assistant_name(config.load())
        self._q: queue.Queue = queue.Queue()
        self._on_tap = on_tap
        self._on_text = on_text
        self._on_exit = on_exit
        self._closed = threading.Event()
        self._collapsed = False
        self._md_text = ""
        threading.Thread(target=self._run, daemon=True, name="era-overlay").start()

    # ---- публичный API (любой поток) ----
    def set_state(self, state: str, text: str = "") -> None:
        self._q.put(("state", state, text))

    def log_user(self, text: str, attachments=None) -> None:
        if attachments:  # в tk чипов нет — хотя бы количество файлов видно
            text = f"{text}  [+{len(attachments)} файл(ов)]"
        self._q.put(("log", "user", text))

    def log_era(self, text: str) -> None:
        self._q.put(("log", "era", text))

    # ---- растущий md-пузырь: в tkinter-панели просто текст без разметки ----
    def log_md_begin(self) -> None:
        self._md_text = ""

    def log_md_append(self, text: str) -> None:
        import re as _re

        if Overlay._MD_RES is None:
            Overlay._MD_RES = (
                _re.compile(r"```.*?```", _re.S),      # блоки кода
                _re.compile(r"\[([^\]]*)\]\(([^)]*)\)"),  # [текст](url)
            )
        self._md_text += str(text)

    def log_md_end(self) -> None:
        if not self._md_text:
            return
        import re as _re

        plain = Overlay._MD_RES[0].sub(" [код] ", self._md_text)
        plain = Overlay._MD_RES[1].sub(lambda m: m.group(1) or m.group(2), plain)
        plain = _re.sub(r"\*\*([^*]+)\*\*", r"\1", plain)
        plain = _re.sub(r"(?<!\w)\*([^*\n]+)\*", r"\1", plain)
        plain = _re.sub(r"^#{1,6}\s*|^>\s*", "", plain, flags=_re.M)
        plain = plain.replace("`", "").strip()
        self._md_text = ""
        if plain:
            self._q.put(("log", "era", plain))

    def set_theme(self, name: str) -> None:
        pass  # tkinter-панель моноцветная

    _MD_RES = None  # компилируется лениво (re недоступен на уровне класса)

    def log_tool(self, text: str, icon: str = "⚙", detail: str = "",
                 cid: str | None = None) -> None:
        self._q.put(("log", "tool", text + (f": {detail}" if detail else "")))

    def tool_done(self, cid: str | None = None, status: str = "ok",
                  dur: float = 0.0) -> None:
        pass  # в tkinter-панели завершение инструментов не показываем

    def tools_finish_all(self) -> None:
        pass

    def log_sys(self, text: str) -> None:
        self._q.put(("log", "sys", text))

    def log_note(self, text: str) -> None:
        # в tkinter-фолбэке ремарка комментатора — служебной строкой
        self._q.put(("log", "sys", text))

    def speed(self, rate: float = 0.0) -> None:
        pass  # бейдж скорости генерации — фишка HTML-панели

    def log_err(self, text: str) -> None:
        self._q.put(("log", "err", text))

    def ask_text(self) -> None:
        self._q.put(("ask", None, None))

    def log_image(self, path: str, caption: str = "") -> None:
        self._q.put(("log", "sys", f"картинка: {caption or path}"))

    def log_link(self, title: str, target: str, kind: str | None = None) -> None:
        self._q.put(("log", "sys", f"→ {title}"))

    def log_hint(self, text: str) -> None:
        self._q.put(("hint", str(text), None))

    def level(self, v: float) -> None:
        pass  # живой орб — фишка HTML-панели; tkinter-фолбэк молча пропускает

    def burst(self) -> None:
        pass

    # ---- поток tkinter ----
    def _run(self) -> None:
        import tkinter as tk

        try:
            import pystray
        except ImportError:
            pystray = None

        root = tk.Tk()
        self._root = root
        root.overrideredirect(True)
        root.attributes("-topmost", True)
        root.attributes("-alpha", 1.0)
        sw, sh = root.winfo_screenwidth(), root.winfo_screenheight()
        self._xy = [sw - W - MARGIN_R, sh - H - MARGIN_B]
        root.geometry(f"{W}x{H}+{self._xy[0]}+{self._xy[1]}")
        root.configure(bg=BG)

        header = tk.Frame(root, bg=BG_HEADER, height=HEADER_H)
        header.pack(fill="x", side="top")
        header.pack_propagate(False)
        self._header = header

        self._dot = tk.Canvas(header, width=12, height=12, bg=BG_HEADER, highlightthickness=0)
        self._dot_id = self._dot.create_oval(1, 1, 11, 11, fill=STATES["loading"][0], outline="")
        self._dot.pack(side="left", padx=(14, 9))
        self._dot.bind("<Button-1>", lambda e: self._on_tap and self._on_tap())

        self._lbl_name = tk.Label(header, text=self._assistant, font=("Segoe UI", 11, "bold"),
                                  fg=FG, bg=BG_HEADER)
        self._lbl_name.pack(side="left")
        self._lbl_state = tk.Label(header, text="", font=("Segoe UI", 10),
                                   fg=FG_DIM, bg=BG_HEADER)
        self._lbl_state.pack(side="left", padx=(8, 0))
        for widget in (self._lbl_name, self._lbl_state, header):
            for w, cb in (("<ButtonPress-1>", self._drag_start),
                          ("<B1-Motion>", self._drag_move)):
                widget.bind(w, cb)

        self._btn_min = tk.Label(header, text="–", font=("Segoe UI", 11),
                                 fg=FG_DIM, bg=BG_HEADER, width=3, cursor="hand2")
        self._btn_min.pack(side="right")
        self._btn_min.bind("<Button-1>", lambda e: self._toggle_collapse())

        body = tk.Frame(root, bg=BG)
        body.pack(fill="both", expand=True)
        self._body = body
        self._txt = tk.Text(body, bg=BG, fg=FG, font=("Segoe UI", 10), wrap="word",
                            state="disabled", bd=0, highlightthickness=0,
                            padx=12, pady=8, spacing1=3, spacing3=3, cursor="arrow")
        sb = tk.Scrollbar(body, command=self._txt.yview, width=8,
                          troughcolor=BG, activebackground="#b7cdd3")
        self._txt.configure(yscrollcommand=sb.set)
        sb.pack(side="right", fill="y")
        self._txt.pack(side="left", fill="both", expand=True)
        for tag, fg, extra in (
            ("ts", FG_DIM, {"font": ("Segoe UI", 8)}),
            ("user", "#285f90", {}),
            ("era", "#197277", {}),
            ("tool", "#605d96", {}),
            ("sys", FG_DIM, {}),
            ("err", "#b23d43", {}),
        ):
            self._txt.tag_configure(tag, foreground=fg, **extra)
        root.bind_all("<MouseWheel>",
                      lambda e: self._txt.yview_scroll(-e.delta // 120, "units"))

        if pystray is not None:
            menu = pystray.Menu(
                pystray.MenuItem("Сказать текстом", lambda: self.ask_text(), default=True),
                pystray.MenuItem("Выход", lambda: self._exit()),
            )
            self._icon = pystray.Icon("era", self._dot_image(pystray, STATES["loading"][0]),
                                      f"{self._assistant} — голосовой помощник", menu)
            self._icon.run_detached()
        else:
            self._icon = None

        def poll() -> None:
            try:
                while True:
                    kind, a, b = self._q.get_nowait()
                    if kind == "state":
                        self._show_state(a, b)
                    elif kind == "hint":
                        self._hint(a)
                    elif kind == "log":
                        self._append(a, b)
                    elif kind == "ask":
                        answer = self._ask_string()
                        if answer and self._on_text:
                            self._on_text(answer)
                    elif kind == "exit":
                        root.quit()
                        return
            except queue.Empty:
                pass
            root.after(80, poll)

        root.after(80, poll)
        root.mainloop()
        if self._icon is not None:
            self._icon.stop()

    # ---- внутреннее (поток tkinter) ----
    _PREFIX = {"user": "ты:  ", "tool": "⚙  ", "sys": "·  ", "err": "✕  "}

    def _append(self, kind: str, text: str) -> None:
        self._txt.configure(state="normal")
        self._txt.insert("end", time.strftime("%H:%M "), "ts")
        prefix = self._assistant + ": " if kind == "era" else self._PREFIX.get(kind, "")
        self._txt.insert("end", prefix, kind)
        self._txt.insert("end", text + "\n", kind)
        if float(self._txt.index("end-1c").split(".")[0]) > 200:
            self._txt.delete("1.0", "30.0")
        self._txt.configure(state="disabled")
        self._txt.see("end")

    def _show_state(self, state: str, text: str = "") -> None:
        self._last_state, self._last_text = state, text
        dot, hbg, label = STATES.get(state, STATES["idle"])
        for w in (self._header, self._dot, self._lbl_name, self._lbl_state, self._btn_min):
            w.config(bg=hbg)
        self._dot.itemconfigure(self._dot_id, fill=dot)
        self._lbl_state.config(text=text or label, fg=dot)
        if self._icon is not None:
            try:
                import pystray

                self._icon.icon = self._dot_image(pystray, dot)
            except Exception:
                pass

    def _hint(self, text: str) -> None:
        """Служебная подсказка в заголовке: 4 с подсветить, потом вернуть состояние."""
        job = getattr(self, "_hint_job", None)
        if job is not None:
            try:
                self._root.after_cancel(job)
            except Exception:  # noqa: BLE001
                pass
        self._lbl_state.config(text=text[:40], fg="#975b18")
        self._hint_job = self._root.after(
            4000, lambda: self._show_state(getattr(self, "_last_state", "idle"),
                                           getattr(self, "_last_text", "")))

    def _toggle_collapse(self) -> None:
        self._collapsed = not self._collapsed
        self._btn_min.config(text="+" if self._collapsed else "–")
        if self._collapsed:
            self._body.pack_forget()
            self._root.geometry(f"{W}x{HEADER_H}+{self._xy[0]}+{self._xy[1] + H - HEADER_H}")
        else:
            self._body.pack(fill="both", expand=True)
            self._root.geometry(f"{W}x{H}+{self._xy[0]}+{self._xy[1]}")
            self._txt.see("end")

    def _drag_start(self, event) -> None:
        self._drag = (event.x, event.y)

    def _drag_move(self, event) -> None:
        x = self._root.winfo_x() + event.x - self._drag[0]
        y = self._root.winfo_y() + event.y - self._drag[1]
        self._xy = [x, y]
        h = HEADER_H if self._collapsed else H
        self._root.geometry(f"{W}x{h}+{x}+{y}")

    def _ask_string(self) -> str | None:
        import tkinter.simpledialog as sd

        return sd.askstring(self._assistant, "Текст команды:", parent=self._root)

    def _exit(self) -> None:
        if self._on_exit is not None:
            self._on_exit()
        self.close()

    def close(self) -> None:
        self._closed.set()
        self._q.put(("exit", None, None))

    @staticmethod
    def _dot_image(pystray, color: str):
        from PIL import Image, ImageDraw

        from pathlib import Path

        try:
            with Image.open(Path(__file__).with_name("ui") / "era.ico") as icon:
                img = icon.ico.getimage((64, 64)).copy()
            ImageDraw.Draw(img).ellipse((44, 44, 63, 63), fill=color, outline="#111417", width=3)
        except OSError:
            img = Image.new("RGBA", (64, 64), (0, 0, 0, 0))
            ImageDraw.Draw(img).ellipse((8, 8, 56, 56), fill=color)
        return img

    def run_mainloop(self) -> None:
        """Панель уже крутит свой tk-поток; главный поток просто ждёт."""
        import threading as _t

        self._closed.wait()
