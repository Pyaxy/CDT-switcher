import http.client
import json
import socket
import time
import unittest
from http.server import ThreadingHTTPServer

from cdt_switcher.status.page import is_allowed_host, parse_listen_address, start_status_server


def _sample_snapshot():
    return {
        "generated_at": "2026-11-17T14:30:00+08:00",
        "stale_after_sec": 180,
        "duty": "A",
        "state": "TRANSITION",
        "transition": {"step": "T3", "from": "A", "to": "B"},
        "accounts": [
            {
                "key": "A",
                "name": "节点 A",
                "status": "RUNNING",
                "observed_at": "2026-11-17T14:29:55+08:00",
                "traffic_gb": 12.34,
                "traffic_updated_at": "2026-11-17T14:20:00+08:00",
                "traffic_stale": False,
                "traffic_threshold_gb": 188,
                "runtime_hours": 45.5,
                "runtime_limit_hours": 360,
                "billing": {
                    "amount": 1.25,
                    "currency": "USD",
                    "queried_at": "2026-11-17T14:00:00+08:00",
                    "error": None,
                },
                "eligibility_reasons": [],
            },
            {
                "key": "B",
                "name": "节点 B",
                "status": "STOPPED_SC",
                "observed_at": None,
                "traffic_gb": None,
                "traffic_updated_at": None,
                "traffic_stale": True,
                "traffic_threshold_gb": 188,
                "runtime_hours": 10.0,
                "runtime_limit_hours": 360,
                "billing": {
                    "amount": None,
                    "currency": "USD",
                    "queried_at": "2026-11-17T13:00:00+08:00",
                    "error": "bill query timeout",
                },
                "eligibility_reasons": ["流量快照过期", "观测时间未知"],
            },
        ],
        "events": [
            {
                "ts": "2026-11-17T14:29:50+08:00",
                "kind": "SWITCH_START",
                "message": "开始从 A 切换至 B",
            }
        ],
    }


class ListenValidationTests(unittest.TestCase):
    def test_valid_loopback_addresses(self):
        self.assertEqual(parse_listen_address("127.0.0.1:8788"), ("127.0.0.1", 8788))
        self.assertEqual(parse_listen_address("127.0.0.1:0"), ("127.0.0.1", 0))
        self.assertEqual(parse_listen_address("[::1]:8788"), ("::1", 8788))
        self.assertEqual(parse_listen_address("[::1]:0"), ("::1", 0))
        self.assertEqual(parse_listen_address("[0:0:0:0:0:0:0:1]:8788"), ("::1", 8788))

    def test_rejects_wildcard_nonloopback_and_malformed_addresses(self):
        invalid = [
            "",
            "   ",
            "127.0.0.1",
            ":8788",
            "*:8788",
            "0.0.0.0:8788",
            "::",
            "[::]:8788",
            "::1:8788",
            "localhost:8788",
            "example.com:8788",
            "127.0.0.2:8788",
            "192.168.1.10:8788",
            "10.0.0.1:8788",
            "[fe80::1]:8788",
            "[::ffff:127.0.0.1]:8788",
            "127.0.0.1:abc",
            "127.0.0.1:-1",
            "127.0.0.1:65536",
            " 127.0.0.1:8788",
            None,
        ]
        for addr in invalid:
            with self.subTest(addr=addr):
                with self.assertRaises(ValueError):
                    parse_listen_address(addr)  # type: ignore[arg-type]

        with self.assertRaises(ValueError):
            start_status_server("0.0.0.0:8788", _sample_snapshot)

    def test_host_header_allowlist(self):
        for ok_host in (
            "127.0.0.1",
            "127.0.0.1:8788",
            "localhost",
            "LOCALHOST:18788",
            "[::1]",
            "[::1]:8788",
        ):
            with self.subTest(host=ok_host):
                self.assertTrue(is_allowed_host(ok_host))

        for bad_host in (
            "",
            "evil.com",
            "evil.com:8788",
            "0.0.0.0:8788",
            "192.168.1.5:8788",
            "[::]:8788",
            "localhost.evil.com:8788",
            "127.0.0.1.nip.io:8788",
            "127.0.0.1@evil.com",
            "127.0.0.1:0",
            "127.0.0.1:70000",
            "127.0.0.1:abc",
            "::1",
            "127.0.0.1 /",
        ):
            with self.subTest(host=bad_host):
                self.assertFalse(is_allowed_host(bad_host))


