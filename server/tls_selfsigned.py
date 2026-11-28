"""tls_selfsigned.py — Self-signed TLS certificate manager for LAN use.

Priority: real user cert > existing valid self-signed cert > generate new.
Only generates when: no real cert, cert missing/unloadable, IP not in SAN,
or expiry < 30 days.
"""
from __future__ import annotations

import datetime
import ipaddress
import logging
import os
import re
import socket
import ssl
import tempfile
from pathlib import Path
from typing import Optional, Tuple

logger = logging.getLogger(__name__)

_CERT_FILE = "lan-selfsigned.crt"
_HOSTNAME_RE = re.compile(
    r'^[a-zA-Z0-9]([a-zA-Z0-9\-]{0,61}[a-zA-Z0-9])?'
    r'(\.[a-zA-Z0-9]([a-zA-Z0-9\-]{0,61}[a-zA-Z0-9])?)*$'
)
_KEY_FILE = "lan-selfsigned.key"
_EXPIRY_WARN_DAYS = 30
_VALIDITY_DAYS = 825


def _parse_extra_san(raw: str) -> tuple[list[str], list[str]]:
    """Parse comma-separated IPs/hostnames from extra_san config string.

    Returns (extra_ips, extra_dns). Invalid items are ignored with VC_CONFIG warning.
    At most 8 valid items total.
    """
    extra_ips: list[str] = []
    extra_dns: list[str] = []
    if not raw or not raw.strip():
        return extra_ips, extra_dns
    total = 0
    for item in raw.split(","):
        item = item.strip()
        if not item:
            continue
        if total >= 8:
            logger.warning("VC_CONFIG extra_san exceeds 8 items; remaining items ignored")
            break
        try:
            ipaddress.ip_address(item)
            extra_ips.append(item)
            total += 1
            continue
        except ValueError:
            pass
        if _HOSTNAME_RE.match(item) and len(item) <= 253:
            extra_dns.append(item)
            total += 1
        else:
            logger.warning("VC_CONFIG extra_san invalid item ignored (not an IP or hostname)")
    return extra_ips, extra_dns


def _collect_lan_ips() -> list[str]:
    ips: set[str] = {"127.0.0.1"}
    # Method 1: gethostbyname_ex
    try:
        _, _, addrs = socket.gethostbyname_ex(socket.gethostname())
        for a in addrs:
            try:
                ipaddress.IPv4Address(a)
                ips.add(a)
            except ValueError:
                pass
    except OSError:
        pass
    # Method 2: UDP connect trick
    try:
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as s:
            s.connect(("8.8.8.8", 80))
            ips.add(s.getsockname()[0])
    except OSError:
        pass
    return sorted(ips)


def _cert_san_ips(cert_path: Path) -> set[str]:
    """Return IP addresses found in certificate SAN."""
    try:
        from cryptography import x509
        data = cert_path.read_bytes()
        cert = x509.load_pem_x509_certificate(data)
        san = cert.extensions.get_extension_for_class(x509.SubjectAlternativeName)
        return {str(ip) for ip in san.value.get_values_for_type(x509.IPAddress)}
    except Exception:
        return set()


def _cert_san_dns(cert_path: Path) -> set[str]:
    """Return DNS names found in certificate SAN."""
    try:
        from cryptography import x509
        data = cert_path.read_bytes()
        cert = x509.load_pem_x509_certificate(data)
        san = cert.extensions.get_extension_for_class(x509.SubjectAlternativeName)
        return {str(d) for d in san.value.get_values_for_type(x509.DNSName)}
    except Exception:
        return set()


def _cert_days_remaining(cert_path: Path) -> int:
    try:
        from cryptography import x509
        data = cert_path.read_bytes()
        cert = x509.load_pem_x509_certificate(data)
        delta = cert.not_valid_after_utc - datetime.datetime.now(datetime.timezone.utc)
        return delta.days
    except Exception:
        return -1


def _can_load(cert_path: Path, key_path: Path) -> bool:
    try:
        ctx = ssl.create_default_context(ssl.Purpose.CLIENT_AUTH)
        ctx.load_cert_chain(str(cert_path), str(key_path))
        return True
    except (OSError, ssl.SSLError):
        return False


