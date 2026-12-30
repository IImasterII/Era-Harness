"""Голосовой цикл Эры: постоянное прослушивание → STT → мозг → TTS.

Прежде это была функция voice_loop на ~600 строк замыканий с состоянием,
размазанным по пяти словарям; теперь — класс VoiceLoop с явной машиной
состояний (VoiceState) и очередью ходов TurnQueue (просмотр/отмена).

Хоткей/клик по точке: перебить ответ и сказать новое; досрочно закончить фразу.
"""
from __future__ import annotations

import enum
import os
import queue
import re
import threading
import time
import traceback
import uuid
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass

import numpy as np

from era import backends, config, model_api, safety, voice_control, voice_profiles
from era.memory import conversation_memory
from era.audio_io import Player, Recorder
from era.memory import Memory
from era.turnqueue import TurnQueue


class VoiceState(enum.Enum):
    LOADING = "loading"
    IDLE = "idle"
    LISTENING = "listening"
    THINKING = "thinking"
    SPEAKING = "speaking"
    PAUSED = "paused"


def make_ui(cfg: dict, on_tap, on_text, on_exit, on_listen_toggle=None,
            on_setting=None, get_settings=None, on_stop=None):
    """HTML-панель (WebView2), при проблемах — tkinter-фолбэк с тем же API."""
    try:
        import webview  # noqa: F401

        from era.ui_bridge import EraUI

        return EraUI(on_tap=on_tap, on_text=on_text, on_exit=on_exit,
                     on_listen_toggle=on_listen_toggle, ui_cfg=cfg.get("ui"),
                     on_setting=on_setting, get_settings=get_settings, on_stop=on_stop)
    except Exception as e:  # noqa: BLE001
        print(f"[ui] webview недоступен ({e}), откат на tkinter", flush=True)
        from era.overlay_tk import Overlay

        return Overlay(on_tap=on_tap, on_text=on_text, on_exit=on_exit)


# человекочитаемые подписи инструментов для панели: имя → (иконка, глагол, аргументы)
LABELS = {
    # иконки — id из набора ICON в era/ui/index.html (единый SVG-стиль)
    "web_search": ("search", "Ищу в интернете", ("query",)),
    "browser": ("search", "Работаю с сайтом", ()),
    "phone_send": ("folder", "Добавляю вложение на телефон", ()),
    "research": ("book", "Собираю информацию", ("query",)),
    "read_page": ("file", "Читаю страницу", ("url",)),
    "read_pages": ("copy", "Читаю страницы", ()),
    "list_files": ("folder", "Смотрю файлы", ("path",)),
    "youtube_search": ("search", "Ищу видео на YouTube", ("query",)),
    "youtube_play": ("play", "Включаю видео", ("query",)),
    "ui_click": ("pointer", "Нажимаю", ("target",)),
    "ui_batch": ("grid", "Выполняю последовательность", ()),
    "ui_files": ("folder", "Работаю с файлами", ("destination",)),
    "ui_drag": ("pointer", "Перемещаю элемент", ("source", "target")),
    "ui_type": ("keyboard", "Заполняю поле", ("into", "text")),
    "ui_read": ("eye", "Читаю окно", ()),
    "ui_wait": ("clock", "Жду, пока загрузится", ("text",)),
    "ui_scroll": ("chevrons", "Прокручиваю", ("window",)),
    "ui_key": ("keyboard", "Нажимаю клавишу", ("key",)),
    "run_app": ("launch", "Запускаю", ("name", "app")),
    "list_apps": ("grid", "Смотрю программы", ()),
    "set_volume": ("volume", "Меняю громкость", ("level",)),
    "set_mute": ("mute", "Переключаю звук", ("on",)),
    "media_key": ("pause", "Управляю плеером", ("key",)),
    "windows_action": ("grid", "Работаю с окнами", ("action", "title")),
    "now": ("clock", "Смотрю время", ()),
    "open_url": ("globe", "Открываю ссылку", ("url",)),
    "remember": ("cpu", "Запоминаю", ("fact",)),
    "recall": ("cpu", "Вспоминаю", ("query",)),
    "forget": ("cpu", "Забываю", ("query",)),
    "screen": ("eye", "Смотрю на экран", ("question",)),
    "mouse": ("pointer", "Действую мышью", ("text", "action")),
    "switch_route": ("layers", "Подключаю инструменты", ("route",)),
    "doc_read": ("file", "Читаю документ", ("path",)),
    "doc_fields": ("file", "Смотрю поля бланка", ("path",)),
    "doc_fill": ("file", "Заполняю бланк", ("path",)),
    "doc_create": ("file", "Создаю документ", ("path",)),
    "skills": ("book", "Ищу проверенный рецепт", ("query", "action")),
    "calc": ("hash", "Считаю", ("expr",)),
    # файловые и служебные инструменты — раньше показывали сырое имя («fs_write»)
    "bash": ("terminal", "Выполняю команду", ("command",)),
    "fs_read": ("file", "Читаю файл", ("path",)),
    "fs_write": ("file", "Записываю файл", ("path",)),
    "fs_edit": ("code", "Правлю файл", ("path",)),
    "fs_append": ("file", "Дописываю файл", ("path",)),
    "fs_copy_lines": ("copy", "Копирую строки", ()),
    "data_reconcile": ("hash", "Сверяю данные", ()),
    "desktop_files": ("folder", "Работаю с файлами на ПК", ()),
    "fs_list": ("folder", "Смотрю папку", ("path",)),
    "image_inspect": ("eye", "Смотрю изображение", ("path",)),
    "image_gen": ("image", "Создаю иллюстрацию", ()),
    "image_edit": ("image", "Меняю изображение", ()),
    "audio_transcribe": ("volume", "Расшифровываю запись", ()),
    "voice_over": ("volume", "Озвучиваю текст", ()),
    "music_gen": ("volume", "Создаю музыку", ()),
    "song_gen": ("volume", "Создаю песню", ()),
    "sfx_gen": ("volume", "Готовлю звук", ()),
    "fs_glob": ("search", "Ищу файлы по маске", ("pattern",)),
    "fs_grep": ("search", "Ищу текст в файлах", ("pattern",)),
    "job_start": ("clock", "Запускаю фоновую задачу", ("task",)),
    "job_status": ("clock", "Проверяю задачу", ("id",)),
    "job_list": ("layers", "Смотрю фоновые задачи", ()),
    "job_cancel": ("pause", "Останавливаю задачу", ("id",)),
    "job_resume": ("play", "Продолжаю задачу", ("id",)),
    "job_answer": ("volume", "Отвечаю задаче", ("question",)),
    "plan": ("layers", "Веду план задачи", ("action",)),
    "ask_user": ("volume", "Спрашиваю тебя", ("question", "text")),
    # режимы работы (вкладка «Работа»)
    "work_mode": ("layers", "Работаю с режимом", ("action", "id")),
    "work_skill": ("book", "Читаю методику", ("name",)),
    "work_project": ("folder", "Веду проект", ("action", "title")),
    "work_deliver": ("eye", "Показываю результат", ("title",)),
    "video_sources": ("folder", "Смотрю материалы", ("path",)),
    "video_preset": ("layers", "Выбираю формат ролика", ("preset",)),
    "video_gen": ("movie", "Генерирую видео в MiniMax H3", ("name", "prompt")),
    "studio_batch": ("layers", "Готовлю материалы проекта", ()),
    "video_lock": ("movie", "Закрепляю фон", ("name",)),
    "video_make": ("play", "Собираю ролик", ("name",)),
    "video_check": ("eye", "Проверяю ролик", ("path",)),
}

_FILE_LABELS = {
    "list": "Ищу файлы на ПК", "read": "Читаю файл на ПК", "import": "Готовлю рабочую копию",
    "copy": "Копирую на рабочий стол", "write": "Сохраняю на рабочем столе",
    "edit": "Правлю файл на рабочем столе", "append": "Дописываю файл на рабочем столе",
    "mkdir": "Создаю папку на рабочем столе",
}


def _tool_label(name, args):
    name = name.split("__")[-1]
    name = {"write": "fs_write", "read": "fs_read", "edit": "fs_edit",
            "grep": "fs_grep", "glob": "fs_glob", "pwsh": "bash"}.get(name, name)
    label = LABELS.get(name, ("", "Работаю на ПК", ()))[1]
    if name == "desktop_files":
        label = _FILE_LABELS.get(str(args.get("action")), label)
    return label


_HALLUCINATIONS = (
    "редактор субтитров", "корректор", "субтитры", "продолжение следует",
    "спасибо за просмотр", "подписывайтесь", "ставьте лайки",
)

def _detail(args: dict, *keys: str) -> str:
    for k in keys:
        v = str(args.get(k, "") or "").strip()
        if v:
            v = re.sub(r"^https?://(www\.)?", "", v)
            return v  # полностью: карточка команды переносит текст, не режет
    return ""


def _hallucination(text: str) -> bool:
    """Whisper на тишине любит дописывать титры и призывы — отсеиваем.
    Одно-двухбуквенный мусор («а», «н») — тоже, но «да» — законный ответ."""
    t = voice_control.normalized(text)
    if len(t) < 2 or t in _HALLUCINATIONS or re.match(
            r"^(?:редактор субтитров|субтитры (?:создавал|сделал|подготовил)|корректор [а-я]\b)", t):
        return True
    # невнятное мычание, распознанное как «ыыы ыы ыы» / «ааа аа» — не фраза:
    # состоит из одной-двух гласных, повторённых без единой согласной
    words = t.split()
    if len(words) >= 2 and all(
            re.fullmatch(r"[аоэуыиаеёюя]{1,4}|хм+|мм+|ух+|ах+", w) for w in words):
        return True
    return False


def _norm_words(s: str) -> str:
    return re.sub(r"[^\w ]", "", s.lower()).strip()


@dataclass
class _StoppedSearch:
    """Прерванный ход или поиск без результата в текущем диалоге."""
    memory: Memory
    generation: int
    request: str
    profile: tuple
    query: str = ""  # У завершившегося с ошибкой поиска уже есть запись в истории.
    followup: str = ""
    resumable: bool = True


_CONTINUE_SEARCH = re.compile(
    r"(?:(?:квазар|эра|да|давай|ну|пожалуйста) )*(?:продолжи|продолжай|продолжим|возобнови)"
    r"(?: поиск| искать)?(?: пожалуйста)?")


