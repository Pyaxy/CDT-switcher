"""Threaded stdlib HTTP server for CDT-switcher Web UI Phase A."""

from __future__ import annotations

import base64
import gzip
import hashlib
import importlib.metadata
import ipaddress
import json
import logging
import os
import re
import secrets
import socket
import threading
import time
from dataclasses import dataclass
from html.parser import HTMLParser
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, Callable, Optional
from urllib.parse import parse_qs, urlsplit

from .auth import (
    LoginRateLimiter,
    SessionManager,
    build_clear_session_cookie,
    build_session_cookie,
    check_csrf,
    credential_version,
    extract_client_ip,
    is_allowed_host,
    is_https_request,
    load_or_create_cred_key,
    parse_session_cookie,
    verify_password,
)
from .log_buffer import LogRingBuffer
from .public import (
    project_public_monthly,
    project_public_status,
    project_public_traffic,
)
from .queries import (
    VALID_TRAFFIC_RANGES,
    build_events_page,
    build_monthly_analytics,
    build_tg_outbox_view,
    build_traffic_analytics,
)
from .snapshot import collect_secrets

LOGGER = logging.getLogger("cdt_switcher.web")

MAX_BODY_SIZE = 64 * 1024
_BRACKETED_LISTEN_RE = re.compile(r"^\[([^\]]+)\]:([0-9]+)$")
_DIGITS_RE = re.compile(r"^[0-9]+$")

_BASE_SECURITY_HEADERS: tuple[tuple[str, str], ...] = (
    ("X-Content-Type-Options", "nosniff"),
    ("X-Frame-Options", "DENY"),
    ("Referrer-Policy", "no-referrer"),
)


def _build_csp(script_src: str) -> str:
    return (
        f"default-src 'none'; style-src 'unsafe-inline'; script-src {script_src}; "
        "img-src 'self' data:; connect-src 'self'; font-src 'self' data:; "
        "base-uri 'none'; form-action 'self'; frame-ancestors 'none'"
    )


_API_CSP = _build_csp("'none'")

_FALLBACK_HTML = """<!doctype html>
<html lang="zh-CN">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>CDT-switcher Web UI</title>
<style>
body { font-family: system-ui, -apple-system, sans-serif; margin: 2rem; color: #1f2937; background: #f9fafb; }
.card { max-width: 560px; margin: 4rem auto; padding: 1.5rem 2rem; background: #fff; border: 1px solid #e5e7eb; border-radius: 12px; }
h1 { margin: 0 0 .5rem; font-size: 1.25rem; }
p { margin: .5rem 0; color: #4b5563; line-height: 1.6; }
code { background: #f3f4f6; padding: .15rem .35rem; border-radius: 4px; }
</style>
</head>
<body>
<div class="card">
  <h1>CDT-switcher Web UI</h1>
  <p>前端单文件构建产物 <code>cdt_switcher/web/management.html</code> 尚未生成。</p>
  <p>请在 <code>frontend/</code> 目录执行 <code>npm ci &amp;&amp; npm run build</code> 后刷新页面。</p>
</div>
</body>
</html>
"""

_ADMIN_GET_ONLY_API_PATHS = frozenset({
    "/api/auth/me",
    "/api/status",
    "/api/analytics/traffic",
    "/api/analytics/monthly",
    "/api/events",
    "/api/logs",
    "/api/telegram/outbox",
    "/api/config",
})

_PUBLIC_GET_API_PATHS = frozenset({
    "/api/public/status",
    "/api/public/analytics/traffic",
    "/api/public/analytics/monthly",
})

_GET_ONLY_API_PATHS = _ADMIN_GET_ONLY_API_PATHS | _PUBLIC_GET_API_PATHS

_ROBOTS_TXT_PUBLIC_BYTES = b"User-agent: *\nDisallow: /admin\nDisallow: /api/\n"
_ROBOTS_TXT_PRIVATE_BYTES = b"User-agent: *\nDisallow: /\n"

_POST_ONLY_API_PATHS = frozenset({
    "/api/auth/login",
    "/api/auth/logout",
    "/api/actions/switch",
    "/api/actions/breaker",
    "/api/actions/resume",
    "/api/actions/refresh-traffic",
    "/api/actions/refresh-billing",
})


class _WebHTTPServer(ThreadingHTTPServer):
    allow_reuse_address = True
    daemon_threads = True
    request_queue_size = 64
    max_concurrent_requests = 64

    def __init__(self, *args: Any, **kwargs: Any) -> None:
        self._conn_sem = threading.BoundedSemaphore(self.max_concurrent_requests)
        super().__init__(*args, **kwargs)

    def process_request(self, request: Any, client_address: Any) -> None:
        if not self._conn_sem.acquire(blocking=False):
            try:
                self.shutdown_request(request)
            except Exception:
                pass
            return
        try:
            super().process_request(request, client_address)
        except Exception:
            self._conn_sem.release()
            raise

    def process_request_thread(self, request: Any, client_address: Any) -> None:
        try:
            super().process_request_thread(request, client_address)
        finally:
            self._conn_sem.release()


class _WebHTTPServerV6(_WebHTTPServer):
    address_family = socket.AF_INET6


def _get_package_version() -> str:
    try:
        return importlib.metadata.version("cdt-switcher")
    except Exception:
        return "0.1.0"


def _detect_systemd() -> bool:
    return bool(os.environ.get("INVOCATION_ID") or os.environ.get("NOTIFY_SOCKET"))


