"""Interactive local control. Closing this window ends both private listeners."""
from __future__ import annotations

import ctypes
import hashlib
import os
import queue
import threading
import time
import tkinter as tk
from tkinter import messagebox

import win32api
import win32event
import winerror

from era import config
from . import bridge, host, identity, routes, server
from .access import Access

BG, PANEL, FG, MUTED = "#111417", "#1b2024", "#eeefec", "#b8bec2"
ORANGE, MINT, RED = "#f6bd8b", "#7cceb5", "#ff9c90"


def button(parent, text, command, primary=False):
    return tk.Button(parent, text=text, font=("Segoe UI", 10, "bold"), cursor="hand2",
                     background=ORANGE if primary else "#2b3138", foreground=BG if primary else FG,
                     activebackground="#ffe1c0" if primary else "#373e45",
                     activeforeground=BG if primary else FG,
                     padx=14, pady=9, relief="flat", bd=0, highlightthickness=0, command=command)


class Panel:
    def __init__(self, win, wake):
        self.win, self.wake = win, wake
        self.access = self.routes = self.worker = None
        self.pending = ""
        self.ready = threading.Event()
        self.closed = threading.Event()
        self.events = queue.SimpleQueue()
        self.shown = None
        self.previous = 0
        self.quit = False
        win.title("Эра · Телефон")
        try:
            win.iconbitmap(default=os.path.join(config.BASE, "era", "ui", "era.ico"))
        except tk.TclError:
            pass
        win.configure(bg=BG, padx=24, pady=19)
        win.protocol("WM_DELETE_WINDOW", self.close)
        win.resizable(False, False)
        self.title = self.text(win, "ЭРА     /     ТЕЛЕФОН", 10, ORANGE, True)
        self.heading = self.text(win, "Частное подключение", 19, FG, True, gap=4)
        self.address = self.text(win, "Проверяю частную сеть Windows…", 10, MUTED, gap=3)
        self.pairing = tk.Frame(win, bg=PANEL, padx=18, pady=15)
        self.pairing.pack(fill="x", pady=(16, 10))
        self.link = self.text(self.pairing, "Подключение телефона", 12, FG, True)
        self.details = self.text(self.pairing, "Запускаю защищённое соединение…", 10, MUTED, gap=6)
        self.actions = tk.Frame(self.pairing, bg=PANEL)
        self.actions.pack(fill="x", pady=(12, 0))
        self.controls = tk.Frame(win, bg=BG)
        self.controls.pack(fill="both")
        self.state = self.text(self.controls, "Режим просмотра", 11, MINT, True, gap=4)
        self.note = self.text(self.controls, "Диалог, результаты и отложенные задачи доступны с телефона. "
                              "Команды запуска разрешаются здесь.", 10, MUTED, gap=4)
        self.options = tk.Frame(self.controls, bg=BG)
        self.options.pack(fill="x", pady=(13, 2))
        self.screen = tk.Frame(self.controls, bg=BG)
        self.screen.pack(fill="x")
        self.label = self.text(win, "Можно свернуть окно. При закрытии связь отключится.", 9, MUTED, gap=10)
        self.begin()
        win.after(200, self.refresh)

    @staticmethod
    def text(parent, text, size, color, bold=False, gap=0):
        dpi = parent.winfo_fpixels("1i") / 96
        inner = 401 if parent.cget("bg") == PANEL else 435
        line = tk.Label(parent, text=text, fg=color, bg=parent.cget("bg"), anchor="w",
                        justify="left", wraplength=int(inner * dpi), padx=0,
                        font=("Segoe UI", size, "bold" if bold else "normal"))
        line.pack(fill="x", pady=(gap, 0))
        return line

    def begin(self):
        self.closed.clear()
        self.ready.clear()
        self.shown = None
        self.previous = 0
        self._clear(self.actions)
        self._clear(self.options)
        self.address.config(text="Проверяю частную сеть Windows…", fg=MUTED)
        self.link.config(text="Подключение телефона", fg=FG, font=("Segoe UI", 12, "bold"))
        self.details.config(text="Запускаю защищённое соединение…")
        self.worker = threading.Thread(target=self._host, daemon=True, name="era-mobile")
        self.worker.start()

    def _host(self):
        try:
            self.routes = routes.Routes(routes.detect_wifi(), routes.enrolled())
            if self.closed.is_set():
                return
            if not identity.belongs_here():
                self.events.put("Сначала запусти build_mobile.bat для сборки личного APK.")
                return
            self.access = Access()
            host.run(server.serve(self.routes, self.access, self.closed, self.ready))
        except OSError:
            self.events.put("Не удалось открыть частное соединение. Проверь порт и настройки сети.")
        except Exception:
            self.events.put("Проверь частный Wi-Fi или собери приложение с Tailscale.")
        finally:
            self.ready.clear()

    def _clear(self, frame):
        for widget in frame.winfo_children():
            widget.destroy()

    def _buttons(self, frame, choices):
        self._clear(frame)
        for title, action, primary in choices:
            button(frame, title, action, primary).pack(side="left", padx=(0, 8))

    def _reject(self):
        self.access.decide(self.pending, False)
        self.redraw()

    def _approve(self):
        if not self.access.decide(self.pending, True):
            messagebox.showinfo("Эра", "Запрос устарел. Начни подключение ещё раз.", parent=self.win)
        self.redraw()

    def _pair(self):
        self.access.arm()
        self.redraw()

    def _apk(self):
        path = identity.package()
        if path.is_file():
            os.startfile(str(path.parent))
        else:
            messagebox.showinfo("Эра", "Сначала собери приложение через build_mobile.bat.", parent=self.win)

    def _wifi_address(self):
        wifi = self.routes.wifi
        if wifi and self.routes.summary[0]:
            messagebox.showinfo("Домашний Wi-Fi", "Адрес для этой сети Wi-Fi\n" + wifi.ip,
                                parent=self.win)

    def _revoke(self):
        if messagebox.askyesno("Отозвать доступ", "Отключить все привязанные телефоны? Для входа "
                               "понадобится заново сверить код.", parent=self.win):
            self.access.revoke()
            self.redraw()

    def _toggle(self):
        live = self.access.live
        if not live and not messagebox.askyesno(
                "Разрешить команды с телефона",
                f"Разрешить команды для всех текущих привязок ({self.access.count()})?\n\n"
                "С телефона можно будет открывать Эру, отправлять сообщения, работать со звуком "
                "и управлять задачами с правами владельца. Показ экрана подтверждается отдельно.\n\n"
                "Выбор сохранится после перезапуска на срок привязки. Чтобы отменить его, "
                "нажми «Запретить команды» на ПК.",
                parent=self.win, default="no"):
            return
        if self.ready.is_set():
            self.access.allow_commands(not live, remember=True)
            self.redraw()

    def _handoff(self, *, for_capture=False):
        from .access import device_label

        rows, selected = self.access.handoff_choices()
        if not rows or not self.ready.is_set() or not self.access.live:
            return
        dialog = tk.Toplevel(self.win, bg=BG, padx=21, pady=18)
        dialog.title("Эра · Снимки и файлы")
        dialog.transient(self.win)
        dialog.resizable(False, False)
        self.text(dialog, "Снимки и файлы", 15, FG, True)
        self.text(dialog, "Сверь метку на телефоне в разделе «ПК» → «Снимки и файлы». "
                  "У Wi-Fi и Tailscale могут быть разные метки.", 10, MUTED, gap=6)
        self.text(dialog, "Получатель", 11, ORANGE, True, gap=12)
        self.text(dialog, "Куда отправлять по просьбе с компьютера. Ответ на запрос с телефона "
                  "всегда возвращается туда, откуда он пришёл.", 10, MUTED, gap=4)
        devices = [row[0] for row in rows]
        chosen = tk.IntVar(dialog, devices.index(selected) if selected in devices else -1)
        checked = [tk.BooleanVar(dialog, bool(row[3])) for row in rows]
        style = dict(font=("Segoe UI", 10), fg=FG, bg=PANEL, selectcolor=BG,
                     cursor="hand2", activebackground=PANEL, activeforeground=ORANGE,
                     highlightthickness=0, bd=0, anchor="w")
        area = tk.Frame(dialog, bg=PANEL, padx=12, pady=10)
        area.pack(fill="x", pady=(10, 0))
        tk.Radiobutton(area, text="Не отправлять с ПК", variable=chosen,
                       value=-1, **style).pack(fill="x")
        choices = tk.Frame(area, bg=PANEL)
        choices.pack(fill="x")
        page = tk.IntVar(dialog, 0)
        def render():
            self._clear(choices)
            for i in range(page.get(), min(page.get() + 5, len(rows))):
                code, _, issued, _ = rows[i]
                row = tk.Frame(choices, bg=PANEL)
                row.pack(fill="x", pady=(6, 0))
                stamp = time.strftime("%d.%m, %H:%M", time.localtime(issued))
                tk.Radiobutton(row, text=device_label(code)+"    ·    "+stamp,
                               variable=chosen, value=i, **style).pack(side="left")
                tk.Checkbutton(row, text="Снимки ПК", variable=checked[i],
                               **style).pack(side="right", padx=(14, 0))
        def move(step):
            page.set(max(0, min(page.get() + step, (len(rows)-1)//5*5)))
            render()
        render()
        if len(rows) > 5:
            nav = tk.Frame(dialog, bg=BG)
            nav.pack(fill="x", pady=(6, 0))
            self._buttons(nav, [("Назад", lambda: move(-5), False),
                                ("Дальше", lambda: move(5), False)])
        self.text(dialog, "Снимки ПК", 11, ORANGE if for_capture else FG, True, gap=10)
        self.text(dialog, "Отметь только доверенные подключения. По запросу будет виден основной "
                  "монитор. В важных моментах видно рабочее окно. Возможны личные данные. "
                  "Разрешение действует до конца привязки, каждый снимок доступен не дольше суток.",
                  10, MUTED, gap=4)

        def save():
            target = devices[chosen.get()] if chosen.get() >= 0 else None
            grant = {key for key, check in zip(devices, checked) if check.get()}
            if not self.ready.is_set():
                dialog.destroy()
                return
            try:
                self.access.configure_handoff(rows, target, grant)
            except ValueError as exc:
                messagebox.showinfo("Эра", str(exc), parent=dialog)
            dialog.destroy()
            self.redraw()

        actions = tk.Frame(dialog, bg=BG)
        actions.pack(fill="x", pady=(14, 0))
        self._buttons(actions, [("Сохранить", save, True), ("Отмена", dialog.destroy, False)])
        dialog.bind("<Escape>", lambda _: dialog.destroy())
        dialog.grab_set()

    def _captures(self):
        if self.access.captures():
            self.access.allow_captures(False)
            self.redraw()
        else:
            self._handoff(for_capture=True)

    def redraw(self):
        left, pending = self.access.standby()
        key = pending["key"] if pending else ""
        count = self.access.count()
        with bridge.db() as conn:
            desktop = bool(bridge.fresh(conn, "desktop"))
        live = self.access.live
        display = self.access.display
        sharing = display.status()
        mode, token = sharing["mode"], sharing["code"]
        nets = self.routes.summary
        captures = live and self.access.captures()
        signature = (nets, 0 if key else left, key, count, desktop, live, mode, token, captures)
        if signature == self.shown:
            return
        self.shown = signature
        self._clear(self.screen)
        if mode == "pending":
            self.text(self.screen, "Запрос экрана  ·  "+token, 12, ORANGE, True, 6)
            self.text(self.screen, "Сверь код на телефоне. Видно всё на основном мониторе. "
                      "Доступ на 10 минут. Мышь разрешает клики и прокрутку.", 10, MUTED, gap=4)
            options = tk.Frame(self.screen, bg=BG)
            options.pack(fill="x", pady=6)
            self._buttons(options, [
                ("Показать", lambda:display.decide(token,"view"), True),
                ("С мышью", lambda:display.decide(token,"mouse"), False),
                ("Отклонить", display.clear, False)])
            self.win.deiconify()
            self.win.lift()
        elif mode:
            self.text(self.screen, "●  Телефон видит экран" +
                      (" и управляет мышью" if mode=="mouse" else ""), 11, RED, True, 6)
            button(self.screen, "Завершить показ", display.clear).pack(anchor="w", pady=6)
        elif live and count and not key and not left:
            self._buttons(self.screen, [("Запретить снимки ПК" if captures else "Разрешить снимки ПК",
                                         self._captures, False), ("Получатель", self._handoff, False)])
        self.heading.config(text="  +  ".join(filter(None, nets)) or "Ожидаю Tailscale")
        waiting = self.routes.binding and not nets[1]
        self.address.config(text="Проверь подключение Tailscale на ПК и прежний аккаунт." if waiting
                            else "Соединение зашифровано личным сертификатом", fg=ORANGE if waiting else MINT)
        self.pending = key
        if key:
            code = pending["code"]
            self.link.config(text=code[:3] + "  " + code[3:], fg=ORANGE, font=("Segoe UI", 22, "bold"))
            self.details.config(text="Сверь коды. После привязки команды нужно разрешить заново." if live else
                                "Подтверди подключение, только если оба кода совпадают и запрос отправил ты.")
            self._buttons(self.actions, [("Разрешить", self._approve, True), ("Отклонить", self._reject, False)])
            self.win.deiconify()
            self.win.lift()
        else:
            self.link.config(text=f"Привязок  ·  {count}" if count else "Подключение телефона",
                             fg=FG, font=("Segoe UI", 12, "bold"))
            if left:
                self.details.config(text=f"Открой Эру на телефоне и нажми «Подключиться». Ожидаю запрос ещё {left} с.")
                self._buttons(self.actions, [("Показать APK", self._apk, False)])
            else:
                self.details.config(text="Для каждой сети сверь код один раз." if self.routes.binding else
                                    "Открой Эру на телефоне в этой же сети Wi-Fi." if count else
                                    "Скопируй на телефон только Era-Android.apk и установи его. "
                                    "Затем нажми «Добавить телефон» и сверь код.")
                actions = [("Добавить телефон", self._pair, True), ("Показать APK", self._apk, False)]
                if nets[0]:
                    actions.append(("Адрес Wi-Fi", self._wifi_address, False))
                self._buttons(self.actions, actions)
        self.state.config(text=("Команды разрешены" if live else "Режим просмотра") +
                          ("  ·  Эра открыта" if desktop else "  ·  Эра закрыта"), fg=ORANGE if live else MINT)
        self.note.config(text=("Разрешение сохранено. Эру можно открыть с телефона в разделе «ПК»." if not desktop else
                               "Разрешение сохранено для текущих привязок. Экран включается отдельно.") if live else
                              "Для озвучки и расшифровки разреши команды. Экран включается отдельно.")
        choices = []
        if count:
            if live or (not key and not left):
                choices.append(("Запретить команды" if live else "Разрешить команды", self._toggle, False))
            choices.append(("Отозвать доступ", self._revoke, False))
        self._buttons(self.options, choices)

    def fail(self, reason):
        self.closed.set()
        self.ready.clear()
        if self.access:
            self.access.suspend()
        self.address.config(text="Соединение остановлено", fg=RED)
        self.link.config(text="Нет подключения", fg=FG, font=("Segoe UI", 12, "bold"))
        self.details.config(text=reason)
        self.state.config(text="Связь отключена", fg=MUTED)
        self.note.config(text="Проверь подключение и повтори попытку.")
        self._clear(self.screen)
        self._clear(self.options)
        self._buttons(self.actions, [("Повторить", self.retry, True)])

    def retry(self):
        if not self.worker.is_alive():
            self.begin()
        else:
            self.win.after(600, self.retry)

    def refresh(self):
        if self.quit:
            return
        if win32event.WaitForSingleObject(self.wake, 0) == 0:
            self.win.deiconify()
            self.win.lift()
        try:
            if not self.events.empty():
                self.fail(self.events.get())
            elif self.ready.is_set() and not self.closed.is_set():
                if time.monotonic() >= self.previous + 2:
                    wifi = self.routes.wifi
                    if wifi:
                        try:
                            valid = wifi.connected()
                        except Exception:
                            valid = False
                        if not valid:
                            self.routes.wifi = None
                            if not self.routes.binding:
                                self.fail("Wi-Fi изменился. Подключись к домашней сети и повтори вход.")
                    self.previous = time.monotonic()
                if not self.closed.is_set():
                    self.redraw()
        except Exception:
            self.fail("Не удалось подтвердить домашнюю сеть. Проверь подключение и повтори.")
        self.win.after(500, self.refresh)

    def close(self):
        self.quit = True
        self.closed.set()
        if self.access:
            self.access.suspend()
        self.win.withdraw()
        if self.worker:
            self.worker.join(2)
        self.win.destroy()


def main():
    tag = hashlib.sha256(os.fsencode(config.STATE_DIR)).hexdigest()[:20]
    wake = win32event.CreateEvent(None, False, False, "Local\\EraWireless-" + tag)
    if win32api.GetLastError() == winerror.ERROR_ALREADY_EXISTS:
        win32event.SetEvent(wake)
        return
    ctypes.windll.user32.SetProcessDPIAware()
    win = tk.Tk()
    panel = Panel(win, wake)
    win.mainloop()
    panel.closed.set()


if __name__ == "__main__":
    main()
