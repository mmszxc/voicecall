"""pytest conftest: register this directory as the astrbot_plugin_voicecall package.

Run from pfix3-work/:
    python -m pytest tests/ -q
"""
import sys
import types
from pathlib import Path

_here = str(Path(__file__).resolve().parent)
_pkg = 'astrbot_plugin_voicecall'
if _pkg not in sys.modules:
    _mod = types.ModuleType(_pkg)
    _mod.__path__ = [_here]
    _mod.__package__ = _pkg
    sys.modules[_pkg] = _mod
