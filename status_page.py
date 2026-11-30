"""Optional read-only local HTTP status page for CDT-switcher."""

from __future__ import annotations

import ipaddress
import json
import logging
import re
import socket
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, Callable
from urllib.parse import urlsplit

LOGGER = logging.getLogger("cdt_switcher.status_page")

_ALLOWED_HOST_IPV4 = ipaddress.IPv4Address("127.0.0.1")
_ALLOWED_HOST_IPV6 = ipaddress.IPv6Address("::1")
_BRACKETED_HOST_RE = re.compile(r"^\[([^\]]+)\](?::([0-9]+))?$")
_BRACKETED_LISTEN_RE = re.compile(r"^\[([^\]]+)\]:([0-9]+)$")
_DIGITS_RE = re.compile(r"^[0-9]+$")

_SECURITY_HEADERS: tuple[tuple[str, str], ...] = (
    ("Cache-Control", "no-store"),
    ("X-Content-Type-Options", "nosniff"),
    ("X-Frame-Options", "DENY"),
    ("Referrer-Policy", "no-referrer"),
    (
        "Content-Security-Policy",
        "default-src 'none'; style-src 'unsafe-inline'; script-src 'unsafe-inline'; "
        "connect-src 'self'; frame-ancestors 'none'",
    ),
)


class _StatusHTTPServer(ThreadingHTTPServer):
    allow_reuse_address = True
    daemon_threads = True


class _StatusHTTPServerV6(_StatusHTTPServer):
    address_family = socket.AF_INET6


def parse_listen_address(listen: str) -> tuple[str, int]:
    """Validate and parse a strictly loopback listen address (127.0.0.1 or ::1)."""
    if not isinstance(listen, str):
        raise ValueError("status_page.listen 必须是字符串")
    if not listen or listen != listen.strip() or any(ch.isspace() for ch in listen):
        raise ValueError(f"status_page.listen 格式无效: {listen!r}")

    if listen.startswith("["):
        match = _BRACKETED_LISTEN_RE.fullmatch(listen)
        if not match:
            raise ValueError(f"status_page.listen 必须为 [::1]:<port> 格式: {listen!r}")
        host_raw, port_raw = match.group(1), match.group(2)
        try:
            ip = ipaddress.ip_address(host_raw)
        except ValueError as exc:
            raise ValueError(f"status_page.listen 包含无效 IPv6 地址: {listen!r}") from exc
        if ip != _ALLOWED_HOST_IPV6:
            raise ValueError(f"status_page.listen 仅允许回环地址 127.0.0.1 或 ::1: {listen!r}")
        canonical_host = "::1"
    else:
        if listen.count(":") != 1:
            raise ValueError(
                f"status_page.listen 必须为 127.0.0.1:<port> 或 [::1]:<port> 格式: {listen!r}"
            )
        host_raw, port_raw = listen.split(":", 1)
        if not host_raw or not _DIGITS_RE.fullmatch(port_raw):
            raise ValueError(f"status_page.listen 格式无效: {listen!r}")
        try:
            ip = ipaddress.ip_address(host_raw)
        except ValueError as exc:
            raise ValueError(f"status_page.listen 仅允许字面回环地址 127.0.0.1 或 ::1: {listen!r}") from exc
        if ip != _ALLOWED_HOST_IPV4:
            raise ValueError(f"status_page.listen 仅允许回环地址 127.0.0.1 或 ::1: {listen!r}")
        canonical_host = "127.0.0.1"

    port = int(port_raw)
    if port < 0 or port > 65535:
        raise ValueError(f"status_page.listen 端口超出范围 (0-65535): {listen!r}")
    return canonical_host, port


def is_allowed_host(host_header: str) -> bool:
    """Validate the HTTP Host header to mitigate DNS rebinding attacks."""
    if not isinstance(host_header, str) or not host_header:
        return False
    if any(
        ch.isspace() or ord(ch) < 0x20 or ord(ch) == 0x7F or ch in "/@\\?#"
        for ch in host_header
    ):
        return False

    if host_header.startswith("["):
        match = _BRACKETED_HOST_RE.fullmatch(host_header)
        if not match:
            return False
        inner_host, port_raw = match.group(1), match.group(2)
        if port_raw is not None:
            port = int(port_raw)
            if port < 1 or port > 65535:
                return False
        try:
            ip = ipaddress.ip_address(inner_host)
        except ValueError:
            return False
        return ip == _ALLOWED_HOST_IPV6

    if host_header.count(":") > 1:
        return False

    host_part, sep, port_raw = host_header.partition(":")
    if sep:
        if not _DIGITS_RE.fullmatch(port_raw):
            return False
        port = int(port_raw)
        if port < 1 or port > 65535:
            return False

    return host_part.lower() in ("127.0.0.1", "localhost")


_ASSET_DIR = Path(__file__).resolve().parent / "status_web"


