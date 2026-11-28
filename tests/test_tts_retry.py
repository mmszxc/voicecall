"""Isolated local tests for TTS retry policy and browser failure notification."""
import ast
import asyncio
import logging
import time
import unittest
from pathlib import Path
from types import SimpleNamespace

ROOT = Path(__file__).resolve().parents[1]


def extract_function(path, name, env):
    tree = ast.parse(path.read_text(encoding="utf-8"))
    fn = next(node for node in tree.body if isinstance(node, ast.AsyncFunctionDef) and node.name == name)
    exec(compile(ast.fix_missing_locations(ast.Module(body=[fn], type_ignores=[])), str(path), "exec"), env)
    return env[name]


class RetryTests(unittest.IsolatedAsyncioTestCase):
    def make_retry(self, outcomes, *, clock_deadline=12):
        history = []
        async def once(provider, text, ffmpeg_exe=None):
            history.append(text)
            result = outcomes.pop(0)
            if isinstance(result, Exception):
                raise result
            return result
        env = {"asyncio": asyncio, "time": time, "_tts_once": once,
               "_TTS_RETRY_DELAYS": (0, 0), "_TTS_RETRY_DEADLINE": clock_deadline,
               "_LOG": logging.getLogger("tts-test"),
               "_FfmpegMissingError": type('_FfmpegMissingError', (Exception,), {})}
        retry = extract_function(ROOT / "h_bridge.py", "tts_to_pcm24", env)
        return retry, history

    async def test_empty_then_success(self):
        retry, history = self.make_retry([b"", b"pcm"])
        self.assertEqual(await retry(None, "private text"), b"pcm")
        self.assertEqual(len(history), 2)

    async def test_all_empty_reports_terminal_failure(self):
        retry, history = self.make_retry([b"", b"", b""])
        with self.assertRaisesRegex(RuntimeError, "temporarily unavailable"):
            await retry(None, "private text")
        self.assertEqual(len(history), 3)

    async def test_429_exception_then_success(self):
        retry, history = self.make_retry([RuntimeError("429 secret"), b"pcm"])
        with self.assertLogs("tts-test", "WARNING") as records:
            self.assertEqual(await retry(None, "private text"), b"pcm")
        self.assertEqual(len(history), 2)
        self.assertNotIn("private text", " ".join(records.output))
        self.assertNotIn("429 secret", " ".join(records.output))

    async def test_cancel_does_not_retry(self):
        retry, history = self.make_retry([b"pcm"])
        task = asyncio.create_task(retry(None, "private text"))
        task.cancel()
        with self.assertRaises(asyncio.CancelledError):
            await task
        self.assertLessEqual(len(history), 1)

    async def test_deadline_bounds_hung_provider(self):
        async def forever(provider, text, ffmpeg_exe=None):
            await asyncio.Event().wait()
        env = {"asyncio": asyncio, "time": time, "_tts_once": forever,
               "_TTS_RETRY_DELAYS": (0, 0), "_TTS_RETRY_DEADLINE": 0.025,
               "_LOG": logging.getLogger("tts-test"),
               "_FfmpegMissingError": type('_FfmpegMissingError', (Exception,), {})}
        retry = extract_function(ROOT / "h_bridge.py", "tts_to_pcm24", env)
        with self.assertRaises(RuntimeError):
            await asyncio.wait_for(retry(None, "private"), 0.5)

    async def test_backoff_is_included_in_strict_deadline(self):
        attempts = []
        async def once(provider, text, ffmpeg_exe=None):
            attempts.append(text)
            return b""
        env = {"asyncio": asyncio, "time": time, "_tts_once": once,
               "_TTS_RETRY_DELAYS": (0.8, 1.6), "_TTS_RETRY_DEADLINE": 0.03,
               "_LOG": logging.getLogger("tts-test"),
               "_FfmpegMissingError": type('_FfmpegMissingError', (Exception,), {})}
        retry = extract_function(ROOT / "h_bridge.py", "tts_to_pcm24", env)
        started = time.monotonic()
        with self.assertRaises(RuntimeError):
            await retry(None, "private")
        self.assertLess(time.monotonic() - started, 0.16)
        self.assertEqual(len(attempts), 1)

    async def test_notification_once_per_turn_without_text(self):
        tree = ast.parse((ROOT / "main.py").read_text(encoding="utf-8"))
        plugin = next(node for node in tree.body if isinstance(node, ast.ClassDef) and node.name == "VoiceCallPlugin")
        websocket = next(node for node in plugin.body if isinstance(node, ast.AsyncFunctionDef) and node.name == "websocket")
        synth = next(node for node in ast.walk(websocket) if isinstance(node, ast.AsyncFunctionDef) and node.name == "synthesize")
        sent = []
        async def send_json(message):
            sent.append(message)
        def provider(provider_id):
            return object()
        async def fail(provider, text, ffmpeg_exe=None):
            raise RuntimeError("429 sensitive")
        state = {"turn": "t1", "sentence": 0}
        env = {"asyncio": asyncio, "self": SimpleNamespace(context=SimpleNamespace(get_provider_by_id=provider),
                       settings=SimpleNamespace(tts_provider_id="mimo_tts"), _ffmpeg_exe=None),
               "turn_var": SimpleNamespace(get=lambda: state),
               "_timing": lambda *a, **k: None, "time": time,
               "tts_to_pcm24": fail, "ws": SimpleNamespace(send_json=send_json),
               "tts_error_turns": set(), "logger": logging.getLogger("tts-test")}
        exec(compile(ast.fix_missing_locations(ast.Module(body=[synth], type_ignores=[])), str(ROOT / "main.py"), "exec"), env)
        for _ in range(2):
            with self.assertRaises(RuntimeError):
                await env["synthesize"]("secret content")
        self.assertEqual(sent, [{"type": "error", "code": "tts_failed", "message": "语音合成暂时不可用"}])


if __name__ == "__main__":
    unittest.main()
