from __future__ import annotations

import asyncio
import contextlib
import contextvars
import datetime
import json
import logging
import os
import re
import ssl
import time
import uuid
import wave
from pathlib import Path

from aiohttp import web, WSMsgType
from astrbot.api import logger
from astrbot.api.event import filter
from astrbot.api.star import Context, Star, register
from astrbot.core.platform.astr_message_event import AstrMessageEvent
from astrbot.core.platform.astrbot_message import AstrBotMessage, MessageMember
from astrbot.core.platform.message_session import MessageSession
from astrbot.core.platform.message_type import MessageType
from astrbot.core.platform.platform_metadata import PlatformMetadata
from astrbot.core.message.components import Plain
from .h_bridge import FRAME_BYTES, VoiceCallBridge, stt_from_pcm, tts_to_pcm24, voicecall_tts_provider_id
from .server.session.text_splitter import SentenceSplitter

PLUGIN_DIR = Path(__file__).resolve().parent
VOICECALL_UMO = "voicecall:FriendMessage:voicecall-test"
HTTPS_CERT = Path("/root/voicecall/certs/fullchain.crt")
HTTPS_KEY = Path("/root/voicecall/certs/cert.key")
HTTPS_PORT = 443
VC_STREAMING = True  # Set False to revert voicecall-only LLM streaming.
VC_HISTORY_TRIM_ENABLED = True  # Default if the optional switch file is absent.
_VC_HISTORY_TRIM_SWITCH_FILE = Path("/root/voicecall/history_trim_enabled")
VOICECALL_HISTORY_LIMIT = 8  # Default user-turn count; never cut inside a tool exchange.
_VC_HISTORY_LIMIT_FILE = Path("/root/voicecall/history_trim_limit")
_VC_PREVIOUS_WAIT_SECONDS = 8.0
_VC_ABANDON_SECONDS = 12.0
_VC_FIRST_TEXT_SECONDS = 30.0
_VC_GENERATION_SECONDS = 90.0
_VC_ERROR_REPLY = "抱歉，我这边出了点问题，请再说一次。"
_VC_ERROR_START = "error occurred during ai execution."
_VC_ERROR_PATTERN = re.compile(
    r"^Error occurred during AI execution\.\s*Error Type\s*:\s*"
    r"([A-Za-z][A-Za-z0-9_.]{0,79})\s*Error Message\s*:", re.IGNORECASE,
)


def _voice_error_prefix_pending(text: str) -> bool:
    candidate = text.lstrip().lower()
    return bool(candidate) and (_VC_ERROR_START.startswith(candidate) or
                                candidate.startswith(_VC_ERROR_START) and
                                not _VC_ERROR_PATTERN.match(candidate) and
                                len(candidate) < 180)


def _voice_error_type(text: str) -> str | None:
    match = _VC_ERROR_PATTERN.match(text.lstrip())
    return match.group(1) if match else None


def _voice_plain_text(chain) -> str:
    # Non-ordinary chains, including tool status/results and reasoning, are never speech.
    if getattr(chain, "type", None) is not None:
        return ""
    components = getattr(chain, "chain", ())
    if any(not isinstance(part, Plain) for part in components):
        return ""
    return "".join(part.text for part in components if isinstance(part.text, str))


def _voice_history_trim_enabled() -> bool:
    """Read an optional private per-turn switch; absence retains the default."""
    try:
        value = _VC_HISTORY_TRIM_SWITCH_FILE.read_text(encoding="ascii").strip().lower()
    except FileNotFoundError:
        return VC_HISTORY_TRIM_ENABLED
    except (OSError, UnicodeError):
        logger.warning("VC_HISTORY_TRIM switch_unreadable=1")
        return False
    if value in ("1", "true", "on"):
        return True
    if value in ("0", "false", "off"):
        return False
    logger.warning("VC_HISTORY_TRIM switch_invalid=1")
    return False


def _voice_history_limit() -> int | None:
    """Bound a private per-turn limit; invalid/unreadable overrides fail closed."""
    try:
        raw = _VC_HISTORY_LIMIT_FILE.read_text(encoding="ascii").strip()
    except FileNotFoundError:
        return VOICECALL_HISTORY_LIMIT
    except (OSError, UnicodeError):
        logger.warning("VC_HISTORY_TRIM limit_unreadable=1")
        return None
    if raw.isascii() and raw.isdecimal() and 1 <= len(raw) <= 2:
        value = int(raw)
        if 1 <= value <= 32:
            return value
    logger.warning("VC_HISTORY_TRIM limit_invalid=1")
    return None