def _load_status_html() -> str:
    """Assemble local assets into one response; no separate asset requests required."""
    template = (_ASSET_DIR / "index.html").read_text(encoding="utf-8")
    return template.replace(
        "/* STATUS_STYLE */", (_ASSET_DIR / "style.css").read_text(encoding="utf-8")
    ).replace(
        "/* STATUS_SCRIPT */", (_ASSET_DIR / "status.js").read_text(encoding="utf-8")
    )


def _make_status_handler(load_snapshot: Callable[[], dict[str, Any]], html_bytes: bytes) -> type[BaseHTTPRequestHandler]:
    class StatusRequestHandler(BaseHTTPRequestHandler):
        def _send_common_headers(self) -> None:
            for name, value in _SECURITY_HEADERS:
                self.send_header(name, value)

        def _send_bytes(
            self,
            status_code: int,
            content_type: str,
            body: bytes,
            *,
            head_only: bool = False,
            extra_headers: tuple[tuple[str, str], ...] = (),
        ) -> None:
            self.send_response(status_code)
            self.send_header("Content-Type", content_type)
            self.send_header("Content-Length", str(len(body)))
            self._send_common_headers()
            for name, value in extra_headers:
                self.send_header(name, value)
            self.end_headers()
            if not head_only and body:
                self.wfile.write(body)

        def _send_json(
            self,
            status_code: int,
            payload: Any,
            *,
            head_only: bool = False,
            extra_headers: tuple[tuple[str, str], ...] = (),
        ) -> None:
            body = json.dumps(payload, ensure_ascii=False, allow_nan=False).encode("utf-8")
            self._send_bytes(
                status_code,
                "application/json; charset=utf-8",
                body,
                head_only=head_only,
                extra_headers=extra_headers,
            )

        def _validate_host(self) -> bool:
            hosts = self.headers.get_all("Host") or []
            if len(hosts) != 1:
                self._send_json(400, {"error": "invalid_host"})
                return False
            if not is_allowed_host(hosts[0]):
                self._send_json(403, {"error": "forbidden_host"})
                return False
            return True

        def _handle_read(self, *, head_only: bool) -> None:
            self.connection.settimeout(5)
            if not self._validate_host():
                return

            path = urlsplit(self.path).path
            if path == "/":
                self._send_bytes(
                    200,
                    "text/html; charset=utf-8",
                    html_bytes,
                    head_only=head_only,
                )
                return

            if path == "/api/status":
                try:
                    snapshot = load_snapshot()
                    if not isinstance(snapshot, dict):
                        raise TypeError("snapshot must be a dict")
                    payload = {**snapshot, "server_time_epoch": time.time()}
                    body = json.dumps(payload, ensure_ascii=False, allow_nan=False).encode("utf-8")
                except Exception as exc:
                    LOGGER.error("生成状态快照失败 (%s)", type(exc).__name__)
                    self._send_json(500, {"error": "snapshot_unavailable"}, head_only=head_only)
                    return

                self._send_bytes(
                    200,
                    "application/json; charset=utf-8",
                    body,
                    head_only=head_only,
                )
                return

            self._send_json(404, {"error": "not_found"}, head_only=head_only)

        def _reject_unsupported(self) -> None:
            self.connection.settimeout(5)
            if not self._validate_host():
                return
            self._send_json(
                405,
                {"error": "method_not_allowed"},
                extra_headers=(("Allow", "GET, HEAD"),),
            )

        def do_GET(self) -> None:
            self._handle_read(head_only=False)

        def do_HEAD(self) -> None:
            self._handle_read(head_only=True)

        def do_POST(self) -> None:
            self._reject_unsupported()

        def do_PUT(self) -> None:
            self._reject_unsupported()

        def do_PATCH(self) -> None:
            self._reject_unsupported()

        def do_DELETE(self) -> None:
            self._reject_unsupported()

        def do_OPTIONS(self) -> None:
            self._reject_unsupported()

        def do_TRACE(self) -> None:
            self._reject_unsupported()

        def do_CONNECT(self) -> None:
            self._reject_unsupported()

        def log_message(self, format: str, *args: Any) -> None:
            return

    return StatusRequestHandler


def start_status_server(
    listen: str,
    load_snapshot: Callable[[], dict[str, Any]],
) -> ThreadingHTTPServer:
    """Start the read-only status page HTTP server on a strictly loopback address."""
    if not callable(load_snapshot):
        raise TypeError("load_snapshot 必须可调用")

    host, port = parse_listen_address(listen)
    server_cls = _StatusHTTPServerV6 if ":" in host else _StatusHTTPServer
    html_bytes = _load_status_html().encode("utf-8")
    server = server_cls((host, port), _make_status_handler(load_snapshot, html_bytes))

    thread = threading.Thread(
        target=server.serve_forever,
        name="status-page",
        daemon=True,
    )
    thread.start()
    return server
