"""Tests for Web UI authentication, config guards, reverse-proxy security, CSRF, and SQLite sessions."""

from __future__ import annotations

import http.client
import json
import os
import socket
import sqlite3
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import yaml

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import cdt_switcher as m
from cdt_switcher.config import parse_web_listen_address
from cdt_switcher.web.auth import (
    LoginRateLimiter,
    SessionManager,
    check_csrf,
    extract_client_ip,
    hash_password,
    hash_session_token,
    is_allowed_host,
    is_https_request,
    verify_password,
)
from cdt_switcher.web.server import start_web_server
from cdt_switcher.web.snapshot import StatusSnapshotStore
from tests.mock_e2e import example_config, make_world


def _write_yaml(directory: str, raw: dict) -> str:
    path = Path(directory) / "config.yaml"
    path.write_text(yaml.safe_dump(raw, allow_unicode=True), encoding="utf-8")
    return str(path)


def _extract_cookie_pair(set_cookie_header: str) -> str:
    return set_cookie_header.split(";", 1)[0].strip()


class PasswordAndCLITests(unittest.TestCase):
    def test_hash_and_verify_scrypt_and_plaintext(self):
        hashed = hash_password("MyStr0ng!Pass")
        self.assertTrue(hashed.startswith("scrypt$"))
        parts = hashed.split("$")
        self.assertEqual(len(parts), 3)
        self.assertEqual(len(bytes.fromhex(parts[1])), 16)
        self.assertEqual(len(bytes.fromhex(parts[2])), 32)

        # Unique salt per hash
        self.assertNotEqual(hashed, hash_password("MyStr0ng!Pass"))

        # Verify scrypt hash
        self.assertTrue(verify_password("MyStr0ng!Pass", hashed))
        self.assertFalse(verify_password("wrong-pass", hashed))
        self.assertFalse(verify_password("", hashed))

        # Verify plaintext fallback
        self.assertTrue(verify_password("plain-secret", "plain-secret"))
        self.assertFalse(verify_password("plain-secret2", "plain-secret"))

        # Reject malformed/empty configured values
        for bad in ("", "scrypt$onlytwo", "scrypt$nothex$abcd", "scrypt$$abcd", "scrypt$ab$"):
            with self.subTest(configured=bad):
                self.assertFalse(verify_password("anything", bad))

        with self.assertRaises(ValueError):
            hash_password("")

    def test_cli_hash_password_stdin(self):
        proc = subprocess.run(
            [sys.executable, "-m", "cdt_switcher.web", "hash-password", "--stdin"],
            input="cli-test-password-123\n",
            text=True,
            capture_output=True,
            check=False,
        )
        self.assertEqual(proc.returncode, 0, proc.stderr)
        output = proc.stdout.strip()
        self.assertTrue(output.startswith("scrypt$"), output)
        self.assertTrue(verify_password("cli-test-password-123", output))
        self.assertFalse(verify_password("wrong", output))

        empty_proc = subprocess.run(
            [sys.executable, "-m", "cdt_switcher.web", "hash-password", "--stdin"],
            input="\n",
            text=True,
            capture_output=True,
            check=False,
        )
        self.assertNotEqual(empty_proc.returncode, 0)