def _history_chars(contexts: list) -> int:
    """Count serialized request size without exposing message contents."""
    return sum(len(json.dumps(item, ensure_ascii=False, default=str)) for item in contexts)


def _voice_history_window(contexts: list, turns: int) -> tuple[list, str]:
    """Trim only complete user-started turns; refuse malformed or unsafe history."""
    if not isinstance(contexts, list) or not isinstance(turns, int) or not 1 <= turns <= 32:
        return contexts, "invalid_config"
    if not contexts:
        return contexts, "short"
    roles = []
    for item in contexts:
        if not isinstance(item, dict):
            return contexts, "invalid_message"
        role = item.get("role")
        if role in ("system", "developer"):
            return contexts, "system_message"
        if role not in ("user", "assistant", "tool"):
            return contexts, "unknown_role"
        roles.append(role)
    starts = [i for i, role in enumerate(roles) if role == "user"]
    if not starts:
        return contexts, "no_user_boundary"
    cut = starts[-turns] if len(starts) > turns else None
    # A leading orphan assistant/tool means the original history is unsafe to cut.
    if roles[0] != "user":
        return contexts, "invalid_start"
    # Validate the entire stored history, including discarded turns: an orphan
    # or unfinished tool exchange anywhere must never be silently hidden by trim.
    pending_tools: set[str] = set()
    for role, item in zip(roles, contexts):
        if role == "user":
            if pending_tools:
                return contexts, "unpaired_tool"
        elif role == "assistant" and item.get("tool_calls"):
            calls = item["tool_calls"]
            if not isinstance(calls, list):
                return contexts, "unpaired_tool"
            for call in calls:
                if not isinstance(call, dict) or not isinstance(call.get("id"), str) or not call["id"] or call["id"] in pending_tools:
                    return contexts, "unpaired_tool"
                pending_tools.add(call["id"])
        elif role == "tool":
            tool_id = item.get("tool_call_id")
            if not isinstance(tool_id, str) or tool_id not in pending_tools:
                return contexts, "unpaired_tool"
            pending_tools.remove(tool_id)
    if pending_tools:
        return contexts, "unpaired_tool"
    return (contexts, "short") if cut is None else (contexts[cut:], "trimmed")


def _timing(turn: str, stage: str, **numbers: int) -> None:
    """Only numeric timing/length metadata; never log speech or reply content."""
    logger.info("VC_TIMING %s", json.dumps({
        "turn": turn, "stage": stage,
        "utc": datetime.datetime.now(datetime.timezone.utc).isoformat(),
        "mono_ns": time.monotonic_ns(), **numbers,
    }, separators=(",", ":")))


