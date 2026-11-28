"""Tests for server/ffmpeg_path.py resolve_ffmpeg() priority and fallback."""
from __future__ import annotations

import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from astrbot_plugin_voicecall.server.ffmpeg_path import resolve_ffmpeg


class ResolveFfmpegPriorityTests(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())

    def tearDown(self):
        import shutil
        shutil.rmtree(self.tmp, ignore_errors=True)

    def _make_exe(self, rel: str) -> Path:
        p = self.tmp / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_bytes(b'')
        return p

    # --- priority 1: plugin-bin ---

    def test_plugin_bin_wins_over_imageio_and_system(self):
        suffix = '.exe' if sys.platform == 'win32' else ''
        self._make_exe(f'bin/ffmpeg{suffix}')
        with patch('imageio_ffmpeg.get_ffmpeg_exe', return_value='/fake/imageio/ffmpeg'), \
             patch('shutil.which', return_value='/fake/system/ffmpeg'):
            exe, src = resolve_ffmpeg(self.tmp)
        self.assertEqual(src, 'plugin-bin')
        self.assertTrue(exe.endswith(f'ffmpeg{suffix}'))

    def test_plugin_bin_missing_falls_through_to_imageio(self):
        imageio_exe = str(self._make_exe('imageio_fake/ffmpeg'))
        with patch('imageio_ffmpeg.get_ffmpeg_exe', return_value=imageio_exe), \
             patch('shutil.which', return_value='/fake/system/ffmpeg'):
            exe, src = resolve_ffmpeg(self.tmp)  # tmp/bin/ffmpeg does not exist
        self.assertEqual(src, 'imageio')
        self.assertEqual(exe, imageio_exe)

    # --- priority 2: imageio ---

    def test_imageio_wins_over_system(self):
        imageio_exe = str(self._make_exe('imageio_fake/ffmpeg'))
        with patch('imageio_ffmpeg.get_ffmpeg_exe', return_value=imageio_exe), \
             patch('shutil.which', return_value='/fake/system/ffmpeg'):
            exe, src = resolve_ffmpeg(None)
        self.assertEqual(src, 'imageio')

    def test_imageio_import_error_falls_to_system(self):
        with patch.dict(sys.modules, {'imageio_ffmpeg': None}), \
             patch('shutil.which', return_value='/usr/bin/ffmpeg'):
            exe, src = resolve_ffmpeg(None)
        self.assertEqual(src, 'system')
        self.assertEqual(exe, '/usr/bin/ffmpeg')

    def test_imageio_get_ffmpeg_exe_raises_falls_to_system(self):
        with patch('imageio_ffmpeg.get_ffmpeg_exe', side_effect=RuntimeError('no binary')), \
             patch('shutil.which', return_value='/usr/bin/ffmpeg'):
            exe, src = resolve_ffmpeg(None)
        self.assertEqual(src, 'system')

    def test_imageio_returns_nonexistent_path_falls_to_system(self):
        with patch('imageio_ffmpeg.get_ffmpeg_exe', return_value='/nonexistent/ffmpeg'), \
             patch('shutil.which', return_value='/usr/bin/ffmpeg'):
            exe, src = resolve_ffmpeg(None)
        self.assertEqual(src, 'system')

    # --- priority 3: system ---

    def test_system_path_returned_when_only_option(self):
        with patch('imageio_ffmpeg.get_ffmpeg_exe', side_effect=ImportError), \
             patch('shutil.which', return_value='/usr/local/bin/ffmpeg'):
            exe, src = resolve_ffmpeg(None)
        self.assertEqual(src, 'system')
        self.assertEqual(exe, '/usr/local/bin/ffmpeg')

    # --- none found ---

    def test_all_sources_missing_returns_none(self):
        with patch('imageio_ffmpeg.get_ffmpeg_exe', side_effect=ImportError), \
             patch('shutil.which', return_value=None):
            exe, src = resolve_ffmpeg(None)
        self.assertIsNone(exe)
        self.assertEqual(src, '')

    def test_no_plugin_dir_skips_plugin_bin_check(self):
        imageio_exe = str(self._make_exe('imageio_fake/ffmpeg'))
        with patch('imageio_ffmpeg.get_ffmpeg_exe', return_value=imageio_exe):
            exe, src = resolve_ffmpeg(None)
        self.assertEqual(src, 'imageio')


class ResolveFfmpegSourceLabelTests(unittest.TestCase):
    """Verify source labels are exactly the documented strings."""

    def _make_tmp_exe(self):
        t = Path(tempfile.mkdtemp())
        suffix = '.exe' if sys.platform == 'win32' else ''
        p = t / 'bin' / f'ffmpeg{suffix}'
        p.parent.mkdir()
        p.write_bytes(b'')
        return t, p

    def test_plugin_bin_label(self):
        t, _ = self._make_tmp_exe()
        try:
            _, src = resolve_ffmpeg(t)
            self.assertEqual(src, 'plugin-bin')
        finally:
            import shutil; shutil.rmtree(t, ignore_errors=True)

    def test_imageio_label(self):
        import tempfile as _tf
        with _tf.NamedTemporaryFile(delete=False) as f:
            fake = f.name
        try:
            with patch('imageio_ffmpeg.get_ffmpeg_exe', return_value=fake), \
                 patch('shutil.which', return_value=None):
                _, src = resolve_ffmpeg(None)
            self.assertEqual(src, 'imageio')
        finally:
            Path(fake).unlink(missing_ok=True)

    def test_system_label(self):
        with patch('imageio_ffmpeg.get_ffmpeg_exe', side_effect=ImportError), \
             patch('shutil.which', return_value='/usr/bin/ffmpeg'):
            _, src = resolve_ffmpeg(None)
        self.assertEqual(src, 'system')

    def test_none_label_is_empty_string(self):
        with patch('imageio_ffmpeg.get_ffmpeg_exe', side_effect=ImportError), \
             patch('shutil.which', return_value=None):
            exe, src = resolve_ffmpeg(None)
        self.assertIsNone(exe)
        self.assertEqual(src, '')


if __name__ == '__main__':
    unittest.main()
