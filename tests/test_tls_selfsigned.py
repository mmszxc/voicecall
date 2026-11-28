"""Tests for server/tls_selfsigned.py."""
from __future__ import annotations

import logging
import ssl
from pathlib import Path

import pytest

# Skip entire module if cryptography is not installed
cryptography = pytest.importorskip("cryptography")

from astrbot_plugin_voicecall.server.tls_selfsigned import (
    _can_load, _cert_days_remaining, _cert_san_dns, _cert_san_ips, _collect_lan_ips,
    _generate_cert, _parse_extra_san, resolve_tls,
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

# ---------------------------------------------------------------------------
# _parse_extra_san
# ---------------------------------------------------------------------------

def test_parse_extra_san_empty_string():
    ips, dns = _parse_extra_san("")
    assert ips == [] and dns == []


def test_parse_extra_san_valid_ipv4():
    ips, dns = _parse_extra_san("203.0.113.10")
    assert ips == ["203.0.113.10"] and dns == []


def test_parse_extra_san_valid_hostname():
    ips, dns = _parse_extra_san("voice.example.com")
    assert ips == [] and dns == ["voice.example.com"]


def test_parse_extra_san_mixed():
    ips, dns = _parse_extra_san("203.0.113.10,voice.example.com,203.0.113.11")
    assert set(ips) == {"203.0.113.10", "203.0.113.11"}
    assert dns == ["voice.example.com"]


def test_parse_extra_san_invalid_items_ignored(caplog):
    import logging
    with caplog.at_level(logging.WARNING):
        ips, dns = _parse_extra_san("not an ip!,valid.host.com,also bad##")
    assert ips == []
    assert dns == ["valid.host.com"]
    assert "invalid item ignored" in caplog.text


def test_parse_extra_san_max_8_items():
    raw = ",".join(f"10.0.0.{i}" for i in range(1, 12))
    ips, dns = _parse_extra_san(raw)
    assert len(ips) == 8


# ---------------------------------------------------------------------------
# extra_san in cert generation and resolve_tls
# ---------------------------------------------------------------------------

def test_generate_cert_includes_extra_ip(tmp_path):
    cert = tmp_path / "test.crt"
    key = tmp_path / "test.key"
    _generate_cert(cert, key, ["127.0.0.1"], extra_ips=["203.0.113.1"])
    san_ips = _cert_san_ips(cert)
    assert "203.0.113.1" in san_ips


def test_generate_cert_includes_extra_dns(tmp_path):
    cert = tmp_path / "test.crt"
    key = tmp_path / "test.key"
    _generate_cert(cert, key, ["127.0.0.1"], extra_dns=["voice.example.com"])
    san_dns = _cert_san_dns(cert)
    assert "voice.example.com" in san_dns


def test_resolve_tls_extra_san_ip_in_cert(tmp_path):
    data_dir = tmp_path / "data"
    missing = tmp_path / "no.crt"
    missing_key = tmp_path / "no.key"
    out_cert, _, source = resolve_tls(missing, missing_key, data_dir,
                                      extra_san="203.0.113.42")
    assert source == "selfsigned"
    assert "203.0.113.42" in _cert_san_ips(out_cert)


def test_resolve_tls_regenerates_when_extra_san_missing(tmp_path):
    data_dir = tmp_path / "data"
    data_dir.mkdir()
    ss_cert = data_dir / "lan-selfsigned.crt"
    ss_key = data_dir / "lan-selfsigned.key"
    # Pre-generate cert without extra IP
    _generate_cert(ss_cert, ss_key, ["127.0.0.1"])
    mtime_before = ss_cert.stat().st_mtime

    missing = tmp_path / "no.crt"
    missing_key = tmp_path / "no.key"
    _, _, source = resolve_tls(missing, missing_key, data_dir,
                               extra_san="203.0.113.99")
    assert source == "selfsigned"
    mtime_after = ss_cert.stat().st_mtime
    assert mtime_after != mtime_before, "cert should regenerate when extra_san IP is missing"
    assert "203.0.113.99" in _cert_san_ips(ss_cert)


def test_resolve_tls_no_regen_when_extra_san_already_present(tmp_path, monkeypatch):
    data_dir = tmp_path / "data"
    data_dir.mkdir()
    ss_cert = data_dir / "lan-selfsigned.crt"
    ss_key = data_dir / "lan-selfsigned.key"
    monkeypatch.setattr(
        "astrbot_plugin_voicecall.server.tls_selfsigned._collect_lan_ips",
        lambda: ["127.0.0.1"],
    )
    # Pre-generate cert including the extra IP
    _generate_cert(ss_cert, ss_key, ["127.0.0.1"], extra_ips=["203.0.113.5"])
    mtime_before = ss_cert.stat().st_mtime

    missing = tmp_path / "no.crt"
    missing_key = tmp_path / "no.key"
    _, _, source = resolve_tls(missing, missing_key, data_dir,
                               extra_san="203.0.113.5")
    assert source == "selfsigned"
    mtime_after = ss_cert.stat().st_mtime
    assert mtime_after == mtime_before, "cert should NOT regenerate when extra_san IP is already present"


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
