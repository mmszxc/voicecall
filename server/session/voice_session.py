"""voice_session.py — WebSocket-agnostic voice session orchestrator.

One VoiceSession per WebSocket connection.  All network I/O is injected as
async callables so the session can be unit-tested without a real socket.

Python 3.10 compatible (no asyncio.TaskGroup / asyncio.timeout / tomllib).

Protocol message order
----------------------
Per-turn start:   audio_start  → transcript{role:assistant, final:False}  → state:speaking
Per-turn end:     audio_end    → transcript{role:assistant, final:True}
"""
from __future__ import annotations

import asyncio
import enum
import logging
import time
import uuid
from dataclasses import dataclass
from typing import Any, Callable, Optional

from .text_splitter import SentenceSplitter, has_content

_log = logging.getLogger(__name__)

# Protocol constants
_FRAME_BYTES  = 1024          # 512 PCM16 samples per mic frame
_CHUNK_BYTES  = 4800          # 100 ms @ 24kHz PCM16
_SAMPLE_RATE  = 24000         # server → browser audio rate
_BYTES_PER_S  = _SAMPLE_RATE * 2  # bytes per second of 24kHz PCM16
_SENTENCE_QUEUE_MAX = 32      # bounded back-pressure limit


class SessionState(enum.Enum):
    IDLE          = 'idle'
    LISTENING     = 'listening'
    USER_SPEAKING = 'user_speaking'
    THINKING      = 'thinking'
    SPEAKING      = 'speaking'


@dataclass
class ResponseCtx:
    """Minimal context passed to reply_stream so adapters can route to AstrBot."""
    session_id:  str
    response_id: int
    user_id:     Optional[str] = None
    umo:         Optional[str] = None


