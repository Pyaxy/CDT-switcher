"""Tests for Web UI snapshot building, secret redaction, API endpoints, actions, and SPA serving."""

from __future__ import annotations

import gzip
import http.client
import json
import logging
import os
import signal
import sys
import tempfile
import threading
import time
import unittest
from contextlib import ExitStack
from datetime import datetime, timedelta
from decimal import Decimal
from pathlib import Path
from unittest.mock import Mock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import cdt_switcher as m
from cdt_switcher import app, billing as bq, clock
from cdt_switcher.web.log_buffer import LogRingBuffer
from cdt_switcher.web.queries import build_monthly_analytics, build_traffic_analytics
from cdt_switcher.web.server import start_web_server
from cdt_switcher.web.snapshot import StatusSnapshotStore, build_snapshot, collect_secrets
from tests.mock_e2e import make_world, ticks


class SnapshotAndRedactionTests(unittest.TestCase):
    def _world(self, seed_traffic=True, account_names=("A", "B")):
        r, f, s, j, tg = make_world(seed_traffic=seed_traffic, account_names=account_names)
        self.addCleanup(s.close)
        return r, f, s, j, tg

    def test_snapshot_store_initial_persistence_and_corrupt_fallback(self):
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
            self.assertIn("summary", initial)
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
            store.close()

            reopened = StatusSnapshotStore(db_path, secrets=["MY_SUPER_SECRET_KEY"])
            self.addCleanup(reopened.close)
            loaded = reopened.load()
            self.assertEqual(loaded["duty"], "B")
            self.assertEqual(loaded["generated_at"], "2026-11-17T14:30:00+08:00")
            count = reopened._conn.execute("SELECT COUNT(*) FROM status_snapshot").fetchone()[0]
            self.assertEqual(count, 1)

            reopened._conn.execute("UPDATE status_snapshot SET payload = '{bad json' WHERE id = 1")
            reopened._conn.commit()
            fallback = reopened.load()
            self.assertEqual(fallback["state"], "UNKNOWN")
            self.assertIsNone(fallback["generated_at"])

    def test_build_snapshot_no_cloud_calls_and_enriched_fields(self):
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
        self.assertEqual(snap["scheduling_strategy"], "balanced")
        self.assertEqual(snap["stale_after_sec"], r.cfg.th.patrol_interval_sec * 3)
        self.assertEqual(snap["summary"]["total_accounts"], 2)
        self.assertEqual(snap["summary"]["eligible_accounts"], 2)
        self.assertFalse(snap["summary"]["has_stopped_km"])

        acc_a = snap["accounts"][0]
        for field in (
            "region", "instance_id", "eip", "service_port", "priority",
            "eip_bound", "duty_on", "lock_recycling", "backoff_until",
        ):
            self.assertIn(field, acc_a)
        self.assertEqual(acc_a["region"], "cn-hongkong")
        self.assertEqual(acc_a["instance_id"], "i-a")
        self.assertTrue(acc_a["duty_on"])
        self.assertIsNone(acc_a["service_probe"])
        self.assertIsNone(acc_a["quota_grace_until"])

    def test_status_projects_recent_tcp_checks_without_probing_again(self):
        r, clients, _, _, _ = self._world()
        checked = datetime(2026, 12, 1, 0, 0, 5, tzinfo=clock.APP_TZ)
        r._last_obs["A"] = m.InstanceObs(exists=True, obs=m.OBS_RUNNING, duty_on=True)
        r._last_obs["B"] = m.InstanceObs(exists=True, obs=m.OBS_STOPPED_SC)
        exact_probe = type(r)._probe_service

        with patch("cdt_switcher.rotator.socket.create_connection") as connect:
            with patch("cdt_switcher.rotator.time.time", return_value=checked.timestamp()):
                self.assertTrue(exact_probe(r, "A"))
            connect.assert_called_once_with((r.cfg.accounts["A"].eip, 443), timeout=3)
            snap = build_snapshot(r, generated_at=checked.isoformat())
            self.assertEqual(snap["accounts"][0]["service_probe"], {
                "ok": True, "checked_at": checked.isoformat(),
            })
            self.assertIsNone(snap["accounts"][1]["service_probe"])
            self.assertEqual(connect.call_count, 1)

            checked += timedelta(seconds=1)
            connect.side_effect = OSError("test failure")
            with patch("cdt_switcher.rotator.time.time", return_value=checked.timestamp()):
                self.assertFalse(exact_probe(r, "A"))
            snap = build_snapshot(r, generated_at=checked.isoformat())
            self.assertEqual(snap["accounts"][0]["service_probe"], {
                "ok": False, "checked_at": checked.isoformat(),
            })
            expired = checked + timedelta(seconds=snap["stale_after_sec"] + 1)
            stale = build_snapshot(r, generated_at=expired.isoformat())
            self.assertIsNone(stale["accounts"][0]["service_probe"])
            self.assertEqual(connect.call_count, 2)

        clients["A"].get_instance_obs = Mock(return_value=m.InstanceObs(
            exists=True, obs=m.OBS_STOPPED_SC,
        ))
        r._last_obs["A"] = r._observe_one("A")
        r._last_obs["A"] = m.InstanceObs(exists=True, obs=m.OBS_RUNNING)
        restarted = build_snapshot(r, generated_at=checked.isoformat())
        self.assertIsNone(restarted["accounts"][0]["service_probe"])

    def test_status_projects_only_current_matching_quota_stop_deadlines(self):
        r, _, _, j, _ = self._world(account_names=("A", "B", "C", "D", "E", "F", "G"))
        ref = datetime(2026, 12, 1, 0, 0, 5, tzinfo=clock.APP_TZ)
        deadline = ref - timedelta(seconds=2)
        j.save({"quota_deadlines": {
            "A": {"month": "2026-12", "instance_id": "i-a", "deadline": deadline.timestamp()},
            "B": {"month": "2026-11", "instance_id": "i-b", "deadline": deadline.timestamp()},
            "C": {"month": "2026-12", "instance_id": "i-other", "deadline": deadline.timestamp()},
            "D": {"month": "2026-12", "instance_id": "i-d", "deadline": deadline.timestamp()},
            "E": {"month": "2026-12", "instance_id": "i-e", "deadline": 10 ** 400},
            "F": {"month": "2026-12", "instance_id": "i-f", "deadline": deadline.timestamp()},
            "G": {"month": "2026-12", "instance_id": "i-g", "deadline": "invalid"},
        }})
        for key in r.cfg.accounts:
            r._last_obs[key] = m.InstanceObs(exists=True, obs=m.OBS_RUNNING)
        r._last_obs["D"] = m.InstanceObs(exists=True, obs=m.OBS_STOPPED_SC)
        r._last_obs["F"] = m.InstanceObs(exists=False, obs=m.OBS_NOT_FOUND)
        before = j.load()

        snap = build_snapshot(r, generated_at=ref.isoformat())

        self.assertEqual(snap["accounts"][0]["quota_grace_until"], deadline.isoformat())
        for acc in snap["accounts"][1:]:
            self.assertIsNone(acc["quota_grace_until"], acc["key"])
        self.assertEqual(j.load(), before)

    def test_analytics_gaps_use_raw_sampling_before_downsampling(self):
        r, _, s, _, _ = self._world(seed_traffic=False)
        start = datetime.now(clock.APP_TZ).replace(microsecond=0) - timedelta(hours=5)

        def stamp(offset):
            return (start + timedelta(minutes=offset)).isoformat()

        def row(account, offset, value):
            return stamp(offset), account, value

        r.cfg.th.traffic_interval_min = 20
        with patch.object(s, "query_traffic_series", return_value=[
            row("A", 0, 1), row("A", 20, 3), row("A", 40, 10), row("A", 60, 1),
            row("A", 140, 1), row("A", 160, 2), row("A", 180, 1),
            row("B", 60, 3), row("B", 0, 1), row("B", 120, 2),
        ]) as query:
            analytics = build_traffic_analytics(s, r.cfg, max_points=3)

        query.assert_called_once()
        first, second = analytics["series"]
        self.assertEqual([point["ts"] for point in first["points"]], [stamp(0), stamp(40), stamp(180)])
        self.assertEqual(first["gaps"], [{"from": stamp(60), "to": stamp(140)}])
        self.assertEqual(second["gaps"], [])

    def test_monthly_analytics_distinguishes_missing_runtime_from_zero(self):
        r, _, s, _, _ = self._world(seed_traffic=False)
        s.set_runtime("A", 0)
        result = build_monthly_analytics(s, r.cfg, months=3)
        first, _, latest = result["months"]

        self.assertTrue(result["data"][latest]["A"]["runtime_sampled"])
        self.assertFalse(result["data"][latest]["B"]["runtime_sampled"])
        self.assertFalse(result["data"][first]["A"]["runtime_sampled"])
        self.assertEqual(result["data"][latest]["A"]["runtime_hours"], 0)
        self.assertEqual(result["data"][latest]["B"]["runtime_hours"], 0)

    def test_enriched_transition_billing_products_and_summary(self):
        r, f, s, j, tg = self._world()
        now_str = m.now_iso()
        obs_at = {"A": now_str, "B": now_str}
        r.cfg.billing = m.BillingCfg(enabled=True, threshold_usd=Decimal("10"))
        r.cfg.th.probe_required_success = 4
        r._last_obs = {
            "A": m.InstanceObs(exists=True, obs=m.OBS_RUNNING, duty_on=True),
            "B": m.InstanceObs(exists=True, obs=m.OBS_STOPPED_KM, duty_on=False),
        }
        r._target_backoff["B"] = (2, time.time() + 600)
        s.add_traffic("A", 42.5)
        s.add_traffic("B", 17.5)
        s.record_bill_budget("A", m.current_month(), Decimal("2.50"))
        s.record_bill_budget("B", m.current_month(), Decimal("1.25"))
        r._bill_cache_month = datetime.now(bq.BILL_TZ).strftime("%Y-%m")
        r._bill_cache["A"] = m.BillSnapshot(
            summary="按量付费小计：USD 2.50",
            products="ECS: USD 1.50\nCDT: USD 1.00",
            queried_at=datetime.now(bq.BILL_TZ).strftime("%Y-%m-%d %H:%M:%S UTC+8"),
            attempted_at=datetime.now(bq.BILL_TZ).strftime("%Y-%m-%d %H:%M:%S UTC+8"),
            attempted_mono=time.monotonic(),
            error="",
        )
        j.save({
            "global_state": m.GS_TRANSITION,
            "duty_account": "A",
            "transition": {
                "step": "T3",
                "from": "A",
                "to": "B",
                "breaker": False,
                "started_at": time.time() - 30,
                "meta": {"reason": "manual", "t3_success": 2, "t2_backoff_idx": 1},
            },
        })

        snap = build_snapshot(r, obs_at, now_str)
        self.assertEqual(snap["state"], m.GS_TRANSITION)
        tr = snap["transition"]
        self.assertEqual(tr["step"], "T3")
        self.assertEqual(tr["from"], "A")
        self.assertEqual(tr["to"], "B")
        self.assertEqual(tr["reason"], "manual")
        self.assertTrue(tr["reason_label"])
        self.assertIsNotNone(tr["started_at"])
        self.assertFalse(tr["breaker"])
        self.assertEqual(tr["probe_ok"], 2)
        self.assertEqual(tr["probe_required"], 4)
        self.assertEqual(tr["nostock_attempts"], 1)

        summary = snap["summary"]
        self.assertEqual(summary["total_accounts"], 2)
        self.assertEqual(summary["eligible_accounts"], 1)
        self.assertEqual(summary["total_traffic_gb"], 60.0)
        self.assertEqual(summary["total_traffic_threshold_gb"], 376.0)
        self.assertEqual(summary["total_billing_usd"], 3.75)
        self.assertTrue(summary["has_stopped_km"])

        by_key = {a["key"]: a for a in snap["accounts"]}
        self.assertEqual(by_key["A"]["billing"]["amount"], 2.5)
        self.assertEqual(by_key["A"]["billing"]["highwater"], 2.5)
        self.assertEqual(by_key["A"]["billing"]["threshold_usd"], 10.0)
        self.assertIn("ECS: USD 1.50", by_key["A"]["billing"]["products"])
        self.assertIsNotNone(by_key["B"]["backoff_until"])

    def test_traffic_freshness_and_eligibility_constraints(self):
        r, f, s, j, tg = self._world(seed_traffic=False, account_names=("A", "B", "C", "D"))
        now_iso = m.now_iso()
        for k in ("A", "B", "C", "D"):
            s.add_traffic(k, 10.0)
        r.cfg.th.tmax_hours = 100.0
        r.cfg.th.traffic_threshold_gb = 188.0
        r.cfg.billing = m.BillingCfg(enabled=True, threshold_usd=Decimal("10"))

        r._last_obs["A"] = m.InstanceObs(exists=True, obs=m.OBS_STOPPED_SC)
        s.set_runtime("A", 3600)
        s.record_bill_budget("A", m.current_month(), Decimal("1.5"))

        r._last_obs["B"] = m.InstanceObs(obs=m.OBS_UNKNOWN)
        r._arrears.add("B")
        r._target_backoff["B"] = (1, time.time() + 900)

        r._last_obs["C"] = m.InstanceObs(exists=False, obs=m.OBS_NOT_FOUND)
        s.set_runtime("C", 100 * 3600)
        s.add_traffic("C", 190.0)

        r._last_obs["D"] = m.InstanceObs(exists=True, obs=m.OBS_RUNNING, lock_recycling=True)
        s.record_bill_budget("D", m.current_month(), Decimal("10.0"))

        snap = build_snapshot(r, {"A": now_iso}, now_iso)
        by_key = {acc["key"]: acc for acc in snap["accounts"]}

        self.assertEqual(by_key["A"]["eligibility_reasons"], [])
        self.assertIn("实例观测状态未知", by_key["B"]["eligibility_reasons"])
        self.assertIn("账号欠费", by_key["B"]["eligibility_reasons"])
        self.assertIn("目标失败冷却中", by_key["B"]["eligibility_reasons"])
        self.assertIn("实例不存在", by_key["C"]["eligibility_reasons"])
        self.assertIn("本月运行时长已达上限", by_key["C"]["eligibility_reasons"])
        self.assertIn("本月流量已达保护阈值", by_key["C"]["eligibility_reasons"])
        self.assertIn("实例收到回收预警", by_key["D"]["eligibility_reasons"])
        self.assertIn("本月账单已达保护阈值", by_key["D"]["eligibility_reasons"])

    def test_redacts_all_secrets_including_web_ui_password_and_komari_key(self):
        r, f, s, j, tg = self._world()
        ak = "LTAI5tSecretKeyIdExample123"
        sk = "SuperSecretAccessKeyValue987"
        bot = "987654321:AAH_FakeTelegramBotToken_XYZ"
        komari_key = "KomariSecretApiKeyValue777"
        web_pw = "WebUISuperSecretPass888"

        r.cfg.accounts["A"].access_key_id = ak
        r.cfg.accounts["A"].access_key_secret = sk
        r.cfg.tg.bot_token = bot
        r.cfg.realtime_traffic.api_key = komari_key
        r.cfg.web_ui.password = web_pw
        r.cfg.billing = m.BillingCfg(enabled=True, threshold_usd=Decimal("10"))

        secrets = collect_secrets(r.cfg)
        for sec in (ak, sk, bot, komari_key, web_pw):
            self.assertIn(sec, secrets)

        r._last_obs = {k: m.InstanceObs(exists=True, obs=m.OBS_RUNNING) for k in ("A", "B")}
        s.log_event(
            "切换异常",
            f"obs=RUNNING ak={ak} sk={sk} bot={bot} komari={komari_key} pw={web_pw}",
        )
        s.record_bill_budget(
            "A",
            m.current_month(),
            None,
            f"TeaException RequestId=abc-123 AccessKeyId={ak} Signature={sk}",
        )

        snap = build_snapshot(r, {}, m.now_iso())
        serialized = json.dumps(snap, ensure_ascii=False)
        for sec in (ak, sk, bot, komari_key, web_pw, "TeaException", "RequestId"):
            self.assertNotIn(sec, serialized)

        with tempfile.TemporaryDirectory() as d:
            store = StatusSnapshotStore(os.path.join(d, "s.db"), secrets=secrets)
            self.addCleanup(store.close)
            store.save({
                **snap,
                "password": web_pw,
                "access_key_secret": sk,
                "events": [{"ts": "2026-11-17T14:30:00+08:00", "kind": "k", "message": f"leak {web_pw} {komari_key}"}],
            })
            loaded = store.load()
            loaded_json = json.dumps(loaded, ensure_ascii=False)
            for sec in (ak, sk, bot, komari_key, web_pw):
                self.assertNotIn(sec, loaded_json)
            self.assertNotIn("password", loaded)
            self.assertNotIn("access_key_secret", loaded)

    def test_billing_refresh_without_budget_guard_and_app_lifecycle(self):
        r, f, store, sj, tg = self._world()
        r.cfg.billing.enabled = True
        r.cfg.web_ui.enabled = True
        self.assertIsNone(r.cfg.billing.threshold_usd)
        with patch.object(r, "_billing_report_text") as refresh:
            r.billing_job()
            refresh.assert_called_once_with(force=True)

        with tempfile.TemporaryDirectory() as d:
            cfg = m.Config(
                accounts={"A": m.AccountCfg("A", "cn-hongkong", "key", "secret", "i-a", "127.0.0.1", 443)},
                tg=m.TGCfg(bot_token="", chat_ids=[], enabled=False),
                th=m.Thresholds(
                    db_path=str(Path(d) / "db"),
                    state_path=str(Path(d) / "state"),
                    patrol_interval_sec=23,
                ),
                web_ui=m.WebUICfg(enabled=True, read_only=True),
            )
            handlers = {}
            scheduler = Mock(running=True)
            scheduler.start.side_effect = lambda: handlers[signal.SIGTERM](signal.SIGTERM, None)
            server = Mock()
            captured = {}

            def fake_start(c, snap_store, st, rot, log_buf):
                captured["snap_store"] = snap_store
                captured["log_buf"] = log_buf
                self.assertEqual(snap_store.load()["stale_after_sec"], 69)
                self.assertIsInstance(log_buf, LogRingBuffer)
                return server

            pkg_logger = logging.getLogger("cdt_switcher")
            before_handlers = set(pkg_logger.handlers)
            with ExitStack() as stack:
                stack.enter_context(patch.object(app, "BackgroundScheduler", return_value=scheduler))
                stack.enter_context(patch.object(signal, "signal", side_effect=lambda s, h: handlers.update({s: h})))
                stack.enter_context(patch.object(m.Rotator, "tick"))
                stack.enter_context(patch.object(m.Rotator, "traffic_job"))
                stack.enter_context(patch.object(app, "start_web_server", side_effect=fake_start))
                app._run(cfg)

            server.shutdown.assert_called_once()
            server.server_close.assert_called_once()
            self.assertTrue(captured["snap_store"]._closed)
            self.assertNotIn(captured["log_buf"], pkg_logger.handlers)
            self.assertEqual(set(pkg_logger.handlers), before_handlers)

    def test_month_rollover_excludes_previous_month_traffic_from_summary(self):
        r, f, s, j, tg = self._world(seed_traffic=False, account_names=("A", "B"))
        r._last_obs = {
            "A": m.InstanceObs(exists=True, obs=m.OBS_RUNNING, duty_on=True),
            "B": m.InstanceObs(exists=True, obs=m.OBS_STOPPED_SC, duty_on=False),
        }
        # Only account A has a previous-month snapshot (2026-11-30); B has none
        s._conn.execute(
            "INSERT INTO traffic_snapshots (ts, account, gb) VALUES (?, ?, ?)",
            ("2026-11-30T23:55:00", "A", 180.0),
        )
        s._conn.commit()

        dec_now = "2026-12-01T00:10:00+08:00"
        snap0 = build_snapshot(r, {"A": dec_now, "B": dec_now}, dec_now)
        by_key0 = {a["key"]: a for a in snap0["accounts"]}
        self.assertEqual(by_key0["A"]["traffic_gb"], 180.0)
        self.assertFalse(by_key0["A"]["traffic_current_month"])
        self.assertFalse(by_key0["B"]["traffic_current_month"])
        self.assertIsNone(snap0["summary"]["total_traffic_gb"])
        self.assertEqual(snap0["summary"]["traffic_sampled_accounts"], 0)
        self.assertEqual(snap0["summary"]["traffic_missing_accounts"], 2)
        self.assertTrue(snap0["summary"]["traffic_incomplete"])

        # Partial current-month sampling: B sampled in Dec, A still only Nov
        s._conn.execute(
            "INSERT INTO traffic_snapshots (ts, account, gb) VALUES (?, ?, ?)",
            ("2026-12-01T00:08:00", "B", 3.5),
        )
        s._conn.commit()

        snap1 = build_snapshot(r, {"A": dec_now, "B": dec_now}, dec_now)
        by_key1 = {a["key"]: a for a in snap1["accounts"]}
        self.assertFalse(by_key1["A"]["traffic_current_month"])
        self.assertTrue(by_key1["B"]["traffic_current_month"])
        self.assertEqual(snap1["summary"]["total_traffic_gb"], 3.5)
        self.assertEqual(snap1["summary"]["traffic_sampled_accounts"], 1)
        self.assertEqual(snap1["summary"]["traffic_missing_accounts"], 1)
        self.assertTrue(snap1["summary"]["traffic_incomplete"])

        # Complete current-month sampling: A also sampled in Dec
        s._conn.execute(
            "INSERT INTO traffic_snapshots (ts, account, gb) VALUES (?, ?, ?)",
            ("2026-12-01T00:09:00", "A", 1.5),
        )
        s._conn.commit()

        snap2 = build_snapshot(r, {"A": dec_now, "B": dec_now}, dec_now)
        by_key2 = {a["key"]: a for a in snap2["accounts"]}
        self.assertTrue(by_key2["A"]["traffic_current_month"])
        self.assertTrue(by_key2["B"]["traffic_current_month"])
        self.assertEqual(snap2["summary"]["total_traffic_gb"], 5.0)
        self.assertEqual(snap2["summary"]["traffic_sampled_accounts"], 2)
        self.assertEqual(snap2["summary"]["traffic_missing_accounts"], 0)
        self.assertFalse(snap2["summary"]["traffic_incomplete"])

    def test_concurrent_web_billing_refresh_does_not_swallow_telegram_bill(self):
        r, f, s, j, tg = self._world()
        r.cfg.billing = m.BillingCfg(enabled=True, threshold_usd=None)
        r.cfg.tg = m.TGCfg(bot_token="123:tok", chat_ids=[1001], enabled=True)

        # Case 1: All-accounts refresh (target=None)
        started = threading.Event()
        release = threading.Event()
        calls: list[str | None] = []

        def fake_report(account=None, force=False):
            calls.append(account)
            started.set()
            release.wait(timeout=3.0)
            return f"💰 本月账单 report account={account}"

        with patch.object(r, "_billing_report_text", side_effect=fake_report):
            ok, _ = r.web_refresh_billing()
            self.assertTrue(ok)
            self.assertTrue(started.wait(timeout=3.0))

            # Telegram /bill arrives while Web refresh is still in-flight
            r._request_bill(None, notify_tg=True)
            release.set()
            assert r._bill_thread is not None
            r._bill_thread.join(timeout=5.0)

        self.assertEqual(calls, [None])
        self.assertTrue(
            any("💰 本月账单 report account=None" in msg for msg in tg.messages),
            f"Telegram bill report was swallowed! messages={tg.messages}",
        )

        # Case 2: Single-account refresh (target="A")
        tg.messages.clear()
        started.clear()
        release.clear()
        calls.clear()

        with patch.object(r, "_billing_report_text", side_effect=fake_report):
            ok, _ = r.web_refresh_billing(account="A")
            self.assertTrue(ok)
            self.assertTrue(started.wait(timeout=3.0))

            r._request_bill("A", notify_tg=True)
            release.set()
            assert r._bill_thread is not None
            r._bill_thread.join(timeout=5.0)

        self.assertEqual(calls, ["A"])
        self.assertTrue(
            any("💰 本月账单 report account=A" in msg for msg in tg.messages),
            f"Telegram single-account bill report was swallowed! messages={tg.messages}",
        )


