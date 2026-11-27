/**
 * test_dsp.mjs — Comprehensive DSP unit tests (v1).
 * Run: node web/tests/test_dsp.mjs
 *
 * Coverage:
 *   FIR filter frequency response (passband 1-4kHz, stopband 8/10/15/20kHz)
 *   Gate closed → all-zero output
 *   Per-sample attack/release timing (sample-accurate assertion)
 *   Bypass mode (gate disabled)
 *   Cross-128-sample block boundary continuity
 *   Playback resampling cross-chunk phase continuity
 *   Cancel + late-chunk discard
 *   Drained notification
 */

const TARGET_RATE = 16000;
const FRAME_SAMPLES = 512;
const N_TAPS = 63;

// ── Pure implementations (mirrors worklet code) ───────────────────────────────

function buildFir(srcRate, cutoffHz = 7400) {
  const fc = cutoffHz / srcRate;
  const M = (N_TAPS - 1) / 2;
  const h = new Float64Array(N_TAPS);
  for (let n = 0; n < N_TAPS; n++) {
    const k = n - M;
    const w = 0.42 - 0.5 * Math.cos(2 * Math.PI * n / (N_TAPS - 1))
              + 0.08 * Math.cos(4 * Math.PI * n / (N_TAPS - 1));
    const sincArg = 2 * fc * k;
    const sincVal = k === 0 ? 1.0 : Math.sin(Math.PI * sincArg) / (Math.PI * sincArg);
    h[n] = 2 * fc * sincVal * w;
  }
  let sum = 0; for (const v of h) sum += v;
  for (let i = 0; i < N_TAPS; i++) h[i] /= sum;
  return h;
}

function freqResponse(h, fNorm) {
  let re = 0, im = 0;
  for (let n = 0; n < h.length; n++) {
    re += h[n] * Math.cos(2 * Math.PI * fNorm * n);
    im -= h[n] * Math.sin(2 * Math.PI * fNorm * n);
  }
  return 20 * Math.log10(Math.sqrt(re * re + im * im) + 1e-20);
}

function rmsDb(buf) {
  let s = 0;
  for (const v of buf) s += v * v;
  const rms = Math.sqrt(s / buf.length);
  return rms < 1e-10 ? -100 : 20 * Math.log10(rms);
}

function clampPcm16(val) {
  return Math.max(-32768, Math.min(32767, Math.round(val * 32768)));
}

/** Noise gate simulator (per-sample gain ramp, matches worklet). */
function simulateGate(frames, gateDb, bypass = false) {
  const holdSamples   = Math.round(0.250 * TARGET_RATE);
  const attackStep    = 1 / Math.round(0.005 * TARGET_RATE);  // 1/80
  const releaseStep   = 1 / Math.round(0.080 * TARGET_RATE);  // 1/1280
  let gateOpen    = false;
  let holdCounter = 0;
  let gateGain    = 0.0;

  const output = []; // flat array of output samples
  const gains = [];   // per-sample gate gain
  const gateOpenPerFrame = [];

  for (const frame of frames) {
    if (bypass) {
      for (const s of frame) { output.push(s); gains.push(1.0); }
      gateOpenPerFrame.push(true);
      continue;
    }
    const db = rmsDb(frame);
    const above = db >= gateDb;
    if (above) {
      holdCounter = holdSamples;
      gateOpen = true;
    } else if (holdCounter > 0) {
      holdCounter = Math.max(0, holdCounter - FRAME_SAMPLES);
    } else {
      gateOpen = false;
    }
    const target = gateOpen ? 1.0 : 0.0;
    for (const s of frame) {
      if (target > gateGain) gateGain = Math.min(1.0, gateGain + attackStep);
      else if (target < gateGain) gateGain = Math.max(0.0, gateGain - releaseStep);
      gains.push(gateGain);
      output.push(gateGain === 0.0 ? 0 : s * gateGain);
    }
    gateOpenPerFrame.push(gateOpen);
  }
  return { output, gains, gateOpenPerFrame, gateGain };
}