class VoiceLoop:
    """Один живой процесс Эры: микрофон → шлюзы → очередь ходов → мозг → речь.

    Явная машина состояний (VoiceState) вместо словарей-замыканий: рассинхрон
    «локальное состояние vs панель» виден сразу, каждое состояние задаётся
    ровно одной парой методов set/_ui_sync.
    """

    def __init__(self) -> None:
        self.cfg = config.load()
        self.events: queue.Queue = queue.Queue()  # "tap" | "text" | "toggle-listen"
        self._state_lock = threading.Lock()
        self._state = VoiceState.LOADING
        self.stop_rec = threading.Event()
        self._end_interrupt = threading.Event()
        self._control_epoch = 0
        self._record_generation = 0
        self._closing = threading.Event()
        self._dialog_lock = threading.Lock()  # ход и замена его клиента взаимоисключающие
        self._threads: list[threading.Thread] = []

        self.player = Player(speed=self.cfg["tts"].get("playback_speed", 1.0))
        self.player.track_playback = True
        self.speak_gen = 0  # tap во время речи: недосинтезированный звук отменяется
        self.spoken_last = ""  # последний озвученный текст — фильтр собственного эха
        self._speech_ended_at = 0.0
        self.stream_q: queue.Queue = queue.Queue()
        self.speak_lock = threading.Lock()  # синтез+постановка в очередь — по очереди
        self._play_lock = threading.Lock()  # отмена и постановка готового звука атомарны
        self.self_talking = threading.Event()  # Эра говорит: микрофон не слушает
        self._tts_busy = threading.Event()     # идёт синтез/постановка в плеер
        self.player.on_idle = self._on_player_idle  # всё прозвучало
        self.turns = TurnQueue()
        self.listen_paused = threading.Event()  # режим тишины: микрофон выключен
        phone_start = os.environ.pop("ERA_PHONE_START", "") == "1"
        if phone_start or self.cfg["audio"].get("start_muted", False):
            self.listen_paused.set()
        self.speech_enabled = not phone_start and bool(self.cfg["audio"].get("speak", True))
        self.speak_ref: dict = {}  # комментатору нужно уметь говорить
        self.ui_ref: dict = {}     # инструментам нужен чат: картинки в панель
        self._enrolled_gate = None  # один отпечаток на выбранный голос
        self._pending_enroll = None
        self._streaming_reply = False  # сейчас стримится финальный ответ:
        self._fallback_reported = False
        self._dialog_generation = 0
        self._file_focus = None
        self._read_target: tuple[Memory, int, str] | None = None
        self._stopped_search: _StoppedSearch | None = None
        # тап в этот момент обязан остановить и генерацию, а не только звук

    # ---------- состояние ----------
    def state(self) -> VoiceState:
        with self._state_lock:
            return self._state

    def set_state(self, s: VoiceState) -> None:
        with self._state_lock:
            self._state = s

    def _idle(self) -> None:
        paused = getattr(self, "listen_paused", None)
        state = VoiceState.PAUSED if paused and paused.is_set() else VoiceState.IDLE
        self.set_state(state)
        self.ui.set_state(state.value)

    def _finish_speaking(self) -> None:
        """Wake the command listener even on empty TTS output or a failed turn."""
        # The listener clears its event before checking self_talking. Publish
        # the state first, so a simultaneous clear cannot lose this wake-up.
        self.self_talking.clear()
        self._end_interrupt.set()

    def _stop_speech(self, *, expected_generation=None) -> bool:
        """Мгновенная тишина + сброс состояния речи.

        Player.stop() не вызывает on_idle (он отменяет дебаунс), поэтому
        self_talking нужно снимать здесь же — иначе _worker навсегда решит,
        что Эра ещё говорит, и микрофон не вернётся.
        """
        with self._play_lock:
            if expected_generation is not None and self.speak_gen != expected_generation:
                return False
            self._speech_ended_at = time.monotonic()
            self.speak_gen += 1
            self._finish_speaking()
            self.player.stop()
            self._tts_busy.clear()  # тап возвращает микрофон даже при незавершённом синтезе
        self._idle()
        return True

    def _invalidate_reply(self) -> None:
        """Новый ход или смена модели отменяют также ещё не звучавшую реплику."""
        with self._play_lock:
            self.speak_gen += 1
            if self.self_talking.is_set() or self.player.speaking():
                self._finish_speaking()
                self._speech_ended_at = time.monotonic()
                self.player.stop()
                self._tts_busy.clear()

    def _on_player_idle(self) -> None:
        """Плеер реально замолчал: вернуть микрофон и состояние IDLE.

        Раньше _worker ставил IDLE сразу, как только видел self_talking, —
        тап во время длинного ответа не останавливал звук (state уже IDLE).
        Теперь состояние снимает только плеер, после дебаунса тишины.
        """
        # Плеер опустел между предложениями стрима — это ещё не конец речи:
        # следующее предложение может синтезироваться прямо сейчас.
        if (self._tts_busy.is_set() or self._streaming_reply
                or not self.stream_q.empty() or self.player.speaking()):
            return
        if self.self_talking.is_set():
            self._speech_ended_at = time.monotonic()
        self._finish_speaking()
        if self.state() not in (VoiceState.THINKING, VoiceState.PAUSED,
                                VoiceState.LOADING):
            self._idle()
        pending, self._pending_enroll = self._pending_enroll, None
        if pending is not None and pending[0] is self.gate:
            threading.Thread(target=self._do_enroll, args=pending,
                             daemon=True, name="era-enroll").start()

    # ---------- сторож конца речи ----------
    def _watchdog_tick(self, silent_since: float | None) -> float | None:
        """Один взгляд на тракт: метка начала тишины или None, пока звук есть.

        Если self_talking стоит, а плеер молчит и синтеза нет дольше 3 с —
        «говорю» зависло (сбой машины состояний): снимаем, микрофон
        возвращается при любом варианте зависания, причина — в журнал.
        """
        if (not self.self_talking.is_set()
                or self.player.speaking() or self._tts_busy.is_set()):
            return None
        now = time.monotonic()
        if silent_since is None:
            return now  # тишина при «говорю» — начало отсчёта
        if now - silent_since < 3.0:
            return silent_since
        from era.tlog import log as tlog

        tlog("watchdog: речь зависла без звука — возвращаю микрофон")
        print("[watchdog] речь зависла без звука — возвращаю микрофон",
              flush=True)
        self._finish_speaking()
        if self.state() not in (VoiceState.THINKING, VoiceState.PAUSED,
                                VoiceState.LOADING):
            self._idle()
        return None

    def _speech_watchdog(self) -> None:
        silent_since = None
        while not self._closing.wait(0.5):
            try:
                silent_since = self._watchdog_tick(silent_since)
            except Exception:  # noqa: BLE001 — сторож не имеет права падать
                pass

    def _do_enroll(self, gate, pcm16) -> None:
        """ECAPA-отпечаток — только после того, как плеер замолчал.

        Прогон во время звучания отбирает ядра у вывода даже на GPU
        (препроцессинг/копирование), поэтому первый же сегмент начинал
        заикаться. Строим отпечаток в тишине; на CPU _embed режет потоки.
        """
        try:
            gate.enroll_pcm(pcm16)
            from era.tlog import log as tlog

            tlog("gate: отпечаток голоса построен после речи")
        except Exception as e:  # noqa: BLE001 — отпечаток не критичен для речи
            from era.tlog import log as tlog

            tlog(f"gate: отпечаток не построен: {e}")

    def _warm_gate(self) -> None:
        """Прогрев ECAPA — только когда плеер молчит.

        Раньше warmup стартовал одновременно с приветствием: загрузка энкодера
        и первый прогон отбирали ядра, и «В работе.» звучало с провалом.
        """
        if self._closing.wait(2.0):
            return
        while self.player.speaking() or self.self_talking.is_set():
            if self._closing.wait(0.25):
                return
        try:
            self.gate.warmup()
        except Exception as e:  # noqa: BLE001 — отпечаток не критичен
            print(f"[gate] прогрев не удался: {e}", flush=True)

    def _warm_stt(self) -> None:
        """Прогрев STT в фоне: первая фраза не должна ждать ни модель, ни
        инициализацию VAD и ядер ctranslate2 (первый вызов дороже вдвое)."""
        if not self.cfg["stt"].get("warmup", True) or self.listen_paused.is_set():
            return
        try:
            # Load the resampler and correlation routines outside playback.
            from scipy import signal  # noqa: F401
            from era.playback_tempo import warmup

            warmup()
        except ImportError:
            pass
        try:
            self.stt.warmup()
            import numpy as np

            self.stt.transcribe(np.zeros(16000, dtype=np.float32))
            print("[stt] модель распознавания готова", flush=True)
        except Exception as e:  # noqa: BLE001 — прогрев не рвёт запуск
            print(f"[stt] прогрев не удался: {e}", flush=True)

    # ---------- запуск ----------
    def run(self) -> int:
        try:
            return self._run()
        finally:
            self.shutdown()

    def _run(self) -> int:
        cfg = self.cfg
        ui = make_ui(
            cfg,
            on_tap=self.on_tap,
            on_text=self._queue_text,
            on_exit=self._quit,
            on_listen_toggle=self._queue_listen_toggle,
            on_stop=self._stop_from_panel,
            on_setting=lambda k, v: self._apply_setting(k, v),
            get_settings=self._setting_values,
        )
        self.ui = ui
        self.ui_ref["ui"] = ui
        if self.listen_paused.is_set() and hasattr(ui, "set_mic"):
            ui.set_mic(False)

        # Карточек инструментов достаточно для прогресса. Ремарки — только по выбору.
        if cfg["audio"].get("commentary", False):
            try:
                from era.commentary import Commentator

                self.commentator = Commentator(ui)
                self.commentator.start()
            except Exception as error:  # noqa: BLE001 — панель важнее ремарок
                print(f"[commentator] не запустился: {error}", flush=True)

        ui.set_state("loading")
        from era.maintenance import tidy_background

        tidy_background()  # кэши и журналы не растут вечно
        from era.audio_worker import AudioModel

        self.tts = AudioModel("tts", cfg["tts"],
                              timeout=float(cfg["audio"].get("tts_timeout_s", 30)))
        self.stt = AudioModel("stt", cfg["stt"],
                              timeout=float(cfg["audio"].get("stt_timeout_s", 30)))
        self.recorder = Recorder(
            device=cfg["audio"].get("input_device"),
            **{k: v for k, v in cfg["audio"].items()
               if k in ("silence_ms", "max_ms", "timeout_ms", "pre_ms",
                        "energy_threshold", "vad_enabled", "vad_threshold")},
        )
        self._interrupt_recorder = None
        memory = conversation_memory(cfg["brain"])
        self.memory = memory
        self._replay_history(memory, ui)
        self.brain = self._new_dialog(cfg)

        from pynput import keyboard

        hotkey = keyboard.GlobalHotKeys({
            "<ctrl>+<alt>+<space>": self.on_tap,
            "<ctrl>+<alt>+m": self._queue_listen_toggle,
        })
        hotkey.start()
        self.hotkey = hotkey

        self.gate = None
        if cfg["audio"].get("self_voice", True):
            from era.speaker import VoiceGate

            self.gate = VoiceGate(
                threshold=float(cfg["audio"].get("self_voice_threshold", 0.70)))
            threading.Thread(target=self._warm_gate, daemon=True,
                             name="era-gate-warmup").start()  # после приветствия

        # голос владельца: фразы других людей игнорируются (запись: --enroll-owner)
        self.owner_gate = None
        owner_required = bool(cfg["audio"].get("owner_voice", False))
        if owner_required and not self._load_owner():
            self.listen_paused.set()
            if hasattr(ui, "set_mic"):
                ui.set_mic(False)
            ui.log_err("Микрофон на паузе. Запиши голос через era --enroll-owner "
                       "или отключи настройку «Только мой голос».")

        # триггер «Эра»: без обращения фразы игнорируются; после ответа — окно
        aw = cfg["audio"]
        self.require_wake = bool(aw.get("wake_word", False))
        self.wake_re = voice_control.wake_pattern(aw, voice_profiles.assistant_name(cfg))
        self.followup_sec = float(aw.get("wake_followup_sec", 45))
        self.wake_last_reply = 0.0

        # живые настройки (окошко ⚙): читаются на каждой фразе, меняются на лету
        self.flags = {
            "wake": self.require_wake,
            "owner": owner_required,
            "bargein": bool(aw.get("bargein", aw.get("always_listen", True))),
        }
        self._FLAG_CFG = {"wake": "wake_word", "owner": "owner_voice",
                          "bargein": "bargein"}
        self.pool = ThreadPoolExecutor(max_workers=3, thread_name_prefix="era-turn")
        self.speak_ref["speak"] = self._comment_speak

        self._select_backend(backends.active())
        for name, target in (("stream-tts", self._stream_worker),
                             ("turns", self._turn_worker), ("worker", self._worker),
                             ("watchdog", self._speech_watchdog), ("starter", self._starter),
                             ("warm-stt", self._warm_stt)):
            thread = threading.Thread(target=target, daemon=True, name=f"era-{name}")
            self._threads.append(thread)
            thread.start()
        # фоновые задачи: прогресс и результат — голосом, когда Эра свободна
        from era.jobwatch import JobWatcher

        self.job_watcher = JobWatcher(self)
        self.job_watcher.start()
        # Телефон обращается к тому же диалогу. Сеть открывается только из панели Wi-Fi.
        from era.mobile.bridge import DesktopLink
        self.mobile_link = DesktopLink(self)
        self.mobile_link.start()

        # главный поток отдаётся панели; при нативном краше WebView2 — ретрай
        outcome = ui.run_mainloop()
        if outcome != "ok" and not self._closing.is_set():
            print("[ui] панель упала при старте — поднимаю окно заново", flush=True)
            outcome = ui.run_mainloop()
        if outcome != "ok" and not self._closing.is_set():
            print("[ui] webview не поднимается — перехожу в простую панель", flush=True)
            from era.overlay_tk import Overlay

            self.ui = Overlay(on_tap=self.on_tap,
                              on_text=self._queue_text,
                              on_exit=self._quit)
            self.ui_ref["ui"] = self.ui  # инструменты шлют картинки в живую панель
            self.ui.log_hint("простая панель")
            self.ui.run_mainloop()
        return 0

    def _quit(self) -> None:
        self.shutdown()

    @staticmethod
    def _replay_history(memory: Memory, ui) -> None:
        """Последние ходы прошлого сеанса — в ленту панели: после перезапуска
        видно, о чём говорили, а не пустой экран. События ждут готовности окна
        в очереди _pump, порядок сохраняется."""
        try:
            turns = memory.recent_history(limit=4)
        except Exception:  # noqa: BLE001 — история не критична
            return
        if not turns:
            return
        try:
            ui.log_sys("⋯ недавний разговор")
            for t in turns:
                text = re.sub(r"\s*\[СИСТЕМА:[^\]]*\]", "",
                              str(t.get("content", ""))).strip()
                if not text:
                    continue
                if t.get("role") == "user":
                    ui.log_user(text)
                else:
                    ui.log_era(text)
        except Exception:  # noqa: BLE001
            pass

    def _discard_waiting(self, *, close=False) -> bool:
        if not isinstance(self.turns, TurnQueue):
            return self.turns.close() if close else self.turns.cancel_pending()
        removed = self.turns.drain(close=close)
        for ident, item in removed:
            if not isinstance(item, tuple):
                continue
            if len(item) > 5 and item[5] == ident:
                from era.mobile import bridge
                bridge.finished(ident, "cancelled")
            elif len(item) > 4 and item[4] is not None:
                turn = item[4]
                turn.cancelled.set()
                if not turn.future.done():
                    turn.done()
        return bool(removed)

    def shutdown(self) -> None:
        if self._closing.is_set():
            return
        self._closing.set()
        self.stop_rec.set()
        self.speak_gen += 1
        self._finish_speaking()
        self._discard_waiting(close=True)
        self.events.put("quit")
        self.stream_q.put(None)
        for name, method in (("mobile_link", "stop"), ("job_watcher", "stop"), ("hotkey", "stop"),
                             ("commentator", "stop"),
                             ("brain", "shutdown"), ("player", "close"),
                             ("stt", "close"), ("tts", "close"), ("ui", "close")):
            resource = getattr(self, name, None)
            if resource is not None:
                try:
                    getattr(resource, method)()
                except Exception as error:
                    self._report_fault(f"shutdown.{name}", error, notify=False)
        pool = getattr(self, "pool", None)
        if pool is not None:
            pool.shutdown(wait=False, cancel_futures=True)
        deadline = time.monotonic() + 2
        for thread in self._threads:
            if thread is not threading.current_thread():
                thread.join(timeout=max(0, deadline - time.monotonic()))

    def _report_fault(self, stage: str, error: Exception, *, notify=True) -> None:
        from era.tlog import event

        event("fault", stage=stage, error=f"{type(error).__name__}: {error}",
              traceback=traceback.format_exc()[-6000:])
        print(f"[{stage}] {type(error).__name__}: {error}", flush=True)
        if notify:
            try:
                self.ui.log_hint("Сбой компонента. Восстанавливаю; текстовый ввод доступен.")
            except Exception:
                pass

    def _queue_text(self, text: str, attachment=None) -> None:
        """Ввод с клавиатуры не ждёт записи, распознавания или прогрева речи."""
        self.handle(text, attachment)

    def _queue_listen_toggle(self) -> None:
        """Кнопка паузы должна работать и во время непрерывной записи."""
        self._set_mic(self.listen_paused.is_set())

    def _set_mic(self, enabled: bool) -> None:
        if enabled and self.flags["owner"] and self.owner_gate is None and not self._load_owner():
            self.ui.log_hint("сначала запиши голос · era --enroll-owner")
            return
        if enabled:
            self.listen_paused.clear()
        else:
            self.listen_paused.set()
            self._end_interrupt.set()
            self._record_generation += 1
            self.stop_rec.set()
        if not self.self_talking.is_set() and not self._streaming_reply:
            self._idle()
        if hasattr(self.ui, "set_mic"):
            self.ui.set_mic(enabled)
        self.ui.log_hint("слушаю" if enabled else "тишина · Ctrl+Alt+M")

    def _stop_from_panel(self) -> int:
        link_id, links = getattr(self, "_turn_jobs", ("", None))
        if links and isinstance(self.turns, TurnQueue):
            speech, source = getattr(self, "_speech_target", (None, ""))
            active = self.turns.busy() and self.turns.target() == link_id
            playing = (speech == self.speak_gen and source == link_id
                       and (self.self_talking.is_set() or self.player.speaking() or self._tts_busy.is_set()))
            if not active and not playing:
                links = None
        self._record_generation += 1
        self.stop_rec.set()
        self._stop_speech()
        if self._streaming_reply or self.brain.task_active():
            self.brain.cancel_active_task()
        if links:
            try:
                return voice_control.cancel_linked(links)
            except Exception as exc:
                self._report_fault("stop", exc, notify=False)
                return -1
        return 0

    def on_tap(self) -> None:  # зовётся из потока pynput и из оверлея
        s = self.state()
        print(f"[tap] state={s.value}", flush=True)
        if s == VoiceState.SPEAKING:
            self._stop_speech()      # тишина + снять self_talking (on_idle не придёт)
            if self._streaming_reply:
                # ответ сейчас генерируется: молча жечь GPU дальше незачем,
                # иначе новая фраза ждала бы хвост старого ответа
                self.brain.cancel_active_task()
            self.events.put("tap")   # и слушаем новую команду
        elif s == VoiceState.LISTENING:
            self._invalidate_reply()
            self.stop_rec.set()      # закончить запись раньше тишины
        else:
            self._invalidate_reply()
            self.brain.cancel_active_task()
            self.events.put("tap")

    # ---------- настройки на лету ----------
    def _load_owner(self) -> bool:
        from era.speaker import OwnerVoice

        try:
            gate = OwnerVoice(threshold=float(
                self.cfg["audio"].get("owner_voice_threshold", 0.60)))
            if gate.load():
                self.owner_gate = gate
                return True
        except Exception as error:
            self._report_fault("owner.load", error, notify=False)
        return False

    def _apply_setting(self, key: str, val) -> str:
        """Переключатель из окошка настроек: применить сразу и записать в config."""

        def as_bool(v):
            return v is True or v == "true" or v == 1

        if key == "clear_dialog":
            if not as_bool(val):
                return "отменено"
            self._dialog_generation += 1
            self._file_focus = None
            self._read_target = None
            self._stopped_search = None
            self._record_generation = getattr(self, "_record_generation", 0) + 1
            if hasattr(self, "stop_rec"):
                self.stop_rec.set()
            self._discard_waiting()
            self.brain.cancel_active_task()
            if hasattr(self, "player"):
                self._stop_speech()
            self.memory.clear_dialog_history()
            self.brain.clear_dialog()
            self.ui.clear_dialog()
            return "ок"
        if key == "mic":
            self._set_mic(as_bool(val))
            if as_bool(val) and self.listen_paused.is_set():
                return "Голос не записан. Сначала выполни era --enroll-owner."
        elif key in self._FLAG_CFG:
            enabled = as_bool(val)
            if key == "owner" and enabled and not self._load_owner():
                return "Голос не записан. Сначала выполни era --enroll-owner."
            config.save_values({f"audio.{self._FLAG_CFG[key]}": enabled})
            self.flags[key] = enabled
            if key == "bargein" and not enabled:
                self._end_interrupt.set()
        elif key == "speak":
            config.save_values({"audio.speak": as_bool(val)})
            self.speech_enabled = as_bool(val)
            if not self.speech_enabled:
                self._stop_speech()
        elif key == "stream":
            section = "model_api" if self.cfg["brain"].get("backend") == "api" else "brain"
            config.save_values({section + ".stream": as_bool(val)})
            self.brain.stream = as_bool(val)
        elif key == "voice_profile":
            from era.voice_profiles import PROFILES

            profile = PROFILES.get(str(val))
            if not profile:
                return "Нет такого голоса"
            updated = profile.settings(str(val))
            config.save_values({f"tts.{k}": v for k, v in updated.items()})
            changed = any(self.cfg["tts"].get(k) != v for k, v in updated.items())
            self.cfg["tts"].update(updated)
            self.wake_re = voice_control.wake_pattern(self.cfg.get("audio", {}),
                                                      voice_profiles.assistant_name(self.cfg))
            if changed and hasattr(self, "_play_lock"):
                self._invalidate_reply()
            if hasattr(self, "tts"):
                self.tts.voice_profile = str(val)
            if changed and getattr(self, "gate", None) is not None:
                from era.speaker import VoiceGate

                # Старая реплика и фоновый расчёт отпечатка остаются у прежнего фильтра.
                self.gate = VoiceGate(threshold=self.gate.threshold)
        elif key == "speed":
            try:
                speed = max(0.5, min(2.0, float(val)))
            except (TypeError, ValueError):
                return "плохое значение скорости"
            config.save_values({"tts.playback_speed": speed})
            self.cfg["tts"]["playback_speed"] = speed
            self.player.speed = speed
        elif key == "theme":
            name = str(val)
            if name not in ("copper", "emerald", "ice"):
                return "нет такой темы"
            config.save_values({"ui.theme": name})
            self.ui.set_theme(name)
        elif key == "backend":
            return self._select_backend(str(val))
        elif key == "model_api":
            return self._select_backend("api", val)
        else:
            return "неизвестная настройка"
        return "ок"

    def _new_dialog(self, cfg):
        from era.dsh_direct import DshConversation

        conversation = DshConversation(cfg, memory=self.memory, desktop=True,
                                       ui_getter=lambda: self.ui)
        conversation.start_keepalive()
        conversation.warmup()
        return conversation

    def _select_backend(self, name: str, api_payload: dict | None = None, *, phone=None) -> str:
        """Не менять адрес посреди ответа. Новые сообщения дождутся загрузки."""
        if name not in backends.available_profiles(self.cfg["brain"]):
            return "нет такой модели"
        if name == "api":
            try:
                model_api.settings(api_payload if api_payload is not None else model_api.public())
            except model_api.ApiError as exc:
                return str(exc)
        if not self._dialog_lock.acquire(blocking=False):
            return "Дождитесь окончания ответа или загрузки модели"
        turns = getattr(self, "turns", None)
        if (turns and (phone is not None or "api" in (name, self.cfg["brain"].get("backend")))
                and (turns.busy() or turns.pending() is not None)):
            self._dialog_lock.release()
            return "Дождитесь завершения сообщений в диалоге."
        try:
            from era.jobqueue import dispatch_lock

            with dispatch_lock:
                if phone is not None:
                    from era.mobile import models

                    desktop = dict(models=models.snapshot(self), in_call=self._on_phone(),
                                   state=self.state().value, busy=self._closing.is_set())
                    if models.validate(desktop, phone) != name or api_payload is not None:
                        raise ValueError("Изменился выбор профиля")
                if api_payload is not None:
                    model_api.save(api_payload)
                backends.announce(name)
                self._model_selection = dict(id=name, version=uuid.uuid4().hex, phase="loading",
                                             started=time.monotonic())
        except Exception as exc:
            self._dialog_lock.release()
            if phone is not None:
                return "Не удалось сменить модель. Обнови экран."
            return str(exc) if isinstance(exc, model_api.ApiError) else "Не удалось сохранить подключение API."
        try:
            if hasattr(self, "_play_lock"):
                self._invalidate_reply()
            if name != backends.active():
                config.save_values({"brain.backend": name})
            threading.Thread(target=self._load_backend_async, args=(phone is not None,),
                             name="era-backend", daemon=True).start()
        except Exception as exc:
            message = f"Не удалось выбрать модель: {exc}"
            try:
                self._model_selection = dict(self._model_selection, id=self.cfg["brain"].get("backend"),
                                             phase="failed")
                backends.finish(message)
            finally:
                self._dialog_lock.release()
            return "Не удалось сохранить выбор модели на ПК." if phone is not None else message
        return "ок"

    def _load_backend_async(self, from_phone=False) -> None:
        try:
            self._load_backend(from_phone=from_phone)
        finally:
            self._dialog_lock.release()

    def _load_backend(self, *, from_phone=False) -> None:
        error = None
        previous = self.cfg["brain"].get("backend")
        requested = None
        restored = None
        try:
            requested = backends.active()
            if getattr(self, "_model_selection", {}).get("phase") != "loading":
                self._model_selection = dict(id=requested, version=uuid.uuid4().hex, phase="loading",
                                             started=time.monotonic())
            error = self._prepare_model()
        except Exception as exc:
            error = f"Не удалось загрузить модель: {exc}"
            if not self._closing.is_set():
                self.ui.log_hint(error)
                self._report_fault("brain.start", exc, notify=False)
        finally:
            # A failed phone switch must leave the previous local dialogue usable.
            # Never turn an API provider back on in the background.
            if (error and requested and previous and previous != requested
                    and "api" not in (previous, requested)
                    and (from_phone or any(backends.is_basalt({"backend": key}) for key in (previous, requested)))
                    and not self._closing.is_set()):
                try:
                    from era.mobile import models
                    if (backends.active() == requested
                            and (not from_phone or any(row["id"] == previous for row in models.choices()))):
                        restored = dict(id=requested, message=models.issue(error))
                        config.save_values({"brain.backend": previous})
                        backends.restoring(previous)
                        self._model_selection = dict(self._model_selection, id=previous, restoring=True)
                        title = backends.profile(previous)["title"]
                        self.ui.log_hint(f"{error} Возвращаю {title}.")
                        error = self._prepare_model()
                except Exception as exc:
                    error = f"{error} Не удалось вернуть предыдущую модель: {exc}"
            selection = getattr(self, "_model_selection", {})
            state = dict(id=selection.get("id", previous), version=selection.get("version"),
                         phase="failed" if error else "ready")
            if restored and not error:
                state["restored"] = restored
            self._model_selection = state
            backends.finish(error)

    def _setting_values(self) -> dict:
        from era import voice_profiles

        selected = backends.active()
        brain = self.brain
        model = ""
        if not backends.busy() and not backends.error() and self.cfg["brain"]["backend"] == selected:
            try:
                model = brain._active_model() or ""
            except Exception:  # noqa: BLE001
                pass
        # Опрос старого сервера мог вернуться уже после смены клиента.
        busy, error = backends.busy(), backends.error()
        if brain is not self.brain or busy or error:
            model = ""
            selected = backends.active()
        elif model and not backends.matches_model(self.cfg["brain"], model):
            error = f"Сервер сообщает другую модель: {model}"
            model = ""
        return {"mic": not self.listen_paused.is_set(), **self.flags,
                "assistant_name": voice_profiles.assistant_name(self.cfg),
                "speak": self.speech_enabled,
                "voice_profile": voice_profiles.current(self.cfg.get("tts", {})),
                "voice_profiles": voice_profiles.choices(),
                "stream": self.brain.stream, "speed": self.player.speed,
                "theme": self.cfg.get("ui", {}).get("theme", "ice"),
                "model": model, "model_name": model if selected == "api" else model.replace("\\", "/").split("/")[-1],
                "api_config": model_api.public(),
                "engine": backends.profile(selected)["engine"],
                "job_engine": self.cfg.get("agent", {}).get("backend", "native"),
                "dialog_engine": "native" if getattr(self.brain, "_legacy", None)
                                 else getattr(self.brain, "engine", "native"),
                "backend": selected, "backends": backends.choices(),
                "backend_busy": busy, "backend_error": error}

    # ---------- триггер «Эра» ----------
    def _wake_clean(self, text: str) -> str | None:
        """None — триггера нет, пропустить; '' — только имя; иначе фраза без «Эра»."""
        if not self.flags["wake"]:
            return text
        m = self.wake_re.match(text)
        if m:
            return text[m.end():].strip()
        if self.wake_last_reply and time.monotonic() - self.wake_last_reply < self.followup_sec:
            self.wake_last_reply = time.monotonic()  # диалог продолжается
            return text
        return None

    # ---------- речь ----------
    def _enroll_fingerprint(self, audio, gate) -> None:
        """Поставить отпечаток голоса Эры в очередь один раз на выбранный тембр.

        Голос TTS стабилен (seed закреплён), перестраивать его на каждом
        предложении не нужно: каждый ECAPA-прогон в тракте речи — это ядра,
        отнятые у синтеза (заикание). Сам прогон делается в _do_enroll уже
        после того, как плеер замолчал, а не во время первого предложения.
        """
        if gate is None or gate is not self.gate or gate is self._enrolled_gate:
            return
        import numpy as np

        src = self.tts.sample_rate
        n = max(1, int(len(audio) * 16000 / src))
        pcm = np.interp(
            np.linspace(0, len(audio) - 1, n),
            np.arange(len(audio)), audio).astype(np.float32)
        self._enrolled_gate = gate
        self._pending_enroll = (gate, pcm)

    def speak(self, text: str, *, show: bool = True) -> None:
        """Озвучить фразу. show=False — текст уже виден в панели (например,
        ответ пришёл в markdown-пузырь через on_raw): не дублируем его
        обычным пузырём."""
        closing = getattr(self, "_closing", None)
        if closing is not None and closing.is_set():
            return
        if not self.speech_enabled:
            if show:
                self.ui.log_era(text)
            return
        my_gen = self.speak_gen  # перебивание во время синтеза отменяет озвучку
        if not show:
            from era.speech_reply import brief_reply

            text = brief_reply(text, {}, use_model=False)
            if not text:
                return
        with self.speak_lock:  # ответы задач звучат строго по очереди
            if self.speak_gen != my_gen:
                return
            self._tts_busy.set()
            try:
                self.self_talking.set()
                self.stop_rec.set()
                self.set_state(VoiceState.SPEAKING)
                if show:
                    self.ui.log_era(text)
                self.ui.burst()  # волна орба вздрагивает на новом предложении
                self.ui.set_state("speaking")
                t0 = time.perf_counter()
                gate = getattr(self, "gate", None)
                audio = self.tts.speech(text)
                from era.tlog import log as tlog

                tlog(f"tts: синтез {time.perf_counter() - t0:.2f}с · "
                     f"{len(audio) / self.tts.sample_rate:.1f}с звука · «{text[:48]}»")
                if self.speak_gen != my_gen:
                    self._finish_speaking()  # перебито — синтез был зря
                    if self.state() not in (VoiceState.THINKING, VoiceState.PAUSED):
                        self._idle()
                    return
                if audio.size == 0:
                    self._finish_speaking()
                    if self.state() not in (VoiceState.THINKING, VoiceState.PAUSED):
                        self._idle()
                    return
                self._enroll_fingerprint(audio, gate)
                with self._play_lock:
                    if self.speak_gen != my_gen or self._closing.is_set():
                        return
                    self.spoken_last = text
                    done = self.player.enqueue(audio, self.tts.sample_rate, wait_output=True)
                done.wait()
                if self.speak_gen != my_gen:
                    return
                if self.stream_q.empty():
                    # фраза отзвучала, стрим-очередь пуста: снять «говорю» сразу.
                    # Подсказка («Я услышала…») во время долгой паузы хода
                    # оставляла self_talking включённым минутами — микрофон
                    # возвращал только сторож («речь зависла без звука»).
                    self._speech_ended_at = time.monotonic()
                    self._finish_speaking()
                    if self.state() not in (VoiceState.THINKING, VoiceState.PAUSED):
                        self._idle()
                # self_talking снимает on_idle после дебаунса тишины: иначе тап
                # в хвосте ответа видел IDLE и не останавливал звук
            except Exception:
                # сбой синтеза не должен оставлять микрофон выключенным навсегда
                self._finish_speaking()
                if self.state() not in (VoiceState.THINKING, VoiceState.PAUSED):
                    self._idle()
                raise
            finally:
                self._tts_busy.clear()

    def _comment_speak(self, text: str) -> None:
        """Голос комментатора: не перебивает того, кто сейчас записывает фразу."""
        if self.state() == VoiceState.LISTENING or self._on_phone():
            return
        self.speak(text)

    def _stream_worker(self) -> None:
        """Краткий ответ или чтение по запросу, без блокировки интерфейса."""
        from era.speech_reply import brief_reply, reading_chunks, reading_text
        from era.tlog import event

        while True:
            item = self.stream_q.get()
            if item is None:
                self.stream_q.task_done()
                return
            synthesizing = False
            try:
                my_gen, reply = item[:2]
                mode = item[2] if len(item) > 2 else "brief"

                def cancelled():
                    return (self.speak_gen != my_gen or self._closing.is_set()
                            or not self.speech_enabled)

                if cancelled():
                    continue
                brain = dict(self.cfg["brain"])
                server = getattr(self.brain, "server", self.brain)
                brain["model"] = getattr(server, "_active_id", None) or brain.get("model")
                if mode == "brief":
                    text = brief_reply(reply, brain, cancelled, use_model=self.cfg["tts"].get("brief", True))
                else:
                    text = reading_text(reply, mode)
                if not text or cancelled():
                    continue
                chunks = list(reading_chunks(text)) if mode != "brief" else [text]
                event("tts.plan", generation=my_gen, mode=mode, reply_chars=len(reply),
                      spoken_chars=len(text), paragraphs=text.count("\n\n") + 1, chunks=len(chunks))
                with self.speak_lock:
                    with self._play_lock:
                        if cancelled():
                            continue
                        # Пока готовился короткий ответ, человек мог начать новую фразу.
                        # Не выдёргивать у него микрофон посреди записи.
                        last_voice = getattr(getattr(self, "recorder", None), "last_voice_at", 0)
                        if (last_voice > getattr(self, "wake_last_reply", 0)
                                and time.monotonic() - last_voice < 1.0):
                            continue
                        synthesizing = True
                        self._tts_busy.set()
                        self.self_talking.set()
                        self.stop_rec.set()
                        self.set_state(VoiceState.SPEAKING)
                    self.ui.set_state("speaking")
                    self.ui.burst()  # волна орба вздрагивает
                    previous = None
                    queued = 0
                    for index, part in enumerate(chunks, 1):
                        if cancelled():
                            break
                        gate = getattr(self, "gate", None)
                        t0 = time.perf_counter()
                        audio = self.tts.speech(part)
                        dt = time.perf_counter() - t0
                        if cancelled():
                            break
                        if not audio.size:
                            event("tts.empty", generation=my_gen, chunk=index)
                            continue
                        self._enroll_fingerprint(audio, gate)
                        # Synthesize ahead while the previous chunk plays. Keep at
                        # most one prepared chunk ahead and never wait under the lock.
                        if previous is not None:
                            while not cancelled() and not previous.wait(.05):
                                pass
                        with self._play_lock:
                            if cancelled():
                                break
                            self.spoken_last = part
                            if index < len(chunks):
                                previous = self.player.enqueue(audio, self.tts.sample_rate, wait_output=False)
                            else:
                                self.player.play(audio, sr=self.tts.sample_rate, block=False)
                            queued += 1
                        event("tts.queued", generation=my_gen, chunk=index, chars=len(part),
                              synthesis_s=round(dt, 3), audio_s=round(len(audio)/self.tts.sample_rate, 3))
                    if cancelled():
                        event("tts.cancelled", generation=my_gen, queued=queued)
                    elif not queued:
                        self._finish_speaking()
                        self._idle()
            except Exception as e:  # noqa: BLE001 — поток живёт всегда
                print(f"[stream-tts] сбой озвучки: {e}", flush=True)
                self._report_fault("tts", e)
                if synthesizing and self.speak_gen == my_gen:
                    self._finish_speaking()
                    self._idle()
            finally:
                if synthesizing:
                    self._tts_busy.clear()
                self.stream_q.task_done()

    def _can_interrupt(self):
        return (getattr(self, "flags", {}).get("bargein", False)
                and not self.listen_paused.is_set() and not self._closing.is_set()
                and (not self.flags.get("owner") or self.owner_gate is not None))

    def _listen_interrupt(self):
        """Only the microphone worker opens the input, also while TTS is playing."""
        if self._interrupt_recorder is None:
            audio = self.cfg["audio"]
            self._interrupt_recorder = Recorder(
                device=audio.get("input_device"), silence_ms=460, max_ms=2300,
                min_speech_ms=180, pre_ms=audio.get("pre_ms", 300),
                **{key: audio[key] for key in ("energy_threshold", "vad_threshold", "vad_enabled")
                   if key in audio})
        epoch, generation = self._record_generation, self.speak_gen
        self._end_interrupt.clear()
        if (not self._can_interrupt() or not self.self_talking.is_set()
                or epoch != self._record_generation or generation != self.speak_gen):
            return

        def inspect_window(sample):
            if epoch != self._record_generation or generation != self.speak_gen:
                return True
            return self._handle_interruption(sample, generation, epoch)

        # Never cycle the input at a recognition boundary: some Windows
        # drivers also suspend playback when their input stream is reopened.
        recorder = self._interrupt_recorder
        if hasattr(type(recorder), "record_windows"):
            recorder.record_windows(self._end_interrupt, inspect_window)
        else:
            # Legacy recorders expose only single-phrase capture.
            sample = recorder.record(self._end_interrupt, timeout_ms=None)
            if sample is not None:
                inspect_window(sample)

    def _handle_interruption(self, sample, generation, epoch):
        """Recognize control phrases only, including on a CPU-only system."""
        def valid():
            return (self._can_interrupt() and generation == self.speak_gen
                    and epoch == self._record_generation)

        if not valid():
            return False
        audio = voice_control.remove_playback(sample, getattr(self.player, "playback_reference", None))
        if audio is None or not valid():
            return False
        text = self.stt.transcribe(audio)
        kind = voice_control.command(text)
        if not kind or not valid():
            return False
        if (self.flags.get("wake") and kind in ("all", "background")
                and not self.wake_re.match(text)):
            return False
        # The assistant may itself read a command aloud. A short speaker
        # embedding is unreliable, so also compare against the playback text.
        if ((self.player.speaking() or time.monotonic() - self._speech_ended_at <= .9)
                and self._spoken_command(text)):
            return False
        gate = self.gate
        if gate is not None and gate.ready:
            sim = gate.similarity(audio)
            if sim is not None and sim >= gate.threshold:
                return False
        if self.flags.get("owner"):
            owner = self.owner_gate
            sim = owner.similarity(audio) if owner is not None else None
            if sim is None or not np.isfinite(sim) or sim < owner.threshold:
                return False
        if not valid():
            return False
        self._control(kind)
        return True

    def _spoken_command(self, text):
        target = voice_control.normalized(text)
        return bool(target and f" {target} " in f" {voice_control.normalized(self.spoken_last)} ")

    def _control(self, kind):
        """Stop sound immediately. Never submit this command to the model."""
        if kind == "quiet":
            self._stop_speech()
            self.ui.log_hint("Озвучка остановлена")
            return
        current = self._streaming_reply or self.brain.task_active() or self.turns.busy()
        pending = self.turns.pending() is not None
        sounding = self.self_talking.is_set() or self.player.speaking() or self._tts_busy.is_set()
        linked = 0
        if kind != "background":
            self._control_epoch += 1
            self._discard_waiting()
            linked = self._stop_from_panel()
        if kind == "current" and (current or pending or sounding):
            if linked:
                self.ui.log_hint(f"Останавливаю связанные задачи · {linked}" if linked > 0
                                 else "Проверь в очереди, остановлена ли связанная работа.")
            else:
                self.ui.log_hint("Останавливаю текущий запрос" if current or pending else "Озвучка остановлена")
            return
        try:
            from era import jobs
            result = voice_control.cancel_work(jobs.store(), kind)
            self.ui.log_hint(result)
        except Exception as error:
            self.ui.log_err("Не удалось подтвердить остановку фоновой работы. Проверь «Задачи».")
            self._report_fault("stop", error, notify=False)

    def _save_phrase(self, audio, phrase_id: str) -> None:
        """Каждая фраза — wav в data/cache/phrases (последние 25): потерянную
        или искажённую речь можно послушать и понять, что услышала модель."""
        try:
            import soundfile as sf
            from pathlib import Path

            from era import config

            folder = Path(config.DATA_DIR) / "cache" / "phrases"
            folder.mkdir(parents=True, exist_ok=True)
            sf.write(folder / f"{time.strftime('%d%H%M%S')}-{phrase_id}.wav",
                     np.asarray(audio, dtype=np.float32), 16000)
            saved = sorted(folder.glob("*.wav"))
            for stale in saved[:-25]:
                try:
                    stale.unlink()
                except OSError:
                    pass
        except Exception:  # noqa: BLE001 — архив фраз не рвёт прослушивание
            pass

    def _echo_of_self(self, text: str, captured_at: float | None = None) -> bool:
        """Микрофон подхватывает хвост собственного ответа из гарнитуры/колонок."""
        # Короткие уточнения законны, даже если эти слова были в ответе.
        if len(text.split()) < 4 or not self.spoken_last:
            return False
        captured_at = time.monotonic() if captured_at is None else captured_at
        ended_at = getattr(self, "_speech_ended_at", 0.0)
        if not ended_at or not -0.3 <= captured_at - ended_at <= 1.5:
            return False
        from era.spoken import prepare

        # GigaAM-v4 возвращает цифры и сокращения, TTS произносит их словами.
        a, b = _norm_words(prepare(text)), _norm_words(prepare(self.spoken_last))
        if len(a.split()) < 4:
            return False
        return f" {a} " in f" {b} "

    # ---------- прогресс инструментов в панели ----------
    def _progress(self, name: str, args: dict, done, cid: str | None = None,
                  dur: float = 0.0) -> None:
        """Карточка инструмента. done: False — старт; дальше статус:
        "ok" (или True) успех, "err" сбой, "skip" не показали (ход прерван)."""
        name = re.sub(r"^mcp__era_(?:core|extra|video)__", "", name)
        name = {"write": "fs_write", "read": "fs_read", "edit": "fs_edit",
                "grep": "fs_grep", "glob": "fs_glob", "pwsh": "bash"}.get(name, name)
        if "file_path" in args and "path" not in args:
            args = dict(args, path=args["file_path"])
        if done is False:
            from era import safety
            args = safety.log_args(name, args)
            print(f"[tool] {name}: {str(args)[:400]}", flush=True)
            icon, _, keys = LABELS.get(name, ("gear", name, ()))
            verb = _tool_label(name, args)
            self.ui.set_state("thinking")
            # глагол и аргумент — раздельно: карточка в панели покажет аргумент целиком
            self.ui.log_tool(verb, icon=icon, detail=_detail(args, *keys), cid=cid)
            self._comment("tool_start", name=name, label=verb, cid=cid)
            return
        status = done if isinstance(done, str) else "ok"
        print(f"[tool] {name} {status} за {dur:.1f} с", flush=True)
        self.ui.tool_done(cid=cid, status=status, dur=dur)
        self._comment("tool_end", cid=cid)

    def _close_tool_cards(self) -> None:
        """Сбойный ход не должен оставлять в панели «работающие» карточки."""
        try:
            self.ui.tools_finish_all()
        except Exception:  # noqa: BLE001
            pass

    def _comment(self, kind: str, **kw) -> None:
        """Событие боковому комментатору (если он запущен). Ремарки — только
        в панель: память/контекст мозга их не видят."""
        try:
            commentator = getattr(self, "commentator", None)
            if commentator is not None:
                commentator.observe(kind, **kw)
        except Exception:  # noqa: BLE001
            pass

    # ---------- ходы ----------
    def _observe_code_error(self, error: BaseException) -> None:
        """Диагностика повторяемого кодового сбоя: предложение правки — в журнал,
        рабочий код не меняется и Эра не перезапускается."""
        try:
            from era.selfrepair import observe_exception

            if observe_exception(error, traceback.format_exc()):
                self.ui.log_hint("проверяю сбой кода")
        except Exception as repair_error:  # noqa: BLE001 — голосовой цикл живёт дальше
            print(f"[selfrepair] недоступна: {repair_error}", flush=True)

    @staticmethod
    def _local_read_request(text, attachments):
        from era.speech_reply import inline_reading, replay_requested

        if attachments:
            return None
        if body := inline_reading(text):
            return "inline", body
        if replay_requested(text):
            return "previous", ""
        return None

    def _read_local(self, request, generation, epoch, speech_generation, phone=None):
        """Чтение уже имеющегося текста не создаёт новый ответ и не меняет историю."""
        from era.tlog import event

        source, body = request
        if source == "previous":
            target = self._read_target
            if target and target[0] is self.memory and target[1] == generation:
                body = target[2]
            else:
                body = self.memory.last_reply()
        if (self._closing.is_set() or self._turn_stopped() or epoch != self._control_epoch
                or generation != self._dialog_generation or self.speak_gen != speech_generation):
            return
        self.wake_last_reply = time.monotonic()
        self._idle()
        if not self.speech_enabled and phone is None:
            self.ui.log_era("Озвучка выключена. Включи её в настройках, чтобы послушать текст.")
            return
        if not body:
            body = "В этом чате ещё нет ответа для чтения. Пришли текст."
            self.ui.log_era(body)
            source = "missing"
        else:
            self._read_target = self.memory, generation, body
            if hasattr(self.ui, "log_hint"):
                self.ui.log_hint("Читаю предыдущий ответ целиком" if source == "previous" else "Читаю текст")
        event("tts.source", generation=speech_generation, source=source, chars=len(body))
        if phone is not None:
            phone.reply(body, "verbatim")
        else:
            self.stream_q.put((speech_generation, body, "verbatim"))

    def _turn_worker(self) -> None:
        from era import runtime
        from era.reasoning import live_dialog

        while not self._closing.is_set():
            item = self.turns.take()
            if item is None:
                return
            text, atts, generation, *epoch = item
            phone = epoch[1] if len(epoch) > 1 else None
            request_id = epoch[2] if len(epoch) > 2 else None
            follow_version = epoch[3] if len(epoch) > 3 else ""
            outcome = None
            self._phone_turn = phone
            live_token = live_dialog.set(phone is not None)
            linked = runtime.TurnJobs(mobile=phone is not None or bool(request_id))
            jobs_token = runtime.turn_jobs.set(linked)
            self._turn_jobs = (self.turns.target() if isinstance(self.turns, TurnQueue) else "", linked)
            if phone is not None:
                phone.linked_jobs = linked
            def stopped():
                return (generation != self._dialog_generation or self._closing.is_set()
                        or self._turn_stopped()
                        or (phone is not None and not phone.valid())
                        or (epoch and epoch[0] != self._control_epoch))
            try:
                with self._dialog_lock:
                    if stopped():
                        continue
                    if follow_version:
                        from era.mobile import bridge
                        selection = getattr(self, "_model_selection", {})
                        if (not request_id or selection.get("phase") != "ready"
                                or selection.get("version") != follow_version
                                or selection.get("id") != self.cfg["brain"].get("backend")
                                or selection.get("id") == "api" or backends.active() != selection.get("id")
                                or not bridge.claim_follow(request_id)):
                            outcome = "rejected"
                            continue
                        try:
                            self.ui.log_user(text, atts)
                        except Exception:
                            pass
                    # После неудачной загрузки новый запрос повторяет подключение.
                    # Сохранённый профиль и старый клиент могут ещё различаться.
                    name = backends.active()
                    if (self.cfg["brain"]["backend"] == name and backends.error()
                            and self._local_read_request(text, atts)):
                        # Повтор не требует запуска сервера. При смене профиля
                        # сначала обязательно переключаем и историю диалога.
                        outcome = self._turn(text, atts, *epoch[:3])
                        continue
                    if backends.error() or self.cfg["brain"]["backend"] != name:
                        backends.announce(name)
                        self._load_backend()
                    if error := backends.error():
                        self.ui.log_err(error)
                        self._idle()
                    elif not stopped():
                        outcome = self._turn(text, atts, *epoch[:3])
            except Exception as e:  # noqa: BLE001 — сбой хода не убивает очередь
                print(f"[turn] ошибка: {e}", flush=True)
                self._observe_code_error(e)
                self._idle()
            finally:
                runtime.turn_jobs.reset(jobs_token)
                live_dialog.reset(live_token)
                self._mobile_activity = None
                self._phone_turn = None
                if phone is not None:
                    phone.done()
                if isinstance(self.turns, TurnQueue):
                    interrupted = stopped()
                    dropped = self.turns.done(answered=outcome == "answered" and not interrupted)
                    if request_id or dropped:
                        from era.mobile import bridge
                        bridge.finished(request_id, "stopped" if interrupted else outcome or "failed")
                        bridge.finished(dropped, "cancelled")
                else:
                    self.turns.done()
                self._comment("turn_end")

    def _search_profile(self) -> tuple:
        from era import workmode

        state = workmode.state()
        mode = state["active"]
        return self.cfg["brain"].get("backend"), mode, state["projects"].get(mode)

    def _file_profile(self):
        from urllib.parse import urlsplit

        brain = self.cfg.get("brain", {})
        endpoint = urlsplit(str(brain.get("base_url") or ""))
        if brain.get("backend") == "api" or endpoint.hostname not in ("127.0.0.1", "localhost", "::1"):
            return None
        selection = getattr(self, "_model_selection", {})
        return self._search_profile(), selection.get("version"), config.workdir()

    def _turn_files(self, text, attachments):
        """Consume one reference. A concrete attachment always takes precedence."""
        from era.file_context import ChatFile, JobDelivery
        from era.reasoning import file_reference, names_document

        focus = getattr(self, "_file_focus", None)
        self._file_focus = None
        if not focus or attachments or not (file_reference(text) or names_document(text)):
            return attachments, ""
        memory, generation, profile, reference = focus
        if (memory is not self.memory or generation != self._dialog_generation
                or not profile or profile != self._file_profile()):
            return attachments, ""
        if isinstance(reference, (JobDelivery, ChatFile)):
            path = (reference.attach(text) if isinstance(reference, JobDelivery)
                    else reference.attach(self.cfg["brain"], text))
            return [path] if path else None, ""
        return attachments, reference.marker() if file_reference(text) else ""

    def _turn_history(self, text: str, generation: int, attachments=None) -> tuple[list[dict], str]:
        """Одна явная просьба продолжить возвращает исходную задачу на один ход."""
        history = self.memory.recent_history(limit=6)
        search = self._stopped_search
        self._stopped_search = None
        if (search is None or attachments or search.memory is not self.memory
                or search.generation != generation or search.profile != self._search_profile()):
            return history, ""
        command = " ".join(re.sub(r"[,!.?…]", " ", text.casefold()).split())
        resume = search.request if search.resumable and _CONTINUE_SEARCH.fullmatch(command) else ""
        if not search.query:  # Не дублируем уже сохранённый ход с ошибкой.
            return history, resume
        if not re.search(r"\b(?:искал\w*|искать|ищ[её]шь|поиск\w*|наш[её]л\w*|нашла|"
                         r"продолж\w*|возобнов\w*|дальше|остановил\w*|куда ты|не туда)\b", text, re.I):
            return history, ""
        # Вставляем до уже состоявшегося уточнения, если оно попало в recent_history.
        pos = len(history)
        if not search.followup and not resume:
            search.followup = text[:400]
            self._stopped_search = search
        elif search.followup and pos >= 2 and history[-2]["content"] == search.followup:
            pos -= 2
        history[pos:pos] = [
            {"role": "user", "content": search.request[:400]},
            {"role": "assistant", "content": (
                f"Выполнялся поиск по запросу «{search.query}». Поиск остановлен пользователем. "
                "Итог не подтверждён. Продолжение только по новой просьбе.")},
        ]
        return history[-12:], resume

    def _turn_stopped(self):
        queue = getattr(self, "turns", None)
        return isinstance(queue, TurnQueue) and queue.interrupted()

    def _turn(self, text: str, attachments: list[str] | None = None,
              control_epoch: int | None = None, phone=None, request_id: str | None = None) -> str | None:
        from era.file_context import NeedAttachment
        from era.reasoning import task_routes
        from era.router import WEB_LOOKUP
        from era.task_card import WEB_TOOLS

        dialog_generation = self._dialog_generation
        if control_epoch is None:
            control_epoch = self._control_epoch
        if self._turn_stopped() or control_epoch != self._control_epoch or (phone is not None and not phone.valid()):
            return
        self._invalidate_reply()
        speech_generation = self.speak_gen
        if isinstance(getattr(self, "turns", None), TurnQueue):
            self._speech_target = (speech_generation, self.turns.target())
        if local := self._local_read_request(text, attachments):
            self._stopped_search = None
            self._file_focus = None
            self._read_local(local, dialog_generation, control_epoch, speech_generation, phone)
            return "control"
        self.set_state(VoiceState.THINKING)
        self.ui.set_state("thinking")
        self._comment("turn_start")
        # фраза уже в ленте: эхо делает handle() в момент постановки в очередь
        raw_shown = {"any": False}  # ответ уже в markdown-пузыре панели
        from era.mobile.turn import Turn
        activity = self._mobile_activity = Turn(self.cfg.get("brain", {}), text, request_id=request_id)
        if phone is not None:
            activity.voice_key = (getattr(getattr(phone, "call", None), "invite", None) or {}).get("device")
        memory = self.memory
        pending_queries = {}
        first_query = ""
        web_only = not attachments and bool(WEB_LOOKUP.search(text)) and not task_routes(text)
        profile = self._search_profile() if web_only else None
        web_error = web_success = False
        needs_file = False
        resume = ""

        def on_progress(name, args, done, cid=None, dur=0.0):
            nonlocal first_query, web_only, web_error, web_success
            activity.progress(cid or name, _tool_label(name, args), done)
            if name not in WEB_TOOLS:
                web_only = False
            elif done == "err":
                web_error = True
            elif done in ("ok", True):
                web_success = True
            # Для параллельных вызовов сверяем событие завершения по id.
            # Не переносим тексты сайтов, аргументы других инструментов и URL.
            if not first_query and name in ("web_search", "research"):
                if done is False:
                    query = re.sub(r"(?i)(?:https?://|www\.)\S+", "", str(args.get("query") or ""))
                    pending_queries[cid] = " ".join(query.split())[:180]
                elif done in ("ok", True):
                    first_query = pending_queries.pop(cid, "")
            self._progress(name, args, done, cid, dur)

        on_progress.output = activity.output
        on_progress.incomplete = activity.incomplete

        def on_raw(piece: str) -> None:
            if self._control_epoch != control_epoch or self._turn_stopped():
                return
            # полный ответ — в панель с markdown-вёрсткой (голос читает только
            # очищенную версию): текст виден сразу при генерации
            raw_shown["any"] = True
            if len(activity.partial) < 32000:
                activity.partial += piece
            try:
                self.ui.log_md_append(piece)
            except Exception:  # noqa: BLE001 — панель не роняет ход
                pass

        def on_stats(rate: float) -> None:
            # скорость генерации: бейдж у стрим-пузыря + сигнал комментатору
            self._comment("speed", rate=rate)
            try:
                self.ui.speed(rate)
            except Exception:  # noqa: BLE001
                pass

        self._streaming_reply = True
        try:
            self.ui.log_md_begin()
        except Exception:  # noqa: BLE001
            pass
        try:
            brain_text = text
            original = attachments
            attachments, file_hint = self._turn_files(text, attachments)
            attachments = activity.bind(attachments, received=bool(attachments and not original))
            if attachments:
                web_only = False
                from era.videomode import stage_frames

                paths = stage_frames(text, attachments)
                brain_text += "\n[прикреплённые файлы: " + "; ".join(paths) + "]"
            history, resume = self._turn_history(text, dialog_generation, attachments)
            extra = "" if self.cfg.get("brain", {}).get("backend") == "api" else self.memory.digest()
            if phone is not None and not resume:
                from era.reasoning import conversational
                from era.speech_reply import reading_mode
                if conversational(text) and reading_mode(text) == "brief":
                    extra += ("\nСейчас идёт устный разговор. Сразу ответь по существу одной или двумя "
                              "короткими естественными фразами, без разметки и вступления. "
                              "Если просят подробности или выполнение работы, выполни просьбу полностью.")
            # Маршрут и цель берём из исходной просьбы. В журнале диалога
            # остаётся фактическая короткая команда владельца.
            reply, actions = self.brain.chat(
                "Продолжи поиск в интернете по исходной просьбе.\n" + resume if resume else brain_text + file_hint,
                cancelled=lambda: (self._closing.is_set() or self._turn_stopped() or control_epoch != self._control_epoch
                                   or (phone is not None and phone.cancelled.is_set())
                                   or dialog_generation != self._dialog_generation),
                history=history,
                extra_system=extra,
                workdir=config.workdir(),
                on_progress=on_progress,
                on_sentence=None,
                on_raw=on_raw,
                on_stats=on_stats,
                # потолка хода нет: работает, пока пользователь не перебьёт
            )
        except NeedAttachment as exc:
            needs_file = True
            reply, actions = str(exc), []
        except Exception as e:  # noqa: BLE001 — голосом сообщаем любую ошибку
            if (self.brain.interrupt.is_set() or dialog_generation != self._dialog_generation
                    or control_epoch != self._control_epoch):
                self._close_tool_cards()
                self._md_end()
                self._idle()
                return
            print(f"[brain] ошибка: {e}", flush=True)
            self._observe_code_error(e)
            self._close_tool_cards()  # карточки не висят с «…» после сбоя
            self.ui.log_err(f"мозг: {e}")
            self._md_end()
            self._idle()
            if phone is not None:
                phone.reply("Не удалось обработать запрос.", "brief")
            elif self.speech_enabled and self.speak_gen == speech_generation:
                self.stream_q.put((speech_generation, "Не удалось обработать запрос."))
            return
        finally:
            self._streaming_reply = False
            if (first_query and not resume and not self._closing.is_set() and memory is self.memory
                    and dialog_generation == self._dialog_generation
                    and (self.brain.interrupt.is_set() or control_epoch != self._control_epoch)):
                self._stopped_search = _StoppedSearch(
                    memory, dialog_generation, text, profile or self._search_profile(), first_query,
                    resumable=web_only)
        self._md_end()
        if self.brain.fallback_reason and not self._fallback_reported:
            self._fallback_reported = True
            self.ui.log_sys("Работаю через встроенный движок. Причина сбоя Harness в консоли.")
        if (self._turn_stopped() or self.brain.interrupt.is_set() or dialog_generation != self._dialog_generation
                or control_epoch != self._control_epoch or (phone is not None and not phone.valid())):
            # перебито: молча — без «пустой ответ» и без записи в память
            self._close_tool_cards()
            self._idle()
            return
        if not reply and (activity.delivered or activity.paths or activity.shared):
            reply = "Результат работы на ПК."
        answered = False
        if reply:
            if not raw_shown["any"]:
                try:
                    self.ui.log_era(reply)
                except Exception:  # noqa: BLE001
                    pass
            if dialog_generation == self._dialog_generation:
                if web_only and web_error and not web_success and not resume and memory is self.memory:
                    self._stopped_search = _StoppedSearch(memory, dialog_generation, text, profile)
                self._read_target = self.memory, dialog_generation, reply
                meta = activity.metadata(attachments)
                self.memory.log_turn(brain_text, reply, actions, generation=dialog_generation,
                                     mobile=meta)
                answered = not activity.unfinished
                if reference := activity.reference(meta):
                    self._file_focus = (memory, dialog_generation, self._file_profile(), reference)
                if phone is not None:
                    phone.delivery_id = activity.ident
            safety.log_turn(text, reply, actions)
        elif text.strip():
            reply = "Пустой ответ. Повтори."
            self.ui.log_era(reply)
        self.wake_last_reply = time.monotonic()  # продлить окно диалога
        talking = getattr(self, "self_talking", None)
        player = getattr(self, "player", None)
        if (player is None or not player.speaking()) and self.state() == VoiceState.THINKING:
            # ответ без озвучки (или хвост уже отзвучал) не должен оставлять
            # THINKING/self_talking навсегда — иначе микрофон не вернётся
            if talking is not None:
                self._finish_speaking()
            self._idle()
        if reply and phone is not None:
            from era.speech_reply import reading_mode
            phone.reply(reply, reading_mode(resume or text))
        elif reply and self.speech_enabled and self.speak_gen == speech_generation:
            from era.speech_reply import reading_mode

            self.stream_q.put((speech_generation, reply, reading_mode(resume or text)))
        return "control" if needs_file else "answered" if answered else "failed"

    def _md_end(self) -> None:
        """Закрыть растущий пузырь ответа (безопасно при любой панели)."""
        try:
            self.ui.log_md_end()
        except Exception:  # noqa: BLE001
            pass

    def handle(self, text: str, attachments: list[str] | None = None) -> None:
        self._submit_message(text, attachments, None)

    def handle_mobile(self, text: str, attachments: list[str] | None, request_id: str, *,
                      after="", version="") -> str:
        """Передать идентификатор вместе с сообщением, даже если в очереди тот же текст."""
        return self._submit_message(text, attachments, request_id, after=after, version=version)

    def _submit_message(self, text: str, attachments: list[str] | None, request_id: str | None, *,
                        after="", version="") -> str:
        """Local controls take precedence over starting a model request."""
        if not attachments and (kind := voice_control.command(text)):
            if request_id is not None:
                # The bridge binds stop actions to a particular request. A chat
                # message must never act on a job that began after submission.
                return "rejected" if after else "control"
            self._control(kind)
            return "control"
        if not attachments and re.fullmatch(r"(?:отмени|очисти|убери) очередь[.!?]?", text, re.I):
            if request_id is not None:
                return "rejected" if after else "control"
            self.ui.log_hint("очередь очищена" if self._discard_waiting() else "очередь пуста")
            return "control"
        item = (text, attachments, self._dialog_generation, self._control_epoch)
        local_read = False
        if request_id is not None:
            # Пятый элемент зарезервирован за живым голосовым разговором.
            item += (None, request_id)
            local_read = self._local_read_request(text, attachments) is not None
        if after:
            if (not version or not request_id or local_read
                    or not self.turns.submit_after(after, request_id, item + (version,))):
                return "rejected"
            return "queued"
        queued = self.turns.submit(item, request_id=request_id) if request_id else self.turns.submit(item)
        # submit False и когда «возьмут немедленно», и когда очередь закрыта:
        # фраза принята во всех случаях, кроме закрытой очереди
        if not queued and self.turns.closed():
            return "rejected"
        try:
            # эхо сразу в ленту: без него фраза «повисала» в неведении,
            # пока идёт текущий ход (а он теперь без потолка времени)
            self.ui.log_user(text, attachments)
        except Exception:  # noqa: BLE001
            pass
        if queued:
            try:
                self.ui.log_hint(f"в очереди: {text[:40]}")
            except Exception:  # noqa: BLE001
                pass
        return "control" if local_read else "sent"

    # ---------- микрофон → шлюзы → очередь ----------
    def _tap_wait_quiet(self) -> bool:
        """Тап пришёл, пока Эра говорит: дождаться тишины, не теряя клик.

        Прежний «continue» возвращал к блокирующему get — клик пропадал:
        Эра договорит («Останавливаю.») и молчит, микрофон включится только
        от СЛЕДУЮЩЕГО клика. Здесь запись начнётся сразу после конца речи;
        текст и повторные тапы, пришедшие при ожидании, разбираются тут же.
        False — Эра закрывается, ждать тишины не нужно.
        """
        while ((self.self_talking.is_set() or self._tts_busy.is_set()
                or self.player.speaking()) and not self._closing.is_set()):
            if self.events.empty() and self._can_interrupt() and self.self_talking.is_set():
                try:
                    self._listen_interrupt()
                    continue
                except Exception as error:
                    if not self._closing.is_set():
                        self._report_fault("interrupt", error, notify=False)
                        self._closing.wait(.5)
            try:
                nxt = self.events.get(timeout=0.2)
            except queue.Empty:
                continue
            if isinstance(nxt, tuple) and nxt[0] == "text":
                self.handle(nxt[1], nxt[2] if len(nxt) > 2 else None)
            # повторные тапы/листены схлопываем в текущий
        return not self._closing.is_set()

    def _worker(self) -> None:
        failures = 0
        while not self._closing.is_set():
            try:
                self._listen()
                return
            except Exception as error:
                # штатное завершение работы воркера (STT остановлен при закрытии,
                # пока распознавание в полёте) — не сбой: раньше писалось как
                # fault с трейсбеком при каждом закрытии приложения
                if self._closing.is_set() or "завершение работы" in str(error):
                    return
                failures += 1
                self._report_fault("voice", error)
                self._idle()
                if self._closing.wait(min(5, failures)):
                    return

    def _on_phone(self) -> bool:
        link = getattr(self, "mobile_link", None)
        return link is not None and link.talking()

    def _listen(self) -> None:
        from era.tlog import event

        always = bool(self.cfg["audio"].get("always_listen", True))
        mic_fails = 0
        mic_retry_at = 0.0
        self.ui.set_state("idle")
        while not self._closing.is_set():
            ev = None
            if always:
                try:
                    ev = self.events.get_nowait()
                except queue.Empty:
                    if time.monotonic() < mic_retry_at:
                        try:
                            ev = self.events.get(timeout=min(
                                0.5, mic_retry_at - time.monotonic()))
                        except queue.Empty:
                            continue
                    else:
                        ev = "listen"
            else:
                try:
                    ev = self.events.get(timeout=.15)
                except queue.Empty:
                    if self._can_interrupt() and self.self_talking.is_set():
                        self._tap_wait_quiet()
                    continue

            if self._on_phone():
                if isinstance(ev, tuple) and ev[0] == "text":
                    self.handle(ev[1], ev[2] if len(ev) > 2 else None)
                else:
                    self._closing.wait(.1)
                continue
            if self.listen_paused.is_set() or (self.flags["owner"] and self.owner_gate is None):
                if self.state() is not VoiceState.PAUSED and not self._streaming_reply:
                    self.set_state(VoiceState.PAUSED)
                    self.ui.set_state("paused")
                if isinstance(ev, tuple) and ev[0] == "text":
                    self.handle(ev[1], ev[2] if len(ev) > 2 else None)
                else:
                    threading.Event().wait(0.3)  # тишина: микрофон не слушаем
                continue

            if isinstance(ev, tuple) and ev[0] == "text":
                self.handle(ev[1], ev[2] if len(ev) > 2 else None)
            elif ev == "tap" or ev == "listen":
                # Эра ещё говорит/синтезирует: не трогаем микрофон и НЕ
                # ставим IDLE — иначе тап перестаёт останавливать звук.
                # Ждём тишины, не теряя событие (см. _tap_wait_quiet).
                if not self._tap_wait_quiet():
                    return
                recording = self._record_generation
                self.stop_rec.clear()
                if self._on_phone():
                    continue
                if self.listen_paused.is_set() or self._closing.is_set() or self.self_talking.is_set():
                    continue
                self.set_state(VoiceState.LISTENING)
                self.ui.set_state("listening")
                try:
                    audio = self.recorder.record(
                        self.stop_rec,
                        timeout_ms=None if always else self.recorder.timeout_ms,
                        on_level=lambda v: self.ui.level(v),  # орб дышит с микрофоном
                    )
                    if mic_fails:
                        self.ui.log_hint("микрофон подключён")
                    mic_fails = 0
                    mic_retry_at = 0.0
                except Exception as e:  # noqa: BLE001 — гарнитуру выдернули
                    mic_fails += 1
                    if mic_fails == 1 or mic_fails % 5 == 0:
                        print(f"[rec] микрофон недоступен: {e}", flush=True)
                    if mic_fails == 1:
                        self.ui.log_hint("нет микрофона · пиши текстом")
                        self.ui.log_sys("Микрофон недоступен. Текстовый ввод работает; "
                                        "после подключения микрофона я попробую снова.")
                    self._idle()
                    mic_retry_at = time.monotonic() + min(30.0, 2.0 ** min(mic_fails, 5))
                    continue
                if (audio is not None and self.self_talking.is_set()
                        and recording == self._record_generation and self._can_interrupt()):
                    self._handle_interruption(audio, self.speak_gen, recording)
                    continue
                if (audio is None or self.self_talking.is_set() or self.listen_paused.is_set()
                        or recording != self._record_generation):
                    # пусто ИЛИ запись шла, пока Эра говорила — там её голос
                    if not self.self_talking.is_set():
                        if not always:  # хоткей без речи: подскажем, как позвать снова
                            self.ui.log_hint("тишина · Ctrl+Alt+Space — ещё раз")
                        self._idle()
                    continue
                print(f"[rec] записано {len(audio)/16000:.1f} с", flush=True)
                phrase_id = uuid.uuid4().hex[:12]
                if self.cfg["audio"].get("save_phrases", False):
                    self._save_phrase(audio, phrase_id)
                peak = float(np.max(np.abs(audio))) if audio.size else 0.0
                rms = float(np.sqrt(np.mean(audio ** 2)))
                event("speech.captured", phrase=phrase_id,
                      seconds=round(len(audio)/16000, 3),
                      peak=round(peak, 3), rms=round(rms, 4))
                captured_at = time.monotonic() - len(audio) / 16000
                if self.owner_gate is not None and self.flags["owner"]:
                    osim = self.owner_gate.similarity(audio)
                    if osim is None or not np.isfinite(osim):
                        event("speech.rejected", phrase=phrase_id, reason="owner_unavailable")
                        self.ui.log_hint("не удалось проверить голос")
                        self._idle()
                        continue
                    print(f"[rec] сходство с голосом владельца: {osim:.2f} "
                          f"(порог {self.owner_gate.threshold})", flush=True)
                    if osim < self.owner_gate.threshold:
                        event("speech.rejected", phrase=phrase_id, reason="owner_voice")
                        self.ui.log_hint("не мой человек")
                        self._idle()
                        continue
                stt_started = time.monotonic()
                try:
                    text = self.stt.transcribe(audio)
                except Exception as error:
                    event("speech.failed", phrase=phrase_id, stage="stt", error=str(error))
                    raise
                event("speech.transcribed", phrase=phrase_id, text=text,
                      seconds=round(time.monotonic() - stt_started, 3))
                if (self.listen_paused.is_set() or self._closing.is_set()
                        or recording != self._record_generation):
                    continue
                if self.gate is not None and self.gate.ready:
                    sim = self.gate.similarity(audio)
                    if sim is not None and sim >= self.gate.threshold:
                        event("speech.rejected", phrase=phrase_id, reason="self_voice")
                        print(f"[rec] мой голос (сходство {sim:.2f}) — игнорирую",
                              flush=True)
                        self._idle()
                        continue
                print(f"[stt] {text!r}", flush=True)
                if not text:
                    event("speech.rejected", phrase=phrase_id, reason="empty")
                    # речь была, но почти не слышна на записи — укажем на микрофон,
                    # а не на распознавание: rms всей записи много тише нормальной речи
                    quiet = rms < 0.01
                    self.ui.log_hint("слышу слишком тихо — говори ближе к микрофону"
                                     if quiet else "повтори, пожалуйста")
                    self._idle()
                    if not always:  # в фоновом режиме не отвечаем на шум голосом
                        self.speak("Слышу слишком тихо, говори ближе к микрофону."
                                   if quiet else "Повтори, пожалуйста.")
                    continue
                if _hallucination(text):
                    event("speech.rejected", phrase=phrase_id, reason="hallucination")
                    print(f"[stt] галлюцинация тишины — игнорирую: {text!r}",
                          flush=True)
                    self._idle()
                    continue
                if self._echo_of_self(text, captured_at=captured_at):
                    event("speech.rejected", phrase=phrase_id, reason="echo")
                    print("[rec] эхо своего ответа — игнорирую", flush=True)
                    self._idle()
                    continue
                kind = voice_control.command(text)
                if kind:
                    if (always and self.flags.get("wake") and kind in ("all", "background")
                            and self._wake_clean(text) is None):
                        self._idle()
                        continue
                    near_tail = (self._speech_ended_at
                                 and -.5 <= captured_at - self._speech_ended_at <= .9)
                    if not (near_tail and self._spoken_command(text)):
                        self._control(kind)
                    else:
                        self._idle()
                    continue
                if always:  # в режиме хоткея нажатие = явное намерение, триггер не нужен
                    cleaned = self._wake_clean(text)
                    if cleaned is None:
                        event("speech.rejected", phrase=phrase_id, reason="wake_word")
                        print(f"[wake] мимо триггера — игнорирую: {text!r}",
                              flush=True)
                        self.ui.log_hint(f"скажи «{voice_profiles.assistant_name(self.cfg)}»")
                        self._idle()
                        continue
                    if cleaned == "":  # назвала только имя
                        self.ui.log_user(text)
                        self.wake_last_reply = time.monotonic()
                        self.speak("Слушаю.")
                        continue
                    text = cleaned
                self.wake_last_reply = time.monotonic()
                if recording != self._record_generation or self.listen_paused.is_set():
                    continue
                event("speech.accepted", phrase=phrase_id, text=text)
                self.handle(text)  # эхо в ленту — внутри handle (сразу, не с началом хода)
            if always:
                threading.Event().wait(0.05)
            if (self.state() is not VoiceState.THINKING
                    and not self.self_talking.is_set()
                    and not self.player.speaking()):
                self._idle()  # THINKING принадлежит потоку хода — не затираем

    def _starter(self) -> None:
        if self._closing.wait(1.5):
            return
        try:
            if not self.listen_paused.is_set() and not self.cfg["audio"].get("always_listen", True):
                self.ui.log_hint("Ctrl+Alt+Space — начать говорить")
            if self.speech_enabled:
                self.tts.warmup()  # тихий запуск без обязательного приветствия
        except Exception as error:
            if not self._closing.is_set():
                self._report_fault("tts.start", error)

    def _prepare_model(self) -> str | None:
        cfg = config.load()
        target = cfg["brain"]
        title = backends.profile(target["backend"])["title"]
        with backends.selection(target, self._closing.is_set):
            # Адрес, ключ, инструменты и выбор native/DSH фиксируются в
            # конструкторах. Перечитывания YAML без замены адаптера недостаточно.
            if self.cfg["brain"]["backend"] != target["backend"] or target["backend"] == "api":
                old = self.brain
                self._stopped_search = None
                self._file_focus = None
                previous = self.memory
                change_history = model_api.target_id(self.cfg["brain"]) != model_api.target_id(target)
                if change_history:
                    self._read_target = None
                    self.memory = conversation_memory(target, generation=getattr(self, "_dialog_generation", 0))
                try:
                    self.brain = self._new_dialog(cfg)
                except Exception:
                    self.memory = previous
                    raise
                self.cfg["brain"] = target
                self.cfg["agent"] = cfg["agent"]
                self._fallback_reported = False
                old.shutdown()
                if change_history and hasattr(self.ui, "clear_dialog"):
                    self.ui.clear_dialog()
                    self._replay_history(self.memory, self.ui)
            self.brain.interrupt.clear()
            if not self.brain._ping():
                self.ui.log_hint(f"Загружаю {title} · панель уже доступна")
            ready = self.brain.ensure_server()
            if self._closing.is_set():
                return None
            model = self.brain._active_model() if ready else None
            if model:
                if not backends.matches_model(target, model):
                    raise RuntimeError(f"Вместо {title} сервер сообщает модель {model}")
                return None
            message = ("Strata не принимает ключ Эры · задай brain.api_key"
                       if self.brain._key_rejected else backends.error()
                       or f"{title} недоступна · повторите загрузку в настройках")
            self.ui.log_hint(message)
            return message


def voice_loop() -> int:
    from contextlib import ExitStack
    from era.runtime import model_slot

    lock = config.path_in_data("state", "voice-instance.lock")
    with ExitStack() as stack:
        try:
            stack.enter_context(model_slot(lock, 0, resource="окно Эры"))
        except TimeoutError:
            print("Эра Harness уже запущена.", flush=True)
            return 0
        return VoiceLoop().run()


if __name__ == "__main__":
    raise SystemExit(voice_loop())
