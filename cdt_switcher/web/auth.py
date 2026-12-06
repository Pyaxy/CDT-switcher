"""Authentication, SQLite sessions, reverse-proxy security, CSRF, and rate limiting."""

from __future__ import annotations

import hashlib
import hmac
import ipaddress
import math
import os
import re
import secrets
import tempfile
import threading
import time
from collections import deque
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any, Callable, Optional
from urllib.parse import urlsplit

SCRYPT_N = 16384
SCRYPT_R = 8
SCRYPT_P = 1
SCRYPT_DKLEN = 32
SCRYPT_MAXMEM = 64 * 1024 * 1024

SESSION_COOKIE_NAME = "cdt_session"
_MUTATING_METHODS = frozenset({"POST", "PUT", "PATCH", "DELETE"})
_BRACKETED_HOST_RE = re.compile(r"^\[([^\]]+)\](?::([0-9]+))?$")
_DIGITS_RE = re.compile(r"^[0-9]+$")


def hash_password(password: str) -> str:
    """Hash a password using stdlib scrypt into `scrypt$<salt_hex>$<hash_hex>`."""
    if not isinstance(password, str) or not password:
        raise ValueError("密码不能为空")
    salt = secrets.token_bytes(16)
    dk = hashlib.scrypt(
        password.encode("utf-8"),
        salt=salt,
        n=SCRYPT_N,
        r=SCRYPT_R,
        p=SCRYPT_P,
        maxmem=SCRYPT_MAXMEM,
        dklen=SCRYPT_DKLEN,
    )
    return f"scrypt${salt.hex()}${dk.hex()}"


def verify_password(plain: str, configured: str) -> bool:
    """Verify plaintext password against either plaintext or `scrypt$<salt>$<hash>`."""
    if not isinstance(plain, str) or not isinstance(configured, str) or not configured:
        return False
    if configured.startswith("scrypt$"):
        parts = configured.split("$")
        if len(parts) != 3:
            return False
        _, salt_hex, hash_hex = parts
        try:
            salt = bytes.fromhex(salt_hex)
            expected = bytes.fromhex(hash_hex)
        except ValueError:
            return False
        if not salt or not expected:
            return False
        dk = hashlib.scrypt(
            plain.encode("utf-8"),
            salt=salt,
            n=SCRYPT_N,
            r=SCRYPT_R,
            p=SCRYPT_P,
            maxmem=SCRYPT_MAXMEM,
            dklen=len(expected),
        )
        return hmac.compare_digest(dk, expected)
    return hmac.compare_digest(plain.encode("utf-8"), configured.encode("utf-8"))


def hash_session_token(token: str) -> str:
    """Hash a raw session token with SHA-256 before storing in SQLite."""
    return hashlib.sha256(token.encode("utf-8")).hexdigest()


def load_or_create_cred_key(key_path: str | Path) -> bytes:
    """Load a 32-byte key from key_path, or atomically create one (mode 0o600) if missing."""
    raw_path = str(key_path).strip() if isinstance(key_path, str) else str(key_path)
    if not raw_path:
        raise ValueError("cred_key path must not be empty")
    path = Path(raw_path).expanduser()

    try:
        raw = path.read_text(encoding="utf-8").strip()
    except FileNotFoundError:
        raw = ""

    if len(raw) == 64:
        try:
            existing = bytes.fromhex(raw)
        except ValueError:
            existing = b""
        if len(existing) == 32:
            return existing

    key = secrets.token_bytes(32)
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(
        prefix=f".{path.name}.",
        suffix=".tmp",
        dir=str(path.parent),
    )
    fd_closed = False
    try:
        if hasattr(os, "fchmod"):
            os.fchmod(fd, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fd_closed = True
            fh.write(key.hex() + "\n")
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp_name, path)
    except BaseException:
        if not fd_closed:
            try:
                os.close(fd)
            except OSError:
                pass
        try:
            os.unlink(tmp_name)
        except OSError:
            pass
        raise
    return key


def credential_version(configured_password: str, key: bytes) -> str:
    """Derive a memory-hard, externally-keyed 32-hex fingerprint binding sessions to the credential."""
    if not isinstance(configured_password, str) or not configured_password:
        return ""
    if not isinstance(key, (bytes, bytearray)) or not key:
        raise ValueError("cred_key must be non-empty bytes")
    return hashlib.scrypt(
        configured_password.encode("utf-8"),
        salt=b"cdt-web-cred-v2:" + bytes(key),
        n=SCRYPT_N,
        r=SCRYPT_R,
        p=SCRYPT_P,
        maxmem=SCRYPT_MAXMEM,
        dklen=16,
    ).hex()