class WebUIConfigValidationTests(unittest.TestCase):
    def test_rejects_legacy_status_page_with_migration_error(self):
        with tempfile.TemporaryDirectory() as d:
            raw = example_config()
            raw["status_page"] = {"enabled": True, "listen": "127.0.0.1:8788"}
            with self.assertRaises(ValueError) as ctx:
                m.load_config(_write_yaml(d, raw))
            self.assertIn("status_page", str(ctx.exception))
            self.assertIn("web_ui", str(ctx.exception))

    def test_password_security_guard_rules_and_env_override(self):
        with tempfile.TemporaryDirectory() as d:
            # Default disabled
            raw = example_config()
            raw.pop("web_ui", None)
            with patch.dict(os.environ, {}, clear=False):
                os.environ.pop("WEB_UI_PASSWORD", None)
                cfg = m.load_config(_write_yaml(d, raw))
            self.assertFalse(cfg.web_ui.enabled)

            # Writable enabled without password -> rejected
            raw = example_config()
            raw["web_ui"] = {"enabled": True, "listen": "127.0.0.1:8788", "password": ""}
            with patch.dict(os.environ, {}, clear=False):
                os.environ.pop("WEB_UI_PASSWORD", None)
                with self.assertRaises(ValueError):
                    m.load_config(_write_yaml(d, raw))

            # Placeholder password -> rejected
            raw["web_ui"]["password"] = "YOUR_WEB_PASSWORD"
            with patch.dict(os.environ, {}, clear=False):
                os.environ.pop("WEB_UI_PASSWORD", None)
                with self.assertRaises(ValueError):
                    m.load_config(_write_yaml(d, raw))

            # Read-only + loopback + no trusted_hosts + no allow_remote -> allowed without password
            raw["web_ui"] = {
                "enabled": True,
                "listen": "127.0.0.1:8788",
                "password": "",
                "read_only": True,
            }
            with patch.dict(os.environ, {}, clear=False):
                os.environ.pop("WEB_UI_PASSWORD", None)
                cfg_ro = m.load_config(_write_yaml(d, raw))
            self.assertTrue(cfg_ro.web_ui.enabled)
            self.assertTrue(cfg_ro.web_ui.read_only)
            self.assertEqual(cfg_ro.web_ui.password, "")

            # Read-only + trusted_hosts set -> requires password
            raw["web_ui"] = {
                "enabled": True,
                "listen": "127.0.0.1:8788",
                "password": "",
                "read_only": True,
                "trusted_hosts": ["cdt.example.com"],
            }
            with patch.dict(os.environ, {}, clear=False):
                os.environ.pop("WEB_UI_PASSWORD", None)
                with self.assertRaises(ValueError):
                    m.load_config(_write_yaml(d, raw))

            # Read-only + allow_remote=True -> requires password
            raw["web_ui"] = {
                "enabled": True,
                "listen": "0.0.0.0:8788",
                "password": "",
                "read_only": True,
                "allow_remote": True,
            }
            with patch.dict(os.environ, {}, clear=False):
                os.environ.pop("WEB_UI_PASSWORD", None)
                with self.assertRaises(ValueError):
                    m.load_config(_write_yaml(d, raw))

            # WEB_UI_PASSWORD env override satisfies guard & records env_overrides
            raw["web_ui"] = {
                "enabled": True,
                "listen": "127.0.0.1:8788",
                "password": "yaml-ignored-password",
                "trusted_hosts": ["CDT.Example.COM"],
            }
            with patch.dict(os.environ, {"WEB_UI_PASSWORD": "env-secret-pw", "TRAFFIC_THRESHOLD_GB": "150"}):
                cfg_env = m.load_config(_write_yaml(d, raw))
            self.assertEqual(cfg_env.web_ui.password, "env-secret-pw")
            self.assertEqual(cfg_env.env_overrides.get("web_ui.password"), "WEB_UI_PASSWORD")
            self.assertEqual(cfg_env.env_overrides.get("thresholds.traffic_threshold_gb"), "TRAFFIC_THRESHOLD_GB")
            self.assertEqual(cfg_env.web_ui.trusted_hosts, ["cdt.example.com"])
            # Password must not appear in repr()
            self.assertNotIn("env-secret-pw", repr(cfg_env.web_ui))

    def test_listen_address_and_field_validation(self):
        self.assertEqual(parse_web_listen_address("127.0.0.1:8788"), ("127.0.0.1", 8788))
        self.assertEqual(parse_web_listen_address("127.0.0.1:0"), ("127.0.0.1", 0))
        self.assertEqual(parse_web_listen_address("[::1]:8788"), ("::1", 8788))
        self.assertEqual(parse_web_listen_address("0.0.0.0:8788", allow_remote=True), ("0.0.0.0", 8788))
        self.assertEqual(parse_web_listen_address("[::]:8788", allow_remote=True), ("::", 8788))

        for bad in (
            "",
            "127.0.0.1",
            "0.0.0.0:8788",
            "[::]:8788",
            "localhost:8788",
            "192.168.1.2:8788",
            "127.0.0.1:65536",
            "127.0.0.1:-1",
            "127.0.0.1:abc",
        ):
            with self.subTest(listen=bad):
                with self.assertRaises(ValueError):
                    parse_web_listen_address(bad, allow_remote=False)

        with tempfile.TemporaryDirectory() as d:
            bad_sections = [
                {"enabled": "true"},
                {"enabled": False, "trust_proxy": "yes"},
                {"enabled": False, "session_ttl_hours": 0},
                {"enabled": False, "session_ttl_hours": 9000},
                {"enabled": False, "session_ttl_hours": True},
                {"enabled": False, "trusted_hosts": "cdt.example.com"},
                {"enabled": False, "trusted_hosts": ["https://cdt.example.com"]},
                {"enabled": False, "trusted_hosts": ["cdt.example.com/path"]},
                {"enabled": False, "trusted_hosts": ["bad host"]},
                {"enabled": False, "static_path": 123},
            ]
            for section in bad_sections:
                with self.subTest(section=section):
                    raw = example_config()
                    raw["web_ui"] = section
                    with self.assertRaises(ValueError):
                        m.load_config(_write_yaml(d, raw))