class VoiceCallEvent(AstrMessageEvent):
    """Isolated synthetic platform: capture output without any platform send."""

    def __init__(self, text: str, done: asyncio.Event, turn: str = ""):
        raw = AstrBotMessage()
        raw.type = MessageType.FRIEND_MESSAGE
        raw.self_id = "voicecall"
        raw.message_id = f"voicecall-{uuid.uuid4().hex}"
        raw.sender = MessageMember(user_id="voicecall-test", nickname="VoiceCall Test")
        raw.message = [Plain(text)]
        raw.message_str = text
        raw.raw_message = text
        raw.session_id = "voicecall-test"
        super().__init__(text, raw, PlatformMetadata(id="voicecall", name="voicecall", description="isolated voicecall"), "voicecall-test")
        self.done = done
        self.turn = turn
        self.first_send_logged = False
        self.first_text_logged = False
        self.first_sentence_logged = False
        self._sentence_splitter = SentenceSplitter() if turn and VC_STREAMING else None
        self.text_queue: asyncio.Queue[str | None] = asyncio.Queue(maxsize=256)
        self.stream_error: BaseException | None = None
        self.streaming_task: asyncio.Task | None = None
        self.reap_task: asyncio.Task | None = None
        self._error_buffer = ""
        self._error_spoken = False
        self.discard_output = False
        self._consumer_closed = False
        self.pending_sends = 0
        self.responses: list[str] = []
        self.audio_file: str | None = None
        if turn and VC_STREAMING:
            self.set_extra("enable_streaming", True)

    def _capture(self, message):
        text = message.get_plain_text() if hasattr(message, "get_plain_text") else str(message)
        if text:
            self.responses.append(text)
        for segment in getattr(message, "chain", []):
            if getattr(segment, "type", None) == "Record":
                path = getattr(segment, "file", None) or getattr(segment, "path", None)
                if isinstance(path, str):
                    path = path.removeprefix("file://")
                    if os.path.isfile(path):
                        self.audio_file = path

    async def _queue_text(self, text: str) -> None:
        if not text:
            return
        if self.turn and not self.first_text_logged:
            _timing(self.turn, "llm_first_text", text_chars=len(text))
            self.first_text_logged = True
        if self._sentence_splitter is not None and not self.first_sentence_logged:
            if self._sentence_splitter.feed(text):
                _timing(self.turn, "llm_first_sentence")
                self.first_sentence_logged = True
        if not self._consumer_closed:
            await self.text_queue.put(text)

    def _record_error(self, text: str) -> None:
        error_type = _voice_error_type(text) or "AgentExecutionError"
        # Never log exception messages or model output; type is bounded above.
        logger.warning("VC_ERROR turn=%s error_type=%s", self.turn or "none", error_type)
        self._error_spoken = True
        self._error_buffer = ""

    async def _safe_stream_text(self, text: str, *, final: bool = False) -> None:
        if self.discard_output:
            return
        if self._error_spoken:
            return
        self._error_buffer += text
        error_type = _voice_error_type(self._error_buffer)
        if error_type:
            self._record_error(self._error_buffer)
            await self._queue_text(_VC_ERROR_REPLY)
            return
        if not self._error_buffer:
            return
        if not final and _voice_error_prefix_pending(self._error_buffer):
            return
        safe_text, self._error_buffer = self._error_buffer, ""
        await self._queue_text(safe_text)

    async def send(self, message):
        if self.turn and not self.first_send_logged:
            _timing(self.turn, "llm_first_send")
            self.first_send_logged = True
        if self.discard_output:
            return
        if not self.turn:
            self._capture(message)
        elif not VC_STREAMING:
            text = _voice_plain_text(message)
            if text:
                error_type = _voice_error_type(text)
                if error_type:
                    self._record_error(text)
                    self.responses.append(_VC_ERROR_REPLY)
                else:
                    self.responses.append(text)
        else:
            text = _voice_plain_text(message)
            if text:
                await self._safe_stream_text(text, final=True)
            if text and not self.pending_sends and not self._consumer_closed:
                await self.text_queue.put(None)
        # Tool/status sends can happen while the streaming runner is still active.
        # Only a non-streaming reply (or a no-turn compatibility event) completes here.
        if not self.turn or (not VC_STREAMING and _voice_plain_text(message)):
            self.done.set()

    async def send_streaming(self, generator, use_fallback=False):
        self.pending_sends += 1
        self.streaming_task = asyncio.current_task()
        try:
            async for item in generator:
                if self.turn and not self.first_send_logged:
                    _timing(self.turn, "llm_first_send")
                    self.first_send_logged = True
                text = _voice_plain_text(item)
                if not text:
                    continue
                if not self.turn:
                    self._capture(item)
                    continue
                if not VC_STREAMING:
                    if _voice_error_type(text):
                        self._record_error(text)
                        self.responses.append(_VC_ERROR_REPLY)
                    else:
                        self.responses.append(text)
                    continue
                await self._safe_stream_text(text)
            if VC_STREAMING and self.turn:
                await self._safe_stream_text("", final=True)
        except BaseException as exc:
            self.stream_error = exc
            raise
        finally:
            self.pending_sends -= 1
            try:
                if self.turn and VC_STREAMING and not self._consumer_closed:
                    if self.stream_error is not None:
                        # A canceled consumer may no longer drain a full queue.
                        while self.text_queue.full():
                            self.text_queue.get_nowait()
                        self.text_queue.put_nowait(None)
                    else:
                        await self.text_queue.put(None)
            finally:
                self.done.set()

    async def send_typing(self):
        return None

    async def stop_typing(self):
        return None

    async def react(self, emoji):
        # An actual platform reaction must never be attempted.
        return None