class WebUIHTTPAPITests(unittest.TestCase):
    def _build_env(
        self,
        *,
        password="admin-password",
        read_only=False,
        billing_enabled=True,
        billing_threshold_usd: Decimal | None = Decimal("20"),
        tg_enabled=True,
    ):
        tmpdir = tempfile.TemporaryDirectory()
        self.addCleanup(tmpdir.cleanup)
        db_path = str(Path(tmpdir.name) / "api.db")

        rotator, fakes, old_store, sj, tg = make_world(seed_traffic=False, account_names=("A", "B"))
        old_store.close()
        store = m.StateStore(db_path)
        self.addCleanup(store.close)
        rotator.store = store
        rotator.cfg.th.state_path = str(Path(tmpdir.name) / "state.json")

        rotator.cfg.accounts["A"].access_key_id = "LTAI5tABCDEF1234567890"
        rotator.cfg.accounts["A"].access_key_secret = "SecretA-DoNotExpose-999"
        rotator.cfg.accounts["A"].instance_name = "香港节点A"
        rotator.cfg.accounts["B"].access_key_id = "SHORTKEY"
        rotator.cfg.accounts["B"].access_key_secret = "SecretB-DoNotExpose-888"
        rotator.cfg.accounts["B"].instance_name = "新加坡节点B"
        rotator.cfg.tg = m.TGCfg(
            bot_token="123456789:AAH_BotSecretToken_XYZ" if tg_enabled else "",
            chat_ids=[987654321] if tg_enabled else [],
            enabled=tg_enabled,
        )
        rotator.cfg.billing = m.BillingCfg(
            enabled=billing_enabled,
            threshold_usd=billing_threshold_usd if billing_enabled else None,
        )
        rotator.cfg.realtime_traffic = m.RealtimeTrafficCfg(
            enabled=True,
            api_key="KomariSecretKey-999",
        )
        rotator.cfg.web_ui = m.WebUICfg(
            enabled=True,
            listen="127.0.0.1:0",
            password=password,
            read_only=read_only,
        )
        rotator.cfg.env_overrides = {
            "web_ui.password": "WEB_UI_PASSWORD",
            "thresholds.traffic_threshold_gb": "TRAFFIC_THRESHOLD_GB",
        }

        # Seed analytics, events, and TG outbox data
        now = datetime.now(clock.APP_TZ).replace(tzinfo=None)
        for i in range(300):
            ts = (now - timedelta(minutes=300 - i)).isoformat(timespec="seconds")
            store._conn.execute(
                "INSERT INTO traffic_snapshots (ts, account, gb) VALUES (?, ?, ?)",
                (ts, "A", round(i * 0.1, 3)),
            )
        store._conn.execute(
            "INSERT INTO traffic_snapshots (ts, account, gb) VALUES (?, ?, ?)",
            ((now - timedelta(hours=2)).isoformat(timespec="seconds"), "B", 15.5),
        )
        store._conn.commit()
        store.set_runtime("A", 7200)
        store.set_runtime("B", 3600)
        if billing_enabled and billing_threshold_usd is not None:
            store.record_bill_budget("A", m.current_month(), Decimal("4.50"))
        store.log_event("临时调度", "切换到节点A SecretA-DoNotExpose-999")
        store.log_event("全局熔断", "触发全局保护停机")
        store.log_event("流量预警", "当班节点A 流量达到 85%")
        store.enqueue_tg_outbox(
            987654321,
            "测试通知含密文 SecretA-DoNotExpose-999",
            due_at=time.time(),
            created_at=time.time(),
            expires_at=time.time() + 3600,
        )

        secrets = collect_secrets(rotator.cfg)
        log_buf = LogRingBuffer(secrets=secrets)
        snap_store = StatusSnapshotStore(db_path, secrets=secrets)
        self.addCleanup(snap_store.close)
        rotator._snapshot_store = snap_store
        rotator._last_obs = {
            "A": m.InstanceObs(exists=True, obs=m.OBS_RUNNING, duty_on=True, eip_bound=True),
            "B": m.InstanceObs(exists=True, obs=m.OBS_STOPPED_SC, duty_on=False, eip_bound=True),
        }
        snap_store.save(build_snapshot(rotator, {"A": m.now_iso(), "B": m.now_iso()}, m.now_iso()))

        srv = start_web_server(rotator.cfg, snap_store, store, rotator, log_buf)
        self.addCleanup(lambda: (srv.shutdown(), srv.server_close()))
        return srv, rotator, store, snap_store, log_buf

    def _req(self, srv, method: str, path: str, *, headers=None, body=None):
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

    def _origin(self, srv) -> str:
        host, port = srv.server_address[:2]
        return f"http://{host}:{port}"

    def _login(self, srv, password: str) -> str:
        st, hdrs, raw = self._req(
            srv,
            "POST",
            "/api/auth/login",
            headers={"X-Requested-With": "fetch", "Origin": self._origin(srv)},
            body={"password": password},
        )
        self.assertEqual(st, 200, raw)
        return hdrs["set-cookie"].split(";", 1)[0]

    def _assert_security_headers(self, hdrs: dict, *, is_api: bool = True):
        for k in hdrs:
            self.assertFalse(k.startswith("access-control-"), f"unexpected CORS header: {k}")
        self.assertEqual(hdrs.get("x-content-type-options"), "nosniff")
        self.assertEqual(hdrs.get("x-frame-options"), "DENY")
        self.assertEqual(hdrs.get("referrer-policy"), "no-referrer")
        csp = hdrs.get("content-security-policy", "")
        self.assertIn("default-src 'none'", csp)
        self.assertIn("frame-ancestors 'none'", csp)
        if is_api:
            self.assertEqual(hdrs.get("cache-control"), "no-store")

    def test_management_html_gzip_etag_304_and_csp(self):
        html_path = Path(__file__).resolve().parents[1] / "cdt_switcher" / "web" / "management.html"
        self.assertTrue(html_path.is_file(), "cdt_switcher/web/management.html must be built before verification")
        raw_disk = html_path.read_bytes()
        self.assertGreater(len(raw_disk), 5000, "management.html looks unexpectedly tiny/empty")

        srv, *_ = self._build_env()
        # Plain GET /
        st, hdrs, raw = self._req(srv, "GET", "/")
        self.assertEqual(st, 200)
        self._assert_security_headers(hdrs, is_api=False)
        self.assertEqual(hdrs.get("content-type"), "text/html; charset=utf-8")
        self.assertEqual(raw, raw_disk)
        etag = hdrs.get("etag", "")
        self.assertTrue(etag)

        # Gzip GET /
        st_gz, hdrs_gz, raw_gz = self._req(srv, "GET", "/", headers={"Accept-Encoding": "gzip, deflate"})
        self.assertEqual(st_gz, 200)
        self.assertEqual(hdrs_gz.get("content-encoding"), "gzip")
        self.assertEqual(gzip.decompress(raw_gz), raw_disk)

        # ETag 304
        st_304, hdrs_304, raw_304 = self._req(srv, "GET", "/", headers={"If-None-Match": etag})
        self.assertEqual(st_304, 304)
        self.assertEqual(raw_304, b"")
        self._assert_security_headers(hdrs_304, is_api=False)

        # Non-/api SPA deep link returns HTML shell
        st_spa, _, raw_spa = self._req(srv, "GET", "/nodes")
        self.assertEqual(st_spa, 200)
        self.assertEqual(raw_spa, raw_disk)

    def test_all_read_endpoints_auth_filtering_and_redaction(self):
        srv, rotator, store, snap_store, log_buf = self._build_env()

        # Public /api/auth/me before login minimizes internal deployment flags
        st, hdrs, raw = self._req(srv, "GET", "/api/auth/me")
        self.assertEqual(st, 200)
        self._assert_security_headers(hdrs)
        me = json.loads(raw.decode("utf-8"))
        self.assertFalse(me["authenticated"])
        self.assertTrue(me["auth_required"])
        self.assertFalse(me["public_access"])
        self.assertTrue(me["read_only"])
        self.assertEqual(me["version"], "")
        self.assertFalse(me["telegram_enabled"])
        self.assertFalse(me["billing_enabled"])
        self.assertFalse(me["realtime_traffic_enabled"])
        self.assertFalse(me["managed_by_systemd"])

        # Protected endpoints require auth
        for path in (
            "/api/status",
            "/api/analytics/traffic",
            "/api/analytics/monthly",
            "/api/events",
            "/api/logs",
            "/api/telegram/outbox",
            "/api/config",
        ):
            with self.subTest(unauth_path=path):
                st_u, _, _ = self._req(srv, "GET", path)
                self.assertEqual(st_u, 401)

        cookie = self._login(srv, "admin-password")
        auth_hdr = {"Cookie": cookie}

        # Authenticated /api/auth/me exposes full deployment capabilities
        st_me2, _, raw_me2 = self._req(srv, "GET", "/api/auth/me", headers=auth_hdr)
        self.assertEqual(st_me2, 200)
        me2 = json.loads(raw_me2.decode("utf-8"))
        self.assertTrue(me2["authenticated"])
        self.assertFalse(me2["read_only"])
        self.assertTrue(me2["telegram_enabled"])
        self.assertTrue(me2["billing_enabled"])
        self.assertTrue(me2["realtime_traffic_enabled"])
        self.assertTrue(bool(me2["version"]))
        self.assertIn("managed_by_systemd", me2)

        # /api/status
        st, hdrs, raw = self._req(srv, "GET", "/api/status", headers=auth_hdr)
        self.assertEqual(st, 200)
        self._assert_security_headers(hdrs)
        status_data = json.loads(raw.decode("utf-8"))
        self.assertIn("server_time_epoch", status_data)
        self.assertEqual(status_data["duty"], "A")
        self.assertEqual(status_data["summary"]["total_accounts"], 2)

        # /api/analytics/traffic (downsampling <= 240 points + invalid range 400)
        st, _, raw = self._req(srv, "GET", "/api/analytics/traffic?range=7d", headers=auth_hdr)
        self.assertEqual(st, 200)
        t_data = json.loads(raw.decode("utf-8"))
        self.assertEqual(t_data["range"], "7d")
        self.assertEqual(t_data["threshold_gb"], 188.0)
        series_by_acc = {s["account"]: s for s in t_data["series"]}
        self.assertLessEqual(len(series_by_acc["A"]["points"]), 240)
        self.assertGreater(len(series_by_acc["A"]["points"]), 100)
        self.assertEqual(len(series_by_acc["B"]["points"]), 1)

        st_bad, _, _ = self._req(srv, "GET", "/api/analytics/traffic?range=invalid", headers=auth_hdr)
        self.assertEqual(st_bad, 400)

        # /api/analytics/monthly
        st, _, raw = self._req(srv, "GET", "/api/analytics/monthly?months=3", headers=auth_hdr)
        self.assertEqual(st, 200)
        m_data = json.loads(raw.decode("utf-8"))
        self.assertEqual(len(m_data["months"]), 3)
        cur_month = m.current_month()
        self.assertEqual(m_data["data"][cur_month]["A"]["runtime_hours"], 2.0)
        self.assertEqual(m_data["data"][cur_month]["A"]["billing_usd"], 4.5)
        self.assertGreater(m_data["data"][cur_month]["A"]["peak_traffic_gb"], 0)

        # /api/events (filter, search, pagination, scrubbing)
        st, _, raw = self._req(srv, "GET", "/api/events?limit=2&offset=0", headers=auth_hdr)
        self.assertEqual(st, 200)
        ev_all = json.loads(raw.decode("utf-8"))
        self.assertEqual(ev_all["total"], 3)
        self.assertEqual(len(ev_all["items"]), 2)
        self.assertIn("临时调度", ev_all["kinds"])
        self.assertNotIn("SecretA-DoNotExpose-999", raw.decode("utf-8"))

        st, _, raw = self._req(srv, "GET", "/api/events?kind=%E5%85%A8%E5%B1%80%E7%86%94%E6%96%AD", headers=auth_hdr)
        self.assertEqual(st, 200)
        ev_kind = json.loads(raw.decode("utf-8"))
        self.assertEqual(ev_kind["total"], 1)
        self.assertEqual(ev_kind["items"][0]["kind"], "全局熔断")

        st, _, raw = self._req(srv, "GET", "/api/events?q=85%25", headers=auth_hdr)
        self.assertEqual(st, 200)
        ev_q = json.loads(raw.decode("utf-8"))
        self.assertEqual(ev_q["total"], 1)
        self.assertIn("85%", ev_q["items"][0]["message"])

        # /api/logs (incremental after_seq, level filter, secret scrubbing)
        test_logger = logging.getLogger("cdt_switcher.test_logs")
        test_logger.setLevel(logging.INFO)
        test_logger.addHandler(log_buf)
        self.addCleanup(lambda: test_logger.removeHandler(log_buf))
        test_logger.info("info msg with SecretA-DoNotExpose-999 and admin-password")
        test_logger.warning("warn msg about KomariSecretKey-999")
        test_logger.error("error msg about 123456789:AAH_BotSecretToken_XYZ")

        st, _, raw = self._req(srv, "GET", "/api/logs?after_seq=0", headers=auth_hdr)
        self.assertEqual(st, 200)
        logs1 = json.loads(raw.decode("utf-8"))
        self.assertEqual(len(logs1["items"]), 3)
        raw_text = raw.decode("utf-8")
        for sec in ("SecretA-DoNotExpose-999", "admin-password", "KomariSecretKey-999", "AAH_BotSecretToken_XYZ"):
            self.assertNotIn(sec, raw_text)
        seq_after_3 = logs1["latest_seq"]

        test_logger.error("second error line")
        st, _, raw = self._req(srv, "GET", f"/api/logs?after_seq={seq_after_3}&level=ERROR", headers=auth_hdr)
        self.assertEqual(st, 200)
        logs2 = json.loads(raw.decode("utf-8"))
        self.assertEqual(len(logs2["items"]), 1)
        self.assertEqual(logs2["items"][0]["level"], "ERROR")
        self.assertIn("second error line", logs2["items"][0]["message"])

        # /api/telegram/outbox (masked chat_id + scrubbed preview)
        st, _, raw = self._req(srv, "GET", "/api/telegram/outbox", headers=auth_hdr)
        self.assertEqual(st, 200)
        outbox = json.loads(raw.decode("utf-8"))
        self.assertTrue(outbox["enabled"])
        self.assertEqual(outbox["counts"]["pending"], 1)
        self.assertEqual(outbox["items"][0]["recipient"], "***4321")
        self.assertNotIn("987654321", raw.decode("utf-8"))
        self.assertNotIn("SecretA-DoNotExpose-999", raw.decode("utf-8"))

        # /api/config (masked secrets + env_overrides)
        st, _, raw = self._req(srv, "GET", "/api/config", headers=auth_hdr)
        self.assertEqual(st, 200)
        cfg_text = raw.decode("utf-8")
        for sec in (
            "SecretA-DoNotExpose-999",
            "SecretB-DoNotExpose-888",
            "AAH_BotSecretToken_XYZ",
            "KomariSecretKey-999",
            "admin-password",
            "LTAI5tABCDEF1234567890",
        ):
            self.assertNotIn(sec, cfg_text)
        cfg_data = json.loads(cfg_text)
        accs = {a["key"]: a for a in cfg_data["accounts"]}
        self.assertEqual(accs["A"]["access_key_id"], "LTAI****7890")
        self.assertTrue(accs["A"]["access_key_secret_configured"])
        self.assertEqual(accs["B"]["access_key_id"], "****")
        self.assertTrue(cfg_data["telegram"]["bot_token_configured"])
        self.assertTrue(cfg_data["realtime_traffic"]["api_key_configured"])
        self.assertTrue(cfg_data["web_ui"]["password_configured"])
        self.assertEqual(cfg_data["env_overrides"]["web_ui.password"], "WEB_UI_PASSWORD")

        # Unknown API route -> 404, wrong method -> 405, invalid JSON -> 400, >64KiB -> 413
        post_csrf = {**auth_hdr, "X-Requested-With": "fetch", "Origin": self._origin(srv)}
        self.assertEqual(self._req(srv, "GET", "/api/nonexistent", headers=auth_hdr)[0], 404)
        self.assertEqual(
            self._req(srv, "POST", "/api/status", headers=post_csrf)[0],
            405,
        )
        self.assertEqual(
            self._req(
                srv,
                "POST",
                "/api/actions/switch",
                headers=post_csrf,
                body=b"{invalid json",
            )[0],
            400,
        )
        self.assertEqual(
            self._req(
                srv,
                "POST",
                "/api/actions/switch",
                headers=post_csrf,
                body=b" " * (65 * 1024),
            )[0],
            413,
        )

    def test_control_actions_and_read_only_mode(self):
        srv, rotator, *_ = self._build_env(password="ctrl-pass", read_only=False, billing_enabled=True)
        cookie = self._login(srv, "ctrl-pass")
        post_hdrs = {"Cookie": cookie, "X-Requested-With": "fetch", "Origin": self._origin(srv)}

        # Switch auto & specific & unknown account
        st, _, raw = self._req(srv, "POST", "/api/actions/switch", headers=post_hdrs, body={})
        self.assertEqual(st, 200, raw)
        self.assertEqual(rotator.intents.get_nowait()["type"], "SWITCH")

        st, _, raw = self._req(srv, "POST", "/api/actions/switch", headers=post_hdrs, body={"account": "B"})
        self.assertEqual(st, 200, raw)
        intent = rotator.intents.get_nowait()
        self.assertEqual(intent["type"], "SWITCH")
        self.assertEqual(intent["account"], "B")

        st, _, _ = self._req(srv, "POST", "/api/actions/switch", headers=post_hdrs, body={"account": "UNKNOWN"})
        self.assertEqual(st, 400)

        # Breaker requires confirm: true
        st, _, raw = self._req(srv, "POST", "/api/actions/breaker", headers=post_hdrs, body={})
        self.assertEqual(st, 400)
        self.assertEqual(json.loads(raw.decode("utf-8"))["error"], "confirmation_required")

        st, _, raw = self._req(srv, "POST", "/api/actions/breaker", headers=post_hdrs, body={"confirm": False})
        self.assertEqual(st, 400)

        st, _, raw = self._req(srv, "POST", "/api/actions/breaker", headers=post_hdrs, body={"confirm": True})
        self.assertEqual(st, 200, raw)
        self.assertTrue(rotator._breaker_requested.is_set())
        rotator._breaker_requested.clear()

        # Resume
        st, _, raw = self._req(srv, "POST", "/api/actions/resume", headers=post_hdrs, body={})
        self.assertEqual(st, 200, raw)
        self.assertEqual(rotator.intents.get_nowait()["type"], "RESUME")

        # Refresh traffic + cooldown (429 on immediate repeat)
        st1, _, raw1 = self._req(srv, "POST", "/api/actions/refresh-traffic", headers=post_hdrs, body={})
        self.assertEqual(st1, 200, raw1)
        self.assertEqual(rotator.intents.get_nowait()["type"], "TRAFFIC_REFRESH")

        st2, _, raw2 = self._req(srv, "POST", "/api/actions/refresh-traffic", headers=post_hdrs, body={})
        self.assertEqual(st2, 429, raw2)
        self.assertFalse(json.loads(raw2.decode("utf-8"))["ok"])

        # Refresh billing (mock _request_bill to avoid background cloud call)
        with patch.object(rotator, "_request_bill") as req_bill:
            st, _, raw = self._req(srv, "POST", "/api/actions/refresh-billing", headers=post_hdrs, body={"account": "A"})
            self.assertEqual(st, 200, raw)
            req_bill.assert_called_once_with("A", notify_tg=False)

            st_bad, _, _ = self._req(
                srv, "POST", "/api/actions/refresh-billing", headers=post_hdrs, body={"account": "NOPE"}
            )
            self.assertEqual(st_bad, 400)

        # Read-only mode: loopback without password returns 403 on ALL /api/actions/*
        srv_ro, *_ = self._build_env(password="", read_only=True, billing_enabled=True)
        ro_hdrs = {"X-Requested-With": "fetch", "Origin": self._origin(srv_ro)}
        for action, payload in (
            ("/api/actions/switch", {}),
            ("/api/actions/breaker", {"confirm": True}),
            ("/api/actions/resume", {}),
            ("/api/actions/refresh-traffic", {}),
            ("/api/actions/refresh-billing", {}),
        ):
            with self.subTest(action=action):
                st_ro, _, raw_ro = self._req(srv_ro, "POST", action, headers=ro_hdrs, body=payload)
                self.assertEqual(st_ro, 403)
                data_ro = json.loads(raw_ro.decode("utf-8"))
                self.assertEqual(data_ro["error"], "read_only")
                self.assertFalse(data_ro["ok"])

    def test_query_only_billing_populates_snapshot_summary_and_monthly_analytics(self):
        srv, rotator, store, snap_store, _ = self._build_env(
            password="bill-pass",
            billing_enabled=True,
            billing_threshold_usd=None,
        )

        def fake_query_overview(account, month):
            if account.key == "A":
                return [
                    bq.BillRow(product="ECS", kind="PayAsYouGoBill", currency="USD", pretax=Decimal("2.20")),
                    bq.BillRow(product="CDT", kind="PayAsYouGoBill", currency="USD", pretax=Decimal("1.00")),
                ]
            return [
                bq.BillRow(product="ECS", kind="PayAsYouGoBill", currency="USD", pretax=Decimal("1.80")),
            ]

        with patch.object(bq, "query_overview", side_effect=fake_query_overview):
            rotator.billing_job()

        # Guard table must stay empty in query-only mode
        budget_count = store._conn.execute("SELECT COUNT(*) FROM bill_budget").fetchone()[0]
        self.assertEqual(budget_count, 0)

        snap_store.save(build_snapshot(rotator, {"A": m.now_iso(), "B": m.now_iso()}, m.now_iso()))
        cookie = self._login(srv, "bill-pass")
        auth_hdr = {"Cookie": cookie}

        # /api/auth/me exposes billing_enabled=True and billing_guard_enabled=False
        st_me, _, raw_me = self._req(srv, "GET", "/api/auth/me", headers=auth_hdr)
        self.assertEqual(st_me, 200)
        me = json.loads(raw_me.decode("utf-8"))
        self.assertTrue(me["billing_enabled"])
        self.assertFalse(me["billing_guard_enabled"])

        # /api/status exposes per-account billing.amount and summary.total_billing_usd
        st_s, _, raw_s = self._req(srv, "GET", "/api/status", headers=auth_hdr)
        self.assertEqual(st_s, 200)
        status_data = json.loads(raw_s.decode("utf-8"))
        self.assertTrue(status_data["summary"]["billing_enabled"])
        self.assertFalse(status_data["summary"]["billing_guard_enabled"])
        self.assertEqual(status_data["summary"]["total_billing_usd"], 5.0)
        self.assertEqual(status_data["summary"]["billing_sampled_accounts"], 2)
        self.assertEqual(status_data["summary"]["billing_missing_accounts"], 0)
        self.assertFalse(status_data["summary"]["billing_incomplete"])
        by_key = {a["key"]: a for a in status_data["accounts"]}
        self.assertEqual(by_key["A"]["billing"]["amount"], 3.2)
        self.assertEqual(by_key["A"]["billing"]["currency"], "USD")
        self.assertIsNone(by_key["A"]["billing"]["threshold_usd"])
        self.assertEqual(by_key["B"]["billing"]["amount"], 1.8)

        # /api/analytics/monthly populates billing_usd in query-only mode
        st_m, _, raw_m = self._req(srv, "GET", "/api/analytics/monthly?months=3", headers=auth_hdr)
        self.assertEqual(st_m, 200)
        m_data = json.loads(raw_m.decode("utf-8"))
        cur_month = m.current_month()
        self.assertEqual(m_data["data"][cur_month]["A"]["billing_usd"], 3.2)
        self.assertEqual(m_data["data"][cur_month]["B"]["billing_usd"], 1.8)

    def test_partial_billing_coverage_summary_states(self):
        srv, rotator, store, snap_store, _ = self._build_env(
            password="bill-partial-pass",
            billing_enabled=True,
            billing_threshold_usd=None,
        )
        cookie = self._login(srv, "bill-partial-pass")
        auth_hdr = {"Cookie": cookie}

        # State 1: 0 accounts sampled -> total_billing_usd is None, billing_incomplete is True
        snap_store.save(build_snapshot(rotator, {"A": m.now_iso(), "B": m.now_iso()}, m.now_iso()))
        st0, _, raw0 = self._req(srv, "GET", "/api/status", headers=auth_hdr)
        self.assertEqual(st0, 200)
        sum0 = json.loads(raw0.decode("utf-8"))["summary"]
        self.assertIsNone(sum0["total_billing_usd"])
        self.assertEqual(sum0["billing_sampled_accounts"], 0)
        self.assertEqual(sum0["billing_missing_accounts"], 2)
        self.assertTrue(sum0["billing_incomplete"])

        # State 2: Partial billing query (A returns $12.50, B times out/fails)
        def fake_partial_query(account, month):
            if account.key == "A":
                return [
                    bq.BillRow(product="ECS", kind="PayAsYouGoBill", currency="USD", pretax=Decimal("10.00")),
                    bq.BillRow(product="CDT", kind="PayAsYouGoBill", currency="USD", pretax=Decimal("2.50")),
                ]
            raise TimeoutError("billing api timed out")

        with patch.object(bq, "query_overview", side_effect=fake_partial_query):
            rotator.billing_job()

        snap_store.save(build_snapshot(rotator, {"A": m.now_iso(), "B": m.now_iso()}, m.now_iso()))
        st1, _, raw1 = self._req(srv, "GET", "/api/status", headers=auth_hdr)
        self.assertEqual(st1, 200)
        data1 = json.loads(raw1.decode("utf-8"))
        sum1 = data1["summary"]
        self.assertEqual(sum1["total_billing_usd"], 12.5)
        self.assertEqual(sum1["billing_sampled_accounts"], 1)
        self.assertEqual(sum1["billing_missing_accounts"], 1)
        self.assertTrue(sum1["billing_incomplete"])
        by_key1 = {a["key"]: a for a in data1["accounts"]}
        self.assertEqual(by_key1["A"]["billing"]["amount"], 12.5)
        self.assertIsNone(by_key1["B"]["billing"]["amount"])
        self.assertTrue(by_key1["B"]["billing"]["error"])

        # State 3: All accounts sampled -> billing_incomplete is False
        def fake_complete_query(account, month):
            if account.key == "A":
                return [
                    bq.BillRow(product="ECS", kind="PayAsYouGoBill", currency="USD", pretax=Decimal("12.50")),
                ]
            return [
                bq.BillRow(product="ECS", kind="PayAsYouGoBill", currency="USD", pretax=Decimal("7.50")),
            ]

        with patch.object(bq, "query_overview", side_effect=fake_complete_query):
            rotator.billing_job()

        snap_store.save(build_snapshot(rotator, {"A": m.now_iso(), "B": m.now_iso()}, m.now_iso()))
        st2, _, raw2 = self._req(srv, "GET", "/api/status", headers=auth_hdr)
        self.assertEqual(st2, 200)
        sum2 = json.loads(raw2.decode("utf-8"))["summary"]
        self.assertEqual(sum2["total_billing_usd"], 20.0)
        self.assertEqual(sum2["billing_sampled_accounts"], 2)
        self.assertEqual(sum2["billing_missing_accounts"], 0)
        self.assertFalse(sum2["billing_incomplete"])

        # State 4: Billing disabled -> total_billing_usd is None, sampled/missing 0, incomplete False
        rotator.cfg.billing = m.BillingCfg(enabled=False, threshold_usd=None)
        snap_disabled = build_snapshot(rotator, {"A": m.now_iso(), "B": m.now_iso()}, m.now_iso())
        sum_dis = snap_disabled["summary"]
        self.assertIsNone(sum_dis["total_billing_usd"])
        self.assertEqual(sum_dis["billing_sampled_accounts"], 0)
        self.assertEqual(sum_dis["billing_missing_accounts"], 0)
        self.assertFalse(sum_dis["billing_incomplete"])

    def test_logs_endpoint_stream_id_and_restart_reset(self):
        srv1, rotator1, store1, snap_store1, log_buf1 = self._build_env(password="log-pass")
        cookie1 = self._login(srv1, "log-pass")
        auth_hdr1 = {"Cookie": cookie1}

        logger1 = logging.getLogger("cdt_switcher.test_restart_logs_1")
        logger1.setLevel(logging.INFO)
        logger1.addHandler(log_buf1)
        self.addCleanup(lambda: logger1.removeHandler(log_buf1))
        logger1.info("proc1 line one")
        logger1.info("proc1 line two")

        # Initial fetch returns stream_id and reset=False
        st, _, raw = self._req(srv1, "GET", "/api/logs?after_seq=0", headers=auth_hdr1)
        self.assertEqual(st, 200)
        res1 = json.loads(raw.decode("utf-8"))
        stream_id_1 = res1["stream_id"]
        self.assertTrue(stream_id_1)
        self.assertFalse(res1["reset"])
        self.assertEqual(res1["latest_seq"], 2)
        self.assertEqual(len(res1["items"]), 2)

        # Normal incremental poll with matching stream_id -> reset=False, no new items
        st, _, raw = self._req(
            srv1, "GET", f"/api/logs?after_seq=2&stream_id={stream_id_1}", headers=auth_hdr1
        )
        self.assertEqual(st, 200)
        res_idle = json.loads(raw.decode("utf-8"))
        self.assertEqual(res_idle["stream_id"], stream_id_1)
        self.assertFalse(res_idle["reset"])
        self.assertEqual(res_idle["items"], [])

        # Stale cursor (after_seq > latest_seq) -> reset=True with full current logs
        st, _, raw = self._req(
            srv1, "GET", f"/api/logs?after_seq=999&stream_id={stream_id_1}", headers=auth_hdr1
        )
        self.assertEqual(st, 200)
        res_stale = json.loads(raw.decode("utf-8"))
        self.assertTrue(res_stale["reset"])
        self.assertEqual(res_stale["stream_id"], stream_id_1)
        self.assertEqual(len(res_stale["items"]), 2)
        self.assertEqual(res_stale["latest_seq"], 2)

        # Simulated process restart: new LogRingBuffer with a new stream_id and seq starting at 1
        srv2, _, _, _, log_buf2 = self._build_env(password="log-pass")
        cookie2 = self._login(srv2, "log-pass")
        auth_hdr2 = {"Cookie": cookie2}
        logger2 = logging.getLogger("cdt_switcher.test_restart_logs_2")
        logger2.setLevel(logging.INFO)
        logger2.addHandler(log_buf2)
        self.addCleanup(lambda: logger2.removeHandler(log_buf2))
        logger2.info("proc2 line one")
        logger2.info("proc2 line two")
        logger2.info("proc2 line three")

        # Client still sends old stream_id and after_seq=2 (<= new latest_seq 3!)
        # Server MUST detect stream_id mismatch, set reset=True, and return all new process logs from seq 1!
        st, _, raw = self._req(
            srv2, "GET", f"/api/logs?after_seq=2&stream_id={stream_id_1}", headers=auth_hdr2
        )
        self.assertEqual(st, 200)
        res_restarted = json.loads(raw.decode("utf-8"))
        self.assertTrue(res_restarted["reset"])
        self.assertNotEqual(res_restarted["stream_id"], stream_id_1)
        self.assertEqual(res_restarted["latest_seq"], 3)
        self.assertEqual(len(res_restarted["items"]), 3)
        self.assertIn("proc2 line one", res_restarted["items"][0]["message"])


if __name__ == "__main__":
    unittest.main()
