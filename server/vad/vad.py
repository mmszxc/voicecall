"""Silero v4 CPU VAD backends with a common 16 kHz / 512-sample interface."""
from __future__ import annotations
from pathlib import Path
from typing import Union
import numpy as np

PathLike = Union[str, Path]

class SileroV4Vad:
    sample_rate = 16000
    frame_samples = 512
    frame_bytes = 1024

    def __init__(self, model_path: PathLike, backend: str = "jit", num_threads: int = 1) -> None:
        if backend not in ("jit", "onnx"):
            raise ValueError("backend must be 'jit' or 'onnx'")
        self.backend = backend
        self.model_path = str(model_path)
        if backend == "jit":
            import torch
            torch.set_num_threads(num_threads)
            self._torch = torch
            self.model = torch.jit.load(self.model_path, map_location="cpu")
            self.model.eval()
            self._h = self._c = None
        else:
            import onnxruntime as ort
            self._torch = None
            opts = ort.SessionOptions()
            opts.intra_op_num_threads = num_threads
            opts.inter_op_num_threads = 1
            opts.execution_mode = ort.ExecutionMode.ORT_SEQUENTIAL
            self.model = ort.InferenceSession(self.model_path, sess_options=opts, providers=["CPUExecutionProvider"])
            self._inputs = {x.name for x in self.model.get_inputs()}
            # Silero v4 ONNX recurrent tensors: [2, batch=1, hidden=64].
            self._h = np.zeros((2, 1, 64), dtype=np.float32)
            self._c = np.zeros((2, 1, 64), dtype=np.float32)

    def reset(self) -> None:
        if self.backend == "jit":
            reset = getattr(self.model, "reset_states", None)
            if callable(reset): reset()
        else:
            self._h.fill(0)
            self._c.fill(0)

    def probability(self, frame: Union[bytes, bytearray, memoryview, np.ndarray]) -> float:
        if isinstance(frame, (bytes, bytearray, memoryview)):
            if len(frame) != self.frame_bytes: raise ValueError("frame must be exactly 1024 PCM16 bytes")
            audio = np.frombuffer(frame, dtype="<i2").astype(np.float32) / 32768.0
        else:
            audio = np.asarray(frame)
            if audio.size != self.frame_samples: raise ValueError("frame must contain exactly 512 samples")
            if audio.dtype == np.int16: audio = audio.astype(np.float32) / 32768.0
            else: audio = audio.astype(np.float32, copy=False)
        if not np.isfinite(audio).all(): raise ValueError("frame contains non-finite samples")
        audio = np.ascontiguousarray(audio.reshape(1, self.frame_samples), dtype=np.float32)
        if self.backend == "jit":
            torch = self._torch
            with torch.inference_mode():
                result = self.model(torch.from_numpy(audio), self.sample_rate)
            return float(result.reshape(-1)[-1].item())
        feed = {"input": audio, "sr": np.asarray(self.sample_rate, dtype=np.int64), "h": self._h, "c": self._c}
        outputs = self.model.run(None, {k:v for k,v in feed.items() if k in self._inputs})
        # v4 output order is output, hn, cn.
        prob = float(np.asarray(outputs[0]).reshape(-1)[-1])
        if len(outputs) >= 3:
            self._h = np.asarray(outputs[1], dtype=np.float32)
            self._c = np.asarray(outputs[2], dtype=np.float32)
        return prob

    __call__ = probability
