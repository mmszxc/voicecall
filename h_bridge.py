"""Local-only preparation for H: connect audited ONNX VAD and VoiceSession.

This module deliberately does not enable the voice pipeline by itself.  Deployment
must wait for both independent reviews and a verified, *voicecall-only* switch that
prevents AstrBot's result-decorator from doing a second online TTS call.
"""
from __future__ import annotations

import asyncio
import io
import logging
import os
import stat
import time
import sys
import tempfile
import wave
from pathlib import Path
from typing import Awaitable, Callable

from astrbot.core.utils.astrbot_path import get_astrbot_temp_path
from .server.paths import resolve_model, resolve_pylibs, resolve_switch

PYLIBS = resolve_pylibs()
MAX_SESSIONS = 2
FRAME_BYTES = 1024
SAMPLE_RATE = 16000
_LOG = logging.getLogger(__name__)
_TTS_TEMP_DIR = Path(get_astrbot_temp_path()).resolve()


class _FfmpegMissingError(Exception):
    """Raised only when the ffmpeg subprocess binary is not found."""
_TTS_RETRY_DELAYS = (0.8, 1.6)
_TTS_RETRY_DEADLINE = 12.0  # Extra retries only; provider's own timeouts are configured upstream.
VC_TTS_PROVIDER_ID = 'mimo_tts'
_VC_TTS_PROVIDER_IDS = frozenset(('mimo_tts', 'mimo_tts_clone'))
MODEL = resolve_model()


def voicecall_tts_provider_id() -> str:
    """Read the private, bounded override per synthesis; reject unsafe files/content."""
    try:
        path = resolve_switch("tts_provider_id")
        metadata = os.lstat(path)
        if (not stat.S_ISREG(metadata.st_mode) or metadata.st_uid != 0 or
                metadata.st_mode & 0o177):
            return VC_TTS_PROVIDER_ID
        flags = os.O_RDONLY | getattr(os, 'O_NOFOLLOW', 0) | getattr(os, 'O_NONBLOCK', 0)
        descriptor = os.open(path, flags)
        try:
            actual = os.fstat(descriptor)
            if (not stat.S_ISREG(actual.st_mode) or actual.st_uid != 0 or
                    actual.st_mode & 0o177 or
                    (actual.st_dev, actual.st_ino) != (metadata.st_dev, metadata.st_ino)):
                return VC_TTS_PROVIDER_ID
            with os.fdopen(descriptor, 'rb') as source:
                descriptor = None
                raw = source.read(65)
        finally:
            if descriptor is not None:
                os.close(descriptor)
        if len(raw) > 64:
            return VC_TTS_PROVIDER_ID
        value = raw.decode('ascii')
    except (OSError, UnicodeError, ValueError):
        return VC_TTS_PROVIDER_ID
    if value.endswith('\n'):
        value = value[:-1]
    return value if value in _VC_TTS_PROVIDER_IDS else VC_TTS_PROVIDER_ID


def prepare_private_dependencies() -> None:
    """Inject plugin-local ONNX wheels, or verify onnxruntime is importable."""
    if PYLIBS.is_dir():
        p = str(PYLIBS)
        if p not in sys.path:
            sys.path.insert(0, p)
        return
    try:
        import importlib
        if importlib.util.find_spec('onnxruntime') is None:
            raise ImportError
    except ImportError:
        raise RuntimeError(
            f'onnxruntime is not available: neither {PYLIBS} exists nor is '
            f'onnxruntime importable. Copy the pylibs directory to {PYLIBS} '
            f'or install onnxruntime (pip install onnxruntime).'
        )


def encode_pcm16_wav(pcm: bytes) -> bytes:
    """Encode detector output for AstrBot's online STT provider."""
    if not pcm or len(pcm) % 2:
        raise ValueError('PCM16 must have a nonzero, even byte count')
    out = io.BytesIO()
    with wave.open(out, 'wb') as wav:
        wav.setnchannels(1)
        wav.setsampwidth(2)
        wav.setframerate(SAMPLE_RATE)
        wav.writeframes(pcm)
    return out.getvalue()


async def stt_from_pcm(provider, pcm: bytes) -> str:
    """Resolve a real, local WAV path for AstrBot's current online STT provider.

    The provider receives a path, never raw PCM or a spoofed HTTP URL. Each
    recording is removed after get_text has returned (including errors).
    """
    folder = Path(tempfile.gettempdir())
    folder.mkdir(parents=True, exist_ok=True)
    path = None
    try:
        with tempfile.NamedTemporaryFile(mode='wb', suffix='.wav', prefix='voicecall_',
                                         dir=folder, delete=False) as tmp:
            path = Path(tmp.name)
            tmp.write(encode_pcm16_wav(pcm))
        result = await provider.get_text(str(path))
        return (result or '').strip()
    finally:
        if path is not None:
            path.unlink(missing_ok=True)


