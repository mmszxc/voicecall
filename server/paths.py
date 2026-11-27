"""paths.py — Centralised path resolution for voicecall plugin.

All paths are resolved relative to the plugin root directory only.
No legacy /root/voicecall fallback.
"""
from __future__ import annotations

import logging
from pathlib import Path

logger = logging.getLogger(__name__)

# Plugin root (absolute, resolved at import time)
plugin_root: Path = Path(__file__).resolve().parent.parent


def resolve_model(name: str = "silero_vad_v4.onnx") -> Path:
    """Return the ONNX model path under plugin models/."""
    p = plugin_root / "models" / name
    if p.exists():
        logger.info("VC_PATHS model=%s source=new", name)
    else:
        logger.warning("VC_PATHS model=%s source=missing", name)
    return p


def resolve_cert_pair():
    """Return (cert, key) under plugin data/certs/."""
    cert = plugin_root / "data" / "certs" / "fullchain.crt"
    key = plugin_root / "data" / "certs" / "cert.key"
    if cert.exists() or key.exists():
        logger.info("VC_PATHS cert source=new")
    else:
        logger.info("VC_PATHS cert source=missing")
    return cert, key


def resolve_switch(name: str) -> Path:
    """Return path for a named switch file under plugin data/.

    name is one of: history_trim_enabled, history_trim_limit, tts_provider_id
    """
    return plugin_root / "data" / name


def resolve_pylibs() -> Path:
    """Return the private ONNX wheels directory under the plugin root."""
    return plugin_root / "pylibs"
