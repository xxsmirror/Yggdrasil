"""Core runtime configuration loaded from environment variables.

All defaults preserve the historical hard-coded values so existing deployments
remain 100% backward compatible. Invalid values fall back to defaults rather
than crashing a running worker or CLI command.
"""

from __future__ import annotations

import logging
import os

DEFAULT_LOG_LEVEL = "INFO"
DEFAULT_LEASE_TTL_SECONDS = 60
DEFAULT_BASE_DELAY_SECONDS = 30
DEFAULT_MAX_DELAY_SECONDS = 3600

_VALID_LOG_LEVELS: frozenset[str] = frozenset(
    {"CRITICAL", "ERROR", "WARNING", "INFO", "DEBUG", "NOTSET"}
)


def _env_int(name: str, default: int, *, minimum: int | None = None) -> int:
    raw = os.environ.get(name)
    if raw is None or not raw.strip():
        return default
    try:
        value = int(raw.strip())
    except ValueError:
        return default
    if minimum is not None and value < minimum:
        return default
    return value


def default_log_level() -> str:
    """Return the configured ``YGG_LOG_LEVEL`` (default ``INFO``)."""
    raw = (os.environ.get("YGG_LOG_LEVEL") or "").strip().upper()
    return raw if raw in _VALID_LOG_LEVELS else DEFAULT_LOG_LEVEL


def default_lease_ttl_seconds() -> int:
    """Return the configured task lease TTL in seconds (default 60)."""
    return _env_int(
        "YGG_DEFAULT_LEASE_TTL", DEFAULT_LEASE_TTL_SECONDS, minimum=1
    )


def default_base_delay_seconds() -> int:
    """Return the configured retry base delay in seconds (default 30)."""
    return _env_int(
        "YGG_DEFAULT_BASE_DELAY", DEFAULT_BASE_DELAY_SECONDS, minimum=0
    )


def default_max_delay_seconds() -> int:
    """Return the configured retry max delay in seconds (default 3600)."""
    return _env_int(
        "YGG_DEFAULT_MAX_DELAY", DEFAULT_MAX_DELAY_SECONDS, minimum=0
    )


def configure_logging(level: str | None = None) -> int:
    """Apply ``YGG_LOG_LEVEL`` to the ``yggdrasil`` logger tree."""
    resolved = (level or default_log_level()).strip().upper()
    if resolved not in _VALID_LOG_LEVELS:
        resolved = DEFAULT_LOG_LEVEL
    numeric = getattr(logging, resolved)
    logging.getLogger("yggdrasil").setLevel(numeric)
    root = logging.getLogger()
    if not root.handlers:
        logging.basicConfig(
            level=numeric,
            format="%(asctime)s %(levelname)s %(name)s: %(message)s",
        )
    return numeric