def _parse_listen_address(listen: str, allow_remote: bool = False) -> tuple[str, int]:
    """Parse listen address (prefers config.parse_web_listen_address if available)."""
    try:
        from ..config import parse_web_listen_address  # type: ignore[attr-defined]

        return parse_web_listen_address(listen, allow_remote=allow_remote)
    except (ImportError, AttributeError):
        pass

    if not isinstance(listen, str) or not listen or listen != listen.strip() or any(ch.isspace() for ch in listen):
        raise ValueError(f"web_ui.listen 格式无效: {listen!r}")
    if listen.startswith("["):
        match = _BRACKETED_LISTEN_RE.fullmatch(listen)
        if not match:
            raise ValueError(f"web_ui.listen IPv6 格式必须为 [addr]:port: {listen!r}")
        host_raw, port_raw = match.group(1), match.group(2)
        ip = ipaddress.ip_address(host_raw)
        if not isinstance(ip, ipaddress.IPv6Address):
            raise ValueError(f"web_ui.listen 包含无效 IPv6 地址: {listen!r}")
    else:
        if listen.count(":") != 1:
            raise ValueError(f"web_ui.listen 格式无效: {listen!r}")
        host_raw, port_raw = listen.split(":", 1)
        if not host_raw or not _DIGITS_RE.fullmatch(port_raw):
            raise ValueError(f"web_ui.listen 格式无效: {listen!r}")
        ip = ipaddress.ip_address(host_raw)
    if not allow_remote and not ip.is_loopback:
        raise ValueError(f"web_ui.listen 仅允许回环地址（如需远程监听请设置 allow_remote: true）: {listen!r}")
    port = int(port_raw)
    if port < 0 or port > 65535:
        raise ValueError(f"web_ui.listen 端口超出范围 (0-65535): {listen!r}")
    return str(ip), port


def _accepts_gzip(accept_encoding: str) -> bool:
    if not accept_encoding:
        return False
    for raw_part in accept_encoding.split(","):
        part = raw_part.strip()
        if not part:
            continue
        pieces = [p.strip() for p in part.split(";")]
        coding = pieces[0].lower()
        if coding != "gzip":
            continue
        q = 1.0
        for param in pieces[1:]:
            if param.lower().startswith("q="):
                try:
                    q = float(param[2:].strip())
                except ValueError:
                    q = 0.0
        if q > 0:
            return True
    return False


def _etag_matches(if_none_match: str, etag: str) -> bool:
    if not if_none_match:
        return False
    target = etag.strip()
    if target.startswith("W/"):
        target = target[2:].strip()
    for raw_part in if_none_match.split(","):
        part = raw_part.strip()
        if part == "*":
            return True
        if part.startswith("W/"):
            part = part[2:].strip()
        if part == target:
            return True
    return False


@dataclass(frozen=True)
class _HtmlBundle:
    raw: bytes
    gzipped: bytes
    etag: str
    csp: str = _API_CSP


@dataclass(frozen=True)
class _CachedJsonBundle:
    raw: bytes
    gzipped: bytes
    etag: str
    version: int
    expires_at: float


def _encode_json_bundle(payload: Any, *, version: int, expires_at: float) -> _CachedJsonBundle:
    raw = json.dumps(payload, ensure_ascii=False, allow_nan=False).encode("utf-8")
    gzipped = gzip.compress(raw, compresslevel=6)
    etag = f'W/"{hashlib.sha256(raw).hexdigest()[:16]}"'
    return _CachedJsonBundle(
        raw=raw,
        gzipped=gzipped,
        etag=etag,
        version=version,
        expires_at=expires_at,
    )


class _PublicResponseCache:
    """Thread-safe, single-flight bounded in-memory cache for public read-only JSON endpoints."""

    STATUS_FALLBACK_TTL_SEC = 1.0
    TRAFFIC_TTL_SEC = 30.0
    MONTHLY_TTL_SEC = 60.0
    MAX_PUBLIC_MONTHS = 12

    def __init__(self, ctx: "WebUIContext") -> None:
        self._ctx = ctx
        self._lock = threading.Lock()
        self._status_fill_lock = threading.Lock()
        self._traffic_fill_lock = threading.Lock()
        self._monthly_fill_lock = threading.Lock()
        self._status: Optional[_CachedJsonBundle] = None
        self._traffic: dict[str, _CachedJsonBundle] = {}
        self._monthly_base: Optional[tuple[float, dict[str, Any]]] = None
        self._monthly: dict[int, _CachedJsonBundle] = {}

    def _snapshot_version(self) -> int:
        ss = self._ctx.snapshot_store
        if ss is not None and hasattr(ss, "version"):
            try:
                return int(ss.version)
            except Exception:
                return 0
        return 0

    def get_status(self) -> _CachedJsonBundle:
        ss = self._ctx.snapshot_store
        if ss is not None and callable(getattr(ss, "load_cached", None)):
            ver = self._snapshot_version()
            with self._lock:
                cached = self._status
                if cached is not None and cached.version == ver:
                    return cached
            with self._status_fill_lock:
                ver = self._snapshot_version()
                with self._lock:
                    cached = self._status
                    if cached is not None and cached.version == ver:
                        return cached
                ver, snapshot = ss.load_cached()
                if not isinstance(snapshot, dict):
                    raise TypeError("snapshot must be a dict")
                payload = project_public_status(snapshot, self._ctx.cfg, self._ctx.secrets or ())
                bundle = _encode_json_bundle(payload, version=ver, expires_at=0.0)
                with self._lock:
                    if self._status is None or bundle.version >= self._status.version:
                        self._status = bundle
                    return self._status

        now = time.monotonic()
        with self._lock:
            cached = self._status
            if cached is not None and now < cached.expires_at:
                return cached
        with self._status_fill_lock:
            now = time.monotonic()
            with self._lock:
                cached = self._status
                if cached is not None and now < cached.expires_at:
                    return cached
            snapshot = self._ctx.load_snapshot()
            if not isinstance(snapshot, dict):
                raise TypeError("snapshot must be a dict")
            payload = project_public_status(snapshot, self._ctx.cfg, self._ctx.secrets or ())
            bundle = _encode_json_bundle(
                payload,
                version=0,
                expires_at=now + self.STATUS_FALLBACK_TTL_SEC,
            )
            with self._lock:
                self._status = bundle
            return bundle

    def get_traffic(self, range_key: str) -> _CachedJsonBundle:
        norm = (range_key or "7d").strip().lower()
        if norm not in VALID_TRAFFIC_RANGES:
            raise ValueError("无效的时间范围，仅支持 7d、30d、month")
        now = time.monotonic()
        with self._lock:
            cached = self._traffic.get(norm)
            if cached is not None and now < cached.expires_at:
                return cached
        with self._traffic_fill_lock:
            now = time.monotonic()
            with self._lock:
                cached = self._traffic.get(norm)
                if cached is not None and now < cached.expires_at:
                    return cached
            raw = build_traffic_analytics(self._ctx.store, self._ctx.cfg, range_key=norm)
            payload = project_public_traffic(raw, self._ctx.cfg, self._ctx.secrets or ())
            bundle = _encode_json_bundle(
                payload,
                version=0,
                expires_at=now + self.TRAFFIC_TTL_SEC,
            )
            with self._lock:
                self._traffic[norm] = bundle
            return bundle

    def get_monthly(self, months: int) -> _CachedJsonBundle:
        count = max(1, min(self.MAX_PUBLIC_MONTHS, int(months)))
        now = time.monotonic()
        with self._lock:
            cached = self._monthly.get(count)
            if cached is not None and now < cached.expires_at:
                return cached
        with self._monthly_fill_lock:
            now = time.monotonic()
            with self._lock:
                cached = self._monthly.get(count)
                if cached is not None and now < cached.expires_at:
                    return cached
                base_entry = self._monthly_base
            if base_entry is None or now >= base_entry[0]:
                raw_full = build_monthly_analytics(
                    self._ctx.store,
                    self._ctx.cfg,
                    months=self.MAX_PUBLIC_MONTHS,
                    include_billing=False,
                )
                proj_full = project_public_monthly(raw_full, self._ctx.cfg, self._ctx.secrets or ())
                expires_at = now + self.MONTHLY_TTL_SEC
                with self._lock:
                    self._monthly_base = (expires_at, proj_full)
                    self._monthly.clear()
            else:
                expires_at, proj_full = base_entry

            sliced_months = proj_full["months"][-count:]
            sliced_payload = {
                "months": sliced_months,
                "accounts": proj_full["accounts"],
                "data": {m: proj_full["data"].get(m, {}) for m in sliced_months},
            }
            bundle = _encode_json_bundle(
                sliced_payload,
                version=0,
                expires_at=expires_at,
            )
            with self._lock:
                self._monthly[count] = bundle
            return bundle