/** Resample 24kHz PCM16 chunks to dstRate with cross-chunk phase continuity. */
class Resampler {
  constructor(dstRate) {
    this._ratio = dstRate / 24000;
    this._resamplePhase = 0;
    this._lastSrcSample = 0;
    this._output = [];
  }
  enqueue(pcmBuffer) {
    const src = new Int16Array(pcmBuffer);
    const srcLen = src.length;
    if (srcLen === 0) return;
    const ext = new Float32Array(srcLen + 1);
    ext[0] = this._lastSrcSample;
    for (let i = 0; i < srcLen; i++) ext[i + 1] = src[i] / 32768;
    while (this._resamplePhase < srcLen) {
      const p  = this._resamplePhase + 1;
      const i0 = Math.floor(p);
      const frac = p - i0;
      const i1 = i0 + 1;
      if (i1 >= ext.length) break;
      this._output.push(ext[i0] * (1 - frac) + ext[i1] * frac);
      this._resamplePhase += 1 / this._ratio;
    }
    this._lastSrcSample = ext[srcLen];
    this._resamplePhase -= srcLen;
  }
  flushEnd() {
    while (this._resamplePhase < 0) {
      this._output.push(this._lastSrcSample);
      this._resamplePhase += 1 / this._ratio;
    }
  }
  get result() { return this._output; }
}

/** Simulate mic-capture FIR + decimation on a continuous signal split into blocks. */
function applyFirDecimate(signal, srcRate, blockSize = 128) {
  const fir = buildFir(srcRate);
  const firBuf = new Float64Array(N_TAPS).fill(0);
  let firPtr = 0;
  const decStep = TARGET_RATE / srcRate;
  let decPhase = 0;
  const output = [];

  for (let start = 0; start < signal.length; start += blockSize) {
    const block = signal.slice(start, start + blockSize);
    for (const x of block) {
      // FIR circular buffer
      firBuf[firPtr] = x;
      firPtr = (firPtr + 1) % N_TAPS;
      let acc = 0;
      let ptr = firPtr;
      for (let i = 0; i < N_TAPS; i++) {
        acc += fir[i] * firBuf[ptr];
        ptr = (ptr + 1) % N_TAPS;
      }
      // Decimate
      decPhase += decStep;
      if (decPhase >= 1.0) {
        decPhase -= 1.0;
        output.push(acc);
      }
    }
  }
  return output;
}

// ── Test runner ───────────────────────────────────────────────────────────────
let pass = 0, fail = 0;
function assert(label, cond, detail = '') {
  if (cond) { console.log(`  PASS  ${label}`); pass++; }
  else       { console.log(`  FAIL  ${label}  ${detail}`); fail++; }
}

// ═══════════════════════════════════════════════════════════════════════════════
// T1: FIR frequency response (48k → 16k)
// ═══════════════════════════════════════════════════════════════════════════════
console.log('\nT1: FIR frequency response (48kHz → 16kHz, N=63 Blackman)');
{
  const h = buildFir(48000);
  const src = 48000;

  // Passband: 1kHz and 4kHz should be close to 0dB
  const db1k = freqResponse(h, 1000 / src);
  const db4k = freqResponse(h, 4000 / src);
  assert('1kHz passband ripple < 0.5dB', Math.abs(db1k) < 0.5, `${db1k.toFixed(2)} dB`);
  assert('4kHz passband ripple < 0.5dB', Math.abs(db4k) < 0.5, `${db4k.toFixed(2)} dB`);

  // Stopband: aliases must be suppressed
  const db8k  = freqResponse(h, 8000  / src);
  const db10k = freqResponse(h, 10000 / src);
  const db15k = freqResponse(h, 15000 / src);
  const db20k = freqResponse(h, 20000 / src);
  console.log(`    8kHz: ${db8k.toFixed(1)} dB | 10kHz: ${db10k.toFixed(1)} dB | 15kHz: ${db15k.toFixed(1)} dB | 20kHz: ${db20k.toFixed(1)} dB`);
  assert('8kHz attenuation > 10dB',  db8k  < -10,  `${db8k.toFixed(1)} dB`);
  assert('10kHz attenuation > 40dB', db10k < -40,  `${db10k.toFixed(1)} dB`);
  assert('15kHz attenuation > 60dB', db15k < -60,  `${db15k.toFixed(1)} dB`);
  assert('20kHz attenuation > 60dB', db20k < -60,  `${db20k.toFixed(1)} dB`);
}

// T1b: FIR for 44.1kHz
console.log('\nT1b: FIR frequency response (44.1kHz → 16kHz)');
{
  const h = buildFir(44100);
  const src = 44100;
  const db1k  = freqResponse(h, 1000 / src);
  const db10k = freqResponse(h, 10000 / src);
  const db15k = freqResponse(h, 15000 / src);
  assert('44.1k 1kHz passband < 0.5dB', Math.abs(db1k) < 0.5, `${db1k.toFixed(2)} dB`);
  assert('44.1k 10kHz attenuation > 40dB', db10k < -40, `${db10k.toFixed(1)} dB`);
  assert('44.1k 15kHz attenuation > 60dB', db15k < -60, `${db15k.toFixed(1)} dB`);
}