def is_loopback_ip(ip_str: str) -> bool:
    """Return True if ip_str is a valid loopback IPv4/IPv6 (including ::ffff:127.0.0.1)."""
    if not isinstance(ip_str, str) or not ip_str.strip():
        return False
    raw = ip_str.strip()
    if raw.startswith("[") and raw.endswith("]"):
        raw = raw[1:-1]
    try:
        ip = ipaddress.ip_address(raw)
    except ValueError:
        return False
    if isinstance(ip, ipaddress.IPv6Address) and ip.ipv4_mapped is not None:
        return ip.ipv4_mapped.is_loopback
    return ip.is_loopback


def _canonical_ip(ip_str: str) -> Optional[str]:
    if not isinstance(ip_str, str) or not ip_str.strip():
        return None
    raw = ip_str.strip()
    if raw.startswith("[") and raw.endswith("]"):
        raw = raw[1:-1]
    try:
        ip = ipaddress.ip_address(raw)
    except ValueError:
        return None
    if isinstance(ip, ipaddress.IPv6Address) and ip.ipv4_mapped is not None:
        return str(ip.ipv4_mapped)
    return str(ip)


def normalize_host(raw: str) -> Optional[tuple[str, Optional[int]]]:
    """Parse and canonicalize a Host header or trusted_hosts entry into (host, port)."""
    if not isinstance(raw, str) or not raw:
        return None
    if any(
        ch.isspace() or ord(ch) < 0x20 or ord(ch) == 0x7F or ch in "/@\\?#"
        for ch in raw
    ):
        return None

    if raw.startswith("["):
        match = _BRACKETED_HOST_RE.fullmatch(raw)
        if not match:
            return None
        inner_host, port_raw = match.group(1), match.group(2)
        port: Optional[int] = None
        if port_raw is not None:
            port = int(port_raw)
            if port < 1 or port > 65535:
                return None
        try:
            ip = ipaddress.ip_address(inner_host)
        except ValueError:
            return None
        if not isinstance(ip, ipaddress.IPv6Address):
            return None
        return f"[{ip.compressed}]", port

    if raw.count(":") > 1:
        return None

    host_part, sep, port_raw = raw.partition(":")
    if not host_part:
        return None
    port = None
    if sep:
        if not _DIGITS_RE.fullmatch(port_raw):
            return None
        port = int(port_raw)
        if port < 1 or port > 65535:
            return None

    # Canonicalize IPv4 literals; lowercase domain names.
    try:
        ip4 = ipaddress.ip_address(host_part)
        if isinstance(ip4, ipaddress.IPv4Address):
            return str(ip4), port
        return None
    except ValueError:
        pass

    lowered = host_part.lower().rstrip(".")
    if not lowered or ".." in lowered:
        return None
    return lowered, port


def is_allowed_host(host_header: str, trusted_hosts: Sequence[str] = ()) -> bool:
    """Allow loopback hosts plus exact case-insensitive matches against trusted_hosts."""
    parsed = normalize_host(host_header)
    if parsed is None:
        return False
    req_host, req_port = parsed
    if req_host in ("127.0.0.1", "localhost", "[::1]"):
        return True
    for candidate in trusted_hosts:
        parsed_th = normalize_host(candidate)
        if parsed_th is None:
            continue
        th_host, th_port = parsed_th
        if req_host != th_host:
            continue
        if th_port is None or req_port == th_port:
            return True
    return False


def is_trusted_proxy_peer(peer_ip: str, trust_proxy: bool) -> bool:
    """Only trust proxy headers when trust_proxy=True AND TCP peer is loopback."""
    return bool(trust_proxy) and is_loopback_ip(peer_ip)


def _get_header_values(headers: Mapping[str, Any], name: str) -> list[str]:
    get_all = getattr(headers, "get_all", None)
    if callable(get_all):
        vals = get_all(name) or []
        return [str(v) for v in vals if v is not None]
    for k, v in headers.items():
        if str(k).lower() == name.lower() and v is not None:
            return [str(v)]
    return []


def _get_header(headers: Mapping[str, Any], name: str) -> str:
    vals = _get_header_values(headers, name)
    return vals[0] if vals else ""


