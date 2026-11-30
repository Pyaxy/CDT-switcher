"""Offline tests for status snapshot: persistence, derivation, freshness, billing, and scrubbing."""

from __future__ import annotations

import http.client
import json
import os
import sys
import tempfile
import time
import unittest
from datetime import datetime
from decimal import Decimal
from pathlib import Path
from unittest.mock import Mock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import cdt_switcher as m
from cdt_switcher import billing as bq, clock
from cdt_switcher.status.page import start_status_server
from cdt_switcher.status.snapshot import StatusSnapshotStore, build_snapshot
from tests.mock_e2e import make_world, ticks


class StatusSnapshotStoreTests(unittest.TestCase):
    def test_initial_load_is_unknown_and_stale_and_persists_across_reopen(self):
        with tempfile.TemporaryDirectory() as d:
            db_path = os.path.join(d, "rotator.db")
            store = StatusSnapshotStore(db_path)
            initial = store.load()
            self.assertEqual(initial["state"], "UNKNOWN")
            self.assertIsNone(initial["generated_at"])
            self.assertIsNone(initial["duty"])
            self.assertIsNone(initial["transition"])
            self.assertEqual(initial["accounts"], [])
            self.assertEqual(initial["events"], [])
            self.assertGreater(initial["stale_after_sec"], 0)

            sample = {
                "generated_at": "2026-11-17T14:30:00+08:00",
                "stale_after_sec": 180,
                "duty": "A",
                "state": "STEADY",
                "transition": None,
                "accounts": [{"key": "A", "status": "RUNNING"}],
                "events": [{"ts": "2026-11-17T14:29:00+08:00", "kind": "调度完成", "message": "ok"}],
            }
            store.save(sample)
            store.save({**sample, "duty": "B"})
            store.close()
            store.close()  # idempotent

            reopened = StatusSnapshotStore(db_path, secrets=["MY_SUPER_SECRET_KEY"])
            self.addCleanup(reopened.close)
            loaded = reopened.load()
            self.assertEqual(loaded["duty"], "B")
            self.assertEqual(loaded["generated_at"], "2026-11-17T14:30:00+08:00")
            count = reopened._conn.execute("SELECT COUNT(*) FROM status_snapshot").fetchone()[0]
            self.assertEqual(count, 1)

            # Corrupt JSON falls back safely to unknown/stale snapshot
            reopened._conn.execute("UPDATE status_snapshot SET payload = '{bad json' WHERE id = 1")
            reopened._conn.commit()
            fallback = reopened.load()
            self.assertEqual(fallback["state"], "UNKNOWN")
            self.assertIsNone(fallback["generated_at"])

    def test_shares_sqlite_file_with_state_store_and_serves_status_page(self):
        with tempfile.TemporaryDirectory() as d:
            db_path = os.path.join(d, "shared.db")
            state_store = m.StateStore(db_path)
            self.addCleanup(state_store.close)
            snap_store = StatusSnapshotStore(db_path)
            self.addCleanup(snap_store.close)

            state_store.add_traffic("A", 12.5)
            snap_store.save({
                "generated_at": "2026-11-17T14:30:00+08:00",
                "stale_after_sec": 180,
                "duty": "A",
                "state": "STEADY",
                "transition": None,
                "accounts": [],
                "events": [],
            })

            srv = start_status_server("127.0.0.1:0", snap_store.load)
            self.addCleanup(lambda: (srv.shutdown(), srv.server_close()))
            host, port = srv.server_address[:2]
            conn = http.client.HTTPConnection(host, port, timeout=3)
            try:
                conn.request("GET", "/api/status")
                resp = conn.getresponse()
                self.assertEqual(resp.status, 200)
                data = json.loads(resp.read().decode("utf-8"))
                self.assertEqual(data["duty"], "A")
                self.assertEqual(data["state"], "STEADY")
            finally:
                conn.close()