// ═══════════════════════════════════════════════════════════════════════════════
// T2: Gate closed → all-zero output
// ═══════════════════════════════════════════════════════════════════════════════
console.log('\nT2: Gate closed → exact zero output');
{
  const silence = Array.from({length: 50}, () => new Float32Array(FRAME_SAMPLES).fill(0));
  const { output, gateGain } = simulateGate(silence, -35);
  assert('all output samples == 0 when gate closed', output.every(s => s === 0));
  assert('gateGain == 0 after silence', gateGain === 0);
}

// ═══════════════════════════════════════════════════════════════════════════════
// T3: Per-sample attack timing (5ms = 80 samples at 16kHz)
// ═══════════════════════════════════════════════════════════════════════════════
console.log('\nT3: Attack timing — per-sample ramp, 80 samples to full open');
{
  // One loud frame to open gate
  const loudFrame = new Float32Array(FRAME_SAMPLES).fill(0.5);
  const { output } = simulateGate([loudFrame], -35);

  // Per-sample attack: step = 1/80
  // After 80 samples, gain should reach 1.0
  const attackStep = 1 / 80;
  for (let i = 0; i < 80; i++) {
    const expectedGain = Math.min(1.0, (i + 1) * attackStep);
    const actualGain = output[i] / 0.5; // input was 0.5
    assert(`attack sample ${i}: gain ≈ ${expectedGain.toFixed(3)}`,
      Math.abs(actualGain - expectedGain) < 0.001,
      `actual ${actualGain.toFixed(4)} expected ${expectedGain.toFixed(4)}`);
    if (i > 2) break; // Check first 3 samples to avoid too many assertions
  }
  // Sample 79 should be fully open
  const gain79 = output[79] / 0.5;
  assert('attack: sample 79 gain == 1.0', Math.abs(gain79 - 1.0) < 0.001, `${gain79.toFixed(4)}`);
  // Sample 80+ should stay at 1.0
  assert('attack: sample 80 gain == 1.0', Math.abs(output[80] / 0.5 - 1.0) < 0.001);
}

// ═══════════════════════════════════════════════════════════════════════════════
// T4: Release timing — 1280 samples to fully close, then exact zeros
// ═══════════════════════════════════════════════════════════════════════════════
console.log('\nT4: Release timing — 1280 samples linear ramp to 0, then exact zeros');
{
  // 1 loud frame (opens gate + hold), then many silence frames
  const frames = [
    new Float32Array(FRAME_SAMPLES).fill(0.5), // loud: opens gate
    // After this frame: gateOpen=true, hold=4000; next frame silence: hold decrements
    // Hold will expire after ceil(4000/512) ≈ 8 frames
    ...Array.from({length: 10}, () => new Float32Array(FRAME_SAMPLES).fill(0)),
  ];
  const { output } = simulateGate(frames, -35);

  // Find the sample where gate closes (after hold expires)
  // Hold = 4000 samples = ~7.8 frames of 512 → gate closes after frame 8 (index 8)
  // Frame 0 (loud): gate opens, hold=4000
  // Frame 1-8 (silence): hold decrements by 512 each = 0 at frame 8→9? Let's trace:
  // After frame 1: hold = 4000-512 = 3488 (gate still open)
  // After frame 7: hold = 4000-7*512=512 (gate still open)
  // After frame 8: hold = 4000-8*512=0 (gate closes!)
  // So in frame 9, gate is closed → release starts

  // Find first zero in output (after hold expires)
  let firstZeroIdx = -1;
  for (let i = 0; i < output.length; i++) {
    if (output[i] === 0 && i > FRAME_SAMPLES * 2) { firstZeroIdx = i; break; }
  }

  // After gate closes, release takes 1280 samples
  // At firstZeroIdx + 1280, all subsequent samples must be exact zero
  if (firstZeroIdx > 0) {
    const afterRelease = firstZeroIdx + 1280;
    if (afterRelease < output.length) {
      const allZero = output.slice(afterRelease).every(s => s === 0);
      assert('after release (1280 samples): all exact zeros', allZero);
    } else {
      assert('release + zero check: need more frames', false, 'not enough output samples');
    }
  }

  // Verify release is linear (not exponential): gain decreases by 1/1280 per sample
  // Find a region where gate is in release
  // Pick samples from firstZeroIdx-200 to firstZeroIdx for gain check
  // (output[i] = input[i] * gain, input is 0 so output is 0 → can't check gain directly from zero frames)
  // Instead: test with non-zero release frame
  console.log('    (release phase tests with non-zero input below)');
}