def extract_client_ip(
    peer_ip: str,
    headers: Mapping[str, Any],
    *,
    trust_proxy: bool = False,
) -> str:
    """Extract real client IP for rate limiting, trusting X-Forwarded-For only from loopback proxy."""
    fallback = _canonical_ip(peer_ip) or str(peer_ip or "")
    if not is_trusted_proxy_peer(peer_ip, trust_proxy):
        return fallback

    xff_headers = _get_header_values(headers, "X-Forwarded-For")
    if not xff_headers:
        return fallback

    parsed_ips: list[str] = []
    for raw_hdr in xff_headers:
        for part in raw_hdr.split(","):
            canon = _canonical_ip(part)
            if canon is not None:
                parsed_ips.append(canon)
    if not parsed_ips:
        return fallback

    # Rightmost non-loopback IP prevents client-side XFF spoofing while supporting local proxy hops.
    for ip_str in reversed(parsed_ips):
        if not is_loopback_ip(ip_str):
            return ip_str
    return parsed_ips[-1]


def is_https_request(
    peer_ip: str,
    headers: Mapping[str, Any],
    *,
    trust_proxy: bool = False,
) -> bool:
    """Return True when X-Forwarded-Proto is https from a trusted loopback proxy."""
    if not is_trusted_proxy_peer(peer_ip, trust_proxy):
        return False
    proto = _get_header(headers, "X-Forwarded-Proto")
    if not proto:
        return False
    first = proto.split(",", 1)[0].strip().lower()
    return first == "https"


def build_session_cookie(token: str, max_age: int, *, secure: bool = False) -> str:
    cookie = (
        f"{SESSION_COOKIE_NAME}={token}; HttpOnly; SameSite=Lax; "
        f"Path=/; Max-Age={max(0, int(max_age))}"
    )
    if secure:
        cookie += "; Secure"
    return cookie


def build_clear_session_cookie(*, secure: bool = False) -> str:
    cookie = f"{SESSION_COOKIE_NAME}=; HttpOnly; SameSite=Lax; Path=/; Max-Age=0"
    if secure:
        cookie += "; Secure"
    return cookie


def parse_session_cookie(
    cookie_header: Optional[str],
    name: str = SESSION_COOKIE_NAME,
) -> Optional[str]:
    if not isinstance(cookie_header, str) or not cookie_header:
        return None
    for chunk in cookie_header.split(";"):
        part = chunk.strip()
        if not part or "=" not in part:
            continue
        k, v = part.split("=", 1)
        if k.strip() == name:
            val = v.strip()
            if len(val) >= 2 and val[0] == '"' and val[-1] == '"':
                val = val[1:-1]
            return val or None
    return None


def _origin_matches_host(url_str: str, host_header: str) -> bool:
    if not isinstance(url_str, str) or not url_str.strip():
        return False
    try:
        parsed = urlsplit(url_str.strip())
    except ValueError:
        return False
    scheme = (parsed.scheme or "").lower()
    if scheme not in ("http", "https") or not parsed.netloc:
        return False
    if parsed.username is not None or parsed.password is not None:
        return False

    orig_norm = normalize_host(parsed.netloc)
    req_norm = normalize_host(host_header)
    if orig_norm is None or req_norm is None:
        return False

    orig_host, orig_port = orig_norm
    req_host, req_port = req_norm
    if orig_host != req_host:
        return False

    default_port = 443 if scheme == "https" else 80
    orig_eff_port = orig_port if orig_port is not None else default_port
    if req_port is not None:
        return orig_eff_port == req_port
    return orig_port is None or orig_port == default_port


def check_csrf(
    method: str,
    headers: Mapping[str, Any],
    host_header: str,
) -> tuple[bool, str]:
    """Validate CSRF protections on mutating HTTP methods."""
    if str(method).upper() not in _MUTATING_METHODS:
        return True, ""

    xrw = _get_header(headers, "X-Requested-With").strip().lower()
    if xrw != "fetch":
        return False, "缺少有效的 X-Requested-With 请求头"

    origin_vals = _get_header_values(headers, "Origin")
    if origin_vals:
        if len(origin_vals) != 1:
            return False, "Origin 请求头无效"
        origin = origin_vals[0].strip()
        if origin.lower() == "null" or not _origin_matches_host(origin, host_header):
            return False, "Origin 与当前站点不匹配"
        return True, ""

    referer_vals = _get_header_values(headers, "Referer")
    if referer_vals:
        if len(referer_vals) != 1:
            return False, "Referer 请求头无效"
        referer = referer_vals[0].strip()
        if not _origin_matches_host(referer, host_header):
            return False, "Referer 与当前站点不匹配"
        return True, ""

    return False, "缺少 Origin 或 Referer 请求头"