async def _tts_once(provider, text: str, ffmpeg_exe: str | None = None) -> bytes:
    """Decode one TTS result, then clean up only that provider-owned temp file."""
    returned = await provider.get_audio(text)
    if not returned:
        raise RuntimeError('TTS returned no audio file')
    path = Path(returned)
    # Never remove an arbitrary path supplied by a different TTS provider.
    # Refuse symlinks, non-temporary paths and filenames outside the expected
    # current AstrBot provider pattern; don't follow a symlinked temp folder.
    owned_temp = (path.parent == _TTS_TEMP_DIR and
                  path.name.startswith('openai_tts_api_') and
                  path.suffix.lower() == '.wav' and
                  not path.is_symlink() and not _TTS_TEMP_DIR.is_symlink())
    import subprocess
    exe = ffmpeg_exe or 'ffmpeg'
    try:
        def decode() -> bytes:
            # MiMo may return MP3, WAV or another format; ffmpeg normalizes it.
            try:
                process = subprocess.run(
                    [exe, '-v', 'error', '-nostdin', '-i', str(path),
                     '-f', 's16le', '-acodec', 'pcm_s16le', '-ac', '1', '-ar', '24000', 'pipe:1'],
                    capture_output=True, timeout=45, check=False,
                )
            except FileNotFoundError:
                raise _FfmpegMissingError('ffmpeg binary not found') from None
            if process.returncode:
                raise RuntimeError(f'TTS decoding failed ({process.returncode})')
            return process.stdout
        pcm = await asyncio.to_thread(decode)
        if not pcm:
            raise RuntimeError('TTS returned empty audio')
        return pcm
    finally:
        if owned_temp:
            try:
                path.unlink(missing_ok=True)
            except OSError:
                _LOG.warning('Could not remove generated TTS temporary file', exc_info=True)


async def tts_to_pcm24(provider, text: str, ffmpeg_exe: str | None = None) -> bytes:
    """Retry empty audio and provider failures twice, with a bounded total duration.

    A final failure is reported by the caller to the browser, not silently skipped.
    No utterance text, provider message or exception traceback is logged here.
    """
    started = time.monotonic()
    failures = 0
    last_error: Exception | None = None
    for attempt in range(1 + len(_TTS_RETRY_DELAYS)):
        if attempt:
            remaining = _TTS_RETRY_DEADLINE - (time.monotonic() - started)
            delay = _TTS_RETRY_DELAYS[attempt - 1]
            if remaining <= delay:
                break
            _LOG.warning('VC_TTS_RETRY attempt=%d failures=%d elapsed_ms=%d',
                         attempt + 1, failures, int((time.monotonic() - started) * 1000))
            await asyncio.sleep(min(delay, remaining))
        try:
            remaining = _TTS_RETRY_DEADLINE - (time.monotonic() - started)
            if remaining <= 0:
                break
            pcm = await asyncio.wait_for(_tts_once(provider, text, ffmpeg_exe), timeout=remaining)
            if pcm:
                return pcm
            raise ValueError('TTS returned empty PCM')
        except asyncio.CancelledError:
            raise
        except _FfmpegMissingError:
            failures += 1
            _LOG.warning('VC_TTS_FALLBACK attempts=%d elapsed_ms=%d error_type=ffmpeg_missing',
                         failures, int((time.monotonic() - started) * 1000))
            raise RuntimeError('TTS unavailable: ffmpeg not found') from None
        except Exception as exc:
            failures += 1
            last_error = exc
            _LOG.warning('VC_TTS_RETRY attempt=%d failures=%d elapsed_ms=%d error_type=%s',
                         attempt + 1, failures, int((time.monotonic() - started) * 1000),
                         type(exc).__name__)
    _LOG.warning('VC_TTS_FALLBACK attempts=%d elapsed_ms=%d error_type=%s',
                 failures, int((time.monotonic() - started) * 1000),
                 type(last_error).__name__ if last_error else 'DeadlineExceeded')
    raise RuntimeError('Voicecall TTS temporarily unavailable') from None


class VoiceCallBridge:
    """Per-plugin limiter and per-connection session factory.

    Transcribe/reply/synthesize are injectable until the actual STT provider's
    accepted URL convention and voicecall-only automatic-TTS switch are verified.
    The caller must release() in a WebSocket finally block.
    """

    def __init__(self, max_sessions: int = MAX_SESSIONS) -> None:
        self._active = 0
        self.max_sessions = max_sessions
        self._limiter = asyncio.Lock()

    async def acquire(self) -> bool:
        async with self._limiter:
            if self._active >= self.max_sessions:
                return False
            self._active += 1
            return True

    async def release(self) -> None:
        async with self._limiter:
            if self._active < 1:
                raise RuntimeError('session counter underflow')
            self._active -= 1

    @staticmethod
    def new_session(
        send_json: Callable[[dict], Awaitable[None]],
        send_bytes: Callable[[bytes], Awaitable[None]],
        transcribe: Callable[[bytes], Awaitable[str]],
        reply_stream: Callable,
        synthesize: Callable[[str], Awaitable[bytes]],
        metrics_callback: Callable | None = None,
    ):
        prepare_private_dependencies()
        if not MODEL.is_file():
            raise RuntimeError('Silero v4 ONNX model missing')
        # The reviewed copies of server/{vad,session} must be installed under
        # this plugin's server/ package as a single, versioned release.
        from .server.vad.vad import SileroV4Vad
        from .server.vad.turn_detector import TurnDetector
        from .server.session.voice_session import VoiceSession
        detector = TurnDetector(SileroV4Vad(MODEL, backend='onnx', num_threads=1),
                                min_silence_ms=1000)
        detector.reset()
        return VoiceSession(send_json, send_bytes, detector,
                            transcribe, reply_stream, synthesize,
                            synth_concurrency=1, metrics_callback=metrics_callback)