class VoiceSession:
    """Stateful session for one WebSocket connection.

    Constructor args
    ----------------
    send_json  : async callable(dict) — sends a JSON control message.
    send_bytes : async callable(bytes) — sends a raw PCM binary chunk.
    detector   : TurnDetector-compatible object; must have process_frame(bytes)->list
                 and set_assistant_speaking(bool).
    transcribe : async (pcm16_16k: bytes) -> str
    reply_stream: async (user_text: str, ctx: ResponseCtx) -> AsyncIterator[str] | str
    synthesize : async (text: str) -> bytes  (PCM16-LE mono 24kHz, no WAV header)

    Keyword args
    ------------
    session_id             : str, auto-generated UUID if omitted.
    asr_timeout            : float seconds (default 20).
    llm_first_token_timeout: float seconds (default 30).
    synth_timeout          : float seconds per sentence (default 30).
    synth_concurrency      : int, 1 or 2 synthesis tasks in parallel (default 1).
    speak_tail_ms          : int ms of silence guard after estimated playback end (default 300).
    metrics_callback       : optional callable(event: str, **kw) for timing stats.
    clock                  : injectable monotonic clock (default time.monotonic).
    """

    def __init__(
        self,
        send_json:   Callable,
        send_bytes:  Callable,
        detector:    Any,
        transcribe:  Callable,
        reply_stream: Callable,
        synthesize:  Callable,
        *,
        session_id:              Optional[str]      = None,
        asr_timeout:             float              = 20.0,
        llm_first_token_timeout: float              = 30.0,
        synth_timeout:           float              = 30.0,
        synth_concurrency:       int                = 1,
        speak_tail_ms:           int                = 300,
        metrics_callback:        Optional[Callable] = None,
        clock:                   Callable           = time.monotonic,
    ) -> None:
        self._send_json_fn  = send_json
        self._send_bytes_fn = send_bytes
        self._detector      = detector
        self._transcribe    = transcribe
        self._reply_stream  = reply_stream
        self._synthesize    = synthesize

        self._session_id              = session_id or str(uuid.uuid4())
        self._asr_timeout             = asr_timeout
        self._llm_first_token_timeout = llm_first_token_timeout
        self._synth_timeout           = synth_timeout
        self._synth_concurrency       = max(1, synth_concurrency)
        self._speak_tail_ms           = speak_tail_ms
        self._metrics_cb              = metrics_callback
        self._clock                   = clock

        self._state               = SessionState.IDLE
        self._started             = False
        self._closed              = False
        self._current_response_id = 0
        self._current_task:       Optional[asyncio.Task] = None
        self._speak_timer_task:   Optional[asyncio.Task] = None

    # ------------------------------------------------------------------ public

    async def on_text(self, msg: Any) -> None:
        """Handle a JSON control message from the browser."""
        if self._closed:
            return
        if not isinstance(msg, dict):
            await self._send_json({'type': 'error', 'code': 'invalid_message',
                                   'message': 'expected JSON object'})
            return
        mtype = msg.get('type')
        if mtype == 'start':
            # Field value validation (only reject before started)
            if not self._started:
                sr  = msg.get('sample_rate')
                fmt = msg.get('format')
                fms = msg.get('frame_ms')
                ngd = msg.get('noise_gate_db')
                err = None
                if sr is not None and sr != 16000:
                    err = f'sample_rate must be 16000, got {sr!r}'
                elif fmt is not None and fmt != 'pcm_s16le':
                    err = f'format must be pcm_s16le, got {fmt!r}'
                elif fms is not None and fms != 32:
                    err = f'frame_ms must be 32, got {fms!r}'
                elif ngd is not None and not isinstance(ngd, (int, float)):
                    err = f'noise_gate_db must be a number, got {ngd!r}'
                if err:
                    await self._send_json({'type': 'error', 'code': 'invalid_start',
                                           'message': err})
                    return
            await self._handle_start(msg)
        elif mtype == 'stop':
            await self._handle_stop()
        elif mtype == 'ping':
            await self._send_json({'type': 'pong'})
        elif mtype == 'playback_done':
            await self._handle_playback_done(msg)
        elif mtype is None:
            await self._send_json({'type': 'error', 'code': 'missing_type',
                                   'message': 'message missing "type" field'})

    async def on_audio(self, frame: bytes) -> None:
        """Handle one 1024-byte PCM16 mic frame (non-blocking)."""
        if self._closed:
            return
        if len(frame) != _FRAME_BYTES:
            await self._send_json({
                'type': 'error', 'code': 'invalid_frame',
                'message': f'frame must be {_FRAME_BYTES} bytes',
            })
            return
        if not self._started:
            await self._send_json({
                'type': 'error', 'code': 'not_started',
                'message': 'send start before audio',
            })
            return
        try:
            events = self._detector.process_frame(frame)
        except Exception as exc:
            _log.warning('detector.process_frame raised: %s', exc)
            return
        for event in events:
            etype = event.get('type')
            if etype == 'speech_start':
                await self._handle_speech_start()
            elif etype == 'speech_end':
                await self._handle_speech_end(
                    event.get('audio', b''), event.get('duration_ms', 0)
                )
            elif etype == 'barge_in':
                await self._handle_barge_in()

    async def close(self) -> None:
        """Cancel all tasks and mark session closed (idempotent)."""
        if self._closed:
            return
        self._closed = True
        # Always clear assistant-speaking on close regardless of state
        try:
            self._detector.set_assistant_speaking(False)
        except Exception:
            pass
        await self._cancel_response()

    # --------------------------------------------------------------- on_text helpers

    async def _handle_start(self, msg: dict) -> None:
        if self._started:
            await self._send_json({'type': 'ready', 'session_id': self._session_id})
            return
        self._started = True
        self._state   = SessionState.LISTENING
        await self._send_json({'type': 'ready', 'session_id': self._session_id})
        await self._send_json({'type': 'state',  'state': 'listening'})

    async def _handle_stop(self) -> None:
        await self.close()

    async def _handle_playback_done(self, msg: dict) -> None:
        rid = msg.get('response_id')
        if rid != self._current_response_id:
            return
        if self._state != SessionState.SPEAKING:
            return
        if self._speak_timer_task and not self._speak_timer_task.done():
            self._speak_timer_task.cancel()
            self._speak_timer_task = None
        self._detector.set_assistant_speaking(False)
        await self._go_listening()

    # --------------------------------------------------------------- detector handlers

    async def _handle_speech_start(self) -> None:
        if not self._started or self._closed:
            return
        if self._state == SessionState.THINKING:
            await self._cancel_response()
            self._state = SessionState.USER_SPEAKING
            await self._send_json({'type': 'state', 'state': 'user_speaking'})
        elif self._state == SessionState.LISTENING:
            self._state = SessionState.USER_SPEAKING
            await self._send_json({'type': 'state', 'state': 'user_speaking'})

    async def _handle_speech_end(self, audio: bytes, duration_ms: int) -> None:
        if not self._started or self._closed:
            return
        if self._current_task and not self._current_task.done():
            if self._state == SessionState.SPEAKING:
                rid = self._current_response_id
                await self._cancel_response()
                self._detector.set_assistant_speaking(False)
                await self._send_json({'type': 'cancelled', 'response_id': rid})
            else:
                await self._cancel_response()

        self._current_response_id += 1
        rid = self._current_response_id
        t0  = self._clock()

        self._state = SessionState.THINKING
        await self._send_json({'type': 'state', 'state': 'thinking'})

        self._current_task = asyncio.create_task(
            self._run_response(audio, rid, t0),
            name=f'response-{rid}',
        )

    async def _handle_barge_in(self) -> None:
        if not self._started or self._closed:
            return
        if self._state != SessionState.SPEAKING:
            return
        rid = self._current_response_id
        await self._cancel_response()
        self._detector.set_assistant_speaking(False)
        await self._send_json({'type': 'cancelled', 'response_id': rid})
        self._state = SessionState.USER_SPEAKING
        await self._send_json({'type': 'state', 'state': 'user_speaking'})

    # --------------------------------------------------------------- response pipeline

    async def _run_response(self, speech_audio: bytes, response_id: int, t_speech_end: float) -> None:
        """Full ASR → LLM → TTS → send pipeline for one response."""
        active_synth: set = set()
        in_flight: list   = []
        producer_task: Optional[asyncio.Task] = None

        try:
            # ── Stage 1: ASR ──────────────────────────────────────────
            try:
                user_text: str = await asyncio.wait_for(
                    self._transcribe(speech_audio), timeout=self._asr_timeout
                )
            except asyncio.TimeoutError:
                await self._send_json({'type': 'error', 'code': 'asr_timeout',
                                       'message': 'ASR timed out'})
                await self._go_listening()
                return
            except asyncio.CancelledError:
                raise
            except Exception:
                await self._send_json({'type': 'error', 'code': 'asr_failed',
                                       'message': 'Transcription failed'})
                await self._go_listening()
                return

            t_asr_done = self._clock()

            if not user_text or not user_text.strip():
                await self._go_listening()
                return

            await self._send_json({
                'type': 'transcript', 'role': 'user',
                'text': user_text, 'final': True,
            })
            self._emit_metrics('asr_done', response_id=response_id,
                               asr_ms=int((t_asr_done - t_speech_end) * 1000),
                               audio_len=len(speech_audio), text_len=len(user_text))

            # ── Stage 2: LLM streaming + TTS pipeline ─────────────────
            ctx = ResponseCtx(session_id=self._session_id, response_id=response_id)
            sentence_queue: asyncio.Queue = asyncio.Queue(maxsize=_SENTENCE_QUEUE_MAX)
            synth_sem     = asyncio.Semaphore(self._synth_concurrency)
            llm_error:    list = [None]
            t_first_token: list = [None]

            async def run_producer() -> None:
                splitter = SentenceSplitter()
                try:
                    stream = self._reply_stream(user_text, ctx)
                    if asyncio.iscoroutine(stream):
                        try:
                            full = await asyncio.wait_for(
                                stream, timeout=self._llm_first_token_timeout
                            )
                        except asyncio.TimeoutError:
                            llm_error[0] = 'llm_timeout'
                            return
                        t_first_token[0] = t_first_token[0] or self._clock()
                        for s in splitter.feed(full) + splitter.flush():
                            if has_content(s):
                                await sentence_queue.put(s)
                    else:
                        aiter = stream.__aiter__()
                        try:
                            first_chunk = await asyncio.wait_for(
                                aiter.__anext__(), timeout=self._llm_first_token_timeout
                            )
                        except StopAsyncIteration:
                            return
                        except asyncio.TimeoutError:
                            llm_error[0] = 'llm_timeout'
                            return
                        t_first_token[0] = self._clock()
                        for s in splitter.feed(first_chunk):
                            if has_content(s):
                                await sentence_queue.put(s)
                        try:
                            async for chunk in aiter:
                                for s in splitter.feed(chunk):
                                    if has_content(s):
                                        await sentence_queue.put(s)
                        except StopAsyncIteration:
                            pass
                        for s in splitter.flush():
                            if has_content(s):
                                await sentence_queue.put(s)
                except asyncio.CancelledError:
                    raise
                except Exception:
                    _log.exception('reply_stream error')
                    llm_error[0] = 'llm_error'
                finally:
                    await sentence_queue.put(None)   # sentinel

            async def synth_one(text: str, fut: asyncio.Future) -> None:
                task = asyncio.current_task()
                active_synth.add(task)
                try:
                    async with synth_sem:
                        try:
                            audio = await asyncio.wait_for(
                                self._synthesize(text), timeout=self._synth_timeout
                            )
                            if not fut.done():
                                fut.set_result(audio or b'')
                        except asyncio.CancelledError:
                            if not fut.done():
                                fut.cancel()
                            raise
                        except Exception as exc:
                            _log.warning('synth failed for %d-char sentence: %s',
                                         len(text), type(exc).__name__)
                            if not fut.done():
                                fut.set_result(b'')   # skip sentence, continue
                finally:
                    active_synth.discard(task)

            producer_task = asyncio.create_task(run_producer(), name=f'producer-{response_id}')

            sentinel_seen    = False
            sent_any_audio   = False
            t_first_audio:   Optional[float] = None
            total_bytes_sent = 0
            full_reply: list = []

            while not sentinel_seen or in_flight:
                # Fill in-flight up to concurrency limit
                while len(in_flight) < self._synth_concurrency and not sentinel_seen:
                    try:
                        sentence = sentence_queue.get_nowait()
                    except asyncio.QueueEmpty:
                        break
                    if sentence is None:
                        sentinel_seen = True
                        break
                    fut = asyncio.get_running_loop().create_future()
                    asyncio.create_task(synth_one(sentence, fut),
                                        name=f'synth-{response_id}-{len(in_flight)}')
                    in_flight.append((sentence, fut))

                if not in_flight:
                    if sentinel_seen:
                        break
                    sentence = await sentence_queue.get()
                    if sentence is None:
                        sentinel_seen = True
                    else:
                        fut = asyncio.get_running_loop().create_future()
                        asyncio.create_task(synth_one(sentence, fut),
                                            name=f'synth-{response_id}-x')
                        in_flight.append((sentence, fut))
                    continue

                text, fut = in_flight[0]
                audio: bytes = await fut
                in_flight.pop(0)

                if not audio:
                    continue

                # Protocol order: audio_start → transcript{partial} → state:speaking
                if not sent_any_audio:
                    t_first_audio = self._clock()
                    await self._send_json({
                        'type': 'audio_start', 'response_id': response_id,
                        'sample_rate': _SAMPLE_RATE, 'format': 'pcm_s16le',
                    })
                    await self._send_json({
                        'type': 'transcript', 'role': 'assistant',
                        'text': text, 'final': False,
                    })
                    self._state = SessionState.SPEAKING
                    await self._send_json({'type': 'state', 'state': 'speaking'})
                    self._detector.set_assistant_speaking(True)
                    sent_any_audio = True

                full_reply.append(text)

                # SUB1: schedule the sentence only after successful TTS. Offsets
                # use PCM bytes actually sent, so failed/empty sentences leave
                # no silent subtitle slot; old clients ignore this JSON type.
                subtitle_start_s = total_bytes_sent / _BYTES_PER_S
                for off in range(0, len(audio), _CHUNK_BYTES):
                    chunk = audio[off: off + _CHUNK_BYTES]
                    await self._send_bytes(chunk)
                    total_bytes_sent += len(chunk)
                await self._send_json({
                    'type': 'subtitle', 'version': 1,
                    'response_id': response_id, 'text': text,
                    'start_s': subtitle_start_s,
                    'end_s': total_bytes_sent / _BYTES_PER_S,
                })

            await producer_task

            if llm_error[0]:
                await self._send_json({'type': 'error', 'code': llm_error[0],
                                       'message': 'LLM generation failed'})
                if sent_any_audio:
                    self._detector.set_assistant_speaking(False)
                    await self._send_json({'type': 'audio_end', 'response_id': response_id})
                await self._go_listening()
                return

            if not sent_any_audio:
                await self._go_listening()
                return

            # Protocol order: audio_end → transcript{final}
            await self._send_json({'type': 'audio_end', 'response_id': response_id})
            await self._send_json({
                'type': 'transcript', 'role': 'assistant',
                'text': ''.join(full_reply), 'final': True,
            })

            # Schedule speak-end timer
            total_dur_s = total_bytes_sent / _BYTES_PER_S
            elapsed     = self._clock() - (t_first_audio or self._clock())
            delay       = max(0.0, total_dur_s - elapsed) + self._speak_tail_ms / 1000.0
            self._speak_timer_task = asyncio.create_task(
                self._speak_end_timer(delay, response_id),
                name=f'speak-timer-{response_id}',
            )

            self._emit_metrics(
                'response_done',
                response_id=response_id,
                speech_to_first_audio_ms=int(
                    ((t_first_audio or self._clock()) - t_speech_end) * 1000
                ),
                llm_first_token_ms=(
                    int((t_first_token[0] - t_asr_done) * 1000)
                    if t_first_token[0] else -1
                ),
                total_bytes=total_bytes_sent,
            )

        except asyncio.CancelledError:
            if producer_task and not producer_task.done():
                producer_task.cancel()
            for _, fut in in_flight:
                if not fut.done():
                    fut.cancel()
            for t in list(active_synth):
                t.cancel()
            gather_targets = (
                ([producer_task] if producer_task else [])
                + list(active_synth)
            )
            if gather_targets:
                await asyncio.gather(*gather_targets, return_exceptions=True)
            raise

        except Exception:
            _log.exception('Unexpected error in _run_response')
            await self._send_json({'type': 'error', 'code': 'internal',
                                   'message': 'Internal error'})
            await self._go_listening()

    async def _speak_end_timer(self, delay: float, response_id: int) -> None:
        try:
            await asyncio.sleep(delay)
            if self._current_response_id == response_id and not self._closed:
                self._detector.set_assistant_speaking(False)
                await self._go_listening()
        except asyncio.CancelledError:
            pass

    # ----------------------------------------------------------------- helpers

    async def _go_listening(self) -> None:
        self._state = SessionState.LISTENING
        await self._send_json({'type': 'state', 'state': 'listening'})

    async def _cancel_response(self) -> None:
        """Cancel speak timer and current response task; wait for cleanup."""
        if self._speak_timer_task and not self._speak_timer_task.done():
            self._speak_timer_task.cancel()
            try:
                await self._speak_timer_task
            except (asyncio.CancelledError, Exception):
                pass
            self._speak_timer_task = None

        if self._current_task and not self._current_task.done():
            self._current_task.cancel()
            try:
                await self._current_task
            except (asyncio.CancelledError, Exception):
                pass
            self._current_task = None

    async def _send_json(self, msg: dict) -> None:
        if self._closed:
            return
        try:
            await self._send_json_fn(msg)
        except Exception as exc:
            _log.debug('send_json failed: %s', exc)

    async def _send_bytes(self, data: bytes) -> None:
        if self._closed:
            return
        try:
            await self._send_bytes_fn(data)
        except Exception as exc:
            _log.debug('send_bytes failed: %s', exc)

    def _emit_metrics(self, event: str, **kwargs: Any) -> None:
        if self._metrics_cb:
            try:
                self._metrics_cb(event, **kwargs)
            except Exception:
                pass