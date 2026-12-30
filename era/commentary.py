"""Боковой комментатор: тихо поясняет в панели, чем занята Эра.

Независимый поток-наблюдатель смотрит на ход — инструменты, скорость
генерации, паузы — и изредка вставляет короткую ремарку в чат, чтобы
молчание было понятным («дожимаю поиск, 40 секунд» вместо тишины).
Ремарки адресованы только человеку: они НЕ пишутся в память и НЕ попадают
в контекст мозга (era.memory о комментаторе не знает).
"""
from __future__ import annotations

import random
import threading
import time


def _mmss(sec: float) -> str:
    sec = int(sec)
    return f"{sec // 60}:{sec % 60:02d}" if sec >= 60 else f"{sec} с"


class Commentator:
    """Комментирует затянувшуюся работу; молчит, когда всё и так видно.

    Громкость намеренно низкая: первая ремарка не раньше min_turn_s от
    начала хода, дальше не чаще interval_s. Скорость генерации свежая,
    если пришла за последние 6 с.
    """

    def __init__(self, ui, min_turn_s: float = 25.0, interval_s: float = 25.0,
                 poll_s: float = 2.0) -> None:
        self.ui = ui
        self.min_turn_s = min_turn_s
        self.interval_s = interval_s
        self.poll_s = poll_s
        self._lock = threading.Lock()
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None
        self._turn_started: float | None = None
        self._last_note = 0.0
        self._speed = (0.0, 0.0)   # (когда, ток/с) — последнее on_stats
        self._tools: dict[str, tuple[str, str, float]] = {}  # cid → (имя, глагол, старт)
        self._recent: list[str] = []  # что говорили последним — не повторять

    # ---- приём событий (любой поток Эры) ----
    def observe(self, kind: str, **kw) -> None:
        now = time.monotonic()
        with self._lock:
            if kind == "turn_start":
                self._turn_started = now
                self._tools.clear()
                self._last_note = 0.0
            elif kind == "turn_end":
                self._turn_started = None
                self._tools.clear()
            elif kind == "tool_start":
                cid = str(kw.get("cid") or len(self._tools))
                self._tools[cid] = (str(kw.get("name") or ""),
                                    str(kw.get("label") or kw.get("name") or ""),
                                    now)
            elif kind == "tool_end":
                self._tools.pop(str(kw.get("cid") or ""), None)
            elif kind == "speed":
                self._speed = (now, float(kw.get("rate") or 0.0))

    def start(self) -> None:
        self._thread = threading.Thread(target=self._loop, daemon=True,
                                        name="era-commentator")
        self._thread.start()

    def stop(self) -> None:
        self._stop.set()

    def _loop(self) -> None:
        while not self._stop.wait(self.poll_s):
            try:
                self._tick()
            except Exception:  # noqa: BLE001 — комментатор не имеет права мешать
                pass

    def _tick(self, now: float | None = None) -> None:
        now = time.monotonic() if now is None else now
        note = self._compose(now)
        if not note:
            return
        with self._lock:
            if self._turn_started is None:
                return
            elapsed = now - self._turn_started
            if (elapsed < self.min_turn_s
                    or now - self._last_note < self.interval_s):
                return
            self._last_note = now
            self._recent.append(note)
            self._recent = self._recent[-3:]
        try:
            self.ui.log_note(note)
        except Exception:  # noqa: BLE001
            pass

    def _compose(self, now: float) -> str:
        """Какая ремарка уместна прямо сейчас (пустая строка — промолчать)."""
        with self._lock:
            started = self._turn_started
            tools = dict(self._tools)
            sp_at, sp_rate = self._speed
        if started is None:
            return ""
        fresh = lambda pool: [v for v in pool if v not in self._recent] or pool
        # самый долгий живой инструмент
        slow = max(tools.values(), key=lambda t: t[2], default=None)
        if slow is not None and now - slow[2] >= 20.0:
            label, dur = (slow[1] or "инструмент").lower(), now - slow[2]
            return random.choice(fresh([
                f"{label} — уже {_mmss(dur)}, дожимаю.",
                f"{label} затянулся ({_mmss(dur)}) — не зависла, работаю.",
                f"жду «{label}»: прошло {_mmss(dur)}, перебей (Ctrl+Alt+Пробел), если передумаешь.",
            ]))
        if now - sp_at <= 6.0 and sp_rate > 0:
            if sp_rate < 6:
                return random.choice(fresh([
                    f"сервер отдаёт всего {sp_rate:.1f} ток/с — думаю медленнее обычного.",
                    f"генерация тяжёлая: {sp_rate:.1f} ток/с, но иду.",
                ]))
            if now - started >= 40.0:
                return random.choice(fresh([
                    f"печатаю ответ — {sp_rate:.0f} ток/с.",
                    f"пишу: {sp_rate:.0f} ток/с, скоро закончу.",
                ]))
            return ""
        # тишина: ни инструментов, ни токенов — модель просто думает
        if not tools and now - max(sp_at, started) >= 20.0:
            return random.choice(fresh([
                "модель думает — вопрос непростой, дай мне ещё секунд.",
                "все ещё размышляю над ответом: это работа, а не пауза.",
                "выстраиваю план шагов — тихо, потому что думаю.",
            ]))
        return ""
