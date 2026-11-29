/**
 * main.js — Voice call frontend logic (v2)
 * Manages WebSocket connection, AudioWorklet pipeline,
 * state machine, and UI updates.
 *
 * Changes vs v1:
 * - Dedicated 24kHz AudioContext for playback; falls back to shared context.
 * - audio_end / cancelled validate response_id before forwarding to worklet.
 * - Duplicate audio_start flushes old response (worklet handles via start msg).
 * - cleanup() closes separate playbackCtx.
 */

// ── State machine ─────────────────────────────────────────────────────────────
const STATES = {
  IDLE:         'idle',
  CONNECTING:   'connecting',
  LISTENING:    'listening',
  USER_SPEAKING:'user_speaking',
  THINKING:     'thinking',
  SPEAKING:     'speaking',
  ERROR:        'error',
};

const STATE_LABELS = {
  idle:          '待机',
  connecting:    '连接中…',
  listening:     '聆听',
  user_speaking: '您在说话…',
  thinking:      '思考中…',
  speaking:      'AI 说话',
  error:         '错误',
};

// ── Settings ──────────────────────────────────────────────────────────────────
function defaultWsUrl() {
  const proto = location.protocol === 'https:' ? 'wss:' : 'ws:';
  return `${proto}//${location.host}/ws`;
}

function loadSettings() {
  try {
    const s = JSON.parse(localStorage.getItem('voice_settings') || '{}');
    return {
      wsUrl:    s.wsUrl    ?? defaultWsUrl(),
      gateDb:   s.gateDb   ?? -35,
      bypass:   s.bypass   ?? false,
      deviceId: s.deviceId ?? '',
    };
  } catch { return { wsUrl: defaultWsUrl(), gateDb: -35, bypass: false, deviceId: '' }; }
}

function saveSettings(s) {
  localStorage.setItem('voice_settings', JSON.stringify(s));
}

// ── DOM refs ──────────────────────────────────────────────────────────────────
const orb        = document.getElementById('orb');
const statusText = document.getElementById('status-text');
const btnCall    = document.getElementById('btn-call');
const btnMute    = document.getElementById('btn-mute');
const btnSettings= document.getElementById('btn-settings');
const settingsPanel = document.getElementById('settings-panel');
const transcriptEl  = document.getElementById('transcript');
const subtitleEl    = document.getElementById('subtitle');
const wsUrlInput    = document.getElementById('ws-url');
const gateSlider    = document.getElementById('gate-slider');
const gateValue     = document.getElementById('gate-value');
const bypassCheck   = document.getElementById('gate-bypass');
const deviceSelect  = document.getElementById('device-select');
const btnSaveSettings = document.getElementById('btn-save-settings');

// ── App state ─────────────────────────────────────────────────────────────────
let settings = loadSettings();
let callState = STATES.IDLE;
let ws = null;
let audioCtx = null;
let playbackCtx = null;   // dedicated 24kHz context; may equal audioCtx if fallback
let micStream = null;
let captureNode = null;
let playbackNode = null;
let muted = false;

// Audio stream tracking
let _activeResponseId = null;
let _audioActive = false;
let _subtitles = [];
let _subtitleStartAt = null;
let _subtitlePlayedSeconds = 0;
let _subtitleFrame = null;
let _subtitleLastClockAt = null;

function clearSubtitles() {
  if (_subtitleFrame !== null) cancelAnimationFrame(_subtitleFrame);
  _subtitleFrame = null;
  _subtitles = [];
  _subtitleStartAt = null;
  _subtitlePlayedSeconds = 0;
  _subtitleLastClockAt = null;
  if (subtitleEl) {
    subtitleEl.textContent = '';
    subtitleEl.hidden = true;
  }
}

function updateSubtitle() {
  if (_activeResponseId === null || !subtitleEl || !playbackCtx || _subtitleStartAt === null) return;
  // The worklet reports rendered frames, not queued/received PCM. Interpolate
  // at most 50 ms between reports using the playback AudioContext clock.
  const elapsed = Math.max(0, _subtitlePlayedSeconds + Math.max(0, Math.min(0.05,
    playbackCtx.currentTime - (_subtitleLastClockAt ?? playbackCtx.currentTime))));
  const current = _subtitles.find(s => elapsed >= s.start_s && elapsed < s.end_s);
  subtitleEl.textContent = current?.text ?? '';
  subtitleEl.hidden = !current;
  _subtitleFrame = requestAnimationFrame(() => {
    _subtitleFrame = null;
    updateSubtitle();
  });
}

