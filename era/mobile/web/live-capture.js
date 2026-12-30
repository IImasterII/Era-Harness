// AudioWorklet runs at the device rate. Keep the output side of the call at
// that rate too, and resample only the microphone for the PC recognizer.
const RATE = 16000;
const FRAMES = RATE * 80 / 1000;
const PHASES = 64;

// A short windowed-sinc low-pass filter avoids folding treble into speech.
// Fractional delays let 44.1 kHz inputs keep exact time across render blocks.
function filters() {
  if (sampleRate === RATE) return [new Float32Array([1])];
  const cutoff = 0.45 * Math.min(1, RATE / sampleRate);
  const half = Math.ceil(10 * Math.max(1, sampleRate / RATE));
  return Array.from({length: PHASES + 1}, (_, phase) => {
    const taps = new Float32Array(2 * half + 1);
    let sum = 0;
    for (let k = 0; k < taps.length; k++) {
      const x = k - half - phase / PHASES;
      const sinc = x ? Math.sin(2 * Math.PI * cutoff * x) / (Math.PI * x) : 2 * cutoff;
      taps[k] = sinc * (0.5 - 0.5 * Math.cos(Math.PI * k / half));
      sum += taps[k];
    }
    for (let k = 0; k < taps.length; k++) taps[k] /= sum;
    return taps;
  });
}

class LiveCapture extends AudioWorkletProcessor {
  constructor() {
    super();
    this.filters = filters();
    this.size = this.filters[0].length;
    this.history = new Float32Array(2 * this.size);
    this.head = this.phase = this.count = this.power = 0;
    this.packet = new DataView(new ArrayBuffer(2 * FRAMES));
  }

  process(inputs, outputs) {
    // This node stays connected for continuous processing. Never monitor the
    // microphone through the phone speaker, even while the assistant is quiet.
    const output = outputs[0][0];
    output.fill(0);
    const input = inputs[0][0];
    const history = this.history;
    for (let i = 0; i < output.length; i++) {
      this.head = this.head ? this.head - 1 : this.size - 1;
      history[this.head] = history[this.head + this.size] = input ? input[i] : 0;
      this.phase += RATE;
      while (this.phase >= sampleRate) {
        this.phase -= sampleRate;
        const taps = this.filters[Math.round(this.phase * PHASES / RATE)];
        let sample = 0;
        for (let k = 0; k < taps.length; k++) sample += history[this.head + k] * taps[k];
        const pcm = Math.min(32767, Math.max(-32768, Math.round(sample * 32768)));
        this.packet.setInt16(2 * this.count++, pcm, true);
        this.power += sample * sample;
        if (this.count === FRAMES) {
          const bytes = this.packet.buffer;
          const level = Math.min(1, Math.sqrt(this.power / FRAMES) * 5);
          this.port.postMessage({bytes, level}, [bytes]);
          this.packet = new DataView(new ArrayBuffer(2 * FRAMES));
          this.power = this.count = 0;
        }
      }
    }
    return true;
  }
}

registerProcessor("era-live-capture", LiveCapture);
