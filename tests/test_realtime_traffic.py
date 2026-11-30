"""Offline tests for Komari real-time traffic fusion and monthly accumulation."""

from __future__ import annotations

import json
import signal
import sqlite3
import sys
import tempfile
import unittest
from contextlib import ExitStack
from datetime import datetime, timezone
from pathlib import Path
from unittest.mock import Mock, patch

import requests
import yaml

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import cdt_switcher as m
from cdt_switcher import app, clock
from cdt_switcher.realtime_traffic import (
    KomariTrafficClient,
    NodeTrafficSample,
    compute_next_state,
    parse_sample_time,
)
from cdt_switcher.status.snapshot import build_snapshot, collect_secrets
from tests.mock_e2e import example_config, make_world, ticks


class RealtimeTrafficConfigTests(unittest.TestCase):
    def _write_cfg(self, raw: dict) -> str:
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        path = Path(directory.name) / "config.yaml"
        path.write_text(yaml.safe_dump(raw), encoding="utf-8")
        return str(path)

    def test_defaults_and_valid_komari_config(self):
        raw = example_config()
        raw.pop("realtime_traffic", None)
        cfg = m.load_config(self._write_cfg(raw))
        self.assertFalse(cfg.realtime_traffic.enabled)
        self.assertEqual(cfg.realtime_traffic.provider, "komari")
        self.assertEqual(cfg.realtime_traffic.counter_timezone, "Asia/Shanghai")

        raw["accounts"]["A"]["komari_uuid"] = "uuid-a"
        raw["accounts"]["B"]["komari_uuid"] = "uuid-b"
        raw["realtime_traffic"] = {
            "enabled": True,
            "provider": "komari",
            "base_url": "http://127.0.0.1:25774/",
            "api_key": "secret-komari-key",
            "interval_sec": 30,
            "stale_sec": 180,
            "max_rate_mbps": 1000,
            "counter_timezone": "Etc/UTC",
        }
        cfg2 = m.load_config(self._write_cfg(raw))
        self.assertTrue(cfg2.realtime_traffic.enabled)
        self.assertEqual(cfg2.realtime_traffic.base_url, "http://127.0.0.1:25774")
        self.assertEqual(cfg2.accounts["A"].komari_uuid, "uuid-a")
        self.assertEqual(cfg2.realtime_traffic.counter_timezone, "Etc/UTC")
        self.assertIn("secret-komari-key", collect_secrets(cfg2))

    def test_rejects_invalid_realtime_configs(self):
        bad_sections = [
            "invalid",
            {"enabled": "true"},
            {"enabled": True, "provider": "nezha"},
            {"enabled": True, "base_url": "ftp://127.0.0.1:25774"},
            {"enabled": True, "base_url": "http://127.0.0.1:wrong"},
            {"enabled": True, "base_url": "http://user:secret@127.0.0.1:25774"},
            {"enabled": True, "base_url": "http://127.0.0.1:25774/path?key=secret"},
            {"enabled": True, "base_url": "http://127.0.0.1:25774/#fragment"},
            {"enabled": True, "api_key": "YOUR_API_KEY"},
            {"enabled": True, "interval_sec": 0},
            {"enabled": True, "interval_sec": True},
            {"enabled": True, "interval_sec": 60, "stale_sec": 30},
            {"enabled": True, "max_rate_mbps": -1},
            {"enabled": True, "max_rate_mbps": True},
            {"enabled": True, "counter_timezone": "invalid/timezone"},
        ]
        for section in bad_sections:
            with self.subTest(section=section):
                raw = example_config()
                raw["accounts"]["A"]["komari_uuid"] = "uuid-a"
                raw["accounts"]["B"]["komari_uuid"] = "uuid-b"
                raw["realtime_traffic"] = section
                with self.assertRaises(ValueError):
                    m.load_config(self._write_cfg(raw))

        # Missing komari_uuid when enabled
        missing = example_config()
        missing["accounts"]["A"]["komari_uuid"] = "uuid-a"
        missing["realtime_traffic"] = {"enabled": True}
        with self.assertRaisesRegex(ValueError, "komari_uuid"):
            m.load_config(self._write_cfg(missing))

        # Duplicate komari_uuid across accounts
        dup = example_config()
        dup["accounts"]["A"]["komari_uuid"] = "same-uuid"
        dup["accounts"]["B"]["komari_uuid"] = "same-uuid"
        with self.assertRaisesRegex(ValueError, "komari_uuid"):
            m.load_config(self._write_cfg(dup))

    def test_enabling_komari_requires_an_explicit_counter_timezone(self):
        data = example_config()
        data["accounts"]["A"]["komari_uuid"] = "uuid-a"
        data["accounts"]["B"]["komari_uuid"] = "uuid-b"
        data["realtime_traffic"] = {"enabled": True}
        with self.assertRaisesRegex(ValueError, "counter_timezone"):
            m.load_config(self._write_cfg(data))