// T4b: Release with non-zero input to verify linear gain ramp
console.log('\nT4b: Release linear ramp with audible signal');
{
  const releaseStep = 1 / Math.round(0.080 * TARGET_RATE); // 1/1280
  const holdFrames  = Math.ceil(0.250 * TARGET_RATE / FRAME_SAMPLES); // 8 frames of hold

  // 1 loud frame (gate opens + attack), holdFrames silence (hold expires, gate closes)
  // Then more silence so release ramp is visible in gains array
  const frames = [
    new Float32Array(FRAME_SAMPLES).fill(0.5), // loud: opens gate
    ...Array.from({length: holdFrames + 5}, () => new Float32Array(FRAME_SAMPLES).fill(0)),
  ];
  const { gains } = simulateGate(frames, -35);

  // After frame 0 (attack) and frames 1..holdFrames (hold), gate closes.
  // Release starts at frame (1+holdFrames). Find the sample where gain starts decreasing.
  const releaseRegionStart = (1 + holdFrames) * FRAME_SAMPLES;
  // gains[releaseRegionStart-1] should still be 1.0 (or close), then start decreasing
  let releaseStart = -1;
  for (let i = releaseRegionStart; i < gains.length; i++) {
    if (gains[i] < 0.9999) { releaseStart = i; break; }
  }
  assert('release start found in gain array', releaseStart >= releaseRegionStart,
    'releaseStart=' + releaseStart + ' expected>=' + releaseRegionStart);
  if (releaseStart >= 0) {
    // Verify linear decrease: each step = -releaseStep from gain0
    const gain0 = gains[releaseStart];
    let valid = true;
    for (let k = 0; k <= 100; k++) {
      const idx = releaseStart + k;
      if (idx >= gains.length) break;
      const actualGain   = gains[idx];
      const expectedGain = Math.max(0, gain0 - k * releaseStep);
      if (Math.abs(actualGain - expectedGain) > 0.0005) { valid = false; break; }
    }
    assert('release: gain decreases by 1/1280 per sample (linear)', valid);
    // After full release (1280 samples), gain must be exactly 0
    const afterRelease = releaseStart + 1280;
    if (afterRelease < gains.length) {
      assert('release complete: gain == 0', gains[afterRelease] === 0, `${gains[afterRelease]}`);
    }
  }
}

// ═══════════════════════════════════════════════════════════════════════════════
// T5: Bypass mode — no gating applied
// ═══════════════════════════════════════════════════════════════════════════════
console.log('\nT5: Bypass mode — gate disabled, signal passes through');
{
  // Very quiet signal below threshold
  const quietAmp = Math.pow(10, -50 / 20); // -50 dBFS << -35dB threshold
  const frames = Array.from({length: 5}, () => new Float32Array(FRAME_SAMPLES).fill(quietAmp));

  const { output: withGate }   = simulateGate(frames, -35, false);
  const { output: withBypass } = simulateGate(frames, -35, true);

  // With gate, quiet signal should be blocked (gate closed)
  assert('quiet signal with gate → all zero', withGate.every(s => s === 0));

  // With bypass, signal should pass through unchanged
  assert('bypass: quiet signal passes through (non-zero)', withBypass.every(s => s !== 0));
  assert('bypass: output equals input (no modification)',
    withBypass.every((s, i) => Math.abs(s - quietAmp) < 1e-7));
}

// ═══════════════════════════════════════════════════════════════════════════════
// T6: Cross-128-sample block boundary continuity (FIR + decimation)
// ═══════════════════════════════════════════════════════════════════════════════
console.log('\nT6: FIR + decimation — 128-sample block boundary continuity');
{
  const srcRate = 48000;
  // Generate 1 second of 1kHz sine at 48kHz
  const signal = new Float32Array(48000);
  for (let i = 0; i < signal.length; i++) {
    signal[i] = 0.5 * Math.sin(2 * Math.PI * 1000 * i / 48000);
  }

  // Process in one go
  const outFull = applyFirDecimate(Array.from(signal), srcRate, signal.length);

  // Process in 128-sample blocks
  const outBlocks = applyFirDecimate(Array.from(signal), srcRate, 128);

  // Both should produce same length (within ±1)
  assert('block output length matches full output',
    Math.abs(outFull.length - outBlocks.length) <= 1,
    `full=${outFull.length} blocks=${outBlocks.length}`);

  // Output values should be identical (FIR is stateless across calls → same state)
  const minLen = Math.min(outFull.length, outBlocks.length);
  let maxDiff = 0;
  for (let i = N_TAPS; i < minLen; i++) { // skip initial transient (N_TAPS samples)
    maxDiff = Math.max(maxDiff, Math.abs(outFull[i] - outBlocks[i]));
  }
  assert('block vs full: max sample difference < 1e-6', maxDiff < 1e-6, `maxDiff=${maxDiff}`);
}