class LoginRateLimiter:
    """Thread-safe per-IP, global sliding-window, and concurrency brute-force limiter."""

    def __init__(
        self,
        *,
        ip_max_failures: int = 5,
        ip_window_sec: float = 600.0,
        ip_lockout_sec: float = 600.0,
        global_max_failures: int = 30,
        global_window_sec: float = 60.0,
        global_lockout_sec: float = 60.0,
        max_concurrent: int = 2,
        time_fn: Callable[[], float] = time.monotonic,
    ) -> None:
        self._ip_max_failures = max(1, int(ip_max_failures))
        self._ip_window_sec = float(ip_window_sec)
        self._ip_lockout_sec = float(ip_lockout_sec)
        self._global_max_failures = max(1, int(global_max_failures))
        self._global_window_sec = float(global_window_sec)
        self._global_lockout_sec = float(global_lockout_sec)
        self._max_concurrent = max(1, int(max_concurrent))
        self._time = time_fn
        self._lock = threading.Lock()
        self._ip_failures: dict[str, deque[float]] = {}
        self._ip_locked_until: dict[str, float] = {}
        self._global_failures: deque[float] = deque()
        self._global_locked_until: float = 0.0
        self._inflight_total: int = 0
        self._inflight_by_ip: dict[str, int] = {}

    def _prune_locked(self, now: float) -> None:
        while self._global_failures and now - self._global_failures[0] > self._global_window_sec:
            self._global_failures.popleft()
        if self._global_locked_until <= now:
            self._global_locked_until = 0.0
        if len(self._ip_locked_until) > 1024:
            expired = [ip for ip, until in self._ip_locked_until.items() if until <= now]
            for ip in expired:
                self._ip_locked_until.pop(ip, None)
        if len(self._ip_failures) > 1024:
            stale = [
                ip for ip, dq in self._ip_failures.items()
                if not dq or now - dq[-1] > self._ip_window_sec
            ]
            for ip in stale:
                self._ip_failures.pop(ip, None)

    def _prune_ip_locked(self, ip: str, now: float) -> Optional[deque[float]]:
        ip_until = self._ip_locked_until.get(ip, 0.0)
        if ip_until and ip_until <= now:
            self._ip_locked_until.pop(ip, None)
        dq = self._ip_failures.get(ip)
        if dq is not None:
            while dq and now - dq[0] > self._ip_window_sec:
                dq.popleft()
            if not dq:
                self._ip_failures.pop(ip, None)
                return None
        return dq

    def _lockout_remaining_locked(self, ip: str, now: float) -> float:
        remaining = 0.0
        if self._global_locked_until > now:
            remaining = max(remaining, self._global_locked_until - now)
        ip_until = self._ip_locked_until.get(ip, 0.0)
        if ip_until > now:
            remaining = max(remaining, ip_until - now)
        elif ip in self._ip_locked_until:
            self._ip_locked_until.pop(ip, None)
        return remaining

    def _record_failure_locked(self, ip: str, now: float) -> Optional[int]:
        self._prune_locked(now)
        dq = self._ip_failures.setdefault(ip, deque())
        while dq and now - dq[0] > self._ip_window_sec:
            dq.popleft()
        dq.append(now)

        self._global_failures.append(now)

        remaining = 0.0
        if len(dq) >= self._ip_max_failures:
            self._ip_locked_until[ip] = now + self._ip_lockout_sec
            dq.clear()
            remaining = max(remaining, self._ip_lockout_sec)

        if len(self._global_failures) >= self._global_max_failures:
            self._global_locked_until = max(
                self._global_locked_until, now + self._global_lockout_sec
            )
            self._global_failures.clear()
            remaining = max(remaining, self._global_locked_until - now)

        if remaining > 0.0:
            return max(1, int(math.ceil(remaining)))
        return None

    def reserve(self, client_ip: str) -> tuple[bool, int]:
        """Atomically reserve an in-flight password verification slot before running scrypt."""
        now = self._time()
        with self._lock:
            self._prune_locked(now)
            ip_dq = self._prune_ip_locked(client_ip, now)

            remaining = self._lockout_remaining_locked(client_ip, now)
            if remaining > 0.0:
                return False, max(1, int(math.ceil(remaining)))

            if self._inflight_total >= self._max_concurrent:
                return False, 2

            ip_failures = len(ip_dq) if ip_dq is not None else 0
            ip_inflight = self._inflight_by_ip.get(client_ip, 0)
            if ip_failures + ip_inflight >= self._ip_max_failures:
                return False, 2

            if len(self._global_failures) + self._inflight_total >= self._global_max_failures:
                return False, 2

            self._inflight_total += 1
            self._inflight_by_ip[client_ip] = ip_inflight + 1
            return True, 0

    def finish(self, client_ip: str, *, success: bool) -> None:
        """Release a reserved verification slot and record login outcome."""
        now = self._time()
        with self._lock:
            self._inflight_total = max(0, self._inflight_total - 1)
            cur = self._inflight_by_ip.get(client_ip, 0)
            if cur <= 1:
                self._inflight_by_ip.pop(client_ip, None)
            else:
                self._inflight_by_ip[client_ip] = cur - 1

            if success:
                self._ip_failures.pop(client_ip, None)
                self._ip_locked_until.pop(client_ip, None)
            else:
                self._record_failure_locked(client_ip, now)

    def check(self, ip: str) -> Optional[int]:
        """Return retry_after_sec if locked out, otherwise None."""
        now = self._time()
        with self._lock:
            remaining = self._lockout_remaining_locked(ip, now)
            if remaining > 0.0:
                return max(1, int(math.ceil(remaining)))
            return None

    def record_failure(self, ip: str) -> Optional[int]:
        """Record a failed login attempt; returns retry_after_sec if lockout triggered."""
        now = self._time()
        with self._lock:
            return self._record_failure_locked(ip, now)

    def record_success(self, ip: str) -> None:
        with self._lock:
            self._ip_failures.pop(ip, None)
            self._ip_locked_until.pop(ip, None)

    def clear(self, ip: str) -> None:
        self.record_success(ip)


