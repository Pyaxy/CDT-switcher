"""CDT-switcher Web UI backend package."""

from __future__ import annotations

from .auth import (
    LoginRateLimiter,
    SessionManager,
    hash_password,
    is_allowed_host,
    verify_password,
)
from .log_buffer import LogRingBuffer
from .server import WebUIContext, start_web_server
from .snapshot import (
    DEFAULT_STALE_AFTER_SEC,
    MAX_EVENTS,
    StatusSnapshotStore,
    build_snapshot,
    collect_secrets,
    empty_snapshot,
)

__all__ = [
    "DEFAULT_STALE_AFTER_SEC",
    "LoginRateLimiter",
    "LogRingBuffer",
    "MAX_EVENTS",
    "SessionManager",
    "StatusSnapshotStore",
    "WebUIContext",
    "build_snapshot",
    "collect_secrets",
    "empty_snapshot",
    "hash_password",
    "is_allowed_host",
    "start_web_server",
    "verify_password",
]