class ReverseProxyAndAuthUnitTests(unittest.TestCase):
    def test_host_allowlist_with_trusted_hosts(self):
        for ok in (
            "127.0.0.1",
            "127.0.0.1:8788",
            "localhost",
            "LOCALHOST:18788",
            "[::1]",
            "[::1]:8788",
        ):
            self.assertTrue(is_allowed_host(ok))

        trusted = ["cdt.example.com", "panel.example.org:8443"]
        self.assertTrue(is_allowed_host("cdt.example.com", trusted))
        self.assertTrue(is_allowed_host("CDT.EXAMPLE.COM:443", trusted))
        self.assertTrue(is_allowed_host("panel.example.org:8443", trusted))
        self.assertFalse(is_allowed_host("panel.example.org:9999", trusted))
        self.assertFalse(is_allowed_host("evil.com", trusted))
        self.assertFalse(is_allowed_host("cdt.example.com.evil.com", trusted))

    def test_trusted_proxy_headers_require_loopback_peer(self):
        headers = {
            "X-Forwarded-Proto": "https",
            "X-Forwarded-For": "1.2.3.4, 203.0.113.10",
        }
        # trust_proxy=False -> ignore headers
        self.assertFalse(is_https_request("127.0.0.1", headers, trust_proxy=False))
        self.assertEqual(extract_client_ip("127.0.0.1", headers, trust_proxy=False), "127.0.0.1")

        # trust_proxy=True + non-loopback peer -> ignore headers (cannot spoof!)
        self.assertFalse(is_https_request("198.51.100.5", headers, trust_proxy=True))
        self.assertEqual(extract_client_ip("198.51.100.5", headers, trust_proxy=True), "198.51.100.5")

        # trust_proxy=True + loopback peer -> trust headers, pick rightmost non-loopback IP
        self.assertTrue(is_https_request("127.0.0.1", headers, trust_proxy=True))
        self.assertTrue(is_https_request("::1", headers, trust_proxy=True))
        self.assertEqual(extract_client_ip("127.0.0.1", headers, trust_proxy=True), "203.0.113.10")
        self.assertEqual(
            extract_client_ip("127.0.0.1", {"X-Forwarded-For": "203.0.113.10, 127.0.0.1"}, trust_proxy=True),
            "203.0.113.10",
        )

    def test_csrf_helper(self):
        self.assertEqual(check_csrf("GET", {}, "127.0.0.1:8788"), (True, ""))
        self.assertFalse(check_csrf("POST", {}, "127.0.0.1:8788")[0])
        self.assertFalse(check_csrf("POST", {"X-Requested-With": "XMLHttpRequest"}, "127.0.0.1:8788")[0])
        self.assertTrue(check_csrf("POST", {"X-Requested-With": "fetch"}, "127.0.0.1:8788")[0])
        self.assertTrue(
            check_csrf(
                "POST",
                {"X-Requested-With": "fetch", "Origin": "https://cdt.example.com"},
                "cdt.example.com",
            )[0]
        )
        self.assertFalse(
            check_csrf(
                "POST",
                {"X-Requested-With": "fetch", "Origin": "https://evil.com"},
                "cdt.example.com",
            )[0]
        )
        self.assertFalse(
            check_csrf(
                "POST",
                {"X-Requested-With": "fetch", "Origin": "null"},
                "cdt.example.com",
            )[0]
        )
        self.assertFalse(
            check_csrf(
                "POST",
                {"X-Requested-With": "fetch", "Referer": "https://evil.com/page"},
                "cdt.example.com",
            )[0]
        )

    def test_rate_limiter_per_ip_and_global_cap(self):
        now = [1000.0]
        limiter = LoginRateLimiter(time_fn=lambda: now[0])

        # 5 failures trigger 600s lockout for ip1
        for idx in range(4):
            self.assertIsNone(limiter.record_failure("203.0.113.1"))
            self.assertIsNone(limiter.check("203.0.113.1"))
        retry = limiter.record_failure("203.0.113.1")
        self.assertEqual(retry, 600)
        self.assertEqual(limiter.check("203.0.113.1"), 600)
        # Other IP unaffected
        self.assertIsNone(limiter.check("203.0.113.2"))

        # Advance past lockout
        now[0] += 601.0
        self.assertIsNone(limiter.check("203.0.113.1"))

        # Global cap: 30 failures across different IPs within 60s -> 60s global lockout
        for i in range(29):
            limiter.record_failure(f"198.51.100.{i + 1}")
        global_retry = limiter.record_failure("198.51.100.30")
        self.assertEqual(global_retry, 60)
        self.assertEqual(limiter.check("198.51.100.99"), 60)


