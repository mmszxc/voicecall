"""wav_utils.py — WAV bytes -> PCM16-LE mono raw bytes at a target sample rate.

Supported bit depths: 8, 16, 24, 32.
Resampling uses linear interpolation (numpy.interp) — no anti-aliasing filter.
Recommended input sample rates for server use: 16 kHz (ASR) or 24 kHz (TTS).
Higher input rates work but alias frequencies above target_rate/2 are not filtered.

Depends only on stdlib ``wave`` and ``numpy``.
"""
from __future__ import annotations

import io
import wave

import numpy as np


def wav_to_pcm16(wav_bytes: bytes, target_rate: int = 24000) -> bytes:
    """Convert WAV file bytes to PCM16-LE mono raw bytes at *target_rate* Hz.

    Args:
        wav_bytes:   Full WAV file content (RIFF header + data).
        target_rate: Output sample rate; default 24 kHz (server TTS rate).

    Returns:
        Raw PCM16-LE bytes, mono, at *target_rate*.
    """
    with wave.open(io.BytesIO(wav_bytes)) as wf:
        n_channels: int = wf.getnchannels()
        sampwidth: int  = wf.getsampwidth()
        framerate: int  = wf.getframerate()
        n_frames: int   = wf.getnframes()
        raw: bytes      = wf.readframes(n_frames)

    if sampwidth == 2:
        samples = np.frombuffer(raw, dtype="<i2").astype(np.float32) / 32768.0
    elif sampwidth == 4:
        samples = np.frombuffer(raw, dtype="<i4").astype(np.float32) / 2147483648.0
    elif sampwidth == 1:
        # 8-bit PCM is unsigned, offset by 128
        samples = (np.frombuffer(raw, dtype=np.uint8).astype(np.float32) - 128) / 128.0
    elif sampwidth == 3:
        # 24-bit little-endian: pad each 3-byte sample to 4 bytes (zero-pad at LSB)
        # so the int32 value = original_int24 * 256, normalised by 2^31 -> same as /2^23
        n = len(raw) // 3
        arr = np.frombuffer(raw, dtype=np.uint8).reshape(n, 3)
        padded = np.zeros((n, 4), dtype=np.uint8)
        padded[:, 1:] = arr          # bytes: [0, b0, b1, b2] little-endian
        samples = padded.view("<i4").reshape(-1).astype(np.float32) / 2147483648.0
    else:
        raise ValueError(f"Unsupported WAV sample width: {sampwidth} bytes")

    # Mix to mono
    if n_channels > 1:
        samples = samples.reshape(-1, n_channels).mean(axis=1)

    # Resample if necessary (linear interpolation via numpy.interp — no anti-aliasing filter;
    # recommended input rates: 16 kHz or 24 kHz for server ASR/TTS pipelines)
    if framerate != target_rate:
        old_len = len(samples)
        new_len = max(1, int(round(old_len * target_rate / framerate)))
        x_old = np.arange(old_len, dtype=np.float64)
        x_new = np.linspace(0.0, old_len - 1, new_len)
        samples = np.interp(x_new, x_old, samples).astype(np.float32)

    # Convert to int16 with clipping
    out = np.clip(np.round(samples * 32768), -32768, 32767).astype("<i2")
    return out.tobytes()