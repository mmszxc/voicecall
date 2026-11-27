"""
demo_fake.py — Demo of VoiceSession with fully fake/stub implementations.

Run (from repo root):
    python -m server.session.demo_fake

No network, no GPU, no AstrBot dependency required.  Simulates a single
voice turn: speech_end → ASR → LLM → TTS → audio_start/chunks/audio_end.
"""
from __future__ import annotations

import asyncio
import json
import struct
import time


# ── Fake implementations ────────────────────────────────────────────────────────

class FakeTurnDetector:
    """Emits one speech_end event on the 3rd frame, then stays silent."""
    def __init__(self):
        self._frame = 0
        self._fired = False
        self.speaking = False

    def process_frame(self, frame: bytes):
        self._frame += 1
        if self._frame == 3 and not self._fired:
            self._fired = True
            return [{"type": "speech_end", "audio": frame * 10, "duration_ms": 320}]
        return []

    def set_assistant_speaking(self, val: bool):
        self.speaking = val
        print(f"[detector] set_assistant_speaking({val})")


async def fake_transcribe(audio: bytes) -> str:
    await asyncio.sleep(0.05)
    return "今天天气怎么样"


async def fake_reply_stream(text: str, ctx):
    words = ["今天", "天气", "晴朗，", "适合", "出门", "散步。"]
    for w in words:
        await asyncio.sleep(0.02)
        yield w


async def fake_synthesize(text: str) -> bytes:
    """Return 200ms of silence (PCM16-LE 24kHz)."""
    await asyncio.sleep(0.03)
    n_samples = int(0.2 * 24000)
    return struct.pack(f"<{n_samples}h", *([0] * n_samples))


# ── Collect output ──────────────────────────────────────────────────────────────

json_msgs  = []
bin_chunks = []

async def send_json(msg: dict):
    json_msgs.append(msg)
    # Pretty-print interesting messages
    t = msg.get("type")
    if t in ("state", "audio_start", "audio_end", "transcript", "error"):
        print(f"  → {json.dumps(msg, ensure_ascii=False)}")

async def send_bytes(data: bytes):
    bin_chunks.append(data)


# ── Run the demo ────────────────────────────────────────────────────────────────

async def main():
    from server.session.voice_session import VoiceSession

    detector = FakeTurnDetector()
    session = VoiceSession(
        send_json=send_json,
        send_bytes=send_bytes,
        detector=detector,
        transcribe=fake_transcribe,
        reply_stream=fake_reply_stream,
        synthesize=fake_synthesize,
        synth_concurrency=2,
        speak_tail_ms=200,
    )

    print("=== VoiceSession Demo (fake) ===\n")

    # Start session
    await session.on_text({"type": "start"})
    print()

    # Send 10 audio frames; detector fires speech_end on frame 3
    FRAME = bytes(1024)
    for i in range(10):
        await session.on_audio(FRAME)
        await asyncio.sleep(0.01)

    # Let the pipeline finish
    await asyncio.sleep(1.5)

    print(f"\n=== Done ===")
    print(f"JSON messages sent : {len(json_msgs)}")
    print(f"Binary chunks sent : {len(bin_chunks)}")
    total_audio = sum(len(c) for c in bin_chunks)
    print(f"Total audio bytes  : {total_audio} ({total_audio / (24000 * 2) * 1000:.0f} ms)")


if __name__ == "__main__":
    asyncio.run(main())