class RealtimeTrafficAccumulatorTests(unittest.TestCase):
    GiB = 1024 ** 3

    def advance(self, current, now, gb, report_time=None, *, tz="Etc/UTC",
                uptime=172800, online=True, counter_mode=None):
        stamp = parse_sample_time(now)
        sample = None if gb is None else NodeTrafficSample(
            "u1", online, int(gb * self.GiB), uptime, report_time or now, counter_mode,
        )
        return compute_next_state(
            current, sample, uuid="u1", now_dt=stamp, counter_timezone=tz,
            stale_sec=300, max_rate_mbps=1200.0,
        )

    def test_parse_sample_time_accepts_rfc3339_nanoseconds_with_an_offset(self):
        for fraction, micros in (("1", "100000"), ("01819", "018190"), ("018192007", "018192")):
            with self.subTest(fraction=fraction):
                dt = parse_sample_time(f"2026-11-30T06:12:43.{fraction}Z")
                self.assertEqual(dt.isoformat(), f"2026-11-30T14:12:43.{micros}+08:00")
        self.assertIsNone(parse_sample_time("bad"))
        self.assertIsNone(parse_sample_time("2026-11-30T06:12:43"))
        self.assertIsNone(parse_sample_time("9999-12-31T23:59:59Z"))

    def test_boot_age_does_not_affect_monthly_counter(self):
        first, warn = self.advance(None, "2026-11-30T14:15:00+08:00", 100, uptime=9000000)
        self.assertIsNone(warn)
        self.assertEqual(first.gb, 100)
        restarted, warn = self.advance(first, "2026-11-30T14:16:00+08:00", 101, uptime=8)
        self.assertIsNone(warn)
        self.assertEqual(restarted.gb, 101)

        rolled_back, warn = self.advance(restarted, "2026-11-30T14:17:00+08:00", 50, uptime=68)
        self.assertIn("回退", warn)
        self.assertEqual((rolled_back.gb, rolled_back.last_raw_bytes), (101, 101 * self.GiB))
        recovered, warn = self.advance(rolled_back, "2026-11-30T14:18:00+08:00", 102, uptime=128)
        self.assertIsNone(warn)
        self.assertEqual((recovered.gb, recovered.error), (102, ""))

    def test_utc_counter_crosses_cdt_midnight_and_resets_at_eight(self):
        old_month, warn = self.advance(
            None, "2026-12-01T00:00:05+08:00", 190, "2026-11-30T23:59:58+08:00"
        )
        self.assertIn("不属于当前 CDT 账期", warn)
        self.assertIsNone(old_month.updated_at)

        baseline, warn = self.advance(old_month, "2026-12-01T00:00:30+08:00", 190)
        self.assertIsNone(warn)
        self.assertEqual(baseline.gb, 0)
        before_reset, warn = self.advance(baseline, "2026-12-01T07:59:00+08:00", 195)
        self.assertIsNone(warn)
        self.assertEqual(before_reset.gb, 5)
        reset, warn = self.advance(before_reset, "2026-12-01T08:01:00+08:00", 1)
        self.assertIsNone(warn)
        self.assertEqual(reset.gb, 6)
        continued, warn = self.advance(reset, "2026-12-01T08:02:00+08:00", 2)
        self.assertIsNone(warn)
        self.assertEqual(continued.gb, 7)

    def test_shanghai_counter_can_seed_from_the_first_new_month_sample(self):
        first, warn = self.advance(None, "2026-12-01T00:01:00+08:00", 1, tz="Asia/Shanghai")
        self.assertIsNone(warn)
        self.assertEqual(first.gb, 1)

    def test_stale_late_future_and_anomalous_samples_preserve_last_good_value(self):
        first, _ = self.advance(None, "2026-12-02T04:00:00+08:00", 20)
        cases = (
            ("2026-12-02T04:00:30+08:00", 21, "2026-12-02T03:59:59+08:00", "早于"),
            ("2026-12-02T04:00:30+08:00", 21, "2026-12-02T04:00:40+08:00", "时间异常"),
            ("2026-12-02T04:08:00+08:00", 21, "2026-12-02T04:00:01+08:00", "已过期"),
            ("2026-12-02T04:01:00+08:00", 60, None, "速率"),
        )
        for now, gb, report_time, error in cases:
            with self.subTest(error=error):
                result, warn = self.advance(first, now, gb, report_time)
                self.assertIn(error, warn)
                self.assertEqual((result.gb, result.updated_at), (first.gb, first.updated_at))

    def test_missing_duplicate_and_offline_samples_cannot_clear_or_refresh_an_error(self):
        first, _ = self.advance(None, "2026-12-02T04:00:00+08:00", 20)
        missing, warn = self.advance(first, "2026-12-02T04:00:30+08:00", None)
        self.assertIn("未返回", warn)
        duplicate, warn = self.advance(
            missing, "2026-12-02T04:01:00+08:00", 20, "2026-12-02T04:00:00+08:00"
        )
        self.assertIsNone(warn)
        self.assertEqual((duplicate.error, duplicate.updated_at), (missing.error, first.updated_at))
        offline, warn = self.advance(duplicate, "2026-12-02T04:01:30+08:00", 0, online=False)
        self.assertIsNone(warn)
        self.assertIn("离线", offline.error)
        new_sample, warn = self.advance(offline, "2026-12-02T04:02:00+08:00", 21)
        self.assertIsNone(warn)
        self.assertEqual((new_sample.gb, new_sample.error), (21, ""))

    def test_server_side_ledger_is_not_interpreted_as_an_agent_counter(self):
        result, warn = self.advance(
            None, "2026-12-02T04:00:00+08:00", 190, counter_mode="monthly"
        )
        self.assertIn("服务端流量账期", warn)
        self.assertIsNone(result.updated_at)