@register("astrbot_plugin_voicecall", "voicecall", "Voice call prototype", "0.1.0")
class VoiceCallPlugin(Star):
    def __init__(self, context: Context, config: dict | None = None):
        super().__init__(context)
        self.config = config or {}
        self.runner: web.AppRunner | None = None
        self.site: web.TCPSite | None = None
        self.https_site: web.TCPSite | None = None
        self._server_task: asyncio.Task | None = None
        self._stopping = False
        self._bridge = VoiceCallBridge()
        self._last_voice_event: VoiceCallEvent | None = None
        self._voice_submit_lock = asyncio.Lock()
        self._reap_tasks: set[asyncio.Task] = set()

    @filter.on_llm_request()
    async def trim_voicecall_history(self, event: AstrMessageEvent, req) -> None:
        if event.unified_msg_origin != VOICECALL_UMO or not _voice_history_trim_enabled():
            return
        before = req.contexts
        if not isinstance(before, list):
            logger.info("VC_HISTORY_TRIM before=0 after=0 before_chars=0 after_chars=0 status=invalid_config")
            return
        after, status = _voice_history_window(before, _voice_history_limit())
        if status == "trimmed":
            req.contexts = after
        logger.info("VC_HISTORY_TRIM before=%d after=%d before_chars=%d after_chars=%d status=%s",
                    len(before), len(after), _history_chars(before), _history_chars(after), status)

    async def initialize(self):
        from astrbot.core.star.session_llm_manager import SessionServiceManager
        # Only the synthetic voicecall UMO is changed; QQ and webchat are untouched.
        await SessionServiceManager.set_tts_status_for_session(VOICECALL_UMO, False)
        if await SessionServiceManager.should_process_tts_request(
                VoiceCallEvent("", asyncio.Event())):
            raise RuntimeError("Voicecall automatic TTS is not disabled")
        app = web.Application(client_max_size=2 * 1024 * 1024)
        app.router.add_get("/", self.index)
        app.router.add_get("/ws", self.websocket)
        app.router.add_static("/", str(PLUGIN_DIR / "web"), show_index=False)
        self.runner = web.AppRunner(app, access_log=None)
        await self.runner.setup()
        self.site = web.TCPSite(self.runner, "0.0.0.0", 18080)
        await self.site.start()
        logger.info("VoiceCall prototype HTTP listening on 0.0.0.0:18080")
        try:
            tls = ssl.create_default_context(ssl.Purpose.CLIENT_AUTH)
            tls.load_cert_chain(str(HTTPS_CERT), str(HTTPS_KEY))
            self.https_site = web.TCPSite(self.runner, "0.0.0.0", HTTPS_PORT,
                                          ssl_context=tls)
            await self.https_site.start()
            logger.info("VoiceCall HTTPS listening on 0.0.0.0:%d", HTTPS_PORT)
        except (OSError, ssl.SSLError) as exc:
            logger.warning("VoiceCall HTTPS unavailable on port %d: %s", HTTPS_PORT, exc)
            self.https_site = None

    async def terminate(self):
        self._stopping = True
        if self.runner:
            await self.runner.cleanup()
            self.runner = None
            self.site = None
            self.https_site = None

    async def index(self, request: web.Request):
        return web.FileResponse(PLUGIN_DIR / "web" / "index.html")

    async def websocket(self, request: web.Request):
        ws = web.WebSocketResponse(heartbeat=30, max_msg_size=1024 * 1024)
        await ws.prepare(request)
        acquired = await self._bridge.acquire()
        if not acquired:
            await ws.send_json({"type": "error", "code": "busy", "message": "At most two calls"})
            await ws.close()
            return ws
        session = None
        # Connection prefix keeps response_id unique across concurrent clients/restarts.
        connection_id = f"{time.monotonic_ns():x}"
        timing = {"sequence": 0}
        turn_var = contextvars.ContextVar("voicecall_timing", default=None)
        try:
            async def transcribe(pcm: bytes) -> str:
                timing["sequence"] += 1
                turn = f"{connection_id}-{timing['sequence']}"
                turn_var.set({"turn": turn, "sentence": 0, "first_audio": False})
                started = time.monotonic_ns()
                _timing(turn, "stt_start", audio_bytes=len(pcm))
                try:
                    provider = await self.context.get_using_stt_provider_async(VOICECALL_UMO)
                    if provider is None:
                        raise RuntimeError("STT provider unavailable")
                    return await stt_from_pcm(provider, pcm)
                finally:
                    _timing(turn, "stt_end", audio_bytes=len(pcm),
                            elapsed_ms=(time.monotonic_ns() - started) // 1_000_000)

            async def reply_stream(text, response_ctx):
                turn_state = turn_var.get()
                turn = turn_state["turn"] if turn_state is not None else ""
                if not VC_STREAMING:
                    reply, _ = await self._submit_synthetic_event(text, turn)
                    yield reply
                    return
                event = await self._enqueue_synthetic_event(text, turn)
                sent = False
                streamed_chars = 0
                completed = False
                timed_out = False
                started = asyncio.get_running_loop().time()
                try:
                    while True:
                        elapsed = asyncio.get_running_loop().time() - started
                        deadline = _VC_FIRST_TEXT_SECONDS if not sent else _VC_GENERATION_SECONDS
                        remaining = deadline - elapsed
                        if remaining <= 0:
                            timed_out = True
                            break
                        try:
                            chunk = await asyncio.wait_for(event.text_queue.get(), timeout=remaining)
                        except asyncio.TimeoutError:
                            timed_out = True
                            break
                        if chunk is None:
                            break
                        sent = True
                        streamed_chars += len(chunk)
                        yield chunk
                    if timed_out:
                        try:
                            await ws.send_json({"type": "error", "code": "llm_timeout",
                                                "message": "回复超时，请再试一次"})
                        except Exception:
                            logger.warning("VC_OVERLAP turn=%s timeout_notice_failed=1",
                                           turn or "none")
                        return
                    if event.stream_error is not None:
                        raise event.stream_error
                    if not sent:
                        fallback = "".join(event.responses).strip()
                        if fallback:
                            streamed_chars += len(fallback)
                            yield fallback
                    # Generator exhaustion includes the agent's normal history save,
                    # but does not prove every later scheduler hook has finished.
                    completed = True
                finally:
                    if not completed:
                        event._consumer_closed = True
                        event.discard_output = True
                        while not event.text_queue.empty():
                            event.text_queue.get_nowait()
                        self._schedule_voice_reap(event)
                    if turn:
                        _timing(turn, "llm_done", completed=completed,
                                reply_chars=streamed_chars)

            tts_error_turns: set[str | None] = set()

            async def synthesize(text: str) -> bytes:
                turn_state = turn_var.get()
                sentence = 0
                turn = ""
                started = time.monotonic_ns()
                provider_id = voicecall_tts_provider_id()
                if turn_state is not None:
                    turn_state["sentence"] += 1
                    sentence = turn_state["sentence"]
                    turn = turn_state["turn"]
                    _timing(turn, "tts_start", sentence=sentence, text_chars=len(text),
                            provider_id=provider_id)
                audio = b""
                try:
                    provider = self.context.get_provider_by_id(provider_id)
                    if provider is None:
                        raise RuntimeError("TTS provider unavailable")
                    audio = await tts_to_pcm24(provider, text)
                    return audio
                except asyncio.CancelledError:
                    raise
                except Exception as exc:
                    # VoiceSession swallows synthesis errors and skips empty PCM.
                    # Notify the browser once per turn instead of silently captioning.
                    if turn not in tts_error_turns:
                        tts_error_turns.add(turn)
                        logger.warning("VC_TTS_FALLBACK turn=%s error_type=%s",
                                       turn or "none", type(exc).__name__)
                        try:
                            await ws.send_json({"type": "error", "code": "tts_failed",
                                                "message": "语音合成暂时不可用"})
                        except Exception:
                            logger.warning("VC_TTS_FALLBACK notification_failed=true")
                    raise
                finally:
                    if turn_state is not None:
                        _timing(turn, "tts_end", sentence=sentence, text_chars=len(text),
                                provider_id=provider_id, pcm_bytes=len(audio),
                                elapsed_ms=(time.monotonic_ns() - started) // 1_000_000)

            async def send_json(data):
                await ws.send_json(data)
                if data.get("type") == "audio_end":
                    state = turn_var.get()
                    if state is not None:
                        _timing(state["turn"], "audio_end_sent", response_id=data.get("response_id"))

            async def send_bytes(audio):
                state = turn_var.get()
                if state is not None and not state["first_audio"]:
                    _timing(state["turn"], "first_audio_sent", pcm_bytes=len(audio))
                    state["first_audio"] = True
                await ws.send_bytes(audio)

            def on_metrics(stage, **numbers):
                state = turn_var.get()
                if state is not None:
                    _timing(state["turn"], stage, **numbers)

            async def make_session():
                nonlocal session
                if session is None:
                    session = self._bridge.new_session(send_json, send_bytes,
                                                       transcribe, reply_stream, synthesize,
                                                       metrics_callback=on_metrics)
                return session

            async for msg in ws:
                if msg.type == WSMsgType.TEXT:
                    try:
                        data = msg.json()
                        if not isinstance(data, dict):
                            raise ValueError("JSON object required")
                    except (ValueError, TypeError):
                        await ws.send_json({"type": "error", "code": "bad_json", "message": "Expected JSON object"})
                        continue
                    kind = data.get("type")
                    if kind == "ping":
                        await ws.send_json({"type": "pong"})
                    elif kind == "debug_text":
                        text = str(data.get("text", "")).strip()
                        if not text or len(text) > 2000:
                            await ws.send_json({"type": "error", "code": "bad_text", "message": "text must be 1..2000 chars"})
                        else:
                            await self.handle_debug_text(ws, text)
                    elif kind == "stop":
                        if session is not None:
                            await session.close()
                            session = None
                        await ws.send_json({"type": "state", "state": "idle"})
                    elif kind in {"start", "playback_done"}:
                        if kind == "start" or session is not None:
                            await (await make_session()).on_text(data)
                    else:
                        await ws.send_json({"type": "error", "code": "unsupported", "message": "Unsupported message type"})
                elif msg.type == WSMsgType.BINARY:
                    if len(msg.data) != FRAME_BYTES:
                        await ws.send_json({"type": "error", "code": "bad_frame", "message": "Expected 1024 bytes"})
                    elif session is None or not session._started:
                        await ws.send_json({"type": "error", "code": "not_started", "message": "Send start first"})
                    else:
                        await session.on_audio(msg.data)
                elif msg.type == WSMsgType.ERROR:
                    logger.warning("VoiceCall websocket error: %s", ws.exception())
        except Exception as exc:
            logger.exception("VoiceCall websocket handler failed")
            with contextlib.suppress(Exception):
                await ws.send_json({"type": "error", "code": "internal", "message": type(exc).__name__})
        finally:
            if session is not None:
                with contextlib.suppress(Exception):
                    await session.close()
            await self._bridge.release()
            with contextlib.suppress(Exception):
                await ws.close()
        return ws

    async def handle_debug_text(self, ws: web.WebSocketResponse, text: str):
        await ws.send_json({"type": "state", "state": "thinking"})
        await ws.send_json({"type": "transcript", "role": "user", "text": text, "final": True})
        try:
            reply, audio_file = await self._submit_synthetic_event(text)
            await ws.send_json({"type": "transcript", "role": "assistant", "text": reply, "final": True})
            if not reply and not audio_file:
                return
            audio = await asyncio.to_thread(self._decode_audio, audio_file) if audio_file else await self._synthesize_pcm24(reply)
            response_id = int(time.time() * 1000) % 2_000_000_000
            await ws.send_json({"type": "audio_start", "response_id": response_id, "sample_rate": 24000, "format": "pcm_s16le"})
            # Send bounded chunks. Provider may return WAV/MP3; conversion below yields PCM.
            for offset in range(0, len(audio), 24_000):
                await ws.send_bytes(audio[offset:offset + 24_000])
            await ws.send_json({"type": "audio_end", "response_id": response_id})
            await ws.send_json({"type": "state", "state": "listening"})
        except Exception as exc:
            logger.exception("VoiceCall debug turn failed")
            await ws.send_json({"type": "error", "code": "turn_failed", "message": type(exc).__name__})

    async def _enqueue_synthetic_event(self, text: str, turn: str = "") -> VoiceCallEvent:
        """Serialize voicecall submission behind the previous response generator."""
        async with self._voice_submit_lock:
            previous = self._last_voice_event
            if previous and not previous.done.is_set():
                try:
                    await asyncio.wait_for(previous.done.wait(), _VC_PREVIOUS_WAIT_SECONDS)
                except asyncio.TimeoutError:
                    logger.warning("VC_OVERLAP turn=%s previous_turn=%s count=1",
                                   turn or "none", previous.turn or "none")
                    self._schedule_voice_reap(previous)
            event = VoiceCallEvent(text, asyncio.Event(), turn)
            if event.unified_msg_origin != VOICECALL_UMO:
                raise RuntimeError("Synthetic event origin mismatch")
            if turn:
                _timing(turn, "llm_submit", text_chars=len(text))
            self.context.get_event_queue().put_nowait(event)
            self._last_voice_event = event
            return event

    def _schedule_voice_reap(self, event: VoiceCallEvent) -> None:
        """Bound an abandoned pipeline without canceling a healthy history save."""
        if event.done.is_set() or getattr(event, "reap_task", None) is not None:
            return

        async def reap() -> None:
            try:
                await asyncio.wait_for(event.done.wait(), _VC_ABANDON_SECONDS)
            except asyncio.TimeoutError:
                logger.warning("VC_OVERLAP turn=%s forced_reap=1", event.turn or "none")
                event.stop_event()
                if event.streaming_task is not None and not event.streaming_task.done():
                    event.streaming_task.cancel()
                elif event.streaming_task is None:
                    # The event-bus dispatcher does not expose Scheduler.execute's
                    # task until send_streaming is entered; surface this gap.
                    logger.warning("VC_OVERLAP turn=%s runner_task_unavailable=1",
                                   event.turn or "none")
            finally:
                event.reap_task = None
        task = asyncio.create_task(reap())
        event.reap_task = task
        self._reap_tasks.add(task)
        task.add_done_callback(self._reap_tasks.discard)

    async def _submit_synthetic_event(self, text: str, turn: str = "") -> tuple[str, str | None]:
        """Submit an isolated event through AstrBot's normal pipeline, capturing all replies."""
        event = await self._enqueue_synthetic_event(text, turn)
        await asyncio.wait_for(event.done.wait(), timeout=120)
        # The pipeline can emit the first streaming chunk before its sender exits.
        for _ in range(120):
            if not event.pending_sends:
                break
            await asyncio.sleep(0.05)
        reply = "".join(event.responses).strip()
        if turn:
            _timing(turn, "llm_done", reply_chars=len(reply))
        return reply, event.audio_file

    @staticmethod
    def _result_text(result) -> str:
        if result is None:
            return ""
        if isinstance(result, str):
            return result
        if hasattr(result, "get_plain_text"):
            return result.get_plain_text()
        chain = getattr(result, "chain", None)
        if chain is not None:
            return "".join(str(getattr(seg, "text", "")) for seg in chain)
        return str(result)

    async def _synthesize_pcm24(self, text: str) -> bytes:
        provider = None
        # API varies slightly across 4.29.x installations; use public Context helper where present.
        for name in ("get_using_tts_provider_async", "get_using_tts_provider"):
            method = getattr(self.context, name, None)
            if method:
                provider = method("voicecall:FriendMessage:voicecall-test")
                if asyncio.iscoroutine(provider):
                    provider = await provider
                break
        if provider is None:
            raise RuntimeError("AstrBot TTS provider could not be resolved")
        path = await provider.get_audio(text)
        if not path or not os.path.isfile(path):
            raise RuntimeError("TTS provider returned no readable audio file")
        return await asyncio.to_thread(self._decode_audio, path)

    @staticmethod
    def _decode_audio(path: str) -> bytes:
        import subprocess
        proc = subprocess.run(
            ["ffmpeg", "-v", "error", "-i", path, "-f", "s16le", "-acodec", "pcm_s16le", "-ac", "1", "-ar", "24000", "pipe:1"],
            check=True, stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=90,
        )
        return proc.stdout