class _InlineScriptExtractor(HTMLParser):
    """Extract raw inline <script> text bodies using stdlib HTML parsing."""

    def __init__(self) -> None:
        super().__init__(convert_charrefs=False)
        self._in_inline_script = False
        self._chunks: list[str] = []
        self.scripts: list[str] = []

    def handle_starttag(self, tag: str, attrs: list[tuple[str, Optional[str]]]) -> None:
        if tag.lower() != "script":
            return
        has_src = any(name.lower() == "src" for name, _ in attrs)
        if not has_src:
            self._in_inline_script = True
            self._chunks = []

    def handle_data(self, data: str) -> None:
        if self._in_inline_script:
            self._chunks.append(data)

    def handle_endtag(self, tag: str) -> None:
        if tag.lower() == "script" and self._in_inline_script:
            body = "".join(self._chunks)
            if body:
                self.scripts.append(body)
            self._in_inline_script = False
            self._chunks = []


def _compute_html_csp(raw: bytes) -> str:
    try:
        text = raw.decode("utf-8")
    except UnicodeDecodeError:
        return _API_CSP
    # HTML input-stream preprocessing normalizes CRLF and lone CR to LF before hashing inline scripts.
    normalized_html = text.replace("\r\n", "\n").replace("\r", "\n")
    extractor = _InlineScriptExtractor()
    extractor.feed(normalized_html)
    extractor.close()
    hashes: list[str] = []
    for body in extractor.scripts:
        digest = base64.b64encode(hashlib.sha256(body.encode("utf-8")).digest()).decode("ascii")
        token = f"'sha256-{digest}'"
        if token not in hashes:
            hashes.append(token)
    script_src = " ".join(hashes) if hashes else "'none'"
    return _build_csp(script_src)


def _load_html_bundle(static_path: str = "") -> _HtmlBundle:
    target = (
        Path(static_path).expanduser()
        if isinstance(static_path, str) and static_path.strip()
        else Path(__file__).resolve().parent / "management.html"
    )
    try:
        raw = target.read_bytes()
    except OSError:
        LOGGER.warning("未找到 Web UI 页面文件 %s，使用内置占位页", target)
        raw = _FALLBACK_HTML.encode("utf-8")
    gzipped = gzip.compress(raw, compresslevel=6)
    etag = f'"{hashlib.sha256(raw).hexdigest()[:16]}"'
    return _HtmlBundle(raw=raw, gzipped=gzipped, etag=etag, csp=_compute_html_csp(raw))