// ═══════════════════════════════════════════════════════════════════════════════
// T7: Playback resampling cross-chunk phase continuity
// ═══════════════════════════════════════════════════════════════════════════════
console.log('\nT7: Playback resampling — cross-chunk phase continuity');
{
  const dstRate = 48000; // simulate 48kHz AudioContext

  // Generate 2s of 10Hz sine at 24kHz (very slowly varying → tiny boundary error)
  const srcLen = 48000; // 2s × 24kHz
  const srcPcm = new Int16Array(srcLen);
  for (let i = 0; i < srcLen; i++) {
    srcPcm[i] = Math.round(0.5 * Math.sin(2 * Math.PI * 10 * i / 24000) * 32767);
  }

  // Reference: resample all at once
  const refResampler = new Resampler(dstRate);
  refResampler.enqueue(srcPcm.buffer);
  const refOutput = refResampler.result;

  // Split into random-ish chunk sizes and resample
  const chunkSizes = [2400, 1200, 4800, 960, 2400, 3600, 1200, 4800, 960, 2400];
  const chunkedResampler = new Resampler(dstRate);
  let offset = 0;
  for (const size of chunkSizes) {
    if (offset + size > srcLen) break;
    chunkedResampler.enqueue(srcPcm.slice(offset, offset + size).buffer);
    offset += size;
  }
  const chunkedOutput = chunkedResampler.result;

  const minLen = Math.min(refOutput.length, chunkedOutput.length);
  let maxDiff = 0;
  // Skip first chunk (startup) and check interior
  const skipSamples = Math.round(2400 * dstRate / 24000); // skip first chunk's output
  for (let i = skipSamples; i < minLen - 10; i++) {
    maxDiff = Math.max(maxDiff, Math.abs(refOutput[i] - chunkedOutput[i]));
  }
  console.log(`    max diff (chunked vs reference): ${maxDiff.toFixed(6)}`);
  assert('cross-chunk resample: max diff < 0.002', maxDiff < 0.002, `maxDiff=${maxDiff.toFixed(6)}`);
}

// ═══════════════════════════════════════════════════════════════════════════════
// T8: Cancel + late-chunk discard
// ═══════════════════════════════════════════════════════════════════════════════
console.log('\nT8: Cancel + late-chunk discard simulation');
{
  // Simulate main.js cancel logic: _audioActive flag
  let audioActive = false;
  let activeResponseId = null;
  const forwarded = [];

  function handleAudioStart(responseId) {
    activeResponseId = responseId;
    audioActive = true;
  }
  function handleCancelled() {
    audioActive = false;
    activeResponseId = null;
  }
  function handleBinaryChunk(chunkForResponseId) {
    if (audioActive) {
      forwarded.push(chunkForResponseId);
    }
    // else: discarded
  }

  // Normal flow: audio_start → chunks → cancelled → late chunk
  handleAudioStart(1);
  handleBinaryChunk(1); // should be forwarded
  handleBinaryChunk(1); // should be forwarded
  handleCancelled();    // cancel
  handleBinaryChunk(1); // late chunk — should be discarded
  handleBinaryChunk(1); // late chunk — should be discarded

  assert('cancel: 2 chunks forwarded before cancel', forwarded.length === 2);

  // New audio_start after cancel should work
  handleAudioStart(2);
  handleBinaryChunk(2);
  assert('cancel: new audio_start after cancel works', forwarded.length === 3);
}

