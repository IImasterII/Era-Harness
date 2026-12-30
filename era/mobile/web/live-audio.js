(() => {
  "use strict";

  const cancelled = () => new DOMException("Звонок завершён.", "AbortError");
  const stopTracks = stream => stream.getTracks().forEach(track => {
    track.onended = null;
    track.stop();
  });

  window.createLiveAudio = function({send, level, error, drained}) {
    if (!window.AudioContext || !navigator.mediaDevices?.getUserMedia)
      throw new Error("Для звонков нужны HTTPS и доступ к микрофону.");

    // Called directly from the tap, before Android permission and signalling.
    // Use one native-rate context so the system echo canceller can use playback.
    const ctx = new AudioContext({latencyHint: "interactive"});
    const activated = ctx.resume().then(() => true, () => false);
    let stream, mic, capture, opening, cancelOpen;
    let closed = false, ready = false, muted=false, zeroMs=0, stalled=null;
    function monitor(){
      clearTimeout(stalled);
      if(ready && !closed && !muted)stalled=setTimeout(()=>{
        if(!closed && !muted)fail("Телефон перестал передавать звук. Проверь доступ к микрофону и начни разговор заново.");
      },8000);
    }
    const sources = new Set();
    let endAt = 0, finishing = false, drainTimer = null;

    function fail(message) {
      if (closed) return;
      close();
      error(message);
    }

    async function connect() {
      if (!ctx.audioWorklet || !window.AudioWorkletNode)
        throw new Error("Для звонков обнови браузер или Android System WebView.");
      try {
        await ctx.audioWorklet.addModule("/live-capture.js");
      } catch {
        throw new Error("Не удалось загрузить обработку звука. Обнови страницу.");
      }
      if (closed) throw cancelled();
      let granted;
      try {
        granted = await navigator.mediaDevices.getUserMedia({
          video: false,
          audio: {channelCount: {ideal: 1}, echoCancellation: true,
                  noiseSuppression: false, autoGainControl: false}
        });
      } catch (e) {
        if (e.name === "NotAllowedError" || e.name === "SecurityError")
          throw new Error("Разреши Эре доступ к микрофону в настройках телефона или браузера.");
        throw new Error("Микрофон недоступен. Проверь, не занят ли он другой программой.");
      }
      // A system permission prompt can outlive the call that opened it.
      if (closed) {
        stopTracks(granted);
        throw cancelled();
      }
      stream = granted;
      const track = stream.getAudioTracks()[0];
      if (!track || track.readyState === "ended") throw new Error("Не удалось включить микрофон.");
      track.onended = () => fail("Связь с микрофоном потеряна. Позвони снова.");
      if (!await activated || ctx.state !== "running") throw new Error("Звук недоступен. Позвони снова.");
      if (closed) throw cancelled();

      mic = ctx.createMediaStreamSource(stream);
      capture = new AudioWorkletNode(ctx, "era-live-capture", {
        channelCount: 1, channelCountMode: "explicit", outputChannelCount: [1]
      });
      capture.onprocessorerror = () => fail("Обработка звука прервалась. Позвони снова.");
      capture.port.onmessage = ({data}) => {
        if (closed) return;
        try {
          send(data.bytes);
          if(!closed && !muted){
            monitor();
            zeroMs=data.level===0 ? zeroMs+80 : 0;
            level(data.level,zeroMs);
          }
        } catch {
          fail("Не удалось передать звук на компьютер.");
        }
      };
      mic.connect(capture);
      capture.connect(ctx.destination);
      ready = true;
      monitor();
    }

    function open() {
      if (closed) return Promise.reject(cancelled());
      if (!opening) {
        const aborted = new Promise((_, reject) => {cancelOpen = () => reject(cancelled());});
        opening = Promise.race([connect(), aborted]).catch(e => {
          close();
          throw e;
        }).finally(() => {cancelOpen = null;});
      }
      return opening;
    }

    function checkDrain() {
      if (closed || !finishing || sources.size || drainTimer !== null || ctx.state !== "running") return;
      // onended means rendered. Allow the device's output queue to play out.
      const latency = (ctx.baseLatency || 0) + (ctx.outputLatency || 0);
      const delay = endAt ? Math.max(0, endAt + latency - ctx.currentTime) : 0;
      drainTimer = setTimeout(() => {
        drainTimer = null;
        if (closed || !finishing || sources.size || ctx.state !== "running") return;
        endAt = 0;
        finishing = false;
        drained();
      }, Math.ceil(delay * 1000));
    }

    ctx.onstatechange = () => {
      if (closed || !ready) return;
      if (ctx.state === "closed") fail("Звуковое устройство отключено. Позвони снова.");
      else if (ctx.state === "running") checkDrain();
    };

    function play(bytes, rate) {
      if (closed || !bytes.byteLength) return;
      if (bytes.byteLength % 2 || !Number.isInteger(rate) || rate < 8000 || rate > 96000)
        return fail("Компьютер прислал повреждённый звук.");
      const pcm = new DataView(bytes);
      const buffer = ctx.createBuffer(1, bytes.byteLength / 2, rate);
      const channel = buffer.getChannelData(0);
      for (let i = 0; i < channel.length; i++) channel[i] = pcm.getInt16(i * 2, true) / 32768;
      const source = ctx.createBufferSource();
      source.buffer = buffer;
      source.connect(ctx.destination);
      source.onended = () => {
        source.disconnect();
        if (sources.delete(source)) checkDrain();
      };
      sources.add(source);
      // Buffer the first packet against Wi-Fi jitter. Schedule every subsequent
      // packet on the same audio clock, without round trips through onended.
      const when = endAt ? Math.max(endAt, ctx.currentTime) : ctx.currentTime + 0.1;
      endAt = when + buffer.duration;
      source.start(when);
    }

    function finish() {
      if (closed) return;
      finishing = true;
      checkDrain();
    }

    function flush() {
      clearTimeout(drainTimer);
      drainTimer = null;
      finishing = false;
      endAt = 0;
      for (const source of sources) {
        source.onended = null;
        source.stop();
        source.disconnect();
      }
      sources.clear();
    }

    function close() {
      if (closed) return;
      closed = true;
      clearTimeout(stalled);
      cancelOpen?.();
      flush();
      if (capture) {
        capture.port.onmessage = capture.onprocessorerror = null;
        capture.port.close();
        capture.disconnect();
      }
      mic?.disconnect();
      if (stream) stopTracks(stream);
      ctx.onstatechange = null;
      if (ctx.state !== "closed") ctx.close().catch(() => {});
    }

    function mute(value) {
      muted=value;zeroMs=0;
      monitor();
      if (!closed && stream) stream.getAudioTracks().forEach(track => { track.enabled = !value; });
    }
    return {open, play, flush, finish, mute, close};
  };
})();