class BuildSnapshotTests(unittest.TestCase):
    def _world(self, seed_traffic=True, account_names=("A", "B")):
        r, f, s, j, tg = make_world(seed_traffic=seed_traffic, account_names=account_names)
        self.addCleanup(s.close)
        return r, f, s, j, tg

    def test_no_cloud_calls_or_state_mutation(self):
        r, f, s, j, tg = self._world()
        ticks(r)
        for cli in f.values():
            cli.get_instance_obs = Mock(side_effect=AssertionError("cloud obs called"))
            cli.get_traffic_gb = Mock(side_effect=AssertionError("cloud traffic called"))
            cli.start_instance = Mock(side_effect=AssertionError("cloud start called"))
            cli.stop_instance_stopcharging = Mock(side_effect=AssertionError("cloud stop called"))
            cli.set_duty = Mock(side_effect=AssertionError("cloud tag called"))
        r.sj.save = Mock(side_effect=AssertionError("sj.save called"))
        s.add_runtime = Mock(side_effect=AssertionError("add_runtime called"))
        s.add_traffic = Mock(side_effect=AssertionError("add_traffic called"))
        s.log_event = Mock(side_effect=AssertionError("log_event called"))

        with patch.object(bq, "query_overview", side_effect=AssertionError("billing cloud called")):
            snap = build_snapshot(r, {"A": m.now_iso(), "B": m.now_iso()}, m.now_iso())

        self.assertEqual(snap["state"], m.GS_STEADY)
        self.assertEqual(snap["duty"], "A")
        self.assertEqual(snap["stale_after_sec"], r.cfg.th.patrol_interval_sec * 3)

    def test_derived_state_reflects_observations_breaker_and_transition(self):
        r, f, s, j, tg = self._world()
        now_str = "2026-11-17T14:30:00+08:00"
        obs_at = {"A": now_str, "B": now_str}

        # Before any observation -> UNKNOWN
        self.assertEqual(build_snapshot(r, {}, now_str)["state"], m.GS_UNKNOWN)

        # Steady single running
        r._last_obs = {
            "A": m.InstanceObs(exists=True, obs=m.OBS_RUNNING),
            "B": m.InstanceObs(exists=True, obs=m.OBS_STOPPED_SC),
        }
        snap = build_snapshot(r, obs_at, now_str)
        self.assertEqual(snap["state"], m.GS_STEADY)
        self.assertEqual(snap["duty"], "A")
        self.assertIsNone(snap["transition"])

        # One account becomes UNKNOWN even though state.json says STEADY
        j.save({"global_state": m.GS_STEADY, "duty_account": "A"})
        r._last_obs["B"] = m.InstanceObs(obs=m.OBS_UNKNOWN)
        self.assertEqual(build_snapshot(r, obs_at, now_str)["state"], m.GS_UNKNOWN)

        # Multi running
        r._last_obs = {
            "A": m.InstanceObs(exists=True, obs=m.OBS_RUNNING),
            "B": m.InstanceObs(exists=True, obs=m.OBS_RUNNING),
        }
        self.assertEqual(build_snapshot(r, obs_at, now_str)["state"], m.GS_MULTI)

        # Zero running
        r._last_obs = {
            "A": m.InstanceObs(exists=True, obs=m.OBS_STOPPED_SC),
            "B": m.InstanceObs(exists=True, obs=m.OBS_STOPPED_SC),
        }
        snap_zero = build_snapshot(r, obs_at, now_str)
        self.assertEqual(snap_zero["state"], m.GS_ZERO)
        self.assertIsNone(snap_zero["duty"])

        # Breaker latched
        j.save({"global_state": m.GS_BREAKER, "breaker_latched": True, "duty_account": None})
        snap_brk = build_snapshot(r, obs_at, now_str)
        self.assertEqual(snap_brk["state"], m.GS_BREAKER)
        self.assertIsNone(snap_brk["duty"])

        # Active normal transition
        j.save({
            "global_state": m.GS_TRANSITION,
            "duty_account": "A",
            "transition": {"step": "T3", "from": "A", "to": "B", "breaker": False},
        })
        r._last_obs = {
            "A": m.InstanceObs(exists=True, obs=m.OBS_RUNNING),
            "B": m.InstanceObs(exists=True, obs=m.OBS_RUNNING),
        }
        snap_tr = build_snapshot(r, obs_at, now_str)
        self.assertEqual(snap_tr["state"], m.GS_TRANSITION)
        self.assertEqual(snap_tr["duty"], "A")
        self.assertEqual(snap_tr["transition"], {"step": "T3", "from": "A", "to": "B"})

        # Breaker transition T4 -> TRANSITION; T5 -> BREAKER
        j.save({
            "global_state": m.GS_TRANSITION,
            "breaker_latched": True,
            "transition": {"step": "T4", "from": None, "to": None, "breaker": True},
        })
        self.assertEqual(build_snapshot(r, obs_at, now_str)["state"], m.GS_TRANSITION)
        j.save({
            "global_state": m.GS_BREAKER,
            "breaker_latched": True,
            "transition": {"step": "T5", "from": None, "to": None, "breaker": True},
        })
        self.assertEqual(build_snapshot(r, obs_at, now_str)["state"], m.GS_BREAKER)

    def test_traffic_freshness_original_time_and_month_check(self):
        r, f, s, j, tg = self._world(seed_traffic=False, account_names=("A", "B", "C"))
        r._last_obs = {k: m.InstanceObs(exists=True, obs=m.OBS_STOPPED_SC) for k in ("A", "B", "C")}
        r.cfg.th.traffic_stale_sec = 3600

        # A: fresh in current month (10 min old)
        # B: previous month even though only 10 min old -> must be stale!
        # C: missing -> None, stale=True
        s._conn.execute("INSERT INTO traffic_snapshots (ts, account, gb) VALUES (?, ?, ?)",
                        ("2026-11-01T00:05:00", "A", 12.34))
        s._conn.execute("INSERT INTO traffic_snapshots (ts, account, gb) VALUES (?, ?, ?)",
                        ("2026-10-31T23:59:00", "B", 200.0))
        s._conn.commit()

        snap = build_snapshot(r, {}, "2026-11-01T00:15:00+08:00")
        by_key = {acc["key"]: acc for acc in snap["accounts"]}

        self.assertEqual(by_key["A"]["traffic_gb"], 12.34)
        self.assertEqual(by_key["A"]["traffic_updated_at"], "2026-11-01T00:05:00+08:00")
        self.assertFalse(by_key["A"]["traffic_stale"])

        self.assertEqual(by_key["B"]["traffic_gb"], 200.0)
        self.assertEqual(by_key["B"]["traffic_updated_at"], "2026-10-31T23:59:00+08:00")
        self.assertTrue(by_key["B"]["traffic_stale"])
        self.assertIn("流量快照已过期", by_key["B"]["eligibility_reasons"])
        self.assertNotIn("本月流量已达保护阈值", by_key["B"]["eligibility_reasons"])

        self.assertIsNone(by_key["C"]["traffic_gb"])
        self.assertIsNone(by_key["C"]["traffic_updated_at"])
        self.assertTrue(by_key["C"]["traffic_stale"])
        self.assertIn("暂无流量快照", by_key["C"]["eligibility_reasons"])

        # Same month but age > traffic_stale_sec -> stale
        snap_aged = build_snapshot(r, {}, "2026-11-01T02:00:00+08:00")
        by_key_aged = {acc["key"]: acc for acc in snap_aged["accounts"]}
        self.assertTrue(by_key_aged["A"]["traffic_stale"])
        self.assertEqual(by_key_aged["A"]["traffic_updated_at"], "2026-11-01T00:05:00+08:00")

    def test_controller_reports_exclude_previous_month_traffic(self):
        r, _, s, j, tg = self._world(seed_traffic=False)
        with patch.object(clock, "now_iso", return_value="2026-10-31T23:59:59"):
            s.add_traffic("A", 200)
        with patch.object(clock, "current_month", return_value="2026-11"):
            r.tick()
            r._tg_check()
            r._tg_traffic()
        self.assertIsNone(j.load()["accounts"]["A"]["quota_exceeded"])
        for report in tg.messages[-2:]:
            self.assertIn("暂无数据", report)
            self.assertNotIn("200.0", report)
            self.assertNotIn("已达到保护阈值", report)

    def test_eligibility_reasons_cover_all_constraints(self):
        r, f, s, j, tg = self._world(seed_traffic=False, account_names=("A", "B", "C", "D"))
        now_iso = m.now_iso()
        for k in ("A", "B", "C", "D"):
            s.add_traffic(k, 10.0)
        r.cfg.th.tmax_hours = 100.0
        r.cfg.th.traffic_threshold_gb = 188.0
        r.cfg.billing = m.BillingCfg(enabled=True, threshold_usd=Decimal("10"))

        # A: completely eligible
        r._last_obs["A"] = m.InstanceObs(exists=True, obs=m.OBS_STOPPED_SC)
        s.set_runtime("A", 3600)
        s.record_bill_budget("A", m.current_month(), Decimal("1.5"))

        # B: unknown obs + arrears + cooldown
        r._last_obs["B"] = m.InstanceObs(obs=m.OBS_UNKNOWN)
        r._arrears.add("B")
        r._target_backoff["B"] = (1, time.time() + 900)

        # C: missing target (NOT_FOUND) + runtime limit + traffic limit
        r._last_obs["C"] = m.InstanceObs(exists=False, obs=m.OBS_NOT_FOUND)
        s.set_runtime("C", 100 * 3600)
        s.add_traffic("C", 190.0)

        # D: recycling lock + billing budget exceeded
        r._last_obs["D"] = m.InstanceObs(exists=True, obs=m.OBS_RUNNING, lock_recycling=True)
        s.record_bill_budget("D", m.current_month(), Decimal("10.0"))

        snap = build_snapshot(r, {"A": now_str if (now_str := now_iso) else ""}, now_iso)
        by_key = {acc["key"]: acc for acc in snap["accounts"]}

        self.assertEqual(by_key["A"]["eligibility_reasons"], [])
        self.assertEqual(by_key["A"]["runtime_hours"], 1.0)
        self.assertEqual(by_key["A"]["runtime_limit_hours"], 100.0)

        self.assertIn("实例观测状态未知", by_key["B"]["eligibility_reasons"])
        self.assertIn("账号欠费", by_key["B"]["eligibility_reasons"])
        self.assertIn("目标失败冷却中", by_key["B"]["eligibility_reasons"])

        self.assertIn("实例不存在", by_key["C"]["eligibility_reasons"])
        self.assertIn("本月运行时长已达上限", by_key["C"]["eligibility_reasons"])
        self.assertIn("本月流量已达保护阈值", by_key["C"]["eligibility_reasons"])

        self.assertIn("实例收到回收预警", by_key["D"]["eligibility_reasons"])
        self.assertIn("本月账单已达保护阈值", by_key["D"]["eligibility_reasons"])

    def test_billing_modes_never_fabricate_zero(self):
        r, f, s, j, tg = self._world()
        r._last_obs = {k: m.InstanceObs(exists=True, obs=m.OBS_STOPPED_SC) for k in ("A", "B")}
        now_iso = m.now_iso()

        # Disabled -> None
        r.cfg.billing = m.BillingCfg(enabled=False)
        snap = build_snapshot(r, {}, now_iso)
        self.assertIsNone(snap["accounts"][0]["billing"])

        # Enabled without threshold -> cached summary with explicit amount=None
        r.cfg.billing = m.BillingCfg(enabled=True, threshold_usd=None)
        r._bill_cache_month = datetime.now(bq.BILL_TZ).strftime("%Y-%m")
        r._bill_cache["A"] = m.BillSnapshot(
            summary="  按量付费 · 税前金额小计：USD 2.500000",
            products=None,
            queried_at=datetime.now(bq.BILL_TZ).strftime("%Y-%m-%d %H:%M:%S UTC+8"),
            attempted_at=datetime.now(bq.BILL_TZ).strftime("%Y-%m-%d %H:%M:%S UTC+8"),
            attempted_mono=time.monotonic(),
            error="",
        )
        snap_cache = build_snapshot(r, {}, now_iso)
        by_key = {acc["key"]: acc for acc in snap_cache["accounts"]}
        self.assertIsNotNone(by_key["A"]["billing"])
        self.assertIsNone(by_key["A"]["billing"]["amount"])
        self.assertIn("USD 2.500000", by_key["A"]["billing"]["summary"])
        self.assertIsNone(by_key["B"]["billing"])

        # Budget guard enabled -> failed query preserves amount=None (not 0)
        r.cfg.billing = m.BillingCfg(enabled=True, threshold_usd=Decimal("10"))
        s.record_bill_budget("A", m.current_month(), None, "账单请求失败（Timeout）")
        s.record_bill_budget("B", m.current_month(), Decimal("3.25"))
        snap_guard = build_snapshot(r, {}, now_iso)
        by_guard = {acc["key"]: acc for acc in snap_guard["accounts"]}
        self.assertIsNone(by_guard["A"]["billing"]["amount"])
        self.assertIn("账单请求失败", by_guard["A"]["billing"]["error"])
        self.assertEqual(by_guard["B"]["billing"]["amount"], 3.25)
        self.assertEqual(by_guard["B"]["billing"]["currency"], "USD")
        self.assertIsNone(by_guard["B"]["billing"]["error"])

    def test_sanitizes_events_and_scrubs_secrets_and_raw_cloud_errors(self):
        r, f, s, j, tg = self._world()
        ak = "LTAI5tSecretKeyIdExample123"
        sk = "SuperSecretAccessKeyValue987"
        bot = "987654321:AAH_FakeTelegramBotToken_XYZ"
        r.cfg.accounts["A"].access_key_id = ak
        r.cfg.accounts["A"].access_key_secret = sk
        r.cfg.tg.bot_token = bot
        r.cfg.billing = m.BillingCfg(enabled=True, threshold_usd=Decimal("10"))

        r._last_obs = {k: m.InstanceObs(exists=True, obs=m.OBS_RUNNING) for k in ("A", "B")}
        s.log_event("切换异常", f"obs=RUNNING T3 reason=manual ak={ak} sk={sk} https://api.telegram.org/bot{bot}/getUpdates")
        s.record_bill_budget("A", m.current_month(), None, f"TeaException RequestId=abc-123 AccessKeyId={ak} Signature={sk}")

        snap = build_snapshot(r, {}, m.now_iso())
        serialized = json.dumps(snap, ensure_ascii=False)

        self.assertNotIn(ak, serialized)
        self.assertNotIn(sk, serialized)
        self.assertNotIn(bot, serialized)
        self.assertNotIn("TeaException", serialized)
        self.assertNotIn("RequestId", serialized)
        self.assertNotIn("obs=RUNNING", serialized)
        self.assertIn("运行中", snap["events"][0]["message"])
        self.assertIn("确认目标服务可用", snap["events"][0]["message"])

        # Verify store.save also enforces scrubbing
        with tempfile.TemporaryDirectory() as d:
            store = StatusSnapshotStore(
                os.path.join(d, "s.db"),
                secrets=[ak, sk, bot],
            )
            self.addCleanup(store.close)
            store.save({
                **snap,
                "access_key_secret": sk,
                "events": [{"ts": "2026-11-17T14:30:00+08:00", "kind": "k", "message": f"bad {sk} {bot}"}],
            })
            loaded = store.load()
            loaded_json = json.dumps(loaded, ensure_ascii=False)
            self.assertNotIn(ak, loaded_json)
            self.assertNotIn(sk, loaded_json)
            self.assertNotIn(bot, loaded_json)
            self.assertNotIn("access_key_secret", loaded)


if __name__ == "__main__":
    unittest.main()
