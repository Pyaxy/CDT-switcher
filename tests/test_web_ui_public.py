"""Tests for Web UI public probe mode, strict privacy masking, caching, and /admin routing."""

from __future__ import annotations

import gzip
import http.client
import json
import os
import sys
import tempfile
import unittest
from contextlib import ExitStack
from decimal import Decimal
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import cdt_switcher as m
from cdt_switcher import config as cfg_mod
from cdt_switcher.web.public import (
    mask_public_ip,
    project_public_monthly,
    project_public_status,
    project_public_traffic,
)
from cdt_switcher.web.server import _compute_html_csp, start_web_server
from cdt_switcher.web.snapshot import StatusSnapshotStore
from tests.mock_e2e import make_world


class PublicConfigTests(unittest.TestCase):
    def _base_yaml(self, web_ui_block: str) -> str:
        return (
            "accounts:\n"
            "  A:\n"
            "    region: cn-hongkong\n"
            "    access_key_id: LTAI5tRealKeyId123456\n"
            "    access_key_secret: RealSecretValue123456\n"
            "    instance_id: i-hp3secret001\n"
            "    instance_name: 香港 01\n"
            "    eip: 47.242.88.99\n"
            "    service_port: 31227\n"
            "telegram:\n"
            "  enabled: false\n"
            f"web_ui:\n{web_ui_block}\n"
        )

    def _load(self, yaml_text: str):
        with tempfile.TemporaryDirectory() as d:
            p = os.path.join(d, "config.yaml")
            with open(p, "w", encoding="utf-8") as fh:
                fh.write(yaml_text)
            with patch.dict(os.environ, {}, clear=False):
                os.environ.pop("WEB_UI_PASSWORD", None)
                return cfg_mod.load_config(p)

    def test_public_access_defaults_false_and_validates_type_and_password(self):
        cfg = self._load(
            self._base_yaml(
                "  enabled: true\n"
                "  password: strong-admin-password\n"
            )
        )
        self.assertFalse(cfg.web_ui.public_access)
        masked = cfg_mod.mask_config_for_web(cfg)
        self.assertFalse(masked["web_ui"]["public_access"])

        cfg_pub = self._load(
            self._base_yaml(
                "  enabled: true\n"
                "  password: strong-admin-password\n"
                "  public_access: true\n"
            )
        )
        self.assertTrue(cfg_pub.web_ui.public_access)
        self.assertTrue(cfg_mod.mask_config_for_web(cfg_pub)["web_ui"]["public_access"])

        with self.assertRaisesRegex(ValueError, "public_access 必须是布尔值"):
            self._load(
                self._base_yaml(
                    "  enabled: true\n"
                    "  password: strong-admin-password\n"
                    "  public_access: 'yes'\n"
                )
            )

        with self.assertRaisesRegex(ValueError, "必须设置 web_ui.password"):
            self._load(
                self._base_yaml(
                    "  enabled: true\n"
                    "  read_only: true\n"
                    "  public_access: true\n"
                )
            )