@dataclass
class WebUIContext:
    """Dependency bundle for the Web UI HTTP handler (easy to construct in unit tests)."""

    cfg: Any
    load_snapshot: Callable[[], dict[str, Any]]
    store: Any
    rotator: Any
    log_buffer: Optional[LogRingBuffer] = None
    session_manager: Optional[SessionManager] = None
    rate_limiter: Optional[LoginRateLimiter] = None
    version: str = ""
    managed_by_systemd: Optional[bool] = None
    html_bundle: Optional[_HtmlBundle] = None
    secrets: Optional[list[str]] = None
    cred_key: Optional[bytes] = None
    cred_key_path: Optional[str | Path] = None
    snapshot_store: Any = None
    public_cache: Optional[_PublicResponseCache] = None

    def __post_init__(self) -> None:
        web_ui_cfg = getattr(self.cfg, "web_ui", None)
        if bool(getattr(web_ui_cfg, "public_access", False)):
            if not str(getattr(web_ui_cfg, "password", "") or "").strip():
                raise ValueError("启用 web_ui.public_access 时必须设置 web_ui.password")
        if not self.version:
            self.version = _get_package_version()
        if self.managed_by_systemd is None:
            self.managed_by_systemd = _detect_systemd()
        if self.session_manager is None and self.store is not None:
            ttl_hours = int(getattr(web_ui_cfg, "session_ttl_hours", 168) or 168)
            configured_pw = str(getattr(web_ui_cfg, "password", "") or "")
            if configured_pw.strip():
                key = self.cred_key
                if key is None:
                    key_path = self.cred_key_path
                    if isinstance(key_path, str) and not key_path.strip():
                        key_path = None
                    if key_path is None:
                        state_path = getattr(getattr(self.cfg, "th", None), "state_path", None)
                        if isinstance(state_path, (str, Path)) and str(state_path).strip():
                            key_path = f"{str(state_path).strip()}.web_key"
                    if key_path is not None:
                        key = load_or_create_cred_key(key_path)
                    else:
                        key = secrets.token_bytes(32)
                    self.cred_key = key
                cred_ver = credential_version(configured_pw, key)
            else:
                cred_ver = ""
            self.session_manager = SessionManager(
                self.store,
                ttl_hours=ttl_hours,
                cred_version=cred_ver,
            )
        if self.rate_limiter is None:
            self.rate_limiter = LoginRateLimiter()
        if self.html_bundle is None:
            static_path = str(getattr(getattr(self.cfg, "web_ui", None), "static_path", "") or "")
            self.html_bundle = _load_html_bundle(static_path)
        if self.secrets is None:
            self.secrets = collect_secrets(self.cfg)
        if self.public_cache is None:
            self.public_cache = _PublicResponseCache(self)


def _get_masked_config(cfg: Any) -> dict[str, Any]:
    from ..config import mask_config_for_web  # type: ignore[attr-defined]

    return mask_config_for_web(cfg)


def _parse_int_param(
    query: dict[str, list[str]],
    name: str,
    default: int,
    *,
    min_val: Optional[int] = None,
    max_val: Optional[int] = None,
) -> int:
    vals = query.get(name)
    if not vals or not vals[0].strip():
        return default
    raw = vals[0].strip()
    try:
        val = int(raw)
    except ValueError as exc:
        raise ValueError(f"参数 {name} 必须是整数") from exc
    if min_val is not None and val < min_val:
        val = min_val
    if max_val is not None and val > max_val:
        val = max_val
    return val


