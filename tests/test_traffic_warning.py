"""Monthly traffic warning behavior through CDT, Komari, and the durable outbox."""

import sqlite3
import tempfile
import unittest
from datetime import datetime
from pathlib import Path
from unittest.mock import Mock, patch

import cdt_switcher as m
from cdt_switcher import clock
from cdt_switcher.realtime_traffic import NodeTrafficSample
from tests.mock_e2e import make_world


class TrafficWarningTests(unittest.TestCase):
    def setUp(self):
        self.rotator, self.cloud, self.store, self.state, self.tg = make_world()
        self.addCleanup(self.store.close)
        self.state.save({"global_state": m.GS_STEADY, "duty_account": "A"})

    def warnings(self):
        return [message for message in self.tg.messages if message.startswith("⚠️ 流量预警")]

    def test_warns_at_85_percent_only_for_duty_and_daily_note_survives_deduplication(self):
        self.cloud["A"].traffic_gb = 159.79
        self.cloud["B"].traffic_gb = 180.0
        self.rotator.traffic_job()
        self.assertEqual(self.warnings(), [])
        self.cloud["A"].traffic_gb = 159.8
        self.rotator.traffic_job()
        self.rotator.traffic_job()
        self.assertEqual(len(self.warnings()), 1)
        self.assertIn("159.8 / 188.0 GiB（85%）", self.warnings()[0])
        self.assertIn("还剩 28.2 GiB", self.warnings()[0])
        self.assertTrue(self.rotator.intents.empty())

        self.rotator.daily_report()
        report = self.tg.messages[-1]
        self.assertEqual(report.count("接近流量保护阈值"), 1)
        self.assertIn("159.8 / 188.0 GiB", report)
        self.assertNotIn("接近流量保护阈值", self.rotator._summary_text("/check"))

        self.state.save({"global_state": m.GS_STEADY, "duty_account": "B"})
        self.cloud["B"].status = "Running"
        self.rotator.tick()
        self.assertEqual(len(self.warnings()), 2)
        self.assertIn("当班节点 B", self.warnings()[-1])
        self.assertIn("180.0 / 188.0 GiB", self.warnings()[-1])

    def test_reaching_protection_threshold_skips_warning_and_still_submits_intent(self):
        self.cloud["A"].traffic_gb = 188.0
        self.rotator.traffic_job()
        self.assertEqual(self.warnings(), [])
        self.assertEqual(self.rotator.intents.get_nowait()["type"], "TRAFFIC")
        self.rotator.daily_report()
        self.assertIn("本月流量已达到保护阈值", self.tg.messages[-1])
        self.assertNotIn("接近流量保护阈值", self.tg.messages[-1])

    def test_komari_can_supply_warning_value_when_cdt_is_lower(self):
        self.store.add_traffic("A", 150.0)
        self.rotator.cfg.realtime_traffic = m.RealtimeTrafficCfg(enabled=True)
        self.rotator.cfg.accounts["A"].komari_uuid = "uuid-a"
        self.rotator.cfg.accounts["B"].komari_uuid = "uuid-b"
        stamp = datetime.now(clock.APP_TZ).replace(day=15, hour=12, minute=0, second=0)
        self.rotator._realtime_client = Mock()
        self.rotator._realtime_client.fetch_latest_status.return_value = {
            "uuid-a": NodeTrafficSample("uuid-a", True, 165 * 1024**3, 1000, stamp.isoformat()),
            "uuid-b": NodeTrafficSample("uuid-b", False, 0, 0, None),
        }
        with patch("cdt_switcher.rotator.datetime") as date:
            date.now.return_value = stamp
            self.rotator.realtime_traffic_job()
        self.assertEqual(len(self.warnings()), 1)
        self.assertIn("165.0 / 188.0 GiB", self.warnings()[0])
        self.rotator.daily_report()
        self.assertIn("165.0 / 188.0 GiB", self.tg.messages[-1])

    def test_stale_cdt_does_not_trigger_warning(self):
        with patch.object(clock, "current_month", return_value="2026-11"), patch(
            "cdt_switcher.storage.datetime", wraps=datetime,
        ) as date:
            date.now.return_value = datetime(2026, 11, 30, 12, tzinfo=clock.APP_TZ)
            for stamp in ("2026-10-31T00:00:00", "2026-11-20T00:00:00"):
                with self.subTest(stamp=stamp), patch.object(clock, "now_iso", return_value=stamp):
                    self.store.add_traffic("A", 165.0)
                    self.rotator.daily_report()
                    self.assertNotIn("接近流量保护阈值", self.tg.messages[-1])
                    self.cloud["A"].status = "Running"
                    self.rotator.tick()
                    self.assertEqual(self.warnings(), [])


class TrafficWarningOutboxTests(unittest.TestCase):
    def test_full_queue_is_retryable_and_monthly_deduplication_survives_restart(self):
        with tempfile.TemporaryDirectory() as directory, patch.object(
            m.TGClient, "_ensure_send_worker"
        ), patch.object(clock, "current_month", return_value="2026-11") as month:
            path = str(Path(directory) / "rotator.db")
            cfg = m.TGCfg(bot_token="test-token", chat_ids=[1, 2])
            store = m.StateStore(path)
            tg = m.TGClient(cfg, store=store)
            try:
                tg.MAX_QUEUE_SIZE = 1
                self.assertFalse(tg.send_traffic_warning("A", month(), "warning"))
                self.assertFalse(store.has_pending_tg_outbox())
                tg.MAX_QUEUE_SIZE = 10
                self.assertTrue(tg.send_traffic_warning("A", month(), "warning & detail"))
            finally:
                tg.stop()
                store.close()

            store = m.StateStore(path)
            tg = m.TGClient(cfg, store=store)
            try:
                self.assertFalse(tg.send_traffic_warning("A", month(), "duplicate"))
                self.assertTrue(tg.send_traffic_warning("B", month(), "other account"))
                month.return_value = "2026-12"
                self.assertFalse(tg.send_traffic_warning("A", "2026-11", "previous month"))
                self.assertTrue(tg.send_traffic_warning("A", month(), "next month"))
            finally:
                tg.stop()
                store.close()

            with sqlite3.connect(path) as conn:
                queued = conn.execute("SELECT recipient, text FROM tg_outbox").fetchall()
            self.assertCountEqual(queued, [
                (recipient, text)
                for recipient in (1, 2)
                for text in ("warning &amp; detail", "other account", "next month")
            ])


if __name__ == "__main__":
    unittest.main()
