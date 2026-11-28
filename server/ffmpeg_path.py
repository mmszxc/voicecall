"""Resolve the ffmpeg executable for this plugin.

Priority:
  1. <plugin_dir>/bin/ffmpeg[.exe]  — user-supplied binary
  2. imageio_ffmpeg bundled binary   — installed via requirements.txt
  3. System PATH ffmpeg              — fallback
"""
from __future__ import annotations

import shutil
import sys
from pathlib import Path


def resolve_ffmpeg(plugin_dir: Path | None = None) -> tuple[str | None, str]:
    """Return (executable_path, source_label) or (None, '') if not found.

    source_label is one of: 'plugin-bin', 'imageio', 'system', ''.
    The path is never logged by callers to avoid leaking internal layout.
    """
    if plugin_dir is not None:
        suffix = '.exe' if sys.platform == 'win32' else ''
        candidate = Path(plugin_dir) / 'bin' / f'ffmpeg{suffix}'
        if candidate.is_file():
            return str(candidate), 'plugin-bin'

    try:
        import imageio_ffmpeg  # type: ignore[import]
        exe = imageio_ffmpeg.get_ffmpeg_exe()
        if exe and Path(exe).is_file():
            return exe, 'imageio'
    except Exception:
        pass

    found = shutil.which('ffmpeg')
    if found:
        return found, 'system'

    return None, ''