function addSubtitle(msg) {
  if (!_audioActive || msg.version !== 1 ||
      msg.response_id !== _activeResponseId ||
      typeof msg.text !== 'string' || !msg.text.trim() ||
      !Number.isFinite(msg.start_s) || !Number.isFinite(msg.end_s) ||
      msg.start_s < 0 || msg.end_s <= msg.start_s) return;
  _subtitles.push({ text: msg.text, start_s: msg.start_s, end_s: msg.end_s });
  _subtitles.sort((a, b) => a.start_s - b.start_s);
  if (_subtitleStartAt !== null) {
    if (_subtitleFrame !== null) cancelAnimationFrame(_subtitleFrame);
    _subtitleFrame = null;
    updateSubtitle();
  }
}

// ── UI helpers ────────────────────────────────────────────────────────────────
function setState(s) {
  callState = s;
  orb.className = 'orb state-' + s;
  statusText.textContent = STATE_LABELS[s] ?? s;
  btnCall.textContent = (s === STATES.IDLE || s === STATES.ERROR) ? '开始通话' : '挂断';
  btnCall.classList.toggle('active', s !== STATES.IDLE && s !== STATES.ERROR);
}

function appendError(message) {
  const div = document.createElement('div');
  div.className = 'transcript-line error';
  div.textContent = `[错误] ${message}`;
  transcriptEl.hidden = false;
  transcriptEl.appendChild(div);
  while (transcriptEl.children.length > 20) transcriptEl.removeChild(transcriptEl.firstChild);
  transcriptEl.scrollTop = transcriptEl.scrollHeight;
}

function setOrbLevel(db) {
  const norm = Math.max(0, Math.min(1, (db + 60) / 60));
  const scale = 1 + norm * 0.35;
  orb.style.setProperty('--level-scale', scale.toFixed(3));
}

// ── Settings panel ────────────────────────────────────────────────────────────
function applySettingsToUI() {
  wsUrlInput.value       = settings.wsUrl;
  gateSlider.value       = settings.gateDb;
  gateValue.textContent  = settings.gateDb + ' dBFS';
  bypassCheck.checked    = settings.bypass;
  gateSlider.disabled    = settings.bypass;
}

async function populateDevices() {
  try {
    const devs = await navigator.mediaDevices.enumerateDevices();
    deviceSelect.innerHTML = '<option value="">默认麦克风</option>';
    devs.filter(d => d.kind === 'audioinput').forEach(d => {
      const opt = document.createElement('option');
      opt.value = d.deviceId;
      opt.textContent = d.label || `麦克风 ${deviceSelect.options.length}`;
      if (d.deviceId === settings.deviceId) opt.selected = true;
      deviceSelect.appendChild(opt);
    });
  } catch {}
}

btnSettings.addEventListener('click', () => {
  settingsPanel.hidden = !settingsPanel.hidden;
  if (!settingsPanel.hidden) populateDevices();
});

gateSlider.addEventListener('input', () => {
  gateValue.textContent = gateSlider.value + ' dBFS';
});

bypassCheck.addEventListener('change', () => {
  gateSlider.disabled = bypassCheck.checked;
});

btnSaveSettings.addEventListener('click', () => {
  settings.wsUrl    = wsUrlInput.value.trim() || defaultWsUrl();
  settings.gateDb   = parseFloat(gateSlider.value);
  settings.bypass   = bypassCheck.checked;
  settings.deviceId = deviceSelect.value;
  saveSettings(settings);
  settingsPanel.hidden = true;
  if (captureNode) {
    captureNode.port.postMessage({ type: 'set_bypass', bypass: settings.bypass });
    if (!settings.bypass) captureNode.port.postMessage({ type: 'set_gate', db: settings.gateDb });
  }
});

