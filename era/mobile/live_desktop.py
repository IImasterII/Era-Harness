"""The desktop half of a live call. Reuse VoiceLoop, its history and warm speech models."""
from __future__ import annotations

import asyncio
import concurrent.futures
import ipaddress
import json
import math
import sqlite3
import ssl
import struct
import threading
import time

from aiohttp import ClientSession, ClientTimeout, WSMsgType

from era import tlog
from . import bridge, identity, network, tailnet


def spoken_answer(reply, mode, brain):
    """Read conversational answers intact, including long single sentences."""
    from era import speech_reply
    if mode != "brief":
        return speech_reply.reading_text(reply, mode)
    full = speech_reply.reading_text(reply, "verbatim")
    if len(full) <= 600:
        return full
    short = speech_reply.brief_reply(reply, brain, use_model=False)
    if short and short != "Подробности в чате.":
        return short
    return next(speech_reply.reading_chunks(full, limit=400), "")


class PhoneTurn:
    """Return precisely this turn, including direct reading, never the latest history row."""

    def __init__(self, call):
        self.call = call
        self.cancelled = threading.Event()
        self.future = concurrent.futures.Future()
        self.result = None
        self.detached = False
        self.quiet = False
        self.notice = ""
        self.linked_jobs = None
        self.generation = call.owner._dialog_generation
        self.epoch = call.owner._control_epoch

    def valid(self):
        return (not self.cancelled.is_set() and (self.call.active.is_set() or self.detached)
                and self.call.owner._dialog_generation == self.generation
                and self.call.owner._control_epoch == self.epoch and self.call.same_profile())

    def reply(self, text, mode):
        self.result = (text, mode)

    def done(self):
        if self.future.set_running_or_notify_cancel():
            self.future.set_result(self.result)


