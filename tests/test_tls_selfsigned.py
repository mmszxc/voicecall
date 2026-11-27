"""Tests for server/tls_selfsigned.py."""
from __future__ import annotations

import logging
import ssl
from pathlib import Path

import pytest

# Skip entire module if cryptography is not installed
cryptography = pytest.importorskip("cryptography")

from astrbot_plugin_voicecall.server.tls_selfsigned import (
    _can_load, _cert_days_remaining, _cert_san_ips, _collect_lan_ips,
    _generate_cert, resolve_tls,
)


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

def _make_cert(tmp_path: Path, days: int = 825, extra_ips: list[str] | None = None) -> tuple[Path, Path]:
    ips = ["127.0.0.1"] + (extra_ips or [])
    cert = tmp_path / "test.crt"
    key = tmp_path / "test.key"
    _generate_cert(cert, key, ips)
    return cert, key


# ---------------------------------------------------------------------------
# _collect_lan_ips
# ---------------------------------------------------------------------------

def test_collect_lan_ips_includes_loopback():
    ips = _collect_lan_ips()
    assert "127.0.0.1" in ips


# ---------------------------------------------------------------------------
# Generation & loadability
# ---------------------------------------------------------------------------

def test_generated_cert_loadable(tmp_path):
    cert, key = _make_cert(tmp_path)
    assert _can_load(cert, key)


def test_generated_cert_san_contains_localhost_and_loopback(tmp_path):
    cert, key = _make_cert(tmp_path)
    san_ips = _cert_san_ips(cert)
    assert "127.0.0.1" in san_ips


def test_generated_cert_days_remaining(tmp_path):
    cert, key = _make_cert(tmp_path, days=825)
    days = _cert_days_remaining(cert)
    assert days > 800


def test_cert_loadable_via_ssl_context(tmp_path):
    cert, key = _make_cert(tmp_path)
    ctx = ssl.create_default_context(ssl.Purpose.CLIENT_AUTH)
    ctx.load_cert_chain(str(cert), str(key))  # must not raise


# ---------------------------------------------------------------------------
# resolve_tls: real cert present and loadable → use real, no generation
# ---------------------------------------------------------------------------

def test_resolve_tls_uses_real_cert_when_available(tmp_path):
    real_cert, real_key = _make_cert(tmp_path / "real")
    data_dir = tmp_path / "data"
    data_dir.mkdir()

    out_cert, out_key, source = resolve_tls(real_cert, real_key, data_dir)
    assert source == "real"
    assert out_cert == real_cert
    assert out_key == real_key
    # self-signed files must NOT have been created
    assert not (data_dir / "lan-selfsigned.crt").exists()


# ---------------------------------------------------------------------------
# resolve_tls: no real cert → generates self-signed
# ---------------------------------------------------------------------------

def test_resolve_tls_generates_when_no_real_cert(tmp_path):
    data_dir = tmp_path / "data"
    missing_cert = tmp_path / "nope.crt"
    missing_key = tmp_path / "nope.key"

    out_cert, out_key, source = resolve_tls(missing_cert, missing_key, data_dir)
    assert source == "selfsigned"
    assert out_cert is not None and out_cert.exists()
    assert out_key is not None and out_key.exists()
    san_ips = _cert_san_ips(out_cert)
    assert "127.0.0.1" in san_ips
    # Verify loadable
    ctx = ssl.create_default_context(ssl.Purpose.CLIENT_AUTH)
    ctx.load_cert_chain(str(out_cert), str(out_key))


def test_resolve_tls_generated_san_contains_local_ips(tmp_path):
    data_dir = tmp_path / "data"
    missing = tmp_path / "no.crt"
    missing_key = tmp_path / "no.key"

    _, _, source = resolve_tls(missing, missing_key, data_dir)
    assert source == "selfsigned"
    ss_cert = data_dir / "lan-selfsigned.crt"
    san_ips = _cert_san_ips(ss_cert)
    for ip in _collect_lan_ips():
        assert ip in san_ips, f"{ip} not in SAN {san_ips}"


# ---------------------------------------------------------------------------
# resolve_tls: reuse on second call (mtime/fingerprint unchanged)
# ---------------------------------------------------------------------------

def test_resolve_tls_reuses_existing_selfsigned(tmp_path):
    data_dir = tmp_path / "data"
    missing = tmp_path / "no.crt"
    missing_key = tmp_path / "no.key"

    resolve_tls(missing, missing_key, data_dir)
    ss_cert = data_dir / "lan-selfsigned.crt"
    mtime1 = ss_cert.stat().st_mtime

    resolve_tls(missing, missing_key, data_dir)
    mtime2 = ss_cert.stat().st_mtime
    assert mtime1 == mtime2, "cert should not be regenerated on second call"


# ---------------------------------------------------------------------------
# resolve_tls: IP not in SAN → regenerate
# ---------------------------------------------------------------------------

def test_resolve_tls_regenerates_when_ip_missing_from_san(tmp_path, monkeypatch):
    data_dir = tmp_path / "data"
    data_dir.mkdir()

    # Pre-generate cert that only covers 127.0.0.1
    ss_cert = data_dir / "lan-selfsigned.crt"
    ss_key = data_dir / "lan-selfsigned.key"
    _generate_cert(ss_cert, ss_key, ["127.0.0.1"])
    mtime_before = ss_cert.stat().st_mtime

    # Pretend current machine also has 10.0.0.1
    monkeypatch.setattr(
        "astrbot_plugin_voicecall.server.tls_selfsigned._collect_lan_ips",
        lambda: ["127.0.0.1", "10.0.0.1"],
    )

    missing = tmp_path / "no.crt"
    missing_key = tmp_path / "no.key"
    _, _, source = resolve_tls(missing, missing_key, data_dir)
    assert source == "selfsigned"
    mtime_after = ss_cert.stat().st_mtime
    assert mtime_after != mtime_before, "cert should be regenerated when IP is missing from SAN"
    assert "10.0.0.1" in _cert_san_ips(ss_cert)


# ---------------------------------------------------------------------------
# Log safety: logs must not contain cert/key PEM content
# ---------------------------------------------------------------------------

def test_logs_do_not_contain_cert_content(tmp_path, caplog):
    data_dir = tmp_path / "data"
    missing = tmp_path / "no.crt"
    missing_key = tmp_path / "no.key"

    with caplog.at_level(logging.DEBUG, logger="astrbot_plugin_voicecall.server.tls_selfsigned"):
        resolve_tls(missing, missing_key, data_dir)

    full_log = caplog.text
    assert "BEGIN" not in full_log
    assert "PRIVATE" not in full_log
    assert "CERTIFICATE" not in full_log