// ── Mute ─────────────────────────────────────────────────────────────────────
btnMute.addEventListener('click', () => {
  muted = !muted;
  btnMute.classList.toggle('muted', muted);
  btnMute.title = muted ? '取消静音' : '静音';
});

// ── WebSocket ─────────────────────────────────────────────────────────────────
function connectWs() {
  ws = new WebSocket(settings.wsUrl);
  ws.binaryType = 'arraybuffer';

  ws.addEventListener('open', () => {
    ws.send(JSON.stringify({
      type: 'start',
      sample_rate: 16000,
      format: 'pcm_s16le',
      frame_ms: 32,
      noise_gate_db: settings.bypass ? null : settings.gateDb,
    }));
  });

  ws.addEventListener('message', (evt) => {
    if (typeof evt.data === 'string') {
      handleTextMessage(JSON.parse(evt.data));
    } else {
      handleBinaryMessage(evt.data);
    }
  });

  ws.addEventListener('close', () => {
    clearSubtitles();
    // Ensure worklet is stopped cleanly before tearing down
    if (playbackNode) playbackNode.port.postMessage({ type: 'cancel' });
    cleanup();
    setState(STATES.IDLE);
    statusText.textContent = '连接已断开';
  });

  ws.addEventListener('error', () => {
    cleanup();
    setState(STATES.ERROR);
    statusText.textContent = '连接错误';
  });
}

function handleTextMessage(msg) {
  switch (msg.type) {
    case 'ready':
      setState(STATES.LISTENING);
      break;
    case 'state':
      if (Object.values(STATES).includes(msg.state)) setState(msg.state);
      break;
    case 'transcript':
      // STT and reply transcripts remain available to the backend/LLM, but the
      // call screen displays only the playback-synchronised AI subtitle.
      break;
    case 'audio_start':
      // Flush any in-progress response (worklet start handler flushes queue)
      clearSubtitles();
      _activeResponseId = msg.response_id;
      _audioActive = true;
      playbackNode?.port.postMessage({ type: 'start', response_id: msg.response_id });
      break;
    case 'subtitle':
      addSubtitle(msg);
      break;
    case 'audio_end':
      // Validate response_id: ignore stale end messages from old responses
      if (msg.response_id != null && msg.response_id !== _activeResponseId) break;
      _audioActive = false;
      playbackNode?.port.postMessage({ type: 'end' });
      break;
    case 'cancelled':
      // Validate response_id: ignore stale cancels that target old responses
      if (msg.response_id != null && msg.response_id !== _activeResponseId) break;
      _audioActive = false;
      _activeResponseId = null;
      clearSubtitles();
      playbackNode?.port.postMessage({ type: 'cancel' });
      break;
    case 'error':
      appendError(msg.message);
      break;
  }
}

function handleBinaryMessage(buf) {
  if (_audioActive && playbackNode) {
    playbackNode.port.postMessage({ type: 'chunk', pcm: buf }, [buf]);
  }
  // else: late chunk after cancel — discard silently
}

// ── Audio pipeline ────────────────────────────────────────────────────────────
async function startAudio() {
  audioCtx = new AudioContext();
  if (audioCtx.state === 'suspended') await audioCtx.resume();

  await audioCtx.audioWorklet.addModule('worklets/mic-capture.js');

  // Try dedicated 24kHz context for playback (browser resamples natively)
  try {
    playbackCtx = new AudioContext({ sampleRate: 24000 });
    if (playbackCtx.sampleRate === 24000) {
      if (playbackCtx.state === 'suspended') await playbackCtx.resume();
    } else {
      // Browser didn't honor 24kHz request; fall back to shared context
      await playbackCtx.close();
      playbackCtx = audioCtx;
      console.warn('已回退到软件重采样 (浏览器未接受 24kHz AudioContext)');
    }
  } catch (_e) {
    playbackCtx = audioCtx;
    console.warn('已回退到软件重采样 (AudioContext 创建失败)');
  }

  await playbackCtx.audioWorklet.addModule('worklets/audio-playback.js');

  const constraints = {
    audio: {
      echoCancellation: true,
      noiseSuppression: true,
      autoGainControl: true,
      channelCount: 1,
      ...(settings.deviceId ? { deviceId: { exact: settings.deviceId } } : {}),
    }
  };
  micStream = await navigator.mediaDevices.getUserMedia(constraints);

  const src = audioCtx.createMediaStreamSource(micStream);

  captureNode = new AudioWorkletNode(audioCtx, 'mic-capture', {
    processorOptions: {
      noiseGateDb: settings.gateDb,
      bypass: settings.bypass,
    },
    numberOfOutputs: 0,
  });

  captureNode.port.onmessage = (e) => {
    if (e.data.type === 'frame') {
      setOrbLevel(e.data.levelDb);
      if (ws && ws.readyState === WebSocket.OPEN && !muted) {
        ws.send(e.data.pcm);
      }
    }
  };

  src.connect(captureNode);

  playbackNode = new AudioWorkletNode(playbackCtx, 'audio-playback', {
    processorOptions: { startupMs: 120 },
    numberOfInputs: 0,
  });

  playbackNode.port.onmessage = handlePlaybackMessage;
  playbackNode.connect(playbackCtx.destination);
}