class DesktopCall:
    def __init__(self, owner, invitation):
        self.owner = owner
        self.invite = invitation
        self.profile = self._profile()
        self.active = threading.Event()
        self.closed = threading.Event()
        self.serial = 0
        self.muted = False
        self.current = self.answer_task = self.control_task = None
        self.waiting_control = None
        self.playing = False
        self.playback_confirmed = False
        self.spoken = ""
        self.drain_deadline = 0.
        self._last_drained = 0.
        self._mic_since = 0.
        self._mic_peak = self._mic_frames = self._mic_speech = 0
        self.idle_at = time.monotonic()
        self.thread = threading.Thread(target=self._run, name="era-live-phone", daemon=True)

    def start(self):
        self.active.set()
        self.owner._record_generation += 1
        self.owner.stop_rec.set()
        self.thread.start()

    def stop(self):
        self.closed.set()
        self.active.clear()

    def same_profile(self):
        from era import jobs
        return self._profile() == self.profile and jobs.api_target(self.owner.cfg) == self.invite["target"]

    def _profile(self):
        brain = self.owner.cfg["brain"]
        return brain.get("backend"), brain.get("model")

    def _run(self):
        try:
            asyncio.run(self._connect())
        except Exception:
            # A transport error ends this call. Never replay audio or reconnect unattended.
            pass
        finally:
            self.active.clear()
            self.closed.set()

    async def _connect(self):
        ip = ipaddress.ip_address(self.invite["ip"])
        if (not ip.is_loopback and not any(ip in n for n in network.HOME)
                and not await asyncio.to_thread(tailnet.is_local_ip, str(ip))):
            return
        tls = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
        tls.load_verify_locations(cadata=identity.anchor())
        url = f"wss://{ip}:{network.PORT}/api/talk/desktop"
        async with ClientSession(trust_env=False, timeout=ClientTimeout(total=None, sock_connect=4)) as http:
            async with http.ws_connect(url, ssl=tls, heartbeat=20, max_msg_size=8192,
                    headers={"X-Era-Link":self.invite["token"]}) as ws:
                self.ws = ws
                try:
                    if not self.same_profile():
                        await self.notify("error", message="Профиль изменился. Проверь модель на ПК.")
                        return
                    await self.notify("warming")
                    listen = asyncio.create_task(self._listen())
                    watch = asyncio.create_task(self._watch())
                    try:
                        done, _ = await asyncio.wait([listen,watch], return_when=asyncio.FIRST_COMPLETED)
                        for task in done:
                            task.result()
                    finally:
                        self._disconnect()
                        for task in (listen,watch):
                            task.cancel()
                        await asyncio.gather(listen,watch,return_exceptions=True)
                except Exception:
                    if not ws.closed:
                        await self.notify("error", message="Не удалось запустить голос. Проверь звуковые модели Эры на ПК.")

    async def notify(self, event, **kwargs):
        await self.ws.send_json(dict(event=event, turn=self.serial, **kwargs))

    def _measure(self, data):
        """One peak and sample count per interval, no audio, names or transcript."""
        import numpy as np
        samples = np.frombuffer(data, dtype="<i2")
        if not len(samples):
            return
        peak = max(int(samples.max()), -int(samples.min()))
        self._mic_peak = max(peak, self._mic_peak)
        self._mic_frames += len(samples)
        self._mic_speech += int(self.vad.speaking)
        if not self._mic_since:
            self._mic_since = time.monotonic()
        if self._mic_frames >= 16000 * 12:
            self._report_input()

    def _report_input(self):
        if self._mic_frames:
            tlog.event("phone.input", seconds=round(self._mic_frames/16000, 2),
                       elapsed=round(time.monotonic()-self._mic_since, 2),
                       peak_db=round(20*math.log10(max(self._mic_peak,1)/32768)) if self._mic_peak else None,
                       speech_packets=self._mic_speech)
        self._mic_since = 0.
        self._mic_peak = self._mic_frames = self._mic_speech = 0

    async def _watch(self):
        while not self.closed.is_set() and not self.owner._closing.is_set():
            await asyncio.sleep(.25)
            if not self.same_profile():
                await self.notify("error", message="Профиль изменился. Начни новый разговор.")
                return
            if self.playing and self.drain_deadline and time.monotonic() >= self.drain_deadline:
                # Never keep routing the next question to the stop-word recognizer.
                tlog.event("phone.drain_timeout", turn=self.serial)
                await self._stop("Телефон не подтвердил конец ответа. Слушаю снова.")
                continue
            if not self.current and not self.answer_task and time.monotonic()-self.idle_at > 300:
                await self.notify("error", message="Разговор завершён после пяти минут тишины.")
                return
            if self.current and (not self.current.valid() or
                    (not self.current.future.done() and not self.owner.turns.busy()
                     and self.owner.turns.pending() is None)):
                await self._stop()

    def _still_authorized(self):
        try:
            with bridge.db() as conn:
                return bool(bridge.fresh(conn, "server").get("live") and conn.execute(
                    "SELECT 1 FROM devices WHERE key=? AND until>?",
                    (self.invite.get("device"), time.time())).fetchone())
        except (OSError, sqlite3.Error):
            return False

    def _disconnect(self):
        # An accepted background request belongs to the PC. Never replay sound or a command.
        turn = self.current
        if (turn and self.invite.get("background") is True and not turn.future.done()
                and not self.closed.is_set() and not self.owner._closing.is_set()
                and turn.valid() and self._still_authorized()):
            turn.detached = True
            self.current = None
        self.active.clear()
        self._report_input()
        self._interrupt()

    def _interrupt(self):
        """Cancel only the turn accepted from this call, never a PC task or background queue."""
        self.serial += 1
        if self.current:
            turn, self.current = self.current, None
            turn.cancelled.set()
            if not turn.future.done() and getattr(self.owner, "_phone_turn", None) is turn:
                self.owner.brain.cancel_active_task()
        for task in (self.answer_task,self.control_task):
            if task and task is not asyncio.current_task():
                task.cancel()
        self.answer_task = self.control_task = None
        self.waiting_control = None
        self.playing = False
        self.drain_deadline = 0.

    async def _stop(self, message="", *, work=False):
        links = getattr(self.current,"linked_jobs",None) if work else None
        self._interrupt()
        stopped_turn = self.serial
        self.vad.reset()
        self.idle_at = time.monotonic()
        if links:
            from era import voice_control
            try:
                count = await asyncio.to_thread(voice_control.cancel_linked,links)
                if count:
                    message = f"Запрос остановлен. Останавливаю связанные задачи · {count}."
            except Exception:
                message = "Запрос прерван. Проверь в очереди, остановлена ли связанная работа."
        if stopped_turn == self.serial:
            await self.notify("stopped", **({"message":message} if message else {}))

    async def _warm(self):
        owner = self.owner
        warm = asyncio.gather(asyncio.to_thread(owner.stt.warmup), asyncio.to_thread(owner.tts.warmup))
        early = None
        try:
            while not warm.done():
                early = asyncio.create_task(self.ws.receive())
                await asyncio.wait([warm, early], return_when=asyncio.FIRST_COMPLETED)
                if not early.done():
                    break
                msg = early.result()
                if msg.type == WSMsgType.TEXT:
                    action = json.loads(msg.data).get("action")
                    if action in ("mute","resume"):
                        self.muted = action == "mute"
                elif msg.type != WSMsgType.BINARY:
                    return False
                # Discard audio before ready. It must never become a new request.
            warm.result()
            return self.active.is_set()
        finally:
            if early:
                early.cancel()
                await asyncio.gather(early,return_exceptions=True)
            warm.cancel()
            await asyncio.gather(warm,return_exceptions=True)

    async def _drained(self, turn):
        if not self.playing or not self.drain_deadline or type(turn) is not int or turn != self.serial:
            return
        # Only audio captured after playback may open the next ordinary request.
        self.vad.reset()
        self.waiting_control = None
        if self.control_task:
            self.control_task.cancel()
            self.control_task = None
        notice = getattr(self.current, "notice", "")
        self.current = None
        self.playing = False
        self.drain_deadline = 0.
        self.idle_at = self._last_drained = time.monotonic()
        tlog.event("phone.drained", turn=turn)
        if notice:
            await self.notify("hint", message=notice)
        await self.notify("ready")

    async def _listen(self):
        from .utterance import Utterance
        owner = self.owner
        self.vad = Utterance(owner.cfg["audio"])
        if not await self._warm():
            return
        tlog.event("phone.ready", background=self.invite.get("background") is True)
        self.idle_at = time.monotonic()
        await self.notify("ready")
        before = False
        async for msg in self.ws:
            if not self.active.is_set():
                break
            if msg.type == WSMsgType.TEXT:
                cmd = json.loads(msg.data)
                action = cmd["action"]
                if action == "stop":
                    await self._stop(work=True)
                elif action in ("mute","resume"):
                    self.muted = action == "mute"
                    self._report_input()
                    tlog.event("phone.mute", turn=self.serial, muted=self.muted)
                    self.vad.reset()
                    self.waiting_control = None
                    if self.control_task:
                        self.control_task.cancel()
                        self.control_task = None
                    if self.muted and self.answer_task and self.current is None and not self.playing:
                        await self._stop()
                elif action == "playing":
                    if (self.playing and not self.playback_confirmed and type(cmd.get("turn")) is int
                            and cmd["turn"] == self.serial):
                        self.playback_confirmed = True
                        tlog.event("phone.playing", turn=self.serial, muted=self.muted)
                elif action=="drained":
                    await self._drained(cmd.get("turn"))
                before = False
                continue
            if msg.type != WSMsgType.BINARY or self.muted:
                continue
            busy = self.answer_task is not None or self.playing
            pcm = self.vad.feed(msg.data, interrupt=busy)
            self._measure(msg.data)
            if not busy and before != self.vad.speaking and pcm is None:
                await self.notify("hearing" if self.vad.speaking else "ready")
            before = self.vad.speaking
            if pcm is None:
                continue
            if busy:
                self.waiting_control = (pcm,self.serial)
                if not self.control_task or self.control_task.done():
                    self.control_task = asyncio.create_task(self._run_controls())
            else:
                self.serial += 1
                self.answer_task = asyncio.create_task(self._respond(pcm,self.serial))

    def _recognize(self, samples, *, control=False):
        def rejected(reason):
            if not control:
                tlog.event("phone.rejected", reason=reason)
            return ""
        from era.voice import _hallucination
        if self.owner.flags.get("owner"):
            gate = self.owner.owner_gate
            score = gate.similarity(samples) if gate else None
            if score is None or not math.isfinite(score) or score < gate.threshold:
                return rejected("owner")
        text = self.owner.stt.transcribe(samples).strip()
        if _hallucination(text) or len(text)>12000:
            return rejected("empty" if not text else "filtered")
        return text

    async def _run_controls(self):
        while self.waiting_control and not self.muted and self.active.is_set():
            item, self.waiting_control = self.waiting_control, None
            await self._check_stop(*item)

    async def _voice_control(self, kind):
        """The call owns just its accepted turn. Never guess a background job."""
        turn = self.current
        if kind == "quiet":
            if turn is not None and not self.playing:
                # Early stopped/hint would reopen capture while the PC is still busy.
                turn.quiet = True
                return
            await self._stop("Озвучка остановлена. Можешь говорить.")
            return
        queue_hint = "Для остановки фоновой задачи выбери её в очереди."
        if kind == "background":
            if turn is not None:
                turn.notice = queue_hint
            else:
                await self.notify("hint", message=queue_hint)
            return
        await self._stop("Запрос разговора остановлен. " + queue_hint if kind == "all" else "", work=True)

    async def _check_stop(self, pcm, serial):
        from era import voice_control
        try:
            text = await asyncio.to_thread(self._recognize, pcm, control=True)
            if serial != self.serial or self.muted or not self.active.is_set():
                return
            if kind := voice_control.command(text):
                phrase = voice_control.normalized(text)
                if phrase and f" {phrase} " not in f" {voice_control.normalized(self.spoken)} ":
                    await self._voice_control(kind)
        except Exception:
            return

    async def _respond(self, pcm, serial):
        from era import voice_control
        try:
            began = time.monotonic()
            stage = "stt"
            await self.notify("recognizing")
            text = await asyncio.to_thread(self._recognize, pcm)
            if self.muted or not self.active.is_set() or serial != self.serial:
                return
            if not text:
                await self.notify("hint", message="Проверь голос владельца или повтори ближе к микрофону."
                                  if self.owner.flags.get("owner") else "Не разобрал. Повтори чуть ближе к микрофону.")
                return
            phrase = voice_control.normalized(text)
            if (self._last_drained and began - self._last_drained < 1.8 and len(phrase.split()) >= 3
                    and (" " + voice_control.normalized(self.spoken)).endswith(" " + phrase)):
                tlog.event("phone.rejected", reason="speaker_tail")
                return
            if kind := voice_control.command(text):
                await self._voice_control(kind)
                return
            if not self.same_profile():
                await self.notify("error", message="Проверь выбранную модель на ПК.")
                return
            tlog.event("phone.transcribed", turn=serial, chars=len(text), elapsed=round(time.monotonic()-began,2))
            stage = "answer"
            owner = self.owner
            turn = PhoneTurn(self)
            self.current = turn
            self.spoken = ""
            if not owner.turns.submit_if_idle((text,None,turn.generation,turn.epoch,turn)):
                await self.notify("hint",message="ПК занят другим запросом. Повтори чуть позже.")
                return
            owner.ui.log_user(text,None)
            await self.notify("thinking", text=text)
            result = await asyncio.shield(asyncio.wrap_future(turn.future))
            if not result or not turn.valid():
                await self.notify("hint", message="Ответ прерван. Проверь Эру на ПК.")
                return
            reply, mode = result
            from .core import clean
            await self.notify("answer", text=clean(reply, 12000), delivery=getattr(turn, "delivery_id", ""))
            tlog.event("phone.answer", turn=serial, chars=len(reply), elapsed=round(time.monotonic()-began,2))
            if turn.quiet:
                await self.notify("hint", message=turn.notice or "Ответ в чате. Озвучка пропущена по твоей просьбе.")
                return
            stage = "tts"
            spoken = spoken_answer(reply,mode,owner.cfg["brain"])
            if not spoken:
                await self.notify("hint", message="Ответ с разметкой доступен в чате.")
                return
            await self._speak(spoken,turn)
        except Exception as exc:
            tlog.event("phone.failure", turn=serial, stage=stage, error=type(exc).__name__)
            if not self.ws.closed and self.active.is_set():
                self.playing = False
                self.drain_deadline = 0.
                await self.notify("hint", message={
                    "stt":"Сбой распознавания на ПК. Повтори фразу.",
                    "answer":"Не удалось получить ответ от Эры.",
                    "tts":"Не удалось озвучить ответ. Текст остался в диалоге.",
                }[stage])
        finally:
            if serial == self.serial:
                self.answer_task = None
                if not self.playing:
                    self.current = None
                    self.idle_at = time.monotonic()
                    self.vad.reset()
                    if not self.ws.closed and self.active.is_set():
                        await self.notify("ready")

    def _render(self,text):
        import numpy as np
        from era.playback_tempo import change_tempo
        tts = self.owner.tts
        audio = tts.speech(text)
        rate = int(tts.sample_rate)
        output = change_tempo(audio, rate, self.owner.player.speed)
        if not output.size or not np.isfinite(output).all():
            raise ValueError("no audio")
        return rate, (np.clip(output,-1,1)*32767).astype("<i2").tobytes()

    async def _speak(self, spoken, turn):
        from era.speech_reply import reading_chunks
        ready_until = 0.
        duration = 0.
        parts = iter(reading_chunks(spoken, limit=165))
        part = next(parts, None)
        if not part or not turn.valid():
            return
        pending = asyncio.create_task(asyncio.to_thread(self._render, part))
        index = 0
        try:
            while part:
                rate, pcm = await pending
                pending = None
                if not turn.valid():
                    return
                if getattr(turn, "quiet", False):
                    await self.notify("hint", message=turn.notice or "Ответ в чате. Озвучка остановлена.")
                    return
                index += 1
                if not self.playing:
                    self.playing = True
                    self.playback_confirmed = False
                    await self.notify("speaking", reportPlayback=True)
                self.spoken = (self.spoken + " " + part)[-500:]
                header = struct.pack("<II", self.serial, rate)
                # Keep control traffic and pongs out of a multi-second backlog. Send
                # 200 ms of mono PCM16 at a time, with at most 1.5 s queued ahead.
                block = min(64000, 2 * (rate // 5))
                part = next(parts, None)
                for offset in range(0, len(pcm), block):
                    packet = pcm[offset:offset+block]
                    seconds = len(packet) / (2 * rate)
                    delay = ready_until + seconds - time.monotonic() - 1.5
                    if delay > 0:
                        await asyncio.sleep(delay)
                    if not turn.valid():
                        return
                    await self.ws.send_bytes(header + packet)
                    ready_until = max(ready_until, time.monotonic()) + seconds
                    duration += seconds
                    if offset == 0:
                        tlog.event("phone.audio_part", turn=self.serial, part=index,
                                   seconds=round(len(pcm)/(2*rate), 2), muted=self.muted)
                    # Render at most one phrase ahead, on the same warm TTS worker.
                    if part and pending is None and len(pcm) - offset <= 10 * rate:
                        pending = asyncio.create_task(asyncio.to_thread(self._render, part))
        finally:
            if pending is not None:
                pending.cancel()
                await asyncio.gather(pending, return_exceptions=True)
        if self.playing:
            self.drain_deadline = max(time.monotonic(),ready_until) + 6.
            tlog.event("phone.audio_sent", turn=self.serial, seconds=round(duration,2))
            await self.notify("finish")
