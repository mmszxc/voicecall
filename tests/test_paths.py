"""Tests for server/paths.py — only plugin-local paths, no legacy fallback."""
from __future__ import annotations

from pathlib import Path
from unittest.mock import patch

import pytest

from astrbot_plugin_voicecall.server import paths as _paths_mod
from astrbot_plugin_voicecall.server.paths import (
    resolve_cert_pair, resolve_model, resolve_switch,
)


# ---------------------------------------------------------------------------
# resolve_model
# ---------------------------------------------------------------------------

def test_resolve_model_returns_plugin_path(tmp_path):
    with patch.object(_paths_mod, "plugin_root", tmp_path):
        result = resolve_model()
    assert result == tmp_path / "models" / "silero_vad_v4.onnx"


def test_resolve_model_exists(tmp_path):
    model = tmp_path / "models" / "silero_vad_v4.onnx"
    model.parent.mkdir()
    model.write_bytes(b"onnx")
    with patch.object(_paths_mod, "plugin_root", tmp_path):
        result = resolve_model()
    assert result == model
    assert result.exists()


def test_resolve_model_missing_returns_path_anyway(tmp_path):
    with patch.object(_paths_mod, "plugin_root", tmp_path):
        result = resolve_model()
    assert result == tmp_path / "models" / "silero_vad_v4.onnx"
    assert not result.exists()


# ---------------------------------------------------------------------------
# resolve_cert_pair
# ---------------------------------------------------------------------------

def test_resolve_cert_pair_returns_plugin_paths(tmp_path):
    with patch.object(_paths_mod, "plugin_root", tmp_path):
        cert, key = resolve_cert_pair()
    assert cert == tmp_path / "data" / "certs" / "fullchain.crt"
    assert key == tmp_path / "data" / "certs" / "cert.key"


def test_resolve_cert_pair_no_legacy(tmp_path):
    # Even if /root/voicecall/certs exists on disk, we never look there
    with patch.object(_paths_mod, "plugin_root", tmp_path):
        cert, key = resolve_cert_pair()
    assert "/root" not in str(cert)
    assert "/root" not in str(key)


# ---------------------------------------------------------------------------
# resolve_switch
# ---------------------------------------------------------------------------

def test_resolve_switch_returns_data_path(tmp_path):
    with patch.object(_paths_mod, "plugin_root", tmp_path):
        result = resolve_switch("history_trim_enabled")
    assert result == tmp_path / "data" / "history_trim_enabled"


def test_resolve_switch_all_names(tmp_path):
    names = ["history_trim_enabled", "history_trim_limit", "tts_provider_id"]
    with patch.object(_paths_mod, "plugin_root", tmp_path):
        for name in names:
            assert resolve_switch(name) == tmp_path / "data" / name


def test_resolve_switch_no_legacy(tmp_path):
    with patch.object(_paths_mod, "plugin_root", tmp_path):
        result = resolve_switch("tts_provider_id")
    assert "/root" not in str(result)