function handlePlaybackMessage(e) {
  if (e.data.type === 'level') {
    setOrbLevel(e.data.db);
  } else if (e.data.type === 'playback_clock_start') {
    if (_activeResponseId !== null && e.data.response_id === _activeResponseId &&
        Number.isFinite(e.data.at)) {
      _subtitleStartAt = e.data.at;
      _subtitlePlayedSeconds = 0;
      _subtitleLastClockAt = e.data.at;
      if (_subtitleFrame === null) updateSubtitle();
    }
  } else if (e.data.type === 'playback_clock') {
    if (_activeResponseId !== null && e.data.response_id === _activeResponseId &&
        Number.isFinite(e.data.seconds)) {
      _subtitlePlayedSeconds = e.data.seconds;
      _subtitleLastClockAt = Number.isFinite(e.data.at)
        ? e.data.at : playbackCtx?.currentTime ?? null;
      if (_subtitleStartAt !== null) {
        if (_subtitleFrame !== null) cancelAnimationFrame(_subtitleFrame);
        _subtitleFrame = null;
        updateSubtitle();
      }
    }
  } else if (e.data.type === 'drained') {
    // An old drained(A) can arrive after audio_start(B); never clear/ack B.
    if (_activeResponseId === null || e.data.response_id !== _activeResponseId) return;
    clearSubtitles();
    if (ws && ws.readyState === WebSocket.OPEN) {
      ws.send(JSON.stringify({ type: 'playback_done', response_id: _activeResponseId }));
    }
    _activeResponseId = null;
    if (callState === STATES.SPEAKING) setState(STATES.LISTENING);
  } else if (e.data.type === 'warn') {
    console.warn(e.data.msg);
  }
}

function cleanup() {
  _audioActive = false;
  _activeResponseId = null;
  clearSubtitles();
  if (captureNode)  { captureNode.disconnect();  captureNode  = null; }
  if (playbackNode) { playbackNode.disconnect(); playbackNode = null; }
  if (micStream)    { micStream.getTracks().forEach(t => t.stop()); micStream = null; }
  // Close playbackCtx only if it's separate from audioCtx
  if (playbackCtx && playbackCtx !== audioCtx) { playbackCtx.close(); playbackCtx = null; }
  if (audioCtx)     { audioCtx.close(); audioCtx = null; }
  if (ws && ws.readyState < 2) ws.close();
  ws = null;
  muted = false;
  btnMute.classList.remove('muted');
}

// ── Call button ───────────────────────────────────────────────────────────────
btnCall.addEventListener('click', async () => {
  if (callState !== STATES.IDLE && callState !== STATES.ERROR) {
    if (ws && ws.readyState === WebSocket.OPEN) {
      ws.send(JSON.stringify({ type: 'stop' }));
    }
    cleanup();
    setState(STATES.IDLE);
    return;
  }

  setState(STATES.CONNECTING);
  try {
    await startAudio();
    connectWs();
  } catch (err) {
    cleanup();
    setState(STATES.ERROR);
    statusText.textContent = '麦克风权限被拒绝或设备不可用';
    console.error(err);
  }
});

// ── Init ──────────────────────────────────────────────────────────────────────
applySettingsToUI();
setState(STATES.IDLE);