def _make_web_handler(ctx: WebUIContext) -> type[BaseHTTPRequestHandler]:
    web_cfg = ctx.cfg.web_ui
    html_bundle = ctx.html_bundle
    assert html_bundle is not None

    class WebRequestHandler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"
        timeout = 10

        def version_string(self) -> str:
            return "cdt-switcher"

        def _send_security_headers(self, *, cache_control: str, csp: str = _API_CSP) -> None:
            self.send_header("Cache-Control", cache_control)
            for name, value in _BASE_SECURITY_HEADERS:
                self.send_header(name, value)
            self.send_header("Content-Security-Policy", csp)

        def _send_bytes(
            self,
            status_code: int,
            content_type: str,
            body: bytes,
            *,
            head_only: bool = False,
            cache_control: str = "no-store",
            csp: str = _API_CSP,
            extra_headers: tuple[tuple[str, str], ...] = (),
        ) -> None:
            self.send_response(status_code)
            self.send_header("Content-Type", content_type)
            self.send_header("Content-Length", str(len(body)))
            self._send_security_headers(cache_control=cache_control, csp=csp)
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
            base_extra = (
                ("Vary", "Cookie"),
                ("X-Robots-Tag", "noindex, nofollow"),
            )
            self._send_bytes(
                status_code,
                "application/json; charset=utf-8",
                body,
                head_only=head_only,
                cache_control="no-store",
                csp=_API_CSP,
                extra_headers=base_extra + extra_headers,
            )

        def _peer_ip(self) -> str:
            addr = getattr(self, "client_address", None)
            if isinstance(addr, tuple) and addr:
                return str(addr[0])
            return ""

        def _client_ip(self) -> str:
            return extract_client_ip(
                self._peer_ip(),
                self.headers,
                trust_proxy=bool(web_cfg.trust_proxy),
            )

        def _is_https(self) -> bool:
            return is_https_request(
                self._peer_ip(),
                self.headers,
                trust_proxy=bool(web_cfg.trust_proxy),
            )

        def _auth_required(self) -> bool:
            return bool(str(web_cfg.password or "").strip())

        def _current_session_token(self) -> Optional[str]:
            return parse_session_cookie(self.headers.get("Cookie"))

        def _is_authenticated(self) -> bool:
            if not self._auth_required():
                return True
            if ctx.session_manager is None:
                return False
            token = self._current_session_token()
            return ctx.session_manager.verify_session(token) is not None

        def _validate_host(self, *, head_only: bool = False) -> Optional[str]:
            hosts = self.headers.get_all("Host") or []
            if len(hosts) != 1:
                self._send_json(
                    400,
                    {"ok": False, "error": "invalid_host", "message": "无效的 Host 请求头"},
                    head_only=head_only,
                )
                return None
            host = hosts[0]
            if not is_allowed_host(host, web_cfg.trusted_hosts):
                self._send_json(
                    403,
                    {"ok": False, "error": "forbidden_host", "message": "拒绝访问未授权的 Host"},
                    head_only=head_only,
                )
                return None
            return host

        def _parse_request_target(
            self,
            *,
            head_only: bool = False,
        ) -> Optional[tuple[str, dict[str, list[str]]]]:
            raw_line = getattr(self, "requestline", "") or ""
            parts = raw_line.split()
            raw = parts[1] if len(parts) >= 2 else (self.path or "")
            if not raw.startswith("/") or raw.startswith("//"):
                self._send_json(
                    400,
                    {"ok": False, "error": "invalid_path", "message": "无效的请求路径"},
                    head_only=head_only,
                )
                return None
            parsed = urlsplit(raw)
            if parsed.scheme or parsed.netloc:
                self._send_json(
                    400,
                    {"ok": False, "error": "invalid_path", "message": "无效的请求路径"},
                    head_only=head_only,
                )
                return None
            return parsed.path or "/", parse_qs(parsed.query, keep_blank_values=True)

        def _validate_csrf(self, host: str) -> bool:
            ok, reason = check_csrf(self.command, self.headers, host)
            if not ok:
                self._send_json(
                    403,
                    {"ok": False, "error": "csrf_failed", "message": reason},
                )
                return False
            return True

        def _require_auth(self, *, head_only: bool = False) -> bool:
            if not self._is_authenticated():
                self._send_json(
                    401,
                    {"ok": False, "error": "unauthorized", "message": "请先登录"},
                    head_only=head_only,
                )
                return False
            return True

        def _read_json_body(self, *, allow_empty: bool = False) -> Optional[dict[str, Any]]:
            raw_len = self.headers.get("Content-Length")
            if raw_len is None or not raw_len.strip():
                if allow_empty:
                    return {}
                self._send_json(
                    400,
                    {"ok": False, "error": "invalid_json", "message": "缺少请求体"},
                )
                return None
            try:
                length = int(raw_len.strip())
            except ValueError:
                self._send_json(
                    400,
                    {"ok": False, "error": "invalid_json", "message": "Content-Length 无效"},
                )
                return None
            if length < 0:
                self._send_json(
                    400,
                    {"ok": False, "error": "invalid_json", "message": "Content-Length 无效"},
                )
                return None
            if length > MAX_BODY_SIZE:
                self._send_json(
                    413,
                    {"ok": False, "error": "payload_too_large", "message": "请求体超过 64 KiB 限制"},
                )
                return None
            if length == 0:
                if allow_empty:
                    return {}
                self._send_json(
                    400,
                    {"ok": False, "error": "invalid_json", "message": "请求体不能为空"},
                )
                return None
            try:
                raw_bytes = self.rfile.read(length)
            except OSError:
                self._send_json(
                    400,
                    {"ok": False, "error": "invalid_json", "message": "读取请求体失败"},
                )
                return None
            if len(raw_bytes) != length:
                self._send_json(
                    400,
                    {"ok": False, "error": "invalid_json", "message": "请求体不完整"},
                )
                return None
            try:
                data = json.loads(raw_bytes.decode("utf-8"))
            except (UnicodeDecodeError, ValueError, RecursionError):
                self._send_json(
                    400,
                    {"ok": False, "error": "invalid_json", "message": "请求 JSON 格式无效"},
                )
                return None
            if not isinstance(data, dict):
                self._send_json(
                    400,
                    {"ok": False, "error": "invalid_json", "message": "请求体必须是 JSON 对象"},
                )
                return None
            return data

        def _send_cached_json(self, bundle: _CachedJsonBundle, *, head_only: bool) -> None:
            inm = self.headers.get("If-None-Match", "")
            common_extra = (
                ("ETag", bundle.etag),
                ("Vary", "Accept-Encoding"),
                ("X-Robots-Tag", "noindex, nofollow"),
            )
            if _etag_matches(inm, bundle.etag):
                self.send_response(304)
                self._send_security_headers(cache_control="no-cache")
                for name, value in common_extra:
                    self.send_header(name, value)
                self.send_header("Content-Length", "0")
                self.end_headers()
                return

            if _accepts_gzip(self.headers.get("Accept-Encoding", "")):
                self._send_bytes(
                    200,
                    "application/json; charset=utf-8",
                    bundle.gzipped,
                    head_only=head_only,
                    cache_control="no-cache",
                    extra_headers=common_extra + (("Content-Encoding", "gzip"),),
                )
            else:
                self._send_bytes(
                    200,
                    "application/json; charset=utf-8",
                    bundle.raw,
                    head_only=head_only,
                    cache_control="no-cache",
                    extra_headers=common_extra,
                )

        def _serve_spa(self, *, head_only: bool, noindex: bool = False) -> None:
            inm = self.headers.get("If-None-Match", "")
            common_extra: tuple[tuple[str, str], ...] = (
                ("ETag", html_bundle.etag),
                ("Vary", "Accept-Encoding"),
            )
            if noindex:
                common_extra = common_extra + (("X-Robots-Tag", "noindex, nofollow"),)
            if _etag_matches(inm, html_bundle.etag):
                self.send_response(304)
                self._send_security_headers(cache_control="no-cache", csp=html_bundle.csp)
                for name, value in common_extra:
                    self.send_header(name, value)
                self.send_header("Content-Length", "0")
                self.end_headers()
                return

            if _accepts_gzip(self.headers.get("Accept-Encoding", "")):
                self._send_bytes(
                    200,
                    "text/html; charset=utf-8",
                    html_bundle.gzipped,
                    head_only=head_only,
                    cache_control="no-cache",
                    csp=html_bundle.csp,
                    extra_headers=common_extra + (("Content-Encoding", "gzip"),),
                )
            else:
                self._send_bytes(
                    200,
                    "text/html; charset=utf-8",
                    html_bundle.raw,
                    head_only=head_only,
                    cache_control="no-cache",
                    csp=html_bundle.csp,
                    extra_headers=common_extra,
                )

        def _handle_get(self, *, head_only: bool) -> None:
            self.connection.settimeout(10)
            if self._validate_host(head_only=head_only) is None:
                return

            target = self._parse_request_target(head_only=head_only)
            if target is None:
                return
            path, query = target

            public_enabled = bool(getattr(web_cfg, "public_access", False))

            if path == "/robots.txt":
                self._send_bytes(
                    200,
                    "text/plain; charset=utf-8",
                    _ROBOTS_TXT_PUBLIC_BYTES if public_enabled else _ROBOTS_TXT_PRIVATE_BYTES,
                    head_only=head_only,
                    cache_control="no-cache",
                )
                return

            # Non-/api/* paths serve the SPA shell; only "/" is indexable when public_access is enabled.
            if not path.startswith("/api/") and path != "/api":
                self._serve_spa(head_only=head_only, noindex=(path != "/" or not public_enabled))
                return

            if path in _POST_ONLY_API_PATHS:
                self._send_json(
                    405,
                    {"ok": False, "error": "method_not_allowed", "message": "仅支持 POST 请求"},
                    head_only=head_only,
                    extra_headers=(("Allow", "POST"),),
                )
                return

            if path == "/api/auth/me":
                is_auth = self._is_authenticated()
                auth_req = self._auth_required()
                if auth_req and not is_auth:
                    self._send_json(
                        200,
                        {
                            "authenticated": False,
                            "auth_required": True,
                            "public_access": public_enabled,
                            "read_only": True,
                            "version": "",
                            "telegram_enabled": False,
                            "billing_enabled": False,
                            "billing_guard_enabled": False,
                            "realtime_traffic_enabled": False,
                            "managed_by_systemd": False,
                        },
                        head_only=head_only,
                    )
                    return
                tg_cfg = getattr(ctx.cfg, "tg", None)
                billing_cfg = getattr(ctx.cfg, "billing", None)
                rt_cfg = getattr(ctx.cfg, "realtime_traffic", None)
                billing_enabled = bool(billing_cfg is not None and getattr(billing_cfg, "enabled", False))
                billing_guard_enabled = bool(
                    billing_enabled and getattr(billing_cfg, "threshold_usd", None) is not None
                )
                self._send_json(
                    200,
                    {
                        "authenticated": is_auth,
                        "auth_required": auth_req,
                        "public_access": public_enabled,
                        "read_only": bool(web_cfg.read_only),
                        "version": ctx.version,
                        "telegram_enabled": bool(tg_cfg is not None and getattr(tg_cfg, "enabled", False)),
                        "billing_enabled": billing_enabled,
                        "billing_guard_enabled": billing_guard_enabled,
                        "realtime_traffic_enabled": bool(rt_cfg is not None and getattr(rt_cfg, "enabled", False)),
                        "managed_by_systemd": bool(ctx.managed_by_systemd),
                    },
                    head_only=head_only,
                )
                return

            if path in _PUBLIC_GET_API_PATHS:
                if not public_enabled:
                    self._send_json(
                        404,
                        {"ok": False, "error": "not_found", "message": "接口不存在"},
                        head_only=head_only,
                    )
                    return
                assert ctx.public_cache is not None
                if path == "/api/public/status":
                    try:
                        bundle = ctx.public_cache.get_status()
                    except Exception as exc:
                        LOGGER.error("生成公开状态快照失败 (%s)", type(exc).__name__)
                        self._send_json(
                            500,
                            {"ok": False, "error": "snapshot_unavailable", "message": "状态快照暂不可用"},
                            head_only=head_only,
                        )
                        return
                    self._send_cached_json(bundle, head_only=head_only)
                    return
                if path == "/api/public/analytics/traffic":
                    range_key = (query.get("range") or ["7d"])[0]
                    try:
                        bundle = ctx.public_cache.get_traffic(range_key)
                    except ValueError as exc:
                        self._send_json(
                            400,
                            {"ok": False, "error": "invalid_param", "message": str(exc)},
                            head_only=head_only,
                        )
                        return
                    except Exception as exc:
                        LOGGER.error("生成公开流量趋势失败 (%s)", type(exc).__name__)
                        self._send_json(
                            500,
                            {"ok": False, "error": "analytics_unavailable", "message": "统计数据暂不可用"},
                            head_only=head_only,
                        )
                        return
                    self._send_cached_json(bundle, head_only=head_only)
                    return
                if path == "/api/public/analytics/monthly":
                    try:
                        months = _parse_int_param(query, "months", 6, min_val=1, max_val=12)
                    except ValueError as exc:
                        self._send_json(
                            400,
                            {"ok": False, "error": "invalid_param", "message": str(exc)},
                            head_only=head_only,
                        )
                        return
                    try:
                        bundle = ctx.public_cache.get_monthly(months)
                    except Exception as exc:
                        LOGGER.error("生成公开月度统计失败 (%s)", type(exc).__name__)
                        self._send_json(
                            500,
                            {"ok": False, "error": "analytics_unavailable", "message": "统计数据暂不可用"},
                            head_only=head_only,
                        )
                        return
                    self._send_cached_json(bundle, head_only=head_only)
                    return

            if path not in _GET_ONLY_API_PATHS:
                self._send_json(
                    404,
                    {"ok": False, "error": "not_found", "message": "接口不存在"},
                    head_only=head_only,
                )
                return

            if not self._require_auth(head_only=head_only):
                return

            if path == "/api/status":
                try:
                    snapshot = ctx.load_snapshot()
                    if not isinstance(snapshot, dict):
                        raise TypeError("snapshot must be a dict")
                    payload = {**snapshot, "server_time_epoch": time.time()}
                    self._send_json(200, payload, head_only=head_only)
                except Exception as exc:
                    LOGGER.error("生成状态快照失败 (%s)", type(exc).__name__)
                    self._send_json(
                        500,
                        {"ok": False, "error": "snapshot_unavailable", "message": "状态快照暂不可用"},
                        head_only=head_only,
                    )
                return

            if path == "/api/analytics/traffic":
                range_key = (query.get("range") or ["7d"])[0]
                try:
                    payload = build_traffic_analytics(ctx.store, ctx.cfg, range_key=range_key)
                except ValueError as exc:
                    self._send_json(
                        400,
                        {"ok": False, "error": "invalid_param", "message": str(exc)},
                        head_only=head_only,
                    )
                    return
                self._send_json(200, payload, head_only=head_only)
                return

            if path == "/api/analytics/monthly":
                try:
                    months = _parse_int_param(query, "months", 6, min_val=1, max_val=24)
                except ValueError as exc:
                    self._send_json(
                        400,
                        {"ok": False, "error": "invalid_param", "message": str(exc)},
                        head_only=head_only,
                    )
                    return
                payload = build_monthly_analytics(ctx.store, ctx.cfg, months=months)
                self._send_json(200, payload, head_only=head_only)
                return

            if path == "/api/events":
                try:
                    limit = _parse_int_param(query, "limit", 50, min_val=1, max_val=200)
                    offset = _parse_int_param(query, "offset", 0, min_val=0)
                except ValueError as exc:
                    self._send_json(
                        400,
                        {"ok": False, "error": "invalid_param", "message": str(exc)},
                        head_only=head_only,
                    )
                    return
                kind = (query.get("kind") or [""])[0]
                q = (query.get("q") or [""])[0]
                public_fn = getattr(ctx.rotator, "_public_event_text", None)
                payload = build_events_page(
                    ctx.store,
                    ctx.cfg,
                    ctx.secrets or (),
                    limit=limit,
                    offset=offset,
                    kind=kind,
                    q=q,
                    public_fn=public_fn if callable(public_fn) else None,
                )
                self._send_json(200, payload, head_only=head_only)
                return

            if path == "/api/logs":
                try:
                    after_seq = _parse_int_param(query, "after_seq", 0, min_val=0)
                    limit = _parse_int_param(query, "limit", 200, min_val=1, max_val=1000)
                except ValueError as exc:
                    self._send_json(
                        400,
                        {"ok": False, "error": "invalid_param", "message": str(exc)},
                        head_only=head_only,
                    )
                    return
                level = (query.get("level") or [""])[0]
                q = (query.get("q") or [""])[0]
                stream_id = (query.get("stream_id") or [""])[0]
                if ctx.log_buffer is None:
                    payload = {"stream_id": "", "reset": False, "items": [], "latest_seq": 0}
                else:
                    payload = ctx.log_buffer.query(
                        after_seq=after_seq,
                        level=level,
                        q=q,
                        limit=limit,
                        stream_id=stream_id,
                    )
                self._send_json(200, payload, head_only=head_only)
                return

            if path == "/api/telegram/outbox":
                try:
                    limit = _parse_int_param(query, "limit", 50, min_val=1, max_val=200)
                except ValueError as exc:
                    self._send_json(
                        400,
                        {"ok": False, "error": "invalid_param", "message": str(exc)},
                        head_only=head_only,
                    )
                    return
                status = (query.get("status") or [""])[0]
                payload = build_tg_outbox_view(
                    ctx.store,
                    ctx.cfg,
                    ctx.secrets or (),
                    status=status,
                    limit=limit,
                )
                self._send_json(200, payload, head_only=head_only)
                return

            if path == "/api/config":
                try:
                    payload = _get_masked_config(ctx.cfg)
                except Exception as exc:
                    LOGGER.error("读取脱敏配置失败 (%s)", type(exc).__name__)
                    self._send_json(
                        500,
                        {"ok": False, "error": "config_unavailable", "message": "配置读取失败"},
                        head_only=head_only,
                    )
                    return
                self._send_json(200, payload, head_only=head_only)
                return

        def _handle_post(self) -> None:
            self.connection.settimeout(10)
            host = self._validate_host()
            if host is None:
                return
            if not self._validate_csrf(host):
                return

            target = self._parse_request_target()
            if target is None:
                return
            path, query = target

            public_enabled = bool(getattr(web_cfg, "public_access", False))
            if path in _ADMIN_GET_ONLY_API_PATHS or (public_enabled and path in _PUBLIC_GET_API_PATHS):
                self._send_json(
                    405,
                    {"ok": False, "error": "method_not_allowed", "message": "仅支持 GET 请求"},
                    extra_headers=(("Allow", "GET, HEAD"),),
                )
                return

            if path == "/api/auth/login":
                self._handle_login()
                return

            if path == "/api/auth/logout":
                self._handle_logout(query)
                return

            if path not in _POST_ONLY_API_PATHS:
                self._send_json(404, {"ok": False, "error": "not_found", "message": "接口不存在"})
                return

            if not self._require_auth():
                return

            if web_cfg.read_only:
                self._send_json(
                    403,
                    {"ok": False, "error": "read_only", "message": "当前处于只读模式"},
                )
                return

            if path == "/api/actions/switch":
                body = self._read_json_body(allow_empty=True)
                if body is None:
                    return
                account = body.get("account")
                if account is not None and (not isinstance(account, str) or not account.strip()):
                    self._send_json(
                        400,
                        {"ok": False, "error": "invalid_param", "message": "account 必须是非空字符串"},
                    )
                    return
                ok, msg = ctx.rotator.web_switch(account=account.strip() if isinstance(account, str) else None)
                self._send_json(200 if ok else 400, {"ok": ok, "message": msg})
                return

            if path == "/api/actions/breaker":
                body = self._read_json_body(allow_empty=False)
                if body is None:
                    return
                if body.get("confirm") is not True:
                    self._send_json(
                        400,
                        {
                            "ok": False,
                            "error": "confirmation_required",
                            "message": "全局保护停机需要 confirm: true 确认",
                        },
                    )
                    return
                ok, msg = ctx.rotator.web_breaker()
                self._send_json(200 if ok else 400, {"ok": ok, "message": msg})
                return

            if path == "/api/actions/resume":
                body = self._read_json_body(allow_empty=True)
                if body is None:
                    return
                ok, msg = ctx.rotator.web_resume()
                self._send_json(200 if ok else 400, {"ok": ok, "message": msg})
                return

            if path == "/api/actions/refresh-traffic":
                body = self._read_json_body(allow_empty=True)
                if body is None:
                    return
                ok, msg = ctx.rotator.web_refresh_traffic()
                status_code = 200 if ok else (429 if "冷却" in msg or "频繁" in msg else 400)
                self._send_json(status_code, {"ok": ok, "message": msg})
                return

            if path == "/api/actions/refresh-billing":
                body = self._read_json_body(allow_empty=True)
                if body is None:
                    return
                account = body.get("account")
                if account is not None and (not isinstance(account, str) or not account.strip()):
                    self._send_json(
                        400,
                        {"ok": False, "error": "invalid_param", "message": "account 必须是非空字符串"},
                    )
                    return
                ok, msg = ctx.rotator.web_refresh_billing(
                    account=account.strip() if isinstance(account, str) else None
                )
                self._send_json(200 if ok else 400, {"ok": ok, "message": msg})
                return

        def _handle_login(self) -> None:
            if not self._auth_required():
                self._send_json(200, {"ok": True})
                return

            client_ip = self._client_ip()
            if ctx.rate_limiter is not None:
                retry_after = ctx.rate_limiter.check(client_ip)
                if retry_after is not None:
                    self._send_json(
                        429,
                        {
                            "ok": False,
                            "error": "rate_limited",
                            "retry_after_sec": retry_after,
                            "message": f"登录失败次数过多，请在 {retry_after} 秒后重试",
                        },
                        extra_headers=(("Retry-After", str(retry_after)),),
                    )
                    return

            body = self._read_json_body(allow_empty=False)
            if body is None:
                return
            password = body.get("password")
            if not isinstance(password, str):
                self._send_json(
                    400,
                    {"ok": False, "error": "invalid_param", "message": "缺少 password 字段"},
                )
                return

            if ctx.rate_limiter is not None:
                allowed, retry_after = ctx.rate_limiter.reserve(client_ip)
                if not allowed:
                    self._send_json(
                        429,
                        {
                            "ok": False,
                            "error": "rate_limited",
                            "retry_after_sec": retry_after,
                            "message": f"登录请求过于频繁，请在 {retry_after} 秒后重试",
                        },
                        extra_headers=(("Retry-After", str(retry_after)),),
                    )
                    return

            ok = False
            try:
                ok = verify_password(password, web_cfg.password)
            finally:
                if ctx.rate_limiter is not None:
                    ctx.rate_limiter.finish(client_ip, success=ok)

            if not ok:
                LOGGER.warning("Web UI 登录失败 ip=%s", client_ip)
                self._send_json(
                    401,
                    {"ok": False, "error": "invalid_credentials", "message": "密码错误"},
                )
                return

            assert ctx.session_manager is not None
            token = ctx.session_manager.create_session(
                ip=client_ip,
                ua=self.headers.get("User-Agent", ""),
            )
            cookie = build_session_cookie(
                token,
                ctx.session_manager.ttl_sec,
                secure=self._is_https(),
            )
            LOGGER.info("Web UI 登录成功 ip=%s", client_ip)
            self._send_json(
                200,
                {"ok": True},
                extra_headers=(("Set-Cookie", cookie),),
            )

        def _handle_logout(self, query: dict[str, list[str]]) -> None:
            body = self._read_json_body(allow_empty=True)
            if body is None:
                return
            raw_all = (query.get("all") or [""])[0].strip().lower()
            logout_all = raw_all in ("1", "true", "yes") or body.get("all") is True

            if logout_all:
                if not self._require_auth():
                    return
                if ctx.session_manager is not None:
                    ctx.session_manager.logout_all()
            else:
                token = self._current_session_token()
                if token and ctx.session_manager is not None:
                    ctx.session_manager.logout(token)

            clear_cookie = build_clear_session_cookie(secure=self._is_https())
            self._send_json(
                200,
                {"ok": True},
                extra_headers=(("Set-Cookie", clear_cookie),),
            )

        def _reject_unsupported(self) -> None:
            self.connection.settimeout(10)
            host = self._validate_host()
            if host is None:
                return
            if self.command in ("PUT", "PATCH", "DELETE"):
                if not self._validate_csrf(host):
                    return
            self._send_json(
                405,
                {"ok": False, "error": "method_not_allowed", "message": "不支持的请求方法"},
                extra_headers=(("Allow", "GET, HEAD, POST"),),
            )

        def do_GET(self) -> None:
            self._handle_get(head_only=False)

        def do_HEAD(self) -> None:
            self._handle_get(head_only=True)

        def do_POST(self) -> None:
            self._handle_post()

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

    return WebRequestHandler


