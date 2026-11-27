/**
 * mic-capture.js — AudioWorklet processor (v1)
 *
 * Pipeline: 48kHz (or other) → 63-tap Blackman LPF → 3:1 decimate → 16kHz
 *   → per-sample noise gate → PCM16-LE frames → main thread.
 *
 * Noise gate: attack 5ms / hold 250ms (frame-quantized) / release 80ms linear.
 * Gate closed → exact zero samples sent (protocol requires all-zero frames).
 * Bypass mode: separate flag; does NOT use threshold = -66 as off.
 */

const TARGET_RATE = 16000;
const FRAME_SAMPLES = 512; // output samples per frame at 16kHz
const N_TAPS = 63;         // Blackman-windowed sinc, ~74dB stopband

/**
 * Build normalized windowed-sinc LPF.
 * fc = cutoffHz / srcRate (normalized cutoff relative to source rate).
 * Uses Blackman window for ~74dB stopband attenuation.
 */
function buildFir(srcRate, cutoffHz = 7400) {
  const fc = cutoffHz / srcRate;
  const M = (N_TAPS - 1) / 2; // = 31
  const h = new Float64Array(N_TAPS);
  for (let n = 0; n < N_TAPS; n++) {
    const k = n - M;
    // Blackman window
    const w = 0.42
              - 0.5  * Math.cos(2 * Math.PI * n / (N_TAPS - 1))
              + 0.08 * Math.cos(4 * Math.PI * n / (N_TAPS - 1));
    // Ideal LPF: h[k] = 2*fc * sinc_pi(2*fc*k) where sinc_pi(x)=sin(πx)/(πx), sinc_pi(0)=1
    const sincArg = 2 * fc * k;
    const sincVal = k === 0 ? 1.0 : Math.sin(Math.PI * sincArg) / (Math.PI * sincArg);
    h[n] = 2 * fc * sincVal * w;
  }
  // Normalize to unity DC gain
  let sum = 0;
  for (const v of h) sum += v;
  const result = new Float32Array(N_TAPS);
  for (let i = 0; i < N_TAPS; i++) result[i] = h[i] / sum;
  return result;
}

class MicCaptureProcessor extends AudioWorkletProcessor {
  constructor(options) {
    super();
    const p = (options && options.processorOptions) || {};
    this._gateDb  = p.noiseGateDb !== undefined ? p.noiseGateDb : -35;
    this._bypass  = p.bypass === true;

    // FIR filter (computed at construction, srcRate = AudioContext rate)
    this._fir     = buildFir(sampleRate);
    this._firBuf  = new Float32Array(N_TAPS).fill(0); // oldest…newest input samples
    this._firPtr  = 0; // circular buffer write pointer

    // Decimation phase accumulator: advance by TARGET_RATE/sampleRate per input sample
    this._decPhase = 0;
    this._decStep  = TARGET_RATE / sampleRate;

    // Output accumulation buffer (16kHz samples)
    this._outBuf = new Float32Array(FRAME_SAMPLES);
    this._outPos = 0;

    // Noise gate state (at TARGET_RATE = 16kHz)
    this._holdSamples    = Math.round(0.250 * TARGET_RATE); // 4000 samples
    this._attackStep     = 1 / Math.round(0.005 * TARGET_RATE); // 1/80 per sample
    this._releaseStep    = 1 / Math.round(0.080 * TARGET_RATE); // 1/1280 per sample
    this._gateOpen    = false;
    this._holdCounter = 0;
    this._gateGain    = 0.0; // smoothed per-sample gain (0=fully closed, 1=fully open)

    this.port.onmessage = (e) => {
      if (e.data.type === 'set_gate')    this._gateDb  = e.data.db;
      if (e.data.type === 'set_bypass')  this._bypass  = e.data.bypass;
    };
  }

  /** Apply FIR to one input sample using circular buffer; return filtered value. */
  _firApply(x) {
    this._firBuf[this._firPtr] = x;
    this._firPtr = (this._firPtr + 1) % N_TAPS;
    // Dot product: fir[0]*oldest…fir[N-1]*newest
    // Oldest sample is at _firPtr (after the increment)
    let acc = 0;
    let ptr = this._firPtr;
    for (let i = 0; i < N_TAPS; i++) {
      acc += this._fir[i] * this._firBuf[ptr];
      ptr = (ptr + 1) % N_TAPS;
    }
    return acc;
  }

  /** Compute RMS dBFS for a Float32Array. */
  _rmsDb(buf) {
    let s = 0;
    for (let i = 0; i < buf.length; i++) s += buf[i] * buf[i];
    const rms = Math.sqrt(s / buf.length);
    return rms < 1e-10 ? -100 : 20 * Math.log10(rms);
  }

  /**
   * Process one complete 16kHz frame:
   * - detect gate open/closed from RMS
   * - apply per-sample linear gain ramp
   * - output exact zeros when gain == 0 (protocol requirement)
   */
  _processFrame(frame) {
    const levelDb = this._rmsDb(frame);

    if (this._bypass) {
      // No gating: pass through raw
      const pcm = new Int16Array(FRAME_SAMPLES);
      for (let i = 0; i < FRAME_SAMPLES; i++) {
        pcm[i] = Math.max(-32768, Math.min(32767, Math.round(frame[i] * 32768)));
      }
      this.port.postMessage({ type: 'frame', pcm: pcm.buffer, levelDb, gateOpen: true }, [pcm.buffer]);
      return;
    }

    // Hold/open decision at frame boundary
    const above = levelDb >= this._gateDb;
    if (above) {
      this._holdCounter = this._holdSamples;
      this._gateOpen = true;
    } else if (this._holdCounter > 0) {
      this._holdCounter = Math.max(0, this._holdCounter - FRAME_SAMPLES);
      // gateOpen stays true during hold period
    } else {
      this._gateOpen = false;
    }

    // Per-sample linear gain ramp
    const target = this._gateOpen ? 1.0 : 0.0;
    const pcm = new Int16Array(FRAME_SAMPLES);
    for (let i = 0; i < FRAME_SAMPLES; i++) {
      if (target > this._gateGain) {
        this._gateGain = Math.min(1.0, this._gateGain + this._attackStep);
      } else if (target < this._gateGain) {
        this._gateGain = Math.max(0.0, this._gateGain - this._releaseStep);
      }
      if (this._gateGain === 0.0) {
        pcm[i] = 0; // exact zero — no floating point residual
      } else {
        const s = frame[i] * this._gateGain;
        pcm[i] = Math.max(-32768, Math.min(32767, Math.round(s * 32768)));
      }
    }

    this.port.postMessage({
      type: 'frame',
      pcm: pcm.buffer,
      levelDb,
      gateOpen: this._gateOpen,
    }, [pcm.buffer]);
  }

  process(inputs) {
    const ch = inputs[0] && inputs[0][0];
    if (!ch || ch.length === 0) return true;

    for (let i = 0; i < ch.length; i++) {
      const filtered = this._firApply(ch[i]);
      this._decPhase += this._decStep;
      if (this._decPhase >= 1.0) {
        this._decPhase -= 1.0;
        this._outBuf[this._outPos++] = filtered;
        if (this._outPos >= FRAME_SAMPLES) {
          this._processFrame(this._outBuf.slice());
          this._outPos = 0;
        }
      }
    }
    return true;
  }
}

registerProcessor('mic-capture', MicCaptureProcessor);
