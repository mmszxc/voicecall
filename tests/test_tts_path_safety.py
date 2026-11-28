"""Tests for _tts_once path safety and prepare_private_dependencies."""
from __future__ import annotations

import asyncio
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch

# ---------------------------------------------------------------------------
# Helpers to load h_bridge without AstrBot installed
# ---------------------------------------------------------------------------

# Stub out astrbot imports so h_bridge can be imported in test env
import types

_astrbot_stub = types.ModuleType("astrbot")
_core_stub = types.ModuleType("astrbot.core")
_utils_stub = types.ModuleType("astrbot.core.utils")
_path_stub = types.ModuleType("astrbot.core.utils.astrbot_path")

_FAKE_TEMP = Path(tempfile.gettempdir()) / "astrbot_test_temp"
_path_stub.get_astrbot_temp_path = lambda: str(_FAKE_TEMP)

sys.modules.setdefault("astrbot", _astrbot_stub)
sys.modules.setdefault("astrbot.core", _core_stub)
sys.modules.setdefault("astrbot.core.utils", _utils_stub)
sys.modules.setdefault("astrbot.core.utils.astrbot_path", _path_stub)

# Now import the module under test
import importlib
from astrbot_plugin_voicecall import h_bridge  # noqa: E402

# Reload so _TTS_TEMP_DIR picks up the stub
importlib.reload(h_bridge)
_FAKE_TEMP.mkdir(parents=True, exist_ok=True)


# ---------------------------------------------------------------------------
# _tts_once path-safety tests
# ---------------------------------------------------------------------------

class TtsPathSafetyTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.tmp_dir = _FAKE_TEMP
        self.tmp_dir.mkdir(parents=True, exist_ok=True)

    def _make_wav(self, name: str) -> Path:
        """Create a minimal valid-ish WAV file in the TTS temp dir."""
        p = self.tmp_dir / name
        p.write_bytes(b"RIFF\x00\x00\x00\x00WAVEfmt ")
        return p

    async def test_owned_file_in_temp_dir_is_cleaned_up(self):
        """File inside _TTS_TEMP_DIR with correct prefix/suffix is removed."""
        wav = self._make_wav("openai_tts_api_test.wav")
        provider = AsyncMock()
        provider.get_audio = AsyncMock(return_value=str(wav))

        with patch.object(h_bridge, '_TTS_TEMP_DIR', self.tmp_dir), \
             patch('subprocess.run') as mock_run:
            mock_run.return_value = MagicMock(returncode=0, stdout=b'\x00' * 100)
            await h_bridge._tts_once(provider, "hello")

        assert not wav.exists(), "owned temp file should be deleted"

    async def test_file_outside_temp_dir_is_not_deleted(self):
        """File outside _TTS_TEMP_DIR should not be removed."""
        with tempfile.NamedTemporaryFile(suffix='.wav', delete=False,
                                         prefix='openai_tts_api_') as f:
            outside = Path(f.name)
            outside.write_bytes(b"RIFF\x00\x00\x00\x00WAVEfmt ")

        provider = AsyncMock()
        provider.get_audio = AsyncMock(return_value=str(outside))

        try:
            with patch.object(h_bridge, '_TTS_TEMP_DIR', self.tmp_dir), \
                 patch('subprocess.run') as mock_run:
                mock_run.return_value = MagicMock(returncode=0, stdout=b'\x00' * 100)
                await h_bridge._tts_once(provider, "hello")
            assert outside.exists(), "file outside temp dir must NOT be deleted"
        finally:
            outside.unlink(missing_ok=True)

    async def test_symlink_file_is_not_deleted(self):
        """Symlink target must not be deleted (owned_temp=False for symlinks)."""
        real = self._make_wav("openai_tts_api_real.wav")
        link = self.tmp_dir / "openai_tts_api_link.wav"
        if link.exists() or link.is_symlink():
            link.unlink()
        try:
            link.symlink_to(real)
        except (OSError, NotImplementedError):
            self.skipTest("symlinks not supported on this platform")

        provider = AsyncMock()
        provider.get_audio = AsyncMock(return_value=str(link))

        with patch.object(h_bridge, '_TTS_TEMP_DIR', self.tmp_dir), \
             patch('subprocess.run') as mock_run:
            mock_run.return_value = MagicMock(returncode=0, stdout=b'\x00' * 100)
            await h_bridge._tts_once(provider, "hello")

        assert real.exists(), "real file behind symlink must not be deleted"
        link.unlink(missing_ok=True)
        real.unlink(missing_ok=True)


# ---------------------------------------------------------------------------
# prepare_private_dependencies tests
# ---------------------------------------------------------------------------

class PreparePrivateDepsTests(unittest.TestCase):
    def test_pylibs_dir_exists_injects_sys_path(self):
        with tempfile.TemporaryDirectory() as td:
            pylibs = Path(td) / "pylibs"
            pylibs.mkdir()
            with patch.object(h_bridge, 'PYLIBS', pylibs):
                before = list(sys.path)
                h_bridge.prepare_private_dependencies()
                assert str(pylibs) in sys.path
                # clean up
                sys.path[:] = [p for p in sys.path if p != str(pylibs)]

    def test_pylibs_missing_but_onnxruntime_importable(self):
        with tempfile.TemporaryDirectory() as td:
            pylibs = Path(td) / "pylibs"  # does not exist
            with patch.object(h_bridge, 'PYLIBS', pylibs), \
                 patch('importlib.util.find_spec', return_value=object()):
                # should not raise
                h_bridge.prepare_private_dependencies()

    def test_pylibs_missing_and_no_onnxruntime_raises(self):
        with tempfile.TemporaryDirectory() as td:
            pylibs = Path(td) / "pylibs"  # does not exist
            with patch.object(h_bridge, 'PYLIBS', pylibs), \
                 patch('importlib.util.find_spec', return_value=None):
                with self.assertRaises(RuntimeError) as ctx:
                    h_bridge.prepare_private_dependencies()
                assert 'onnxruntime' in str(ctx.exception).lower()


