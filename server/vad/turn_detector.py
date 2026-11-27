"""Frame-clocked speech turn and barge-in detector."""
from __future__ import annotations

from collections import deque
from dataclasses import dataclass
from typing import Deque, Dict, List, Optional, Union

FRAME_SAMPLES = 512
FRAME_BYTES = 1024
SAMPLE_RATE = 16000
FRAME_MS = 32

@dataclass
class _Frame:
    audio: bytes
    probability: float
    index: int = 0

class TurnDetector:
    """Consume fixed 16 kHz PCM16 frames; events are dictionaries."""
    def __init__(self, vad, threshold: float = 0.5, neg_threshold: float = 0.35,
                 min_silence_ms: int = 600, min_speech_ms: int = 250,
                 speech_pad_ms: int = 300, barge_in_ms: int = 150,
                 barge_in_threshold: float = 0.6) -> None:
        self.vad = vad
        self.threshold = threshold
        self.neg_threshold = neg_threshold
        self.min_silence_frames = self._frames(min_silence_ms)
        self.min_speech_frames = self._frames(min_speech_ms)
        self.speech_pad_frames = self._frames(speech_pad_ms)
        self.barge_frames = self._frames(barge_in_ms)  # ceil: 150 ms -> 5 frames -> 160 ms
        # Each millisecond setting is quantized with ceil(ms/32); the tuple stores
        # (actual frames, actual milliseconds), e.g. 150 -> (5,160), 601 -> (19,608).
        self.frame_parameters = {"min_silence": (self.min_silence_frames, self.min_silence_frames * FRAME_MS),
                                 "min_speech": (self.min_speech_frames, self.min_speech_frames * FRAME_MS),
                                 "speech_pad": (self.speech_pad_frames, self.speech_pad_frames * FRAME_MS),
                                 "barge_in": (self.barge_frames, self.barge_frames * FRAME_MS)}
        self.barge_in_threshold = barge_in_threshold
        # Keep enough history in addition to the two confirmation frames so
        # speech_pad_ms is true pre-onset audio, not reduced by confirmation.
        self._pre: Deque[_Frame] = deque(maxlen=self.speech_pad_frames + 2)
        self._pre_floor_frame = 0
        self._frame_index = 0
        self._barge_frames_seen = 0
        self._active = False
        self._candidate: List[_Frame] = []
        self._segment: List[_Frame] = []
        self._silence = 0
        self._assistant = False
        self._barge_count = 0
        self._barge_fired = False

    @staticmethod
    def _frames(ms: int) -> int:
        return max(1, (int(ms) + FRAME_MS - 1) // FRAME_MS)

    def set_assistant_speaking(self, speaking: bool) -> None:
        self._assistant = bool(speaking)
        if not speaking:
            self._barge_count = 0
            self._barge_frames_seen = 0
            self._barge_fired = False

    def reset(self) -> None:
        self._active = False
        self._candidate.clear()
        self._segment.clear()
        self._silence = self._barge_count = 0
        self._barge_fired = False
        self._frame_index = 0
        self._barge_frames_seen = 0
        self._pre_floor_frame = 0
        self._pre.clear()
        self._pre_floor_frame = self._frame_index
        self.vad.reset()

    def process_frame(self, frame: Union[bytes, bytearray, memoryview]) -> List[Dict[str, object]]:
        raw = bytes(frame)
        current_index = self._frame_index
        self._frame_index += 1
        if len(raw) != FRAME_BYTES:
            raise ValueError("frame must be exactly 1024 PCM16 bytes")
        prob = float(self.vad.probability(raw))
        item = _Frame(raw, prob, current_index)
        events: List[Dict[str, object]] = []

        # The barge-in path is independent of turn segmentation, and fires once
        # per assistant-speaking interval. The caller stops playback on event.
        if self._assistant and not self._barge_fired:
            self._barge_count = self._barge_count + 1 if prob >= self.barge_in_threshold else 0
            if self._barge_count == 1:
                self._barge_frames_seen = 0
            if self._barge_count > 0:
                self._barge_frames_seen += 1
            else:
                self._barge_frames_seen = 0
            if self._barge_count >= self.barge_frames:
                self._barge_fired = True
                events.append({"type": "barge_in", "probability": prob, "frame": current_index,
                               "time_ms": current_index * FRAME_MS,
                               "latency_frames": self._barge_frames_seen,
                               "latency_ms": self._barge_frames_seen * FRAME_MS})

        if not self._active:
            self._pre.append(item)
            if prob >= self.threshold:
                self._candidate.append(item)
                if len(self._candidate) >= 2:
                    # Include only the configured pre-onset window, excluding
                    # onset confirmation frames from the pre-roll budget.
                    pre = list(self._pre)
                    candidate_ids = {id(x) for x in self._candidate}
                    prefix = [x for x in pre if id(x) not in candidate_ids]
                    prefix = prefix[-self.speech_pad_frames:]
                    start_frames = prefix + self._candidate
                    self._candidate[0].index = max(self._candidate[0].index, self._pre_floor_frame)
                    self._active = True
                    self._segment = [x.audio for x in start_frames]
                    self._silence = 0
                    onset_index = self._candidate[0].index
                    events.append({"type": "speech_start", "audio": b"".join(x.audio for x in start_frames),
                                   "probability": prob, "frame": onset_index, "time_ms": onset_index * FRAME_MS,
                                   "confirmed_frame": current_index, "confirmed_time_ms": current_index * FRAME_MS})
                    self._candidate = []
            elif prob < self.neg_threshold:
                self._candidate.clear()
            else:
                self._candidate.clear()
        else:
            self._segment.append(raw)
            if prob < self.neg_threshold:
                self._silence += 1
            else:
                self._silence = 0
            if self._silence >= self.min_silence_frames:
                # Remove the trailing endpoint silence from speech payload.
                speech = self._segment[:-self._silence] if self._silence else self._segment
                if len(speech) >= self.min_speech_frames:
                    events.append({"type": "speech_end", "audio": b"".join(speech),
                                   "duration_ms": len(speech) * FRAME_MS, "frame": current_index,
                                   "time_ms": current_index * FRAME_MS})
                self._active = False
                self._segment = []
                self._silence = 0
                self._pre.clear()
                self._pre_floor_frame = current_index
                self._pre.append(item)
        return events

    process = process_frame
