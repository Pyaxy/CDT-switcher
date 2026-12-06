"""In-memory ring buffer logging handler with secret scrubbing for Web UI."""

from __future__ import annotations

import logging
import secrets as _secrets
import threading
from collections import deque
from collections.abc import Iterable
from datetime import datetime
from typing import Any

from ..clock import APP_TZ
from .snapshot import _scrub_text


class LogRingBuffer(logging.Handler):
    """Thread-safe bounded logging handler scrubbing secrets before storing."""

    def __init__(
        self,
        *,
        maxlen: int = 1000,
        secrets: Iterable[str] = (),
        level: int = logging.NOTSET,
    ) -> None:
        super().__init__(level=level)
        self._buf: deque[dict[str, Any]] = deque(maxlen=max(1, int(maxlen)))
        self._buf_lock = threading.Lock()
        self._seq: int = 0
        self._stream_id: str = _secrets.token_hex(8)
        self._secrets: list[str] = self._normalize_secrets(secrets)
        self.setFormatter(logging.Formatter("%(message)s"))

    @property
    def stream_id(self) -> str:
        return self._stream_id

    @staticmethod
    def _normalize_secrets(secrets: Iterable[str]) -> list[str]:
        return sorted(
            {s.strip() for s in secrets if isinstance(s, str) and s.strip()},
            key=len,
            reverse=True,
        )

    def update_secrets(self, secrets: Iterable[str]) -> None:
        normalized = self._normalize_secrets(secrets)
        with self._buf_lock:
            self._secrets = normalized

    def emit(self, record: logging.LogRecord) -> None:
        try:
            raw_msg = self.format(record)
            ts = datetime.fromtimestamp(record.created, tz=APP_TZ).isoformat(timespec="seconds")
            level = str(record.levelname or "INFO")
            logger_name = str(record.name or "")
            with self._buf_lock:
                scrubbed = _scrub_text(raw_msg, self._secrets)
                self._seq += 1
                self._buf.append({
                    "seq": self._seq,
                    "ts": ts,
                    "level": level,
                    "logger": logger_name,
                    "message": scrubbed,
                })
        except Exception:
            self.handleError(record)

    def query(
        self,
        *,
        after_seq: int = 0,
        level: str = "",
        q: str = "",
        limit: int = 200,
        stream_id: str = "",
    ) -> dict[str, Any]:
        safe_after = max(0, int(after_seq))
        safe_limit = max(1, min(1000, int(limit)))
        want_level = str(level or "").strip().upper()
        if want_level == "ALL":
            want_level = ""
        needle = str(q or "").strip().lower()
        req_stream_id = str(stream_id or "").strip()

        with self._buf_lock:
            snapshot = list(self._buf)
            current_seq = self._seq
            cur_stream_id = self._stream_id

        reset = bool(
            (req_stream_id and req_stream_id != cur_stream_id)
            or (safe_after > current_seq)
        )
        effective_after = 0 if reset else safe_after

        matched: list[dict[str, Any]] = []
        for entry in snapshot:
            if entry["seq"] <= effective_after:
                continue
            if want_level:
                entry_level = entry["level"].upper()
                if want_level == "ERROR":
                    if entry_level not in ("ERROR", "CRITICAL"):
                        continue
                elif entry_level != want_level:
                    continue
            if needle:
                if (
                    needle not in entry["message"].lower()
                    and needle not in entry["logger"].lower()
                ):
                    continue
            matched.append(dict(entry))

        if effective_after > 0:
            if len(matched) > safe_limit:
                items = matched[:safe_limit]
                latest_seq = items[-1]["seq"]
            else:
                items = matched
                latest_seq = current_seq
        else:
            items = matched[-safe_limit:]
            latest_seq = current_seq

        return {
            "stream_id": cur_stream_id,
            "reset": reset,
            "items": items,
            "latest_seq": latest_seq,
        }