# ---------------------------------------------------------------------------
# ffmpeg pre-check and no-retry tests
# ---------------------------------------------------------------------------

class FfmpegPreCheckTests(unittest.TestCase):
    def _load_plugin_init(self, resolve_ffmpeg_fn):
        """Extract VoiceCallPlugin.__init__ body for isolated testing."""
        import ast, types as _types
        from pathlib import Path as _Path
        root = _Path(__file__).resolve().parents[1]
        tree = ast.parse((root / 'main.py').read_text(encoding='utf8'))
        plugin = next(n for n in tree.body if isinstance(n, ast.ClassDef) and n.name == 'VoiceCallPlugin')
        init = next(n for n in plugin.body if isinstance(n, ast.FunctionDef) and n.name == '__init__')
        scope = {
            'asyncio': asyncio,
            'shutil': __import__('shutil'),
            'logger': __import__('logging').getLogger('ffmpeg-test'),
            'VoiceCallSettings': object,
            'load_settings': lambda c: _types.SimpleNamespace(max_sessions=2),
            'migrate_legacy_switches': lambda c: None,
            'VoiceCallBridge': lambda **kw: _types.SimpleNamespace(max_sessions=kw.get('max_sessions', 2)),
            'web': _types.SimpleNamespace(WebSocketResponse=object),
            'resolve_ffmpeg': resolve_ffmpeg_fn,
            'PLUGIN_DIR': root,
        }
        cls_node = ast.ClassDef(name='Concrete',
                                bases=[ast.Name(id='Star', ctx=ast.Load())],
                                keywords=[], body=[init], decorator_list=[])
        code = compile(ast.fix_missing_locations(ast.Module(body=[cls_node], type_ignores=[])),
                       'main.py', 'exec')
        Star = type('Star', (), {'__init__': lambda self, ctx: setattr(self, 'context', ctx)})
        scope['Star'] = Star

        class FakeCfg(dict):
            def get(self, k, d=None): return super().get(k, d)

        exec(code, scope)
        return scope['Concrete'], FakeCfg

    def test_ffmpeg_missing_logs_vc_deps_warning_once(self):
        Concrete, FakeCfg = self._load_plugin_init(lambda _d: (None, ''))
        with self.assertLogs('ffmpeg-test', 'WARNING') as cm:
            Concrete(object(), FakeCfg())
        self.assertEqual(sum(1 for line in cm.output if 'VC_DEPS' in line), 1)
        self.assertTrue(any('ffmpeg' in line.lower() for line in cm.output))

    def test_ffmpeg_present_no_vc_deps_warning(self):
        Concrete, FakeCfg = self._load_plugin_init(lambda _d: ('/usr/bin/ffmpeg', 'system'))
        import logging
        with self.assertNoLogs('ffmpeg-test', 'WARNING'):
            Concrete(object(), FakeCfg())

    def test_ffmpeg_present_logs_source(self):
        Concrete, FakeCfg = self._load_plugin_init(lambda _d: ('/fake/ffmpeg', 'imageio'))
        with self.assertLogs('ffmpeg-test', 'INFO') as cm:
            Concrete(object(), FakeCfg())
        self.assertTrue(any('source=imageio' in line for line in cm.output))


class FfmpegNoRetryTests(unittest.IsolatedAsyncioTestCase):
    async def test_file_not_found_error_no_retry(self):
        """_FfmpegMissingError from _tts_once must not trigger TTS retry loop."""
        call_count = 0

        async def _tts_once_raises(_provider, _text, _exe=None):
            nonlocal call_count
            call_count += 1
            raise h_bridge._FfmpegMissingError('ffmpeg not found')

        with patch.object(h_bridge, '_tts_once', side_effect=_tts_once_raises), \
             self.assertLogs(h_bridge._LOG.name, 'WARNING') as cm:
            with self.assertRaises(RuntimeError) as ctx:
                provider = object()
                await h_bridge.tts_to_pcm24(provider, 'test')

        self.assertEqual(call_count, 1, 'must not retry on FileNotFoundError')
        self.assertIn('ffmpeg_missing', ' '.join(cm.output))
        self.assertIn('ffmpeg', str(ctx.exception).lower())

    async def test_other_error_still_retries(self):
        """Non-FileNotFoundError exceptions still go through retry loop."""
        call_count = 0

        async def _tts_once_raises(_provider, _text, _exe=None):
            nonlocal call_count
            call_count += 1
            raise RuntimeError('provider down')

        with patch.object(h_bridge, '_tts_once', side_effect=_tts_once_raises), \
             self.assertLogs(h_bridge._LOG.name, 'WARNING'):
            with self.assertRaises(RuntimeError):
                await h_bridge.tts_to_pcm24(object(), 'test')

        self.assertGreater(call_count, 1, 'other errors should trigger retry')


if __name__ == '__main__':
    unittest.main()
