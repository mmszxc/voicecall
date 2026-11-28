/**
 * audio-playback.js — AudioWorklet processor (v2)
 *
 * Primary path: Expects a 24kHz AudioContext; outputs PCM samples 1:1,
 * letting the browser resample to the output device natively.
 *
 * Fallback path: When sampleRate != 24000, uses streaming linear interpolation
 * with correct cross-chunk boundary handling (no self-interpolation).
 *
 * Fixes vs v1:
 * - audio_start always flushes old queue → prevents cancel-resurrection.
 * - audio_end forces _buffering=false → short audio always plays and drains.
 * - Fallback resampler: break before self-interpolation at chunk boundary.
 * - Fallback resampler: flushResampleTail() on end to emit deferred tail samples.
 * - One-time console warn when falling back to software resampling.
 */

const SRC_RATE = 24000;

class AudioPlaybackProcessor extends AudioWorkletProcessor {
  constructor(options) {
    super();
    const p = (options && options.processorOptions) || {};
    const startupMs = p.startupMs !== undefined ? p.startupMs : 120;

    this._native24k = sampleRate === SRC_RATE;

    // Ring buffer (~10s capacity)
    const cap = Math.ceil(10 * sampleRate);
    this._buf      = new Float32Array(cap);
    this._writePos = 0;
    this._readPos  = 0;
    this._filled   = 0;

    this._startupSamples = Math.ceil((startupMs / 1000) * sampleRate);
    this._buffering = true;

    // Fade-out state (for cancel)
    this._fading      = false;
    this._fadeSamples = Math.ceil(0.030 * sampleRate);
    this._fadeCounter = 0;

    // Fallback resampling state
    this._resamplePhase = 0;
    this._lastSrcSample = 0;
    this._warnedFallback = false;

    // Stream control
    this._active     = false;
    this._endPending = false;
    this._responseId = null;
    this._clockStarted = false;
    this._playedFrames = 0;

    this.port.onmessage = (e) => {
      const msg = e.data;
      if (msg.type === 'chunk') {
        if (this._active) this._enqueue(msg.pcm);
      } else if (msg.type === 'start') {
        // New response: flush everything and start clean (prevents cancel resurrection)
        this._flushAll();
        this._active = true;
        this._endPending = false;
        this._responseId = msg.response_id ?? null;
      } else if (msg.type === 'cancel') {
        this._active = false;
        this._endPending = false;
        this._buffering = false;
        if (this._filled > 0) {
          this._fading = true;
          this._fadeCounter = 0;
        } else {
          this._flushAll();
        }
      } else if (msg.type === 'end') {
        this._active = false;
        this._endPending = true;
        // Flush deferred resampler tail
        if (!this._native24k) this._flushResampleTail();
        // Force playback start even if below startup threshold (short audio fix)
        this._buffering = false;
      }
    };
  }

  _flushAll() {
    this._writePos = 0;
    this._readPos  = 0;
    this._filled   = 0;
    this._fading      = false;
    this._fadeCounter = 0;
    this._resamplePhase  = 0;
    this._lastSrcSample  = 0;
    this._buffering  = true;
    this._endPending = false;
    this._clockStarted = false;
    this._playedFrames = 0;
    this._responseId = null;
  }

  _enqueue(pcmBuffer) {
    const src = new Int16Array(pcmBuffer);
    const srcLen = src.length;
    if (srcLen === 0) return;

    if (this._native24k) {
      // No resampling: 24kHz in → 24kHz out, browser resamples to output device
      for (let i = 0; i < srcLen; i++) this._writeSample(src[i] / 32768);
    } else {
      if (!this._warnedFallback) {
        this._warnedFallback = true;
        this.port.postMessage({ type: 'warn', msg: '已回退到软件重采样' });
      }
      this._enqueueFallback(src, srcLen);
    }

    let rmsSum = 0;
    for (let i = 0; i < srcLen; i++) rmsSum += (src[i] / 32768) ** 2;
    const db = rmsSum < 1e-10 * srcLen ? -100 : 20 * Math.log10(Math.sqrt(rmsSum / srcLen));
    this.port.postMessage({ type: 'level', db });
  }

  _enqueueFallback(src, srcLen) {
    // Build ext: [prevLastSample, src[0]..src[srcLen-1]]
    const ext = new Float32Array(srcLen + 1);
    ext[0] = this._lastSrcSample;
    for (let i = 0; i < srcLen; i++) ext[i + 1] = src[i] / 32768;

    const ratio = sampleRate / SRC_RATE;
    while (this._resamplePhase < srcLen) {
      const p  = this._resamplePhase + 1;
      const i0 = Math.floor(p);
      const frac = p - i0;
      const i1 = i0 + 1;
      if (i1 >= ext.length) break; // defer: needs first sample of next chunk
      this._writeSample(ext[i0] * (1 - frac) + ext[i1] * frac);
      this._resamplePhase += 1 / ratio;
    }

    this._lastSrcSample = ext[srcLen];
    this._resamplePhase -= srcLen;
  }

  _flushResampleTail() {
    // Emit deferred tail samples using last-known sample as constant extrapolation
    const ratio = sampleRate / SRC_RATE;
    while (this._resamplePhase < 0) {
      this._writeSample(this._lastSrcSample);
      this._resamplePhase += 1 / ratio;
    }
  }

  _writeSample(s) {
    if (this._filled >= this._buf.length) return;
    this._buf[this._writePos] = s;
    this._writePos = (this._writePos + 1) % this._buf.length;
    this._filled++;
  }

  _readSample() {
    if (this._filled === 0) return 0;
    const s = this._buf[this._readPos];
    this._readPos = (this._readPos + 1) % this._buf.length;
    this._filled--;
    return s;
  }

  process(_inputs, outputs) {
    const out = outputs[0] && outputs[0][0];
    if (!out) return true;

    if (this._buffering) {
      if (this._filled >= this._startupSamples) {
        this._buffering = false;
      } else {
        out.fill(0);
        // Empty audio: drain immediately during buffering
        if (this._endPending && this._filled === 0) {
          this._endPending = false;
          this.port.postMessage({ type: 'drained', response_id: this._responseId });
        }
        return true;
      }
    }

    if (this._fading) {
      for (let i = 0; i < out.length; i++) {
        const gain = Math.max(0, 1 - this._fadeCounter / this._fadeSamples);
        out[i] = this._readSample() * gain;
        this._fadeCounter++;
      }
      if (this._fadeCounter >= this._fadeSamples) {
        this._fading = false;
        this._flushAll();
      }
      return true;
    }

    const audibleFrames = Math.min(out.length, this._filled);
    if (audibleFrames > 0 && !this._clockStarted) {
      this._clockStarted = true;
      this.port.postMessage({ type: 'playback_clock_start', response_id: this._responseId,
        at: currentTime });
    }
    for (let i = 0; i < out.length; i++) {
      out[i] = this._readSample();
    }
    if (audibleFrames > 0) {
      this._playedFrames += audibleFrames;
      this.port.postMessage({ type: 'playback_clock', response_id: this._responseId,
        seconds: this._playedFrames / sampleRate, at: currentTime });
    }

    if (this._endPending && this._filled === 0) {
      this._endPending = false;
      this._buffering = true;
      this.port.postMessage({ type: 'drained', response_id: this._responseId });
    }

    return true;
  }
}

registerProcessor('audio-playback', AudioPlaybackProcessor);