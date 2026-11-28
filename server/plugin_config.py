"""Validated, immutable voicecall-only AstrBot panel settings and one-time switch migration."""
from __future__ import annotations

from dataclasses import dataclass, fields
import logging
import os
from typing import Any

from .paths import resolve_switch

_logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class VoiceCallSettings:
    http_port: int = 18080
    https_enabled: bool = True
    https_port: int = 18443
    history_trim_enabled: bool = True
    history_trim_limit: int = 8
    tts_provider_id: str = "mimo_tts"
    llm_first_text_timeout_s: int = 30
    llm_total_timeout_s: int = 90
    max_sessions: int = 2
    extra_san: str = ""


_DEFAULTS = VoiceCallSettings()
_RANGES = {
    "http_port": (1, 65535), "https_port": (1, 65535),
    "history_trim_limit": (1, 32), "llm_first_text_timeout_s": (1, 120),
    "llm_total_timeout_s": (1, 300), "max_sessions": (1, 8),
}
_WARNED: set[tuple[str, str]] = set()


def _warn_once(field: str, reason: str) -> None:
    token = (field, reason)
    if token not in _WARNED:
        _WARNED.add(token)
        _logger.warning("VC_CONFIG field=%s reason=%s fallback=default", field, reason)


def _validated(name: str, value: Any) -> Any:
    default = getattr(_DEFAULTS, name)
    if type(default) is bool:
        valid = type(value) is bool
    elif type(default) is int:
        valid = type(value) is int
    elif name == "tts_provider_id":
        valid = type(value) is str and value in ("mimo_tts", "mimo_tts_clone")
    else:
        valid = type(value) is str
    if not valid:
        _warn_once(name, "invalid_type_or_value")
        return default
    if name in _RANGES:
        lower, upper = _RANGES[name]
        if not lower <= value <= upper:
            _warn_once(name, "out_of_range")
            return default
    return value


def load_settings(config: Any) -> VoiceCallSettings:
    """Never trust UI or saved JSON types; log names/reasons, never values."""
    values = {}
    for field in fields(VoiceCallSettings):
        try:
            value = config.get(field.name, getattr(_DEFAULTS, field.name))
        except (AttributeError, TypeError, ValueError):
            value = getattr(_DEFAULTS, field.name)
        values[field.name] = _validated(field.name, value)
    if values["http_port"] == values["https_port"] and values["https_enabled"]:
        _warn_once("https_port", "same_as_http_port")
        values["https_port"] = _DEFAULTS.https_port
        if values["http_port"] == values["https_port"]:
            values["http_port"] = _DEFAULTS.http_port
    return VoiceCallSettings(**values)


def _legacy_bytes(name: str) -> bytes | None:
    """Migration-only strict root-owned ordinary file, at most 64 bytes."""
    import os
    import stat
    path = resolve_switch(name)
    try:
        st = path.lstat()
        if (not stat.S_ISREG(st.st_mode) or st.st_uid != 0 or
                st.st_mode & 0o077 or st.st_size > 64):
            return None
        flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)
        fd = os.open(path, flags)
        try:
            actual = os.fstat(fd)
            if (not stat.S_ISREG(actual.st_mode) or actual.st_ino != st.st_ino or
                    actual.st_dev != st.st_dev or actual.st_uid != 0 or
                    actual.st_mode & 0o077):
                return None
            raw = os.read(fd, 65)
            return raw if len(raw) <= 64 else None
        finally:
            os.close(fd)
    except (OSError, ValueError):
        return None


def _legacy_value(name: str) -> Any:
    raw = _legacy_bytes(name)
    if name == "tts_provider_id":
        if raw in (b"mimo_tts", b"mimo_tts\n"):
            return "mimo_tts"
        if raw in (b"mimo_tts_clone", b"mimo_tts_clone\n"):
            return "mimo_tts_clone"
    elif name == "history_trim_enabled":
        if raw in (b"on", b"on\n"):
            return True
        if raw in (b"off", b"off\n"):
            return False
    elif name == "history_trim_limit" and raw is not None:
        body = raw.removesuffix(b"\n")
        if body and body.isdigit() and len(body) <= 2:
            limit = int(body)
            if 1 <= limit <= 32:
                return limit
    if raw is not None:
        _warn_once(name, "invalid_legacy_switch")
    return None


def migrate_legacy_switches(config: Any) -> bool:
    """One-time import of private switches, preserving non-default UI choices.

    AstrBotConfig.save_config() is synchronous and does not reload the plugin.
    Persist imported values before creating the marker so a crash cannot mark
    an import complete without persisting its values.
    """
    if config is None:
        return False
    try:
        marker = resolve_switch(".config_migrated")
        if marker.exists():
            return False
    except (OSError, ValueError, TypeError):
        _warn_once("migration", "marker_unavailable")
        return False
    changes = {}
    originals = {}
    saved = False
    marker_created = False
    try:
        for name in ("history_trim_enabled", "history_trim_limit", "tts_provider_id"):
            original = config.get(name, getattr(_DEFAULTS, name))
            if (type(original) is not type(getattr(_DEFAULTS, name)) or
                    original != getattr(_DEFAULTS, name)):
                continue  # Explicit non-default administrator selection wins.
            value = _legacy_value(name)
            if value is not None and value != original:
                changes[name] = value
                originals[name] = original
        marker.parent.mkdir(parents=True, exist_ok=True)
        if changes:
            config.update(changes)
            config.save_config()
        saved = True
        # Exclusive creation prevents overwriting an existing migration marker.
        # No marker is created before the new config has been persisted.
        marker_fd = os.open(marker, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        marker_created = True
        with os.fdopen(marker_fd, "w", encoding="ascii") as output:
            output.write("migrated\n")
            output.flush()
            os.fsync(output.fileno())
        return True
    except (OSError, ValueError, TypeError, AttributeError):
        if not saved:
            try:
                config.update(originals)
            except (OSError, ValueError, TypeError, AttributeError):
                pass
        # Remove only a marker created by this attempt. In particular, never
        # erase an already-existing marker when O_EXCL rejects creation.
        if marker_created:
            try:
                marker.unlink()
            except OSError:
                pass
        # After a successful save, preserve imported in-memory values and
        # retry marker creation next startup.
        _warn_once("migration", "failed")
        return False