class PublicMaskingAndEndpointsTests(unittest.TestCase):
    def _req(self, srv, method: str, path: str, *, headers=None, body=None):
        host, port = srv.server_address[:2]
        conn = http.client.HTTPConnection(host, port, timeout=5)
        try:
            hdrs = {"Host": f"127.0.0.1:{port}"}
            if headers:
                hdrs.update(headers)
            conn.request(method, path, body=body, headers=hdrs)
            resp = conn.getresponse()
            raw = resp.read()
            return resp.status, resp.headers, raw
        finally:
            conn.close()

    def _build_env(self, *, public_access: bool):
        stack = ExitStack()
        self.addCleanup(stack.close)
        tmp = stack.enter_context(tempfile.TemporaryDirectory())
        rotator, _, store, _, _ = make_world(
            seed_traffic=True,
            account_names=("secret_acct_alpha", "secret_acct_beta"),
        )
        self.addCleanup(store.close)

        ac_a = rotator.cfg.accounts["secret_acct_alpha"]
        ac_a.instance_name = "香港 01"
        ac_a.instance_id = "i-j6csecretalpha01"
        ac_a.eip = "47.242.88.99"
        ac_a.service_port = 31227
        ac_a.region = "cn-hongkong"
        ac_a.priority = 10
        ac_a.komari_uuid = "uuid-komari-alpha-999"

        ac_b = rotator.cfg.accounts["secret_acct_beta"]
        ac_b.instance_name = "新加坡 02"
        ac_b.instance_id = "i-j6csecretbeta02"
        ac_b.eip = "2001:db8:85a3::8a2e:370:7334"
        ac_b.service_port = 44556
        ac_b.region = "ap-southeast-1"
        ac_b.priority = 20
        ac_b.komari_uuid = "uuid-komari-beta-888"

        rotator.cfg.billing.enabled = True
        rotator.cfg.billing.threshold_usd = Decimal("25.00")
        rotator.cfg.realtime_traffic.enabled = True
        rotator.cfg.realtime_traffic.provider = "komari"
        rotator.cfg.tg.enabled = True
        rotator.cfg.tg.bot_token = "123456:SECRET_TG_BOT_TOKEN_XYZ"

        rotator.cfg.web_ui.enabled = True
        rotator.cfg.web_ui.listen = "127.0.0.1:0"
        rotator.cfg.web_ui.password = "super-secret-admin-pw"
        rotator.cfg.web_ui.public_access = public_access

        store.add_runtime("secret_acct_alpha", 36000)
        store.add_runtime("secret_acct_beta", 18000)
        store.add_traffic("secret_acct_alpha", 42.5)
        store.add_traffic("secret_acct_beta", 12.25)
        store.save_bill_monthly_total("secret_acct_alpha", "2026-12", Decimal("18.75"), "USD", "2026-12-07T00:00:00+08:00")

        snap_store = StatusSnapshotStore(os.path.join(tmp, "snap.db"))
        self.addCleanup(snap_store.close)
        rich_snapshot = {
            "generated_at": "2026-12-07T01:00:00+08:00",
            "stale_after_sec": 180,
            "duty": "secret_acct_alpha",
            "state": "TRANSITION",
            "scheduling_strategy": "priority",
            "transition": {
                "step": "T3",
                "from": "secret_acct_alpha",
                "to": "secret_acct_beta",
                "reason": "bill_budget",
                "reason_label": "本月账单达到保护阈值",
                "origin_state": "STEADY",
                "started_at": "2026-12-07T00:59:00+08:00",
                "breaker": False,
                "probe_ok": 1,
                "probe_required": 3,
                "nostock_attempts": 0,
            },
            "summary": {
                "total_accounts": 2,
                "eligible_accounts": 1,
                "total_traffic_gb": 54.75,
                "total_traffic_threshold_gb": 376.0,
                "traffic_sampled_accounts": 2,
                "traffic_missing_accounts": 0,
                "traffic_incomplete": False,
                "total_billing_usd": 18.75,
                "billing_sampled_accounts": 1,
                "billing_missing_accounts": 1,
                "billing_incomplete": True,
                "billing_enabled": True,
                "billing_guard_enabled": True,
                "has_stopped_km": True,
            },
            "accounts": [
                {
                    "key": "secret_acct_alpha",
                    "name": "香港 01",
                    "region": "cn-hongkong",
                    "instance_id": "i-j6csecretalpha01",
                    "eip": "47.242.88.99",
                    "service_port": 31227,
                    "priority": 10,
                    "status": "RUNNING",
                    "eip_bound": True,
                    "duty_on": True,
                    "lock_recycling": True,
                    "backoff_until": "2026-12-07T02:00:00+08:00",
                    "observed_at": "2026-12-07T01:00:00+08:00",
                    "service_probe": {"ok": True, "checked_at": "2026-12-07T00:59:50+08:00"},
                    "quota_grace_until": None,
                    "traffic_gb": 42.5,
                    "traffic_updated_at": "2026-12-07T00:55:00+08:00",
                    "traffic_current_month": True,
                    "traffic_stale": False,
                    "traffic_error": "内部流量错误细节",
                    "realtime_traffic": {
                        "provider": "komari",
                        "gb": 43.1,
                        "updated_at": "2026-12-07T00:59:30+08:00",
                        "stale": False,
                        "error": "komari timeout 127.0.0.1:25774",
                    },
                    "traffic_threshold_gb": 188.0,
                    "runtime_hours": 10.0,
                    "runtime_limit_hours": 360.0,
                    "billing": {
                        "amount": 18.75,
                        "highwater": 18.75,
                        "threshold_usd": 25.0,
                        "currency": "USD",
                        "queried_at": "2026-12-07T00:30:00+08:00",
                        "error": None,
                        "summary": "CDT $12.50 + ECS $6.25",
                        "products": [{"product": "CDT", "amount": 12.5}],
                    },
                    "eligibility_reasons": ["账号欠费", "本月账单已达保护阈值", "实例收到回收预警"],
                },
                {
                    "key": "secret_acct_beta",
                    "name": "新加坡 02",
                    "region": "ap-southeast-1",
                    "instance_id": "i-j6csecretbeta02",
                    "eip": "2001:db8:85a3::8a2e:370:7334",
                    "service_port": 44556,
                    "priority": 20,
                    "status": "STOPPED_KM",
                    "eip_bound": False,
                    "duty_on": False,
                    "lock_recycling": False,
                    "backoff_until": None,
                    "observed_at": "2026-12-07T01:00:00+08:00",
                    "service_probe": None,
                    "quota_grace_until": None,
                    "traffic_gb": 12.25,
                    "traffic_updated_at": "2026-12-07T00:55:00+08:00",
                    "traffic_current_month": True,
                    "traffic_stale": False,
                    "traffic_error": None,
                    "realtime_traffic": None,
                    "traffic_threshold_gb": 188.0,
                    "runtime_hours": 5.0,
                    "runtime_limit_hours": 360.0,
                    "billing": None,
                    "eligibility_reasons": [],
                },
            ],
            "events": [
                {
                    "ts": "2026-12-07T00:58:00+08:00",
                    "kind": "账单预警",
                    "message": "私有事件文本不应泄露 47.242.88.99:31227",
                }
            ],
        }
        snap_store.save(rich_snapshot)

        srv = start_web_server(rotator.cfg, snap_store, store, rotator)
        self.addCleanup(srv.server_close)
        self.addCleanup(srv.shutdown)
        return srv, rotator, store, snap_store, rich_snapshot

    def test_public_endpoints_disabled_by_default(self):
        srv, _, _, _, _ = self._build_env(public_access=False)
        st, _, raw = self._req(srv, "GET", "/api/auth/me")
        self.assertEqual(st, 200)
        me = json.loads(raw.decode("utf-8"))
        self.assertFalse(me["public_access"])

        for path in (
            "/api/public/status",
            "/api/public/analytics/traffic",
            "/api/public/analytics/monthly",
        ):
            st_p, _, _ = self._req(srv, "GET", path)
            self.assertEqual(st_p, 404, f"{path} must return 404 when public_access=False")

        # POST to /api/public/* returns 404 (not 405) when public_access=False
        port = srv.server_address[1]
        st_post_off, _, _ = self._req(
            srv,
            "POST",
            "/api/public/status",
            headers={
                "Origin": f"http://127.0.0.1:{port}",
                "X-Requested-With": "fetch",
                "Content-Type": "application/json",
            },
            body=b"{}",
        )
        self.assertEqual(st_post_off, 404)

        # Root page emits X-Robots-Tag: noindex, nofollow when public_access=False; /robots.txt disallows /
        st_root, hdrs_root, _ = self._req(srv, "GET", "/")
        self.assertEqual(st_root, 200)
        self.assertEqual(hdrs_root.get("X-Robots-Tag"), "noindex, nofollow")
        self.assertEqual(hdrs_root.get("Server"), "cdt-switcher")
        self.assertNotIn("unsafe-inline", (hdrs_root.get("Content-Security-Policy") or "").split("script-src", 1)[-1].split(";", 1)[0])
        st_rob_priv, _, raw_rob_priv = self._req(srv, "GET", "/robots.txt")
        self.assertEqual(st_rob_priv, 200)
        self.assertEqual(raw_rob_priv, b"User-agent: *\nDisallow: /\n")

    def test_public_endpoints_strict_masking_and_auth_isolation(self):
        srv, _, store, _, _ = self._build_env(public_access=True)

        # Unauthenticated /api/auth/me minimizes internal deployment flags
        st_me, _, raw_me = self._req(srv, "GET", "/api/auth/me")
        self.assertEqual(st_me, 200)
        me = json.loads(raw_me.decode("utf-8"))
        self.assertFalse(me["authenticated"])
        self.assertTrue(me["auth_required"])
        self.assertTrue(me["public_access"])
        self.assertEqual(me["version"], "")
        self.assertFalse(me["telegram_enabled"])
        self.assertFalse(me["billing_enabled"])
        self.assertFalse(me["billing_guard_enabled"])
        self.assertFalse(me["realtime_traffic_enabled"])
        self.assertFalse(me["managed_by_systemd"])

        # Admin endpoints MUST remain 401 when unauthenticated
        for path in (
            "/api/status",
            "/api/analytics/traffic",
            "/api/analytics/monthly",
            "/api/events",
            "/api/logs",
            "/api/telegram/outbox",
            "/api/config",
        ):
            st_a, _, _ = self._req(srv, "GET", path)
            self.assertEqual(st_a, 401, f"{path} must remain 401")

        # POST to public endpoint rejected with 405 (when CSRF passes)
        port = srv.server_address[1]
        st_post, hdrs_post, _ = self._req(
            srv,
            "POST",
            "/api/public/status",
            headers={
                "Origin": f"http://127.0.0.1:{port}",
                "X-Requested-With": "fetch",
                "Content-Type": "application/json",
            },
            body=b"{}",
        )
        self.assertEqual(st_post, 405)
        self.assertEqual(hdrs_post.get("Allow"), "GET, HEAD")

        # /admin and non-root subpaths set X-Robots-Tag: noindex, nofollow; / does not; /robots.txt disallows /admin
        st_root, hdrs_root, _ = self._req(srv, "GET", "/")
        self.assertEqual(st_root, 200)
        self.assertIsNone(hdrs_root.get("X-Robots-Tag"))
        csp_root = hdrs_root.get("Content-Security-Policy") or ""
        self.assertIn("script-src 'sha256-", csp_root)

        for non_root in ("/admin", "/admin/login", "/unknown-path"):
            st_nr, hdrs_nr, _ = self._req(srv, "GET", non_root)
            self.assertEqual(st_nr, 200)
            self.assertEqual(hdrs_nr.get("X-Robots-Tag"), "noindex, nofollow")

        st_me_h, hdrs_me_h, _ = self._req(srv, "GET", "/api/auth/me")
        self.assertEqual(st_me_h, 200)
        self.assertEqual(hdrs_me_h.get("Vary"), "Cookie")
        self.assertEqual(hdrs_me_h.get("X-Robots-Tag"), "noindex, nofollow")

        st_rob, hdrs_rob, raw_rob = self._req(srv, "GET", "/robots.txt")
        self.assertEqual(st_rob, 200)
        self.assertIn("text/plain", hdrs_rob.get("Content-Type", ""))
        self.assertIn(b"Disallow: /admin", raw_rob)
        self.assertIn(b"Disallow: /api/", raw_rob)

        # Request-target parsing desync hardening: reject // and absolute-URI paths with 400
        import socket as _socket

        host, srv_port = srv.server_address[:2]
        for bad_target in ("//admin", "//bypass/api/auth/login", "http://evil/api/status"):
            with _socket.create_connection((host, srv_port), timeout=5) as sock:
                sock.sendall(
                    f"GET {bad_target} HTTP/1.1\r\nHost: 127.0.0.1:{srv_port}\r\nConnection: close\r\n\r\n".encode("ascii")
                )
                first_line = sock.recv(256).split(b"\r\n", 1)[0]
                self.assertIn(b"400", first_line, f"{bad_target!r} must be rejected with 400, got {first_line!r}")

        # Server header does not leak Python version
        self.assertEqual(hdrs_root.get("Server"), "cdt-switcher")

        # Public JSON endpoints emit weak ETag and X-Robots-Tag
        st_s, hdrs_s, raw_s = self._req(srv, "GET", "/api/public/status")
        self.assertEqual(st_s, 200)
        self.assertTrue((hdrs_s.get("ETag") or "").startswith('W/"'))
        self.assertEqual(hdrs_s.get("X-Frame-Options"), "DENY")
        self.assertEqual(hdrs_s.get("X-Robots-Tag"), "noindex, nofollow")

        st_t, _, raw_t = self._req(srv, "GET", "/api/public/analytics/traffic?range=7d")
        self.assertEqual(st_t, 200)

        with patch.object(store, "query_monthly_bills", side_effect=AssertionError("public monthly must not query bills")):
            st_m, _, raw_m = self._req(srv, "GET", "/api/public/analytics/monthly?months=3")
        self.assertEqual(st_m, 200)

        combined_text = (raw_s + b"\n" + raw_t + b"\n" + raw_m).decode("utf-8")
        forbidden_substrings = [
            "47.242.88.99",
            "2001:db8:85a3",
            "31227",
            "44556",
            "i-j6csecretalpha01",
            "i-j6csecretbeta02",
            "secret_acct_alpha",
            "secret_acct_beta",
            "18.75",
            "CDT $12.50",
            "bill_budget",
            "账单",
            "欠费",
            "回收预警",
            "私有事件文本",
            "komari",
            "uuid-komari",
            "127.0.0.1:25774",
            "内部流量错误细节",
            "STOPPED_KM",
            "SECRET_TG_BOT_TOKEN",
            "super-secret-admin-pw",
            "service_port",
            "instance_id",
            "lock_recycling",
            "backoff_until",
            "eip_bound",
            "duty_on",
        ]
        for token in forbidden_substrings:
            self.assertNotIn(token, combined_text, f"Sensitive token leaked in public response: {token!r}")

        status_data = json.loads(raw_s.decode("utf-8"))
        self.assertEqual(status_data["duty"], "node-1")
        self.assertEqual(status_data["events"], [])
        self.assertFalse(status_data["summary"]["billing_enabled"])
        self.assertIsNone(status_data["summary"]["total_billing_usd"])
        self.assertFalse(status_data["summary"]["has_stopped_km"])
        self.assertEqual(status_data["transition"]["from"], "node-1")
        self.assertEqual(status_data["transition"]["to"], "node-2")
        self.assertEqual(status_data["transition"]["reason"], "quota_limit")
        self.assertEqual(status_data["transition"]["reason_label"], "触发保护阈值")

        acc0, acc1 = status_data["accounts"]
        self.assertEqual(acc0["key"], "node-1")
        self.assertEqual(acc0["name"], "香港 01")
        self.assertEqual(acc0["eip"], "***.***.***.***")
        self.assertIsNone(acc0["billing"])
        self.assertEqual(acc0["realtime_traffic"]["provider"], "")
        self.assertIsNone(acc0["realtime_traffic"]["error"])
        self.assertEqual(acc0["eligibility_reasons"], ["暂不可接管", "触发保护阈值", "节点维护中"])

        self.assertEqual(acc1["key"], "node-2")
        self.assertEqual(acc1["name"], "新加坡 02")
        self.assertEqual(acc1["eip"], "****:****:****:****")
        self.assertEqual(acc1["status"], "STOPPED_SC")

        traffic_data = json.loads(raw_t.decode("utf-8"))
        self.assertEqual([s["account"] for s in traffic_data["series"]], ["node-1", "node-2"])
        self.assertEqual([s["name"] for s in traffic_data["series"]], ["香港 01", "新加坡 02"])

        monthly_data = json.loads(raw_m.decode("utf-8"))
        self.assertEqual(monthly_data["accounts"], [
            {"key": "node-1", "name": "香港 01"},
            {"key": "node-2", "name": "新加坡 02"},
        ])
        for month_rec in monthly_data["data"].values():
            for entry in month_rec.values():
                self.assertIsNone(entry["billing_usd"])

    def test_public_cache_etag_304_gzip_and_save_invalidation(self):
        srv, _, store, snap_store, snap = self._build_env(public_access=True)

        # First fetch populates cache
        st1, hdrs1, raw1 = self._req(srv, "GET", "/api/public/status")
        self.assertEqual(st1, 200)
        etag1 = hdrs1.get("ETag")
        self.assertTrue(etag1)

        # Subsequent hits MUST NOT hit SQLite load()
        with patch.object(snap_store, "load", side_effect=AssertionError("SQLite load hit on cached public status")):
            st304, _, raw304 = self._req(
                srv, "GET", "/api/public/status", headers={"If-None-Match": etag1}
            )
            self.assertEqual(st304, 304)
            self.assertEqual(raw304, b"")

            st_gz, hdrs_gz, raw_gz = self._req(
                srv, "GET", "/api/public/status", headers={"Accept-Encoding": "gzip"}
            )
            self.assertEqual(st_gz, 200)
            self.assertEqual(hdrs_gz.get("Content-Encoding"), "gzip")
            self.assertEqual(gzip.decompress(raw_gz), raw1)

        # Saving a new snapshot immediately invalidates the in-memory public cache
        updated = json.loads(json.dumps(snap))
        updated["state"] = "STEADY"
        updated["transition"] = None
        snap_store.save(updated)

        st2, hdrs2, raw2 = self._req(
            srv, "GET", "/api/public/status", headers={"If-None-Match": etag1}
        )
        self.assertEqual(st2, 200)
        self.assertNotEqual(hdrs2.get("ETag"), etag1)
        self.assertEqual(json.loads(raw2.decode("utf-8"))["state"], "STEADY")

        # Invalid range/months still rejected cleanly with 400 (without reflecting input)
        st_bad_r, _, raw_bad_r = self._req(srv, "GET", "/api/public/analytics/traffic?range=999d_reflect_probe")
        self.assertEqual(st_bad_r, 400)
        self.assertNotIn(b"999d_reflect_probe", raw_bad_r)
        st_bad_m, _, _ = self._req(srv, "GET", "/api/public/analytics/monthly?months=abc")
        self.assertEqual(st_bad_m, 400)

        # Monthly slicing reuses the cached 12-month query across different months= values
        _, _, raw_m3 = self._req(srv, "GET", "/api/public/analytics/monthly?months=3")
        self.assertEqual(len(json.loads(raw_m3.decode("utf-8"))["months"]), 3)
        # Second months=6 slice uses the cached 12-month base without touching SQLite
        with patch.object(
            store,
            "query_monthly_runtimes",
            side_effect=AssertionError("monthly slice should reuse 12-month cache"),
        ):
            st_m6, _, raw_m6 = self._req(srv, "GET", "/api/public/analytics/monthly?months=6")
            self.assertEqual(st_m6, 200)
            self.assertEqual(len(json.loads(raw_m6.decode("utf-8"))["months"]), 6)

    def test_start_web_server_fails_closed_when_public_access_has_no_password(self):
        rotator, _, store, _, _ = make_world(seed_traffic=False)
        self.addCleanup(store.close)
        rotator.cfg.web_ui.enabled = True
        rotator.cfg.web_ui.listen = "127.0.0.1:0"
        rotator.cfg.web_ui.public_access = True
        rotator.cfg.web_ui.password = "   "
        with self.assertRaisesRegex(ValueError, "必须设置 web_ui.password"):
            start_web_server(rotator.cfg, lambda: {}, store, rotator)

    def test_public_account_name_scrubs_ips_instance_ids_and_removed_accounts(self):
        class _Ac:
            def __init__(self, name, eip="", iid=""):
                self.instance_name = name
                self.eip = eip
                self.instance_id = iid
                self.komari_uuid = ""

        class _Cfg:
            accounts = {
                "a1": _Ac("HK 47.242.88.99", eip="47.242.88.99"),
                "a2": _Ac("节点 i-hp3secret001", iid="i-hp3secret001"),
                "a3": _Ac("新加坡 03", eip="1.2.3.4", iid="i-hp3secret003"),
            }

        proj = project_public_status(
            {
                "generated_at": "2026-12-07T01:00:00+08:00",
                "stale_after_sec": 180,
                "duty": "a3",
                "state": "STEADY",
                "accounts": [
                    {"key": "a1", "name": "HK 47.242.88.99", "status": "RUNNING"},
                    {"key": "a2", "name": "节点 i-hp3secret001", "status": "STOPPED_SC"},
                    {"key": "a3", "name": "新加坡 03", "status": "RUNNING"},
                    {"key": "removed_acct", "name": "iZbp1leakedecs", "status": "STOPPED_SC"},
                ],
                "events": [],
            },
            _Cfg(),
        )
        names = [a["name"] for a in proj["accounts"]]
        self.assertEqual(names, ["节点 1", "节点 2", "新加坡 03", "节点 4"])
        dumped = json.dumps(proj, ensure_ascii=False)
        for leaked in ("47.242.88.99", "i-hp3secret001", "iZbp1leakedecs", "removed_acct"):
            self.assertNotIn(leaked, dumped)

    def test_mask_public_ip_helper_and_fallback_names(self):
        self.assertEqual(mask_public_ip("1.2.3.4"), "***.***.***.***")
        self.assertEqual(mask_public_ip("2408:4005::1"), "****:****:****:****")
        self.assertEqual(mask_public_ip("::ffff:1.2.3.4"), "***.***.***.***")
        self.assertIsNone(mask_public_ip(""))
        self.assertIsNone(mask_public_ip(None))

        # Account with blank instance_name must NOT leak its internal YAML key
        class _DummyAc:
            instance_name = ""

        class _DummyCfg:
            accounts = {"alice_private_aliyun_key": _DummyAc()}

        proj = project_public_status(
            {
                "generated_at": "2026-12-07T01:00:00+08:00",
                "stale_after_sec": 180,
                "duty": "alice_private_aliyun_key",
                "state": "STEADY",
                "accounts": [{"key": "alice_private_aliyun_key", "name": "alice_private_aliyun_key", "status": "RUNNING"}],
                "events": [],
            },
            _DummyCfg(),
        )
        self.assertEqual(proj["accounts"][0]["key"], "node-1")
        self.assertEqual(proj["accounts"][0]["name"], "节点 1")
        self.assertNotIn("alice_private_aliyun_key", json.dumps(proj, ensure_ascii=False))

        # Traffic & monthly helpers never leak raw account keys either
        proj_t = project_public_traffic(
            {"range": "7d", "threshold_gb": 188.0, "series": [{"account": "alice_private_aliyun_key", "name": "alice_private_aliyun_key", "points": []}]},
            _DummyCfg(),
        )
        self.assertEqual(proj_t["series"][0]["account"], "node-1")
        self.assertEqual(proj_t["series"][0]["name"], "节点 1")

        proj_m = project_public_monthly(
            {
                "months": ["2026-12"],
                "accounts": [{"key": "alice_private_aliyun_key", "name": "alice_private_aliyun_key"}],
                "data": {"2026-12": {"alice_private_aliyun_key": {"runtime_hours": 1.5, "runtime_sampled": True, "peak_traffic_gb": 12.0, "billing_usd": 99.99}}},
            },
            _DummyCfg(),
        )
        self.assertEqual(proj_m["accounts"][0]["name"], "节点 1")
        self.assertIsNone(proj_m["data"]["2026-12"]["node-1"]["billing_usd"])
        self.assertNotIn("99.99", json.dumps(proj_m))

    def test_compute_html_csp_normalizes_crlf_and_handles_quoted_gt_in_script_attrs(self):
        lf_html = b"<!doctype html><script type=\"module\">const a = 1 < 2 && 3 > 2;\nconsole.log('&amp; </foo>');\n</script>"
        crlf_html = lf_html.replace(b"\n", b"\r\n")
        cr_html = lf_html.replace(b"\n", b"\r")
        quoted_gt_html = lf_html.replace(
            b'<script type="module">',
            b'<script type="module" data-label="CDT > 0">',
        )
        with_external_script = (
            b'<script src="/app.js">ignored</script>' + quoted_gt_html
        )
        csp_lf = _compute_html_csp(lf_html)
        self.assertIn("script-src 'sha256-", csp_lf)
        self.assertEqual(_compute_html_csp(crlf_html), csp_lf)
        self.assertEqual(_compute_html_csp(cr_html), csp_lf)
        self.assertEqual(_compute_html_csp(quoted_gt_html), csp_lf)
        self.assertEqual(_compute_html_csp(with_external_script), csp_lf)


if __name__ == "__main__":
    unittest.main()