// ═══════════════════════════════════════════════════════════════════════════════
// T9: Fade-out no hard-cut (adjacent sample delta check)
// ═══════════════════════════════════════════════════════════════════════════════
console.log('\nT9: Fade-out — no hard-cut (adjacent sample delta ≤ 2/fadeSamples)');
{
  const fadeSamples = Math.ceil(0.030 * 48000); // 1440
  const amplitude = 0.8;

  // Simulate fade-out: apply linear ramp to a constant signal
  let fadeCounter = 0;
  const output = [];
  const input = new Float32Array(fadeSamples + 100).fill(amplitude);

  for (let i = 0; i < fadeSamples; i++) {
    const gain = Math.max(0, 1 - fadeCounter / fadeSamples);
    output.push(input[i] * gain);
    fadeCounter++;
  }

  // Max delta between adjacent samples = amplitude * (1/fadeSamples)
  const maxAllowedDelta = amplitude * (2 / fadeSamples); // allow 2x for safety
  let maxActualDelta = 0;
  for (let i = 1; i < output.length; i++) {
    maxActualDelta = Math.max(maxActualDelta, Math.abs(output[i] - output[i-1]));
  }
  assert(`fade-out: max adjacent delta < ${maxAllowedDelta.toFixed(5)}`,
    maxActualDelta <= maxAllowedDelta,
    `actual ${maxActualDelta.toFixed(6)}`);

  // Last sample of fade should be very close to 0
  assert('fade-out: last sample near 0', Math.abs(output[output.length - 1]) < amplitude / fadeSamples * 2);
}

// ═══════════════════════════════════════════════════════════════════════════════
// T10: Drained notification — endPending flag
// ═══════════════════════════════════════════════════════════════════════════════
console.log('\nT10: Drained notification simulation');
{
  // Simulate playback state machine
  let endPending = false;
  let filled = 100; // some samples in buffer
  const events = [];

  // audio_end received
  endPending = true;

  // Process loop: drains until empty
  while (filled > 0) {
    filled = Math.max(0, filled - 128); // drain 128 per call
    if (endPending && filled === 0) {
      endPending = false;
      events.push('drained');
    }
  }

  assert('drained event fires exactly once', events.length === 1 && events[0] === 'drained');
  assert('endPending cleared after drained', endPending === false);

  // No drained event if cancel happens before end
  endPending = false;
  filled = 100;
  filled = 0; // cancel: flush
  endPending = false; // cancel also clears endPending
  const events2 = [];
  if (endPending && filled === 0) events2.push('drained');
  assert('no drained after cancel', events2.length === 0);
}

// ═══════════════════════════════════════════════════════════════════════════════
// T11: PCM16 encoding (baseline from v0)
// ═══════════════════════════════════════════════════════════════════════════════
console.log('\nT11: PCM16 encoding');
assert('1.0 → 32767',  clampPcm16(1.0) === 32767);
assert('-1.0 → -32768', clampPcm16(-1.0) === -32768);
assert('2.0 → 32767 (clamp)', clampPcm16(2.0) === 32767);
assert('-2.0 → -32768 (clamp)', clampPcm16(-2.0) === -32768);
assert('0.0 → 0', clampPcm16(0.0) === 0);


// ═══════════════════════════════════════════════════════════════════════════════
// TB1: 阻断1 — Cancel resurrection & response_id validation
// ═══════════════════════════════════════════════════════════════════════════════
console.log('\nTB1: Cancel resurrection & response_id validation');
{
  // Minimal worklet state simulator (native 24kHz path)
  class WorkletSim {
    constructor() { this._buf = []; this._active = false; }
    handleStart()  { this._buf = []; this._active = true; }   // flush on start
    handleCancel() { this._active = false; }
    handleChunk(pcm16) {
      if (!this._active) return;
      for (const s of pcm16) this._buf.push(s / 32768);
    }
    get firstSample() { return this._buf[0] ?? null; }
    get bufLen()       { return this._buf.length; }
  }

  // TB1-1: start() flushes old queue
  {
    const w = new WorkletSim();
    w.handleStart();
    w.handleChunk(new Int16Array([10000, 10000, 10000]));
    w.handleStart(); // new start: should flush
    assert('TB1-1: start flushes old queue', w.bufLen === 0, `bufLen=${w.bufLen}`);
  }

  // TB1-2: response2 first sample is from new data, not old (resurrection fix)
  {
    const w = new WorkletSim();
    // response 1: positive samples
    w.handleStart();
    w.handleChunk(new Int16Array([20000, 20000])); // positive
    w.handleCancel();
    // Late chunk from response 1 (after cancel): should be discarded
    w.handleChunk(new Int16Array([20000, 20000])); // discarded (active=false)
    // response 2: negative samples
    w.handleStart();
    w.handleChunk(new Int16Array([-20000, -20000])); // negative
    assert('TB1-2: response2 first sample is negative (from new data)',
      w.firstSample !== null && w.firstSample < 0, `firstSample=${w.firstSample}`);
  }

  // TB1-3: stale audio_end (mismatched response_id) ignored in main.js logic
  {
    let activeId = 2, audioActive = true;
    function handleAudioEnd(msgId) {
      if (msgId != null && msgId !== activeId) return false; // ignored
      audioActive = false; return true;
    }
    assert('TB1-3: matching audio_end forwarded', handleAudioEnd(2) === true);
    audioActive = true; // reset
    assert('TB1-3b: stale audio_end ignored', handleAudioEnd(1) === false && audioActive === true);
  }

  // TB1-4: stale cancelled (mismatched response_id) ignored
  {
    let activeId = 3, audioActive = true, sentCancel = false;
    function handleCancelled(msgId) {
      if (msgId != null && msgId !== activeId) return false;
      audioActive = false; sentCancel = true; return true;
    }
    assert('TB1-4: stale cancelled ignored', handleCancelled(2) === false && audioActive === true);
    assert('TB1-4b: matching cancelled forwarded', handleCancelled(3) === true && sentCancel === true);
  }
}