class StatusServerHTTPTests(unittest.TestCase):
    def setUp(self):
        self.snapshot = _sample_snapshot()
        self.should_fail = False

        def load_snapshot():
            if self.should_fail:
                raise RuntimeError("secret-token-must-not-leak")
            return self.snapshot

        self.server = start_status_server("127.0.0.1:0", load_snapshot)
        self.assertIsInstance(self.server, ThreadingHTTPServer)
        self.addCleanup(self._close_server)

    def _close_server(self):
        self.server.shutdown()
        self.server.server_close()

    def _request(self, method, path, headers=None, body=None):
        host, port = self.server.server_address[:2]
        conn = http.client.HTTPConnection(host, port, timeout=3)
        try:
            conn.request(method, path, body=body, headers=headers or {})
            resp = conn.getresponse()
            raw = resp.read()
            return resp.status, dict(resp.getheaders()), raw
        finally:
            conn.close()

    def _assert_no_cors_and_has_security_headers(self, headers):
        lowered = {k.lower(): v for k, v in headers.items()}
        for key in lowered:
            self.assertFalse(key.startswith("access-control-"), f"unexpected CORS header: {key}")
        self.assertEqual(lowered.get("cache-control"), "no-store")
        self.assertEqual(lowered.get("x-content-type-options"), "nosniff")
        self.assertEqual(lowered.get("x-frame-options"), "DENY")
        self.assertEqual(lowered.get("referrer-policy"), "no-referrer")
        self.assertIn("default-src 'none'", lowered.get("content-security-policy", ""))

    def test_get_html_is_self_contained_and_safe(self):
        status, headers, raw = self._request("GET", "/")
        self.assertEqual(status, 200)
        self._assert_no_cors_and_has_security_headers(headers)
        lowered = {k.lower(): v for k, v in headers.items()}
        self.assertEqual(lowered.get("content-type"), "text/html; charset=utf-8")

        html = raw.decode("utf-8")
        self.assertIn("CDT-switcher 运行状态", html)
        self.assertIn("/api/status", html)
        self.assertIn("textContent", html)
        self.assertNotIn("http://", html)
        self.assertNotIn("https://", html)
        self.assertNotIn("innerHTML", html)
        self.assertNotIn("outerHTML", html)
        self.assertNotIn("insertAdjacentHTML", html)
        self.assertNotIn("document.write", html)

    def test_get_api_status_returns_snapshot_json(self):
        status, headers, raw = self._request("GET", "/api/status")
        self.assertEqual(status, 200)
        self._assert_no_cors_and_has_security_headers(headers)
        lowered = {k.lower(): v for k, v in headers.items()}
        self.assertEqual(lowered.get("content-type"), "application/json; charset=utf-8")

        payload = json.loads(raw.decode("utf-8"))
        self.assertLess(abs(payload.pop("server_time_epoch") - time.time()), 5)
        self.assertEqual(payload, self.snapshot)

    def test_snapshot_error_returns_500_without_leaking_details(self):
        self.should_fail = True
        status, headers, raw = self._request("GET", "/api/status")
        self.assertEqual(status, 500)
        self._assert_no_cors_and_has_security_headers(headers)
        self.assertEqual(json.loads(raw.decode("utf-8")), {"error": "snapshot_unavailable"})
        self.assertNotIn(b"secret-token-must-not-leak", raw)

    def test_unknown_path_returns_404(self):
        status, headers, _ = self._request("GET", "/nonexistent")
        self.assertEqual(status, 404)
        self._assert_no_cors_and_has_security_headers(headers)

    def test_write_and_preflight_methods_rejected(self):
        for method in ("POST", "PUT", "PATCH", "DELETE", "OPTIONS"):
            for path in ("/", "/api/status"):
                with self.subTest(method=method, path=path):
                    status, headers, _ = self._request(method, path, body=b"{}")
                    self.assertEqual(status, 405)
                    self._assert_no_cors_and_has_security_headers(headers)
                    lowered = {k.lower(): v for k, v in headers.items()}
                    self.assertIn("GET", lowered.get("allow", ""))

    def test_host_header_rebinding_rejected(self):
        for bad_host in (
            "evil.com:8788",
            "0.0.0.0:8788",
            "192.168.1.20:8788",
            "[::]:8788",
            "localhost.evil.com:8788",
            "127.0.0.1.nip.io:8788",
        ):
            for path in ("/", "/api/status"):
                with self.subTest(host=bad_host, path=path):
                    status, headers, _ = self._request("GET", path, headers={"Host": bad_host})
                    self.assertEqual(status, 403)
                    self._assert_no_cors_and_has_security_headers(headers)

    def test_allowed_tunnel_host_headers(self):
        for ok_host in ("localhost:18788", "127.0.0.1:18788", "[::1]:18788"):
            with self.subTest(host=ok_host):
                status, _, _ = self._request("GET", "/api/status", headers={"Host": ok_host})
                self.assertEqual(status, 200)

    def test_missing_or_duplicate_host_header_rejected(self):
        host, port = self.server.server_address[:2]
        with socket.create_connection((host, port), timeout=3) as sock:
            sock.sendall(b"GET /api/status HTTP/1.1\r\nConnection: close\r\n\r\n")
            resp = sock.recv(4096)
        self.assertTrue(resp.startswith(b"HTTP/1.0 400 "), resp[:64])

        with socket.create_connection((host, port), timeout=3) as sock:
            sock.sendall(
                b"GET /api/status HTTP/1.1\r\n"
                b"Host: 127.0.0.1:8788\r\n"
                b"Host: evil.com:8788\r\n"
                b"Connection: close\r\n\r\n"
            )
            resp = sock.recv(4096)
        self.assertTrue(resp.startswith(b"HTTP/1.0 400 "), resp[:64])

    def test_ipv6_loopback_server_serves_requests(self):
        try:
            srv6 = start_status_server("[::1]:0", _sample_snapshot)
        except OSError as exc:
            self.skipTest(f"IPv6 loopback unavailable: {exc}")
        try:
            _, port = srv6.server_address[:2]
            conn = http.client.HTTPConnection("::1", port, timeout=3)
            try:
                conn.request("GET", "/api/status")
                resp = conn.getresponse()
                data = json.loads(resp.read().decode("utf-8"))
                self.assertEqual(resp.status, 200)
                self.assertEqual(data["duty"], "A")
            finally:
                conn.close()
        finally:
            srv6.shutdown()
            srv6.server_close()


if __name__ == "__main__":
    unittest.main()
