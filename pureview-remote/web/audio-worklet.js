// Low-latency stereo ring buffer AudioWorkletProcessor with automatic drift clamping
class PureViewAudioProcessor extends AudioWorkletProcessor {
  constructor() {
    super();
    this.capacity = 48000; // 1 second max ring buffer
    this.bufL = new Float32Array(this.capacity);
    this.bufR = new Float32Array(this.capacity);
    this.readPos = 0;
    this.writePos = 0;
    this.available = 0;
    this.maxBuffered = 4800; // ~100ms hard cap before skipping stale audio
    this.targetBuffered = 1440; // ~30ms target after skip
    this.gain = 1.0;

    this.port.onmessage = (ev) => {
      const msg = ev.data;
      if (!msg) return;
      if (msg.type === "gain") {
        this.gain = Math.max(0, Math.min(2, msg.value));
        return;
      }
      if (msg.type === "clear") {
        this.readPos = 0;
        this.writePos = 0;
        this.available = 0;
        return;
      }
      if (msg.type === "planar" && msg.left) {
        const left = msg.left;
        const right = msg.right || left;
        this._pushPlanar(left, right);
      } else if (msg.type === "interleaved_s16" && msg.samples) {
        this._pushInterleavedS16(msg.samples);
      }
    };
  }

  _pushPlanar(left, right) {
    const n = left.length;
    const cap = this.capacity;
    for (let i = 0; i < n; i++) {
      this.bufL[this.writePos] = left[i];
      this.bufR[this.writePos] = right[i];
      this.writePos = (this.writePos + 1) % cap;
    }
    this.available = Math.min(cap, this.available + n);
    this._clampDrift();
  }

  _pushInterleavedS16(s16) {
    const frames = s16.length >> 1;
    const cap = this.capacity;
    const scale = 1.0 / 32768.0;
    for (let i = 0; i < frames; i++) {
      this.bufL[this.writePos] = s16[i * 2] * scale;
      this.bufR[this.writePos] = s16[i * 2 + 1] * scale;
      this.writePos = (this.writePos + 1) % cap;
    }
    this.available = Math.min(cap, this.available + frames);
    this._clampDrift();
  }

  _clampDrift() {
    if (this.available > this.maxBuffered) {
      const drop = this.available - this.targetBuffered;
      this.readPos = (this.readPos + drop) % this.capacity;
      this.available -= drop;
    }
  }

  process(_inputs, outputs) {
    const out = outputs[0];
    if (!out || out.length === 0) return true;
    const outL = out[0];
    const outR = out[1] || out[0];
    const n = outL.length;
    const g = this.gain;
    const cap = this.capacity;

    for (let i = 0; i < n; i++) {
      if (this.available > 0) {
        outL[i] = this.bufL[this.readPos] * g;
        outR[i] = this.bufR[this.readPos] * g;
        this.readPos = (this.readPos + 1) % cap;
        this.available--;
      } else {
        outL[i] = 0;
        outR[i] = 0;
      }
    }
    return true;
  }
}

registerProcessor("pureview-audio-processor", PureViewAudioProcessor);