def _generate_cert(cert_path: Path, key_path: Path, lan_ips: list[str],
                   extra_ips: list[str] | None = None,
                   extra_dns: list[str] | None = None) -> None:
    from cryptography import x509
    from cryptography.hazmat.primitives import hashes, serialization
    from cryptography.hazmat.primitives.asymmetric import rsa
    from cryptography.x509.oid import ExtendedKeyUsageOID

    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)

    hostname = socket.gethostname()
    now = datetime.datetime.now(datetime.timezone.utc)
    subject = x509.Name([x509.NameAttribute(
        x509.oid.NameOID.COMMON_NAME, "voicecall-selfsigned")])

    san_dns = [x509.DNSName("localhost"), x509.DNSName(hostname)]
    for dns in (extra_dns or []):
        san_dns.append(x509.DNSName(dns))

    san_ip = [x509.IPAddress(ipaddress.IPv4Address(ip)) for ip in lan_ips]
    seen_ips: set[str] = set(lan_ips)
    for ip_str in (extra_ips or []):
        if ip_str in seen_ips:
            continue
        seen_ips.add(ip_str)
        try:
            san_ip.append(x509.IPAddress(ipaddress.IPv4Address(ip_str)))
        except ValueError:
            try:
                san_ip.append(x509.IPAddress(ipaddress.IPv6Address(ip_str)))
            except ValueError:
                pass

    cert = (
        x509.CertificateBuilder()
        .subject_name(subject)
        .issuer_name(subject)
        .public_key(key.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(now - datetime.timedelta(minutes=5))
        .not_valid_after(now + datetime.timedelta(days=_VALIDITY_DAYS))
        .add_extension(x509.SubjectAlternativeName(san_dns + san_ip), critical=False)
        .add_extension(x509.BasicConstraints(ca=False, path_length=None), critical=True)
        .add_extension(
            x509.KeyUsage(digital_signature=True, key_encipherment=True,
                          content_commitment=False, data_encipherment=False,
                          key_agreement=False, encipher_only=False,
                          decipher_only=False, key_cert_sign=False, crl_sign=False),
            critical=True)
        .add_extension(
            x509.ExtendedKeyUsage([ExtendedKeyUsageOID.SERVER_AUTH]), critical=False)
        .sign(key, hashes.SHA256())
    )

    key_pem = key.private_bytes(
        serialization.Encoding.PEM,
        serialization.PrivateFormat.TraditionalOpenSSL,
        serialization.NoEncryption(),
    )
    cert_pem = cert.public_bytes(serialization.Encoding.PEM)

    # Write key with 0600 permissions (best-effort on Windows)
    key_path.parent.mkdir(parents=True, exist_ok=True)
    fd = os.open(str(key_path) + ".tmp", os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    try:
        os.write(fd, key_pem)
    finally:
        os.close(fd)
    os.replace(str(key_path) + ".tmp", str(key_path))

    cert_path.write_bytes(cert_pem)


def resolve_tls(
    real_cert: Path,
    real_key: Path,
    data_dir: Path,
    extra_san: str = "",
) -> Tuple[Optional[Path], Optional[Path], str]:
    """Return (cert_path, key_path, source) where source is 'real'|'selfsigned'|'none'.

    Tries real cert first; falls back to self-signed generation only when real
    cert is missing or unloadable. Never modifies real cert files.
    """
    # 1. Try real cert
    if real_cert.exists() and real_key.exists():
        if _can_load(real_cert, real_key):
            logger.info("VC_TLS source=real cert=%s", real_cert)
            return real_cert, real_key, "real"
        else:
            logger.warning("VC_TLS real cert exists but cannot be loaded (cert=%s key=%s); "
                           "falling back to self-signed", real_cert, real_key)
    elif real_cert.exists() or real_key.exists():
        logger.warning("VC_TLS real cert pair incomplete (cert_exists=%s key_exists=%s); "
                       "falling back to self-signed", real_cert.exists(), real_key.exists())

    # 2. Self-signed path
    ss_cert = data_dir / _CERT_FILE
    ss_key = data_dir / _KEY_FILE
    lan_ips = _collect_lan_ips()
    extra_ips, extra_dns = _parse_extra_san(extra_san)

    need_generate = False
    if not ss_cert.exists() or not ss_key.exists():
        need_generate = True
        reason = "missing"
    elif not _can_load(ss_cert, ss_key):
        need_generate = True
        reason = "unloadable"
    elif _cert_days_remaining(ss_cert) < _EXPIRY_WARN_DAYS:
        need_generate = True
        reason = "expiring"
    else:
        existing_ips = _cert_san_ips(ss_cert)
        existing_dns = _cert_san_dns(ss_cert)
        missing_ips = (set(lan_ips) | set(extra_ips)) - existing_ips
        missing_dns = set(extra_dns) - existing_dns
        if missing_ips or missing_dns:
            need_generate = True
            reason = (f"san_mismatch(missing_ips={sorted(missing_ips)},"
                      f"missing_dns={sorted(missing_dns)})")
        else:
            reason = "reused"

    if need_generate:
        try:
            _generate_cert(ss_cert, ss_key, lan_ips, extra_ips, extra_dns)
            logger.info("VC_TLS source=generated cert=%s ip_count=%d reason=%s",
                        ss_cert, len(lan_ips) + len(extra_ips), reason)
        except Exception as exc:
            logger.warning("VC_TLS self-signed generation failed: %s", exc)
            return None, None, "none"
    else:
        logger.info("VC_TLS source=selfsigned cert=%s ip_count=%d reason=%s",
                    ss_cert, len(lan_ips), reason)

    return ss_cert, ss_key, "selfsigned"