class KomariClientTests(unittest.TestCase):
    def test_fetch_parses_162_payload_and_redacts_api_key(self):
        client = KomariTrafficClient("http://127.0.0.1:25774", api_key="top-secret-komari")
        self.addCleanup(client.close)

        resp = Mock(
            ok=True,
            status_code=200,
            json=lambda: {
                "jsonrpc": "2.0",
                "id": 1,
                "result": {
                    "u-online": {
                        "online": True,
                        "net_total_up": 123456,
                        "uptime": 900,
                        "time": "2026-11-30T06:12:43.018192007Z",
                    },
                    "u-offline": {
                        "online": False,
                        "net_total_up": 999,
                        "uptime": 10,
                    },
                    "u-broken": {"online": True, "net_total_up": "nan"},
                    "u-overflow": {"online": True, "net_total_up": 1 << 63},
                    "u-good-after-broken": {"online": True, "net_total_up": 42, "uptime": 1 << 63},
                },
            },
        )
        with patch.object(client._session, "post", return_value=resp) as post:
            samples = client.fetch_latest_status()
        self.assertEqual(post.call_args.kwargs["headers"]["Authorization"], "Bearer top-secret-komari")
        self.assertEqual(samples["u-online"].raw_up_bytes, 123456)
        self.assertFalse(samples["u-offline"].online)
        self.assertNotIn("u-broken", samples)
        self.assertNotIn("u-overflow", samples)
        self.assertEqual(samples["u-good-after-broken"].raw_up_bytes, 42)
        self.assertIsNone(samples["u-good-after-broken"].uptime_sec)

        with patch.object(
            client._session, "post",
            side_effect=requests.ConnectionError("failed with top-secret-komari"),
        ):
            with self.assertRaises(m.CloudAPIError) as ctx:
                client.fetch_latest_status()
            self.assertNotIn("top-secret-komari", str(ctx.exception))
            self.assertIn("<redacted>", str(ctx.exception))