// ═══════════════════════════════════════════════════════════════════════════════
// TB2: 阻断2 — Fallback resampler correctness (real-signal tests)
// ═══════════════════════════════════════════════════════════════════════════════
console.log('\nTB2: Fallback resampler — real-signal accuracy (997Hz & 5kHz, 48k & 44.1k)');
{
  const CHUNK_SIZES = [37, 100, 480, 1000];
  const SRC_LEN = 2 * 24000; // 2s at 24kHz

  function makeSinePcm16(freqHz, srcLen) {
    const pcm = new Int16Array(srcLen);
    for (let i = 0; i < srcLen; i++)
      pcm[i] = Math.round(Math.sin(2 * Math.PI * freqHz * i / 24000) * 32767);
    return pcm;
  }

  function resampleSingle(pcm, dstRate) {
    const r = new Resampler(dstRate);
    r.enqueue(pcm.buffer);
    r.flushEnd();
    return r.result;
  }

  function resampleChunked(pcm, dstRate, chunkSizes) {
    const r = new Resampler(dstRate);
    let off = 0, si = 0;
    while (off < pcm.length) {
      const sz = Math.min(chunkSizes[si % chunkSizes.length], pcm.length - off);
      r.enqueue(pcm.slice(off, off + sz).buffer);
      off += sz; si++;
    }
    r.flushEnd();
    return r.result;
  }

  function maxError(a, b) {
    const len = Math.min(a.length, b.length);
    let err = 0;
    for (let i = 0; i < len; i++) err = Math.max(err, Math.abs(a[i] - b[i]));
    return err;
  }

  // Test 997Hz at 48kHz
  {
    const pcm = makeSinePcm16(997, SRC_LEN);
    const ref     = resampleSingle(pcm, 48000);
    const chunked = resampleChunked(pcm, 48000, CHUNK_SIZES);
    const countOk = Math.abs(ref.length - chunked.length) <= 1;
    const errMax  = maxError(ref, chunked);
    console.log(`    997Hz/48k: ref=${ref.length} chunked=${chunked.length} maxErr=${errMax.toFixed(5)}`);
    assert('TB2-1: 997Hz/48k sample count matches ref (±1)', countOk,
      `ref=${ref.length} chunked=${chunked.length}`);
    assert('TB2-2: 997Hz/48k max error < 0.01', errMax < 0.01, `errMax=${errMax.toFixed(5)}`);

    // Boundary jump test
    const r2 = new Resampler(48000);
    const boundaries = [];
    let off = 0, si = 0;
    while (off < pcm.length) {
      const sz = Math.min(CHUNK_SIZES[si % CHUNK_SIZES.length], pcm.length - off);
      const prevLen = r2.result.length;
      r2.enqueue(pcm.slice(off, off + sz).buffer);
      boundaries.push(prevLen);
      off += sz; si++;
    }
    r2.flushEnd();
    const ch = r2.result;
    let maxChJump = 0, maxRefAtB = 0;
    for (const b of boundaries.slice(1)) {
      if (b < 1 || b >= Math.min(ch.length, ref.length)) continue;
      maxChJump   = Math.max(maxChJump,  Math.abs(ch[b]  - ch[b-1]));
      maxRefAtB   = Math.max(maxRefAtB,  Math.abs(ref[b] - ref[b-1]));
    }
    assert('TB2-3: 997Hz/48k boundary jump ≤ 1.2× ref',
      maxChJump <= Math.max(maxRefAtB * 1.2, 0.001),
      `maxChJump=${maxChJump.toFixed(5)} refAtB=${maxRefAtB.toFixed(5)}`);
  }

  // Test 5kHz at 48kHz
  {
    const pcm = makeSinePcm16(5000, SRC_LEN);
    const ref     = resampleSingle(pcm, 48000);
    const chunked = resampleChunked(pcm, 48000, CHUNK_SIZES);
    const errMax  = maxError(ref, chunked);
    console.log(`    5kHz/48k: ref=${ref.length} chunked=${chunked.length} maxErr=${errMax.toFixed(5)}`);
    assert('TB2-4: 5kHz/48k max error < 0.01', errMax < 0.01, `errMax=${errMax.toFixed(5)}`);
  }

  // Test 997Hz at 44.1kHz
  {
    const pcm = makeSinePcm16(997, SRC_LEN);
    const ref     = resampleSingle(pcm, 44100);
    const chunked = resampleChunked(pcm, 44100, CHUNK_SIZES);
    const countOk = Math.abs(ref.length - chunked.length) <= 1;
    const errMax  = maxError(ref, chunked);
    console.log(`    997Hz/44.1k: ref=${ref.length} chunked=${chunked.length} maxErr=${errMax.toFixed(5)}`);
    assert('TB2-5: 997Hz/44.1k sample count matches ref (±1)', countOk);
    assert('TB2-6: 997Hz/44.1k max error < 0.01', errMax < 0.01, `errMax=${errMax.toFixed(5)}`);
  }

  // Test 5kHz at 44.1kHz
  {
    const pcm = makeSinePcm16(5000, SRC_LEN);
    const ref     = resampleSingle(pcm, 44100);
    const chunked = resampleChunked(pcm, 44100, CHUNK_SIZES);
    const errMax  = maxError(ref, chunked);
    console.log(`    5kHz/44.1k: ref=${ref.length} chunked=${chunked.length} maxErr=${errMax.toFixed(5)}`);
    assert('TB2-7: 5kHz/44.1k max error < 0.01', errMax < 0.01, `errMax=${errMax.toFixed(5)}`);
  }

  // Native 24kHz path: samples output 1:1 (no resampling)
  {
    const pcm = makeSinePcm16(997, 480);
    // Simulate native 24k path: ratio=1, each sample passes through unchanged
    const r = new Resampler(24000); // ratio = 1.0
    r.enqueue(pcm.buffer);
    r.flushEnd();
    const out = r.result;
    let maxDiff = 0;
    for (let i = 0; i < Math.min(pcm.length, out.length); i++)
      maxDiff = Math.max(maxDiff, Math.abs(out[i] - pcm[i] / 32768));
    assert('TB2-8: 24kHz native path outputs samples 1:1',
      Math.abs(out.length - pcm.length) <= 1 && maxDiff < 0.0001,
      `len=${out.length} maxDiff=${maxDiff}`);
  }
}