class SessionManager:
    """SQLite-backed Web UI session manager wrapping StateStore."""

    TOUCH_INTERVAL_SEC = 60.0

    def __init__(
        self,
        store: Any,
        *,
        ttl_hours: int = 168,
        cred_version: str = "",
        time_fn: Callable[[], float] = time.time,
    ) -> None:
        self._store = store
        self._ttl_sec = max(60, int(ttl_hours) * 3600)
        self._cred_version = str(cred_version or "")
        self._time = time_fn
        if self._cred_version:
            self._store.delete_web_sessions_except_version(self._cred_version)

    @property
    def ttl_sec(self) -> int:
        return self._ttl_sec

    @property
    def cred_version(self) -> str:
        return self._cred_version

    def create_session(self, *, ip: str = "", ua: str = "") -> str:
        token = secrets.token_urlsafe(32)
        token_hash = hash_session_token(token)
        now = float(self._time())
        expires_at = now + self._ttl_sec
        safe_ip = str(ip or "")[:64]
        safe_ua = str(ua or "")[:200]
        self._store.create_web_session(
            token_hash,
            now,
            expires_at,
            ip=safe_ip,
            ua=safe_ua,
            cred_version=self._cred_version,
        )
        return token

    def verify_session(self, token: Optional[str]) -> Optional[dict[str, Any]]:
        if not isinstance(token, str) or not token:
            return None
        token_hash = hash_session_token(token)
        session = self._store.get_web_session(token_hash)
        if not session:
            return None
        session_cred_version = str(session.get("cred_version", "") or "")
        if not hmac.compare_digest(session_cred_version, self._cred_version):
            self._store.delete_web_session(token_hash)
            return None
        now = float(self._time())
        expires_at = float(session.get("expires_at", 0.0))
        if expires_at <= now:
            self._store.delete_web_session(token_hash)
            return None
        last_seen_at = float(session.get("last_seen_at", 0.0))
        if now - last_seen_at >= self.TOUCH_INTERVAL_SEC:
            self._store.touch_web_session(token_hash, now)
        return session

    def logout(self, token: Optional[str]) -> None:
        if not isinstance(token, str) or not token:
            return
        self._store.delete_web_session(hash_session_token(token))

    def logout_all(self) -> int:
        return int(self._store.delete_all_web_sessions() or 0)

    def cleanup(self) -> int:
        return int(self._store.cleanup_web_sessions(float(self._time())) or 0)