class RealtimeTrafficIntegrationTests(unittest.TestCase):
    def _world(self):
        r, f, store, sj, tg = make_world()
        self.addCleanup(store.close)
        r.cfg.accounts["A"].komari_uuid = "uuid-a"
        r.cfg.accounts["B"].komari_uuid = "uuid-b"
        r.cfg.realtime_traffic = m.RealtimeTrafficCfg(
            enabled=True,
            provider="komari",
            base_url="http://127.0.0.1:25774",
            api_key="komari-secret-token",
            interval_sec=60,
            stale_sec=300,
            max_rate_mbps=1200.0,
        )
        r._realtime_client = KomariTrafficClient(
            r.cfg.realtime_traffic.base_url, r.cfg.realtime_traffic.api_key
        )
        self.addCleanup(r.close_realtime_client)
        ticks(r)
        tg.messages.clear()
        return r, f, store, sj, tg

    def test_realtime_exceed_triggers_switch_even_when_cdt_lags(self):
        r, f, store, sj, tg = self._world()
        duty = sj.load()["duty_account"]
        other = "B" if duty == "A" else "A"
        duty_uuid = r.cfg.accounts[duty].komari_uuid
        other_uuid = r.cfg.accounts[other].komari_uuid
        gib = 1024 ** 3

        # CDT still lags at 10 GB, while the Agent's monthly counter is 190 GiB.
        store.add_traffic(duty, 10.0)
        store.add_traffic(other, 5.0)
        sample_dt = datetime.now(clock.APP_TZ).replace(day=15, hour=12, minute=0, second=0)
        sample_ts = sample_dt.astimezone(timezone.utc).isoformat()
        with patch("cdt_switcher.rotator.datetime") as dt, patch.object(
            r._realtime_client,
            "fetch_latest_status",
            return_value={
                duty_uuid: NodeTrafficSample(duty_uuid, True, 190 * gib, 3600, sample_ts),
                other_uuid: NodeTrafficSample(other_uuid, False, 0, 0, None),
            },
        ):
            dt.now.return_value = sample_dt
            r.realtime_traffic_job()

        ticks(r)
        self.assertEqual(sj.load()["duty_account"], other)
        self.assertEqual(f[duty].status, "Stopped")
        self.assertEqual(f[other].status, "Running")

        # Komari failure afterwards does NOT freeze UNKNOWN or drop the exceeded record.
        with patch.object(
            r._realtime_client, "fetch_latest_status",
            side_effect=m.CloudAPIError("请求 http://127.0.0.1:25774/api/rpc2 失败"),
        ):
            r.realtime_traffic_job()
        self.assertFalse(r._freeze_unknown({k: c.get_instance_obs() for k, c in f.items()}))
        self.assertFalse(r._eligible(duty, store.get_runtimes(), store.latest_traffic(3600)))

        # Reports & status snapshot include Komari breakdown and scrub api_key.
        r._tg_check()
        r._tg_traffic()
        self.assertIn("Komari 190.0", tg.messages[-2])
        self.assertIn("Komari 190.0 GB", tg.messages[-1])

        snap = build_snapshot(r, {}, sample_ts)
        by_key = {acc["key"]: acc for acc in snap["accounts"]}
        self.assertAlmostEqual(by_key[duty]["realtime_traffic"]["gb"], 190.0, places=2)
        self.assertIn("实时流量查询异常", by_key[duty]["realtime_traffic"]["error"])
        self.assertIn("本月实时流量已达保护阈值", by_key[duty]["eligibility_reasons"])
        self.assertNotIn("komari-secret-token", json.dumps(snap))

        # Stale CDT still blocks _eligible even if realtime is low, while realtime > thresh still protects.
        store._conn.execute("DELETE FROM traffic_snapshots")
        store._conn.commit()
        self.assertFalse(r._eligible(other, store.get_runtimes(), store.latest_traffic(3600)))
        self.assertTrue(r._traffic_exceeded(duty, store.latest_traffic(3600)))

    def test_legacy_samples_and_changed_uuid_cannot_drive_protection(self):
        r, _, store, _, _ = self._world()
        month = clock.current_month()
        stamp = m.now_iso()
        legacy = m.RealtimeTrafficState(300 * 1024 ** 3, 220, 10, stamp, stamp, stamp)
        store.save_realtime_traffic("A", month, legacy)
        self.assertFalse(r._traffic_exceeded("A", {"A": 10}))
        by_key = {a["key"]: a for a in build_snapshot(r)["accounts"]}
        self.assertIsNone(by_key["A"]["realtime_traffic"]["gb"])

        trusted = m.RealtimeTrafficState(
            190 * 1024 ** 3, 190 * 1024 ** 3, 10, stamp, stamp, stamp,
            counter_timezone=r.cfg.realtime_traffic.counter_timezone, source_uuid="uuid-a",
        )
        store.save_realtime_traffic("A", month, trusted)
        self.assertTrue(r._traffic_exceeded("A", {"A": 10}))
        r.cfg.accounts["A"].komari_uuid = "different-node"
        self.assertFalse(r._traffic_exceeded("A", {"A": 10}))

    def test_database_upgrade_keeps_old_rows_but_marks_them_unverified(self):
        with tempfile.TemporaryDirectory() as directory:
            path = str(Path(directory) / "rotator.db")
            db = sqlite3.connect(path)
            db.executescript(
                "CREATE TABLE realtime_traffic (account TEXT, month TEXT, month_bytes INTEGER, "
                "last_raw_bytes INTEGER, last_uptime INTEGER, last_sample_time TEXT, updated_at TEXT, "
                "attempted_at TEXT NOT NULL, error TEXT NOT NULL DEFAULT '', PRIMARY KEY(account, month));"
                "INSERT INTO realtime_traffic (account, month, month_bytes, attempted_at) "
                "VALUES ('A', '2026-11', 1234, '2026-11-02T00:00:00');"
            )
            db.close()
            store = m.StateStore(path)
            try:
                st = store.get_realtime_traffic("A", "2026-11")
                self.assertEqual(st.month_bytes, 1234)
                self.assertFalse(st.matches_source("uuid-a", "Etc/UTC"))
            finally:
                store.close()

    def test_cleanup_history_cleans_old_realtime_traffic_and_lifecycle_schedules_job(self):
        r, f, store, sj, tg = self._world()
        store.save_realtime_traffic(
            "A", "2020-01",
            m.RealtimeTrafficState(100, 100, 10, None, "2020-01-02T00:00:00", "2020-01-02T00:00:00", ""),
        )
        deleted = store.cleanup_history(180, 180, 24)
        self.assertEqual(deleted["realtime_traffic"], 1)

        with tempfile.TemporaryDirectory() as d:
            cfg = m.Config(
                accounts={"A": m.AccountCfg("A", "cn-hongkong", "k", "s", "i-a", "127.0.0.1", 443, komari_uuid="ua")},
                tg=m.TGCfg(""),
                th=m.Thresholds(db_path=str(Path(d) / "db"), state_path=str(Path(d) / "state")),
                realtime_traffic=m.RealtimeTrafficCfg(enabled=True, interval_sec=45),
            )
            handlers = {}
            scheduler = Mock(running=True)
            scheduler.start.side_effect = lambda: handlers[signal.SIGTERM](signal.SIGTERM, None)
            with ExitStack() as stack:
                stack.enter_context(patch.object(app, "BackgroundScheduler", return_value=scheduler))
                stack.enter_context(patch.object(signal, "signal", side_effect=lambda s, h: handlers.update({s: h})))
                stack.enter_context(patch.object(m.Rotator, "tick"))
                stack.enter_context(patch.object(m.Rotator, "traffic_job"))
                rt_job = stack.enter_context(patch.object(m.Rotator, "realtime_traffic_job"))
                close_rt = stack.enter_context(patch.object(m.Rotator, "close_realtime_client"))
                app._run(cfg)
            rt_job.assert_called_once()
            close_rt.assert_called_once()
            job_ids = [call.kwargs.get("id") for call in scheduler.add_job.call_args_list]
            self.assertIn("realtime_traffic", job_ids)


if __name__ == "__main__":
    unittest.main()