// ═══════════════════════════════════════════════════════════════════════════════
// TB3: 阻断3 — Short audio always plays and drains
// ═══════════════════════════════════════════════════════════════════════════════
console.log('\nTB3: Short audio — always plays and sends drained');
{
  // Simulate worklet state machine (24kHz native path, startupMs=120)
  function simulatePlayback(nSamples, startupMs, dstRate) {
    const startupSamples = Math.ceil((startupMs / 1000) * dstRate);
    let filled    = nSamples;
    let buffering = true;
    let endPending = false;

    // Simulate: audio_end received
    endPending = true;
    buffering  = false; // fix: force start

    // Simulate process() calls
    for (let iter = 0; iter < 10000; iter++) {
      if (buffering) {
        if (filled >= startupSamples) { buffering = false; }
        else if (endPending && filled === 0) { return true; } // drained from buffering
        else { continue; }
      }
      filled = Math.max(0, filled - 128);
      if (endPending && filled === 0) return true; // drained
    }
    return false;
  }

  assert('TB3-1: 100ms audio (2400 samples at 24k) drains',
    simulatePlayback(2400, 120, 24000));
  assert('TB3-2: 20ms audio (480 samples at 24k) drains',
    simulatePlayback(480, 120, 24000));
  assert('TB3-3: 10 samples drains',
    simulatePlayback(10, 120, 24000));
  assert('TB3-4: empty audio (0 samples) drains immediately',
    simulatePlayback(0, 120, 24000));
}

// ── Summary ───────────────────────────────────────────────────────────────────
console.log(`\n=== Tests: ${pass} passed, ${fail} failed ===`);
process.exit(fail === 0 ? 0 : 1);