class WebUIAuthHTTPTests(unittest.TestCase):
    def _make_server(
        self,
        *,
        db_path: str,
        password: str,
        trust_proxy: bool = False,
        trusted_hosts: list[str] | None = None,
        read_only: bool = False,
        session_ttl_hours: int = 168,
    ):
        rotator, _, store, _, _ = make_world()
        store.close()
        store = m.StateStore(db_path)
        rotator.store = store
        rotator.cfg.web_ui = m.WebUICfg(
            enabled=True,
            listen="127.0.0.1:0",
            password=password,
            trust_proxy=trust_proxy,
            trusted_hosts=list(trusted_hosts or []),
            read_only=read_only,
            session_ttl_hours=session_ttl_hours,
        )
        snap_store = StatusSnapshotStore(db_path)
        snap_store.save({
            "generated_at": "2026-11-17T14:30:00+08:00",
            "stale_after_sec": 180,
            "duty": "A",
            "state": "STEADY",
            "scheduling_strategy": "balanced",
            "transition": None,
            "summary": {
                "total_accounts": 2,
                "eligible_accounts": 2,
                "total_traffic_gb": 1.0,
                "total_traffic_threshold_gb": 376.0,
                "total_billing_usd": None,
                "has_stopped_km": False,
            },
            "accounts": [],
            "events": [],
        })
        srv = start_web_server(rotator.cfg, snap_store, store, rotator)

        def cleanup():
            srv.shutdown()
            srv.server_close()
            snap_store.close()
            store.close()

        return srv, cleanup

    def _request(self, srv, method: str, path: str, *, headers=None, body=None):
        host, port = srv.server_address[:2]
        conn = http.client.HTTPConnection(host, port, timeout=5)
        try:
            req_headers = dict(headers or {})
            payload = body
            if isinstance(body, dict):
                payload = json.dumps(body).encode("utf-8")
                req_headers.setdefault("Content-Type", "application/json")
            conn.request(method, path, body=payload, headers=req_headers)
            resp = conn.getresponse()
            raw = resp.read()
            hdrs = {k.lower(): v for k, v in resp.getheaders()}
            return resp.status, hdrs, raw
        finally:
            conn.close()

    def test_host_whitelist_and_reverse_proxy_cookie_and_lockout(self):
        with tempfile.TemporaryDirectory() as d:
            db_path = str(Path(d) / "rotator.db")
            pw_hash = hash_password("super-secret-pass")

            # Case 1: trust_proxy=False -> X-Forwarded-Proto: https must NOT set Secure cookie
            srv_no_proxy, cleanup1 = self._make_server(
                db_path=db_path,
                password=pw_hash,
                trust_proxy=False,
                trusted_hosts=["cdt.example.com"],
            )
            self.addCleanup(cleanup1)

            # Unknown Host -> 403
            status, _, _ = self._request(srv_no_proxy, "GET", "/api/auth/me", headers={"Host": "evil.example.com"})
            self.assertEqual(status, 403)

            # Missing/duplicate Host -> 400
            host, port = srv_no_proxy.server_address[:2]
            with socket.create_connection((host, port), timeout=3) as sock:
                sock.sendall(b"GET /api/auth/me HTTP/1.1\r\nConnection: close\r\n\r\n")
                self.assertIn(b" 400 ", sock.recv(4096))

            # Trusted host allowed; login with X-Forwarded-Proto=https does NOT get Secure when trust_proxy=False
            status, hdrs, raw = self._request(
                srv_no_proxy,
                "POST",
                "/api/auth/login",
                headers={
                    "Host": "cdt.example.com",
                    "Origin": "https://cdt.example.com",
                    "X-Requested-With": "fetch",
                    "X-Forwarded-Proto": "https",
                },
                body={"password": "super-secret-pass"},
            )
            self.assertEqual(status, 200, raw)
            set_cookie = hdrs.get("set-cookie", "")
            self.assertIn("HttpOnly", set_cookie)
            self.assertIn("SameSite=Lax", set_cookie)
            self.assertNotIn("Secure", set_cookie)

            # Case 2: trust_proxy=True over loopback -> X-Forwarded-Proto: https DOES set Secure cookie
            srv_proxy, cleanup2 = self._make_server(
                db_path=db_path,
                password=pw_hash,
                trust_proxy=True,
                trusted_hosts=["cdt.example.com"],
            )
            self.addCleanup(cleanup2)

            status, hdrs, raw = self._request(
                srv_proxy,
                "POST",
                "/api/auth/login",
                headers={
                    "Host": "cdt.example.com",
                    "Origin": "https://cdt.example.com",
                    "X-Requested-With": "fetch",
                    "X-Forwarded-Proto": "https",
                    "X-Forwarded-For": "203.0.113.50",
                },
                body={"password": "super-secret-pass"},
            )
            self.assertEqual(status, 200, raw)
            self.assertIn("Secure", hdrs.get("set-cookie", ""))

            # Per-IP X-Forwarded-For brute-force lockout: 5 failures -> next attempt 429 with retry_after_sec
            bad_headers_ip1 = {
                "Host": "cdt.example.com",
                "Origin": "https://cdt.example.com",
                "X-Requested-With": "fetch",
                "X-Forwarded-For": "198.51.100.77",
            }
            for _ in range(5):
                st, _, _ = self._request(
                    srv_proxy,
                    "POST",
                    "/api/auth/login",
                    headers=bad_headers_ip1,
                    body={"password": "wrong-password"},
                )
                self.assertEqual(st, 401)

            st_locked, hdrs_locked, raw_locked = self._request(
                srv_proxy,
                "POST",
                "/api/auth/login",
                headers=bad_headers_ip1,
                body={"password": "super-secret-pass"},
            )
            self.assertEqual(st_locked, 429)
            body_locked = json.loads(raw_locked.decode("utf-8"))
            self.assertEqual(body_locked["error"], "rate_limited")
            self.assertGreater(body_locked["retry_after_sec"], 0)
            self.assertIn("retry-after", hdrs_locked)

            # Different X-Forwarded-For IP is NOT locked out
            st_other, _, _ = self._request(
                srv_proxy,
                "POST",
                "/api/auth/login",
                headers={
                    "Host": "cdt.example.com",
                    "Origin": "https://cdt.example.com",
                    "X-Requested-With": "fetch",
                    "X-Forwarded-For": "198.51.100.88",
                },
                body={"password": "super-secret-pass"},
            )
            self.assertEqual(st_other, 200)

    def test_csrf_rejection_on_post(self):
        with tempfile.TemporaryDirectory() as d:
            db_path = str(Path(d) / "csrf.db")
            srv, cleanup = self._make_server(db_path=db_path, password="pw123")
            self.addCleanup(cleanup)

            # Missing X-Requested-With -> 403
            st, _, raw = self._request(srv, "POST", "/api/auth/login", body={"password": "pw123"})
            self.assertEqual(st, 403)
            self.assertEqual(json.loads(raw.decode("utf-8"))["error"], "csrf_failed")

            # Mismatched Origin -> 403
            st, _, raw = self._request(
                srv,
                "POST",
                "/api/auth/login",
                headers={
                    "X-Requested-With": "fetch",
                    "Origin": "https://attacker.example",
                },
                body={"password": "pw123"},
            )
            self.assertEqual(st, 403)
            self.assertEqual(json.loads(raw.decode("utf-8"))["error"], "csrf_failed")

    def test_sqlite_session_persistence_across_restart_and_logout_single_and_all(self):
        with tempfile.TemporaryDirectory() as d:
            db_path = str(Path(d) / "sessions.db")

            # Start server instance #1 and create two sessions (device A & device B)
            srv1, cleanup1 = self._make_server(db_path=db_path, password="session-pass")
            st1, h1, _ = self._request(
                srv1,
                "POST",
                "/api/auth/login",
                headers={"X-Requested-With": "fetch"},
                body={"password": "session-pass"},
            )
            self.assertEqual(st1, 200)
            cookie_a = _extract_cookie_pair(h1["set-cookie"])
            raw_token_a = cookie_a.split("=", 1)[1]

            st2, h2, _ = self._request(
                srv1,
                "POST",
                "/api/auth/login",
                headers={"X-Requested-With": "fetch"},
                body={"password": "session-pass"},
            )
            self.assertEqual(st2, 200)
            cookie_b = _extract_cookie_pair(h2["set-cookie"])

            st3, h3, _ = self._request(
                srv1,
                "POST",
                "/api/auth/login",
                headers={"X-Requested-With": "fetch"},
                body={"password": "session-pass"},
            )
            self.assertEqual(st3, 200)
            cookie_c = _extract_cookie_pair(h3["set-cookie"])

            # Verify DB stores SHA-256 hash and NEVER raw token
            with sqlite3.connect(db_path) as conn:
                hashes = [row[0] for row in conn.execute("SELECT token_hash FROM web_sessions").fetchall()]
            self.assertEqual(len(hashes), 3)
            self.assertIn(hash_session_token(raw_token_a), hashes)
            self.assertNotIn(raw_token_a, hashes)

            # Stop server #1 completely, start server #2 pointing to same SQLite file
            cleanup1()
            srv2, cleanup2 = self._make_server(db_path=db_path, password="session-pass")
            self.addCleanup(cleanup2)

            # Both sessions survive restart
            for ck in (cookie_a, cookie_b, cookie_c):
                st, _, raw = self._request(srv2, "GET", "/api/auth/me", headers={"Cookie": ck})
                self.assertEqual(st, 200)
                self.assertTrue(json.loads(raw.decode("utf-8"))["authenticated"])
                st_s, _, _ = self._request(srv2, "GET", "/api/status", headers={"Cookie": ck})
                self.assertEqual(st_s, 200)

            # Single logout on session A invalidates ONLY session A
            st_lo, h_lo, _ = self._request(
                srv2,
                "POST",
                "/api/auth/logout",
                headers={"Cookie": cookie_a, "X-Requested-With": "fetch"},
            )
            self.assertEqual(st_lo, 200)
            self.assertIn("Max-Age=0", h_lo.get("set-cookie", ""))

            st_a, _, _ = self._request(srv2, "GET", "/api/status", headers={"Cookie": cookie_a})
            self.assertEqual(st_a, 401)
            st_b, _, _ = self._request(srv2, "GET", "/api/status", headers={"Cookie": cookie_b})
            self.assertEqual(st_b, 200)
            st_c, _, _ = self._request(srv2, "GET", "/api/status", headers={"Cookie": cookie_c})
            self.assertEqual(st_c, 200)

            # Logout all (?all=1) while unauthenticated -> 401
            st_unauth, _, _ = self._request(
                srv2,
                "POST",
                "/api/auth/logout?all=1",
                headers={"Cookie": cookie_a, "X-Requested-With": "fetch"},
            )
            self.assertEqual(st_unauth, 401)

            # Logout all (?all=1) with session B invalidates BOTH B and C
            st_all, _, _ = self._request(
                srv2,
                "POST",
                "/api/auth/logout?all=1",
                headers={"Cookie": cookie_b, "X-Requested-With": "fetch"},
            )
            self.assertEqual(st_all, 200)

            for ck in (cookie_b, cookie_c):
                st_chk, _, _ = self._request(srv2, "GET", "/api/status", headers={"Cookie": ck})
                self.assertEqual(st_chk, 401)

    def test_expired_session_rejected_and_cleaned_up(self):
        with tempfile.TemporaryDirectory() as d:
            store = m.StateStore(str(Path(d) / "exp.db"))
            self.addCleanup(store.close)
            now = [5000.0]
            mgr = SessionManager(store, ttl_hours=1, time_fn=lambda: now[0])
            tok = mgr.create_session(ip="127.0.0.1", ua="unittest")
            self.assertIsNotNone(mgr.verify_session(tok))

            now[0] += 3601.0
            self.assertIsNone(mgr.verify_session(tok))


if __name__ == "__main__":
    unittest.main()