def start_web_server(
    cfg: Any,
    snapshot_store: Any = None,
    store: Any = None,
    rotator: Any = None,
    log_buffer: Optional[LogRingBuffer] = None,
    *,
    context: Optional[WebUIContext] = None,
    cred_key: Optional[bytes] = None,
    cred_key_path: Optional[str | Path] = None,
) -> ThreadingHTTPServer:
    """Start the CDT-switcher Web UI HTTP server on a background daemon thread."""
    if context is not None:
        ctx = context
    elif isinstance(cfg, WebUIContext):
        ctx = cfg
    else:
        load_fn = snapshot_store if callable(snapshot_store) else getattr(snapshot_store, "load", None)
        if not callable(load_fn):
            raise TypeError("snapshot_store 必须提供可调用的 load 方法")
        ctx = WebUIContext(
            cfg=cfg,
            load_snapshot=load_fn,
            store=store,
            rotator=rotator,
            log_buffer=log_buffer,
            cred_key=cred_key,
            cred_key_path=cred_key_path,
            snapshot_store=snapshot_store if not callable(snapshot_store) else None,
        )

    web_cfg = ctx.cfg.web_ui
    if bool(getattr(web_cfg, "public_access", False)) and not str(getattr(web_cfg, "password", "") or "").strip():
        raise ValueError("启用 web_ui.public_access 时必须设置 web_ui.password")
    host, port = _parse_listen_address(web_cfg.listen, allow_remote=bool(web_cfg.allow_remote))
    server_cls = _WebHTTPServerV6 if ":" in host else _WebHTTPServer
    server = server_cls((host, port), _make_web_handler(ctx))

    thread = threading.Thread(
        target=server.serve_forever,
        name="web-ui",
        daemon=True,
    )
    thread.start()
    bound_host, bound_port = server.server_address[:2]
    LOGGER.info("Web UI 已启动，监听 %s:%s", bound_host, bound_port)
    return server
