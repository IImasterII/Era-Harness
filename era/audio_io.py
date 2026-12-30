"""Микрофон с авто-стопом по тишине и прерываемое воспроизведение."""
from __future__ import annotations

import queue
import sys
import threading
import time
import weakref
from collections import deque

import numpy as np
import sounddevice as sd
import soundfile as sf

from era.speech_detection import SpeechDetector

SR = 16000          # частота записи под STT
BLOCK_MS = 20
BLOCK = SR * BLOCK_MS // 1000
_DEFAULT_TIMEOUT = object()
# A global PortAudio refresh invalidates *every* open stream, including output.
_pa_lock = threading.Lock()
_pa_players = weakref.WeakSet()


class Recorder:
    """Одна фраза: ждёт начала речи, пишет до паузы (silence_ms), хоткей — через stop_event."""

    def __init__(
        self,
        silence_ms: int = 780,
        max_ms: int = 30000,
        timeout_ms: int = 7000,
        pre_ms: int = 300,
        min_speech_ms: int = 400,
        energy_threshold: float = 0.004,
        device: str | int | None = None,
        vad_enabled: bool = True,
        vad_threshold: float = 0.55,
    ) -> None:
        self.silence_ms = silence_ms
        self.max_ms = max_ms
        self.timeout_ms = timeout_ms
        self.pre_blocks = max(1, pre_ms // BLOCK_MS)
        self.min_speech_ms = min_speech_ms
        self.energy_threshold = energy_threshold
        self.vad_enabled = vad_enabled
        self.vad_threshold = vad_threshold
        self.device = self._resolve_device(device)
        self._device_hint = device
        self._failed_until: dict[int, float] = {}
        self._capture_sr = SR
        self.last_voice_at = 0.0
        self._ok_device: int | None = None
        self._warned: set[int] = set()
        self._warned_rates: set[tuple[int, int]] = set()
        self._last_refresh = 0.0

    def _disable_vad(self, exc: Exception) -> None:
        self.vad_enabled = False
        print(f"[rec] Silero VAD недоступен ({str(exc)[:120]}), "
              "использую порог громкости.", flush=True)

    @staticmethod
    def _resolve_device(device: str | int | None) -> int | None:
        """Найти индекс входного устройства по части названия."""
        if device is None or isinstance(device, int):
            return device
        want = str(device).lower()
        try:
            devices = sd.query_devices()
        except sd.PortAudioError:
            return None
        for i, info in enumerate(devices):
            if info["max_input_channels"] > 0 and want in str(info["name"]).lower():
                return i
        return None  # не нашли — устройство по умолчанию

    @staticmethod
    def _usable_inputs() -> list[int]:
        """Входные устройства без WDM-KS: этот host API не умеет блокирующее чтение
        и отдаёт «сырые» Bluetooth-эндпоинты, которые не открываются."""
        apis = sd.query_hostapis()
        out = []
        for i, info in enumerate(sd.query_devices()):
            if info["max_input_channels"] == 0:
                continue
            api_name = str(apis[info["hostapi"]]["name"])
            if "wdm" in api_name.lower():
                continue
            out.append(i)
        return out

    def _candidates(self) -> list[int]:
        """Порядок попыток открытия: рабочий (если известен), настроенный, остальные входы."""
        usable = [dev for dev in self._usable_inputs()
                  if self._failed_until.get(dev, 0) <= time.monotonic()]
        order: list[int] = []
        for dev in (self._ok_device, self.device):
            if dev is not None and dev in usable and dev not in order:
                order.append(dev)
        for i in usable:
            if i not in order:
                order.append(i)
        if not order:
            # входов вне WDM-KS нет (гарнитура отключена и т.п.) — пробуем сырые
            # KS-эндпоинты: не откроются — PortAudioError и следующий кандидат
            for dev in (self._ok_device, self.device):
                if dev is not None and dev not in order:
                    order.append(dev)
            for i, info in enumerate(sd.query_devices()):
                if info["max_input_channels"] > 0 and i not in order:
                    order.append(i)
        return order

    def _open_input(self, cb) -> sd.InputStream:
        """Открывает первый доступный микрофон; если ни один — обновляет список
        устройств PortAudio (горячее подключение гарнитуры) и пробует заново."""
        last: Exception | None = None
        for attempt in (0, 1):
            if attempt == 1:
                if time.perf_counter() - self._last_refresh < 10:
                    break  # недавно уже обновляли список — микрофонов реально нет
                try:
                    with _pa_lock:
                        if _pa_players:
                            break
                        sd._terminate()
                        sd._initialize()
                    self.device = self._resolve_device(self._device_hint)
                    self._ok_device = None
                    self._last_refresh = time.perf_counter()
                except Exception:  # noqa: BLE001
                    pass
            for dev in self._candidates():
                stream = None
                for rate in (SR, 48000, 44100):
                    try:
                        stream = sd.InputStream(
                            samplerate=rate, channels=1, dtype="float32",
                            blocksize=rate * BLOCK_MS // 1000,
                            callback=cb, device=dev,
                        )
                        self._capture_sr = rate
                        break
                    except sd.PortAudioError as e:
                        last = e
                if stream is None:
                    continue
                if dev != self.device and dev not in self._warned:
                    self._warned.add(dev)
                    print(
                        f"[rec] «{self.device}» недоступен — пишу с "
                        f"«{sd.query_devices(dev)['name']}»",
                        flush=True,
                    )
                if (self._capture_sr != SR
                        and (dev, self._capture_sr) not in self._warned_rates):
                    self._warned_rates.add((dev, self._capture_sr))
                    print(f"[rec] запись {self._capture_sr} Гц → {SR} Гц для STT",
                          flush=True)
                self._ok_device = dev
                return stream
        raise last or sd.PortAudioError("нет доступных микрофонов")

    def record(
        self, stop_event: threading.Event | None = None,
        timeout_ms: int | None | object = _DEFAULT_TIMEOUT,
        on_level=None,
    ) -> np.ndarray | None:
        """float32-моно 16 кГц или None. timeout_ms=None → ждать речь бесконечно.

        on_level(v) — уровень 0..1 каждые ~100 мс (живой индикатор панели);
        вызывается из потока PortAudio: только быстрые вычисления."""
        return self._capture(stop_event, timeout_ms, on_level)

    def record_windows(self, stop_event: threading.Event, on_window) -> None:
        """Listen for commands in one input stream for the whole reply.

        The microphone worker handles a window synchronously. PortAudio keeps
        sending blocks into the same bounded deque during echo removal and STT.
        A true result from on_window ends this session.
        """
        tail = self._capture(stop_event, None, None, on_window)
        if tail is not None:
            on_window(tail)

    def _capture(self, stop_event, timeout_ms, on_level, on_window=None):
        stop_event = stop_event or threading.Event()
        timeout = self.timeout_ms if timeout_ms is _DEFAULT_TIMEOUT else timeout_ms
        continuous = on_window is not None
        window = max(1, self.max_ms // BLOCK_MS)
        # A command can straddle a cut when speaker echo keeps the VAD open.
        # Keep up to 1.1 s, including consonants, from each full 2.3 s window.
        overlap = min(window // 2, 1100 // BLOCK_MS)
        emitted_at = -1.0
        detector = None
        if self.vad_enabled:
            try:
                detector = SpeechDetector(self.vad_threshold, self.energy_threshold)
            except Exception as exc:  # optional acceleration/provider failure
                self._disable_vad(exc)
        blocks: deque[tuple[np.ndarray, float]] = deque(maxlen=window * 2 if continuous else 2000)
        keep = max(self.pre_blocks, detector.PREROLL_MS // BLOCK_MS) if detector else self.pre_blocks
        if continuous:
            keep = min(keep, max(1, window - 1))
        recent: deque[np.ndarray] = deque(maxlen=keep)
        speech: list[np.ndarray] = []
        state = {"speaking": False, "last_voice": 0.0,
                 "floor": deque(maxlen=50), "loud_run": 0}
        seen = {"n": 0}
        started = time.perf_counter()
        last_block = [started]
        captured_ms = 0.0
        speech_start_ms = 0.0
        voiced_ms = 0.0

        def cb(indata, frames, t, status):  # noqa: ANN001 — сигнатура PortAudio
            if continuous and stop_event.is_set():
                return
            last_block[0] = time.perf_counter()
            rms = float(np.sqrt(np.mean(indata[:, 0] ** 2)))
            blocks.append((indata[:, 0].copy(), rms))
            if on_level is not None:
                seen["n"] += 1
                if seen["n"] % 5 == 0:  # каждые ~100 мс — чаще панели не нужно
                    thr = max(state.get("threshold", self.energy_threshold), 1e-6)
                    try:
                        on_level(min(1.0, rms / (thr * 4)))
                    except Exception:  # noqa: BLE001 — индикатор не рвёт запись
                        pass

        if continuous and stop_event.is_set():
            return None
        with self._open_input(cb):
            while True:
                if (continuous or not blocks) and stop_event.is_set():
                    if state["speaking"] and state["last_voice"] > emitted_at:
                        break
                    return None
                if not blocks:
                    now = time.perf_counter()
                    if (not state["speaking"] and timeout is not None
                            and (now - started) * 1000 >= timeout):
                        return None
                    if now - last_block[0] > 3.0:
                        if self._ok_device is not None:
                            self._failed_until[self._ok_device] = time.monotonic() + 15
                            self._ok_device = None
                        raise sd.PortAudioError(
                            "микрофон открылся, но не передаёт звук")
                    time.sleep(0.01)
                    continue
                pcm, rms = blocks.popleft()
                now = time.perf_counter()
                elapsed_ms = (now - started) * 1000
                block_ms = len(pcm) * 1000 / self._capture_sr
                captured_ms += block_ms

                if not state["speaking"]:
                    recent.append(pcm)
                else:
                    speech.append(pcm)

                if detector:
                    try:
                        active = detector.feed(pcm, self._capture_sr, state["speaking"])
                    except Exception as exc:
                        self._disable_vad(exc)
                        detector = None
                        state["loud_run"] = 0
                if not detector:
                    if not state["speaking"]:
                        if rms < self.energy_threshold:
                            state["floor"].append(rms)
                        if len(state["floor"]) >= 15:
                            floor = float(np.percentile(state["floor"], 20))
                            state["threshold"] = max(self.energy_threshold, floor * 4)
                    threshold = state.get("threshold", self.energy_threshold)
                    active = rms > threshold * (0.7 if state["speaking"] else 1.0)

                decision_ms = detector.FRAME_MS if detector else block_ms
                if not state["speaking"]:
                    if active is not None:
                        state["loud_run"] = state["loud_run"] + 1 if active else 0
                    if state["loud_run"] >= 2:
                        state["speaking"] = True
                        state["last_voice"] = captured_ms
                        self.last_voice_at = time.monotonic()
                        voiced_ms = state["loud_run"] * decision_ms
                        speech_start_ms = captured_ms - voiced_ms
                        # Несколько уже обработанных блоков до начала речи.
                        # Новые блоки остаются в очереди и будут добавлены
                        # ровно один раз следующим проходом цикла.
                        speech.extend(recent)
                        recent.clear()
                    elif (timeout is not None and elapsed_ms > timeout) or stop_event.is_set():
                        return None
                    continue

                if active:
                    self.last_voice_at = time.monotonic()
                    state["last_voice"] = captured_ms
                    voiced_ms += decision_ms
                quiet = captured_ms - state["last_voice"] >= self.silence_ms
                if not continuous:
                    if quiet or stop_event.is_set() or captured_ms - speech_start_ms >= self.max_ms:
                        break
                    continue
                if not quiet and len(speech) < window:
                    continue

                if state["last_voice"] > emitted_at:
                    segment = self._segment(speech, voiced_ms, detector)
                    if segment is not None and on_window(segment):
                        return None
                    emitted_at = state["last_voice"]
                if stop_event.is_set():
                    return None
                if quiet or not overlap:
                    speech.clear()
                    state["speaking"] = False
                    state["loud_run"] = 0
                    voiced_ms = 0.0
                else:
                    del speech[:-overlap]
                    voiced_ms = min(voiced_ms, overlap * BLOCK_MS)

        return self._segment(speech, voiced_ms, detector)

    def _segment(self, speech, voiced_ms, detector):
        # Короткий щелчок с длинным хвостом тишины — не фраза. Проверяем
        # длительность активного звука вместо отсечения всей тихой речи по RMS.
        if voiced_ms < min(96 if detector else 100, self.min_speech_ms):
            return None
        audio = np.concatenate(speech)
        if len(audio) < self._capture_sr * self.min_speech_ms // 1000:
            return None
        if self._capture_sr != SR:
            try:
                from fractions import Fraction
                from scipy.signal import resample_poly

                ratio = Fraction(SR, self._capture_sr)
                audio = resample_poly(audio, ratio.numerator, ratio.denominator)
            except ImportError:
                count = max(1, round(len(audio) * SR / self._capture_sr))
                audio = np.interp(
                    np.linspace(0, len(audio) - 1, count),
                    np.arange(len(audio)), audio)
        return np.asarray(audio, dtype=np.float32)


class Player:
    """Гаплесс-озвучка: ОДИН постоянный выходной поток + очередь сегментов.

    Сегменты (предложения стрима, ответы, фразы задач) играют встык, без
    переоткрытия устройства — нет щелчков и стартовой задержки WASAPI. Пока
    сегмент N играет, следующий уже синтезируется и лежит в очереди: дырки
    «между предложениями» исчезают.

    speed — темп без сдвига высоты голоса, читается на каждый сегмент,
    меняется на лету из настроек. stop() — мгновенная тишина: буфер
    вычищается, очередь выкидывается, поток устройства остаётся живым.
    on_idle — всё договорено и замолчало (с дебаунсом: глохнет между
    предложениями только по-настоящему).
    """

    AHEAD_S = 1.2          # сегмент подаётся в буфер с опережением не больше этого;
                           # 1.2 с: CPU-провал (антивирус, компиляция) не успевает
                           # опустошить буфер — внутри предложения нет щелей
    IDLE_DEBOUNCE_S = 0.35  # тишина дольше — считается концом речи

    def __init__(self, speed: float = 1.0, sr: int = 44100,
                 offline: bool = False, offline_rate: float = 50.0) -> None:
        self.speed = max(0.5, min(2.0, float(speed) or 1.0))
        self.sr = int(sr)
        self._offline = offline
        self._offline_rate = float(offline_rate)  # офлайн-тест: звук «играет» быстрее
        self._closed = threading.Event()
        self._q: queue.Queue = queue.Queue()      # ("seg", data, sr, gen, done) | None
        self._buf: deque[np.ndarray] = deque()    # готовые чанки, ждут колбэка устройства
        self._buf_lock = threading.Lock()
        self._active_done: threading.Event | None = None
        self.track_playback = False
        self.playback_reference: np.ndarray | None = None
        self._buf_end_t = 0.0  # когда по расчёту доиграет последний сэмпл буфера
        self._gen = 0                             # поколение: сегменты старше — выкинуть
        self._speaking = threading.Event()
        self._busy = threading.Event()            # сегмент сейчас в конвейере
        self._idle_timer: threading.Timer | None = None
        self._idle_lock = threading.Lock()
        self._stream: sd.OutputStream | None = None
        self._use_wave = sys.platform == "win32" and not offline
        self._wave = None
        self._stuck_played, self._stuck_t = -1, 0.0
        self._underruns = 0       # устройство получило тишину при живой речи
        self._driver_gaps = 0
        self._reported_gaps = (0, 0)
        self.on_idle = None
        self._played = 0
        self.timeline: list[tuple[float, int]] = []  # (t, сыграно сэмплов) — для тестов
        threading.Thread(target=self._feed, daemon=True, name="era-player").start()
        if offline:
            threading.Thread(target=self._fake_out, daemon=True,
                             name="era-player-fake").start()

    # ---- публичное ----
    def stop(self) -> None:
        """Мгновенная тишина: текущее и всё заказанное — выкинуть."""
        with self._buf_lock:
            self._gen += 1
            if self._active_done is not None:
                self._active_done.set()
            self.playback_reference = None
            self._buf.clear()
            self._buf_end_t = 0.0
            self._stuck_played = -1
            if self._wave is not None:
                try:
                    self._wave.reset()
                    if self._closed.is_set():
                        self._wave.close()
                        self._wave = None
                except OSError as error:
                    self._wave_failed_locked(error)
        while True:  # очередь выкидываем, ожидавших не вешаем
            try:
                item = self._q.get_nowait()
            except queue.Empty:
                break
            if item is None:
                self._q.put(None)  # маркер закрытия не теряем
                break
            if item[0] == "seg":
                item[4].set()
        self._cancel_idle()
        self._speaking.clear()
        self._busy.clear()
        # у PortAudio в недрах ещё до ~150 мс звука: сбрасываем конвейер,
        # поток не закрывая — следующая фраза стартует без задержки
        stream = self._stream
        if stream is not None and not self._offline:
            try:
                stream.abort()
                stream.start()
            except Exception:  # noqa: BLE001 — не поднялся — пересоздадим позже
                self._drop_stream()

    def play(self, audio: np.ndarray, sr: int, block: bool = True) -> None:
        """Сегмент в очередь. block=True — ждать, пока он прозвучит целиком."""
        done = self.enqueue(audio, sr, wait_output=block)
        if block:
            done.wait()

    def enqueue(self, audio: np.ndarray, sr: int, *, wait_output: bool) -> threading.Event:
        """Queue while the caller holds its generation lock. Wait outside the lock."""
        done = threading.Event()
        if self._closed.is_set():
            done.set()
            return done
        data = np.asarray(audio, dtype=np.float32)
        if data.ndim == 2:
            data = data.mean(axis=1)
        self._q.put(("seg", data, int(sr), self._gen, done, wait_output))
        return done

    def play_file(self, path: str, block: bool = True) -> None:
        data, sr = sf.read(path, dtype="float32", always_2d=True)
        self.play(data.mean(axis=1), sr, block=block)

    def drain(self) -> None:
        """Дождаться, пока всё заказанное прозвучит (без дебаунса тишины)."""
        while self._busy.is_set() or not self._q.empty() or self._buf_len() > 0:
            time.sleep(0.03)

    def speaking(self) -> bool:
        return self._speaking.is_set() or not self._q.empty() or self._buf_len() > 0

    def close(self) -> None:
        if self._closed.is_set():
            return
        self._closed.set()
        self.stop()
        self._drop_stream()
        self._q.put(None)

    # ---- конвейер ----
    def _feed(self) -> None:
        while True:
            item = self._q.get()
            if item is None:
                return
            _kind, data, sr, gen, done, block = item
            try:
                try:
                    with self._buf_lock:
                        if gen != self._gen:
                            continue
                        self._active_done = done
                        self._speaking.set()
                        self._busy.set()
                    self._cancel_idle()
                    self._render(data, sr, gen, block)
                finally:
                    with self._buf_lock:
                        self._active_done = None
                    self._busy.clear()
                    done.set()
                self._report_gaps()
            except Exception as e:  # noqa: BLE001 — мёртвый _feed = вечное «говорю»
                # поток конвейера не имеет права умирать: с ним очередь и
                # speaking() замирают навсегда, а play(block=True) виснет
                print(f"[player] сбой сегмента: {e}", flush=True)
                from era.tlog import log as _vlog

                _vlog(f"player: сбой сегмента ({type(e).__name__}) — конвейер жив")
            self._arm_idle()  # тишина дольше дебаунса — конец речи

    def _report_gaps(self) -> None:
        # Never log from the audio callback. An asynchronous segment may still
        # be playing when _feed returns, so check again at the end of speech.
        totals = self._underruns, self._driver_gaps
        if totals == self._reported_gaps:
            return
        from era.tlog import log

        empty, late = self._reported_gaps
        self._reported_gaps = totals
        log(f"player: PortAudio недогруз буфера ×{totals[0]-empty}, "
            f"пропуски драйвера ×{totals[1]-late}")

    def _wave_failed_locked(self, error) -> None:
        from era.tlog import log

        self._use_wave = False
        if self._wave is not None:
            try:
                self._wave.close()
                self._wave = None
            except OSError:
                # A broken driver can still hold the header. Keep it alive.
                log("player: waveOut не освободил устройство")
        log(f"player: {error}, резервный выход PortAudio")

    def _wave_frames_locked(self) -> int:
        if self._wave is None or not self._use_wave:
            return 0
        try:
            count = self._wave.poll()
            if count and time.monotonic() > self._wave.end_at + 3.:
                raise OSError("waveOut не подтвердил конец воспроизведения")
            return count
        except OSError as error:
            self._wave_failed_locked(error)
            return 0

    def _render_wave(self, data, reference, gen, block) -> bool:
        """Queue an entire utterance. Fall back only if it wasn't submitted."""
        from era.wave_output import WaveOutput, pcm16
        from era.tlog import log

        pcm = pcm16(data)
        with self._buf_lock:
            if gen != self._gen or self._closed.is_set():
                return True
            if not self._use_wave:
                return False
            opening = self._wave is None
            try:
                if opening:
                    self._wave = WaveOutput(self.sr)
                self._wave.submit(pcm)
                self.playback_reference = reference
            except OSError as error:
                self._wave_failed_locked(error)
                return False
        if opening:
            log(f"player: waveOut PCM16 {self.sr} Гц, скорость {self.speed:g}")
        while True:
            with self._buf_lock:
                if gen != self._gen or not self._wave_frames_locked():
                    return True
                # Leave enough time for the next phrase to be queued before
                # this one ends. For blocking speech only WHDR_DONE counts.
                if not block and self._wave.end_at - time.monotonic() <= self.AHEAD_S:
                    return True
            time.sleep(.01)

    def _render(self, data: np.ndarray, sr: int, gen: int,
                block: bool = True) -> None:
        data = self._resample(data, sr)
        if data.size == 0 or gen != self._gen:
            return
        # Compute the microphone reference from the exact samples going to
        # PortAudio. Never run tempo twice or on the stop/recording thread.
        reference = None
        if self.track_playback:
            from era.voice_control import reference as to_mic_rate

            reference = to_mic_rate(data, self.sr)
            # The next phrase can be queued with up to AHEAD_S of the previous
            # one still playing. Keep enough of its tail for the 2.3 s mic
            # window crossing that boundary, without retaining the whole chat.
            previous = self.playback_reference
            if previous is not None and self._buf_len():
                tail = int((self.AHEAD_S + 2.5) * SR)
                reference = np.concatenate((previous[-tail:], reference))
        if gen != self._gen:
            return
        if self._use_wave and self._render_wave(data, reference, gen, block):
            return
        if not self._offline and self._stream is None:
            self._ensure_stream()
            if self._stream is None:
                # устройства нет (колонки выдернули): не виснем — «проиграли» всухую
                time.sleep(min(2.0, data.size / self.sr / 20))
                return
        chunk = max(1, self.sr // 10)  # подаём по 100 мс
        i = 0
        while i < len(data):
            if gen < self._gen:
                return  # stop(): буфер уже вычищен, остальное не нужно
            part = data[i:i + chunk]
            i += part.size
            while self._buf_len() > self.sr * self.AHEAD_S and gen >= self._gen:
                if self._stuck():
                    # устройство подвисло: перезапуск с сохранением буфера;
                    # вычищать нельзя — это обрыв фразы на середине
                    self._restart_stream()
                    if self._stream is None:
                        return  # устройства нет — ждём следующего сегмента
                    continue
                time.sleep(0.02)  # не забегаем вперёд звучания больше AHEAD_S
            with self._buf_lock:
                if gen != self._gen:
                    return
                if i == part.size:
                    self.playback_reference = reference
                self._buf.append(part)
                # ожидаемое время конца очереди: нужно, чтобы отличать
                # реальный недогруз от естественного хвоста сегмента
                now = time.perf_counter()
                self._buf_end_t = max(now, self._buf_end_t) + part.size / self.sr
        if not block:
            # стрим-речь: всё в буфере — отдаём конвейер следующему сегменту
            # СРАЗУ, чтобы он сшивался с хвостом текущего без дырок.
            # Ждать конца звучания здесь — баг: буфер пересыхал на стыке
            # предложений, и каждое начиналось с недогруза (заикание).
            return
        while self._buf_len() > 0 and gen >= self._gen:
            if self._stuck():
                self._restart_stream()  # буфер не сливается — не теряем его
                if self._stream is None:
                    return  # устройства нет — блокирующий сегмент «сыграл всухую»
                continue
            time.sleep(0.02)  # блокирующим сегментам нужен факт конца звучания

    def _resample(self, data: np.ndarray, sr: int) -> np.ndarray:
        """Match the output sample rate, then change tempo at constant pitch."""
        from era.playback_tempo import change_tempo

        if sr != self.sr:
            from math import gcd
            from scipy.signal import resample_poly

            common = gcd(self.sr, sr)
            data = resample_poly(data, self.sr // common, sr // common)
        return change_tempo(data, self.sr, self.speed)

    def _stuck(self, limit: float = 3.0) -> bool:
        """Буфер не двигается дольше limit секунд — поток устройства умер."""
        # A refilling queue can have exactly the same length at each check.
        # Only a lack of real device progress indicates a stalled callback.
        if self._use_wave:
            return False
        n = self._played
        now = time.perf_counter()
        if n != self._stuck_played:
            self._stuck_played, self._stuck_t = n, now
            return False
        return not self._offline and now - self._stuck_t > limit

    def _close_portaudio(self) -> None:
        with _pa_lock:
            stream, self._stream = self._stream, None
            if stream is not None:
                try:
                    stream.close()
                except Exception:  # noqa: BLE001 — он и так мёртв
                    pass
            _pa_players.discard(self)

    def _drop_stream(self) -> None:
        self._close_portaudio()
        with self._buf_lock:
            self._buf.clear()
            self._buf_end_t = 0.0
        if self._closed.is_set():
            return
        from era.tlog import log as _vlog

        _vlog("player: выходной поток умер — пересоздам на следующей фразе")
        print("[player] выходной поток умер — пересоздам на следующей фразе",
              flush=True)

    def _restart_stream(self) -> None:
        """Поток подвис: закрыть и открыть заново, СОХРАНИВ буфер.

        Прежний путь (_drop_stream) вычищал буфер — фраза обрывалась на
        середине, а звук продолжался только с новой фразы. Ложные срабатывания
        (короткий stall устройства под нагрузкой) звучали как обрыв речи.
        Перезапуск устройства при живом буфере продолжает ту же фразу.
        """
        self._close_portaudio()
        from era.tlog import log as _vlog

        _vlog("player: выходной поток подвис — перезапускаю, буфер сохранён")
        print("[player] выходной поток подвис — перезапускаю на лету", flush=True)
        self._ensure_stream()
        if self._stream is None:  # устройства нет совсем — чистим, как раньше
            with self._buf_lock:
                self._buf.clear()
                self._buf_end_t = 0.0
            _vlog("player: устройство недоступно — буфер вычищен")

    def _ensure_stream(self) -> None:
        try:
            with _pa_lock:
                if self._closed.is_set() or self._stream is not None:
                    return
                self._stuck_played = -1
                self._stream = sd.OutputStream(
                    samplerate=self.sr, channels=1, dtype="float32",
                    blocksize=0, latency="high", callback=self._cb)
                _pa_players.add(self)
                self._stream.start()
        except Exception as exc:
            from era.tlog import log

            self._close_portaudio()
            log(f"player: не удалось открыть PortAudio ({exc})")

    def _cb(self, outdata, frames, _time, _status):  # noqa: ANN001 — PortAudio
        n = 0
        with self._buf_lock:
            if self._buf and getattr(_status, "output_underflow", False):
                self._driver_gaps += 1
            while n < frames and self._buf:
                c = self._buf[0]
                take = min(c.size, frames - n)
                outdata[n:n+take, 0] = c[:take]
                n += take
                if take == c.size:
                    self._buf.popleft()
                else:
                    self._buf[0] = c[take:]
        if n < frames:
            outdata[n:] = 0.0  # тишина между сегментами — поток всегда живой
            # недогруз считаем только если буфер опустел РАНЬШЕ расчётного
            # конца сегмента; естественный хвост (последний колбэк) — не баг
            lat = 0.0
            if self._stream is not None:
                try:
                    lat = float(self._stream.latency or 0.0)
                except Exception:  # noqa: BLE001 — latency может быть кортежем
                    lat = 0.0
            if (self._speaking.is_set()
                    and time.perf_counter() + lat < self._buf_end_t - 0.05):
                self._underruns += 1  # речь идёт, а буфер пуст — звук не успел
        # сколько звука реально отзвучало (для замеров стыков)
        self._played += n

    # ---- тишина/конец речи ----
    def _arm_idle(self) -> None:
        with self._idle_lock:
            if self._idle_timer is not None:
                self._idle_timer.cancel()
            self._idle_timer = threading.Timer(self.IDLE_DEBOUNCE_S, self._go_idle)
            self._idle_timer.daemon = True
            self._idle_timer.start()

    def _cancel_idle(self) -> None:
        with self._idle_lock:
            if self._idle_timer is not None:
                self._idle_timer.cancel()
                self._idle_timer = None

    def _go_idle(self) -> None:
        with self._idle_lock:
            self._idle_timer = None  # этот выстрел отработал
        if self._buf_len() > 0 and self._stuck(limit=3.0):
            # Короткий сегмент уже целиком поставлен в буфер. Если драйвер
            # перестал вызывать callback, _render больше не работает и сам
            # не заметит зависание: перезапускаем поток здесь, буфер жив —
            # фраза продолжается с места подвисания.
            self._restart_stream()
        if self._busy.is_set() or not self._q.empty() or self._buf_len() > 0:
            # Таймер взводится сразу после ПОСТАНОВКИ сегмента, когда в буфере
            # ещё до AHEAD_S звука (block=False, стрим): единственный выстрел
            # попадал на звук, и после его конца никто не проверял тишину —
            # плеер навсегда оставался «говорящим», микрофон не возвращался.
            # Перезапускаемся, пока очередь/буфер реально не опустеют.
            self._arm_idle()
            return
        if not self._speaking.is_set():
            return  # уже отработали — on_idle не дублируем
        self._report_gaps()
        self._speaking.clear()
        if self.on_idle is not None:
            try:
                self.on_idle()
            except Exception:  # noqa: BLE001 — колбэк не должен ронять плеер
                pass

    def _buf_len(self) -> int:
        with self._buf_lock:
            return self._wave_frames_locked() + sum(c.size for c in self._buf)

    # ---- офлайн-тесты: «устройство», съедающее буфер в offline_rate раз быстрее ----
    def _fake_out(self) -> None:
        step = max(1, int(self.sr * 0.02))
        played = 0
        while not self._closed.is_set():
            n = step
            with self._buf_lock:
                while n > 0 and self._buf:
                    c = self._buf[0]
                    if c.size <= n:
                        n -= c.size
                        played += c.size
                        self._buf.popleft()
                    else:
                        self._buf[0] = c[n:]
                        played += n
                        n = 0
            self.timeline.append((time.perf_counter(), played))
            time.sleep(0.02 / self._offline_rate)
