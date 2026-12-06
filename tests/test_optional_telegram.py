"""Tests for first-class optional Telegram mode (config, TGClient, app lifecycle, and 85% traffic warning)."""

from __future__ import annotations

import logging
import signal
import sys
import tempfile
import unittest
from contextlib import ExitStack
from pathlib import Path
from unittest.mock import Mock, patch

import yaml

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import cdt_switcher as m
from cdt_switcher import app, clock
from tests.mock_e2e import example_config, make_world


def _write_yaml(directory: str, raw: dict) -> str:
    path = Path(directory) / "config.yaml"
    path.write_text(yaml.safe_dump(raw, allow_unicode=True), encoding="utf-8")
    return str(path)


class OptionalTelegramConfigTests(unittest.TestCase):
    def test_loads_cleanly_when_telegram_omitted_null_or_disabled(self):
        with tempfile.TemporaryDirectory() as d:
            # 1. telegram section omitted
            raw = example_config()
            raw.pop("telegram", None)
            cfg = m.load_config(_write_yaml(d, raw))
            self.assertFalse(cfg.tg.enabled)
            self.assertEqual(cfg.tg.bot_token, "")
            self.assertEqual(cfg.tg.chat_ids, [])

            # 2. telegram: null
            raw = example_config()
            raw["telegram"] = None
            cfg = m.load_config(_write_yaml(d, raw))
            self.assertFalse(cfg.tg.enabled)

            # 3. telegram.enabled: false (ignores placeholder token & invalid chat_ids)
            raw = example_config()
            raw["telegram"] = {
                "enabled": False,
                "bot_token": "YOUR_BOT_TOKEN",
                "chat_ids": ["ignored-when-disabled"],
            }
            cfg = m.load_config(_write_yaml(d, raw))
            self.assertFalse(cfg.tg.enabled)
            self.assertEqual(cfg.tg.bot_token, "")
            self.assertEqual(cfg.tg.chat_ids, [])

            # 4. enabled omitted with empty bot_token -> disabled
            raw = example_config()
            raw["telegram"] = {"bot_token": "", "chat_ids": []}
            cfg = m.load_config(_write_yaml(d, raw))
            self.assertFalse(cfg.tg.enabled)

            # 5. enabled omitted with real bot_token -> enabled
            raw = example_config()
            raw["telegram"] = {"bot_token": "12345:RealToken", "chat_ids": [10001]}
            cfg = m.load_config(_write_yaml(d, raw))
            self.assertTrue(cfg.tg.enabled)
            self.assertEqual(cfg.tg.bot_token, "12345:RealToken")
            self.assertEqual(cfg.tg.chat_ids, [10001])

    def test_enabled_telegram_still_validates_token_and_chat_ids(self):
        with tempfile.TemporaryDirectory() as d:
            for bad_tg in (
                {"enabled": "false"},
                {"enabled": True, "bot_token": "", "chat_ids": [1]},
                {"enabled": True, "bot_token": "YOUR_BOT_TOKEN", "chat_ids": [1]},
                {"enabled": True, "bot_token": "12345:valid", "chat_ids": ["not-int"]},
            ):
                with self.subTest(telegram=bad_tg):
                    raw = example_config()
                    raw["telegram"] = bad_tg
                    with self.assertRaises(ValueError):
                        m.load_config(_write_yaml(d, raw))


class OptionalTelegramClientAndAppTests(unittest.TestCase):
    def test_disabled_tg_client_does_not_poll_send_or_warn(self):
        with tempfile.TemporaryDirectory() as d:
            store = m.StateStore(str(Path(d) / "rotator.db"))
            self.addCleanup(store.close)
            cfg = m.TGCfg(bot_token="", chat_ids=[], enabled=False)
            tg = m.TGClient(cfg, store=store)
            self.addCleanup(tg.stop)

            self.assertFalse(tg.enabled)
            self.assertIsNone(tg._send_thread)

            with patch("cdt_switcher.telegram.requests.post", side_effect=AssertionError("should not post")):
                tg.register_commands(billing_enabled=True)

            with self.assertLogs("cdt_switcher", level="INFO") as logs:
                tg.start_polling(lambda *_: None)
            self.assertIsNone(tg._poll_thread)
            self.assertFalse(any("WARNING" in line for line in logs.output), logs.output)

            tg.send("hello")
            self.assertFalse(tg.send_traffic_warning("A", "2026-11", "warn"))
            self.assertFalse(store.has_pending_tg_outbox())
            self.assertIsNone(tg._send_thread)

    def test_app_skips_telegram_registration_and_polling_when_disabled(self):
        with tempfile.TemporaryDirectory() as d:
            cfg = m.Config(
                accounts={"A": m.AccountCfg("A", "cn-hongkong", "key", "secret", "i-a", "127.0.0.1", 443)},
                tg=m.TGCfg(bot_token="", chat_ids=[], enabled=False),
                th=m.Thresholds(
                    db_path=str(Path(d) / "db"),
                    state_path=str(Path(d) / "state"),
                ),
                web_ui=m.WebUICfg(enabled=False),
            )
            handlers = {}
            scheduler = Mock(running=True)
            scheduler.start.side_effect = lambda: handlers[signal.SIGTERM](signal.SIGTERM, None)

            with ExitStack() as stack:
                stack.enter_context(patch.object(app, "BackgroundScheduler", return_value=scheduler))
                stack.enter_context(patch.object(signal, "signal", side_effect=lambda s, h: handlers.update({s: h})))
                stack.enter_context(patch.object(m.Rotator, "tick"))
                stack.enter_context(patch.object(m.Rotator, "traffic_job"))
                reg_mock = stack.enter_context(patch.object(m.TGClient, "register_commands"))
                poll_mock = stack.enter_context(patch.object(m.TGClient, "start_polling"))
                app._run(cfg)

            reg_mock.assert_not_called()
            poll_mock.assert_not_called()

    def test_traffic_85_percent_warning_deduplicates_in_sqlite_without_telegram(self):
        from datetime import datetime as real_datetime

        with tempfile.TemporaryDirectory() as d:
            db_path = str(Path(d) / "warn.db")

            def _make_rotator():
                rotator, cloud, old_store, state, _ = make_world()
                old_store.close()
                store = m.StateStore(db_path)
                rotator.store = store
                rotator.cfg.tg = m.TGCfg(bot_token="", chat_ids=[], enabled=False)
                tg = m.TGClient(rotator.cfg.tg, store=store)
                rotator.tg = tg
                state.save({"global_state": m.GS_STEADY, "duty_account": "A"})
                cloud["A"].status = "Running"
                return rotator, cloud, store, tg

            month_now = [real_datetime(2026, 11, 15, 12, 0, 0, tzinfo=clock.APP_TZ)]
            fake_dt = Mock(wraps=real_datetime)
            fake_dt.now.side_effect = lambda tz=None: month_now[0]

            with patch.object(
                clock, "current_month", side_effect=lambda: month_now[0].strftime("%Y-%m")
            ), patch.object(
                clock, "now_iso", side_effect=lambda: month_now[0].replace(tzinfo=None).isoformat(timespec="seconds")
            ), patch("cdt_switcher.storage.datetime", fake_dt):
                # Below 85% of 188 GiB (159.8 GiB) -> no warning; at >= 85% (160.0 GiB) -> ONE 流量预警 event
                r1, cloud1, store1, tg1 = _make_rotator()
                try:
                    self.assertAlmostEqual(m.Rotator.TRAFFIC_WARNING_FRACTION, 0.85)
                    cloud1["A"].traffic_gb = 159.0
                    r1.traffic_job()
                    self.assertEqual([e for e in store1.recent_events(20) if e[1] == "流量预警"], [])

                    cloud1["A"].traffic_gb = 160.0
                    r1.traffic_job()
                    r1.traffic_job()
                    events = store1.recent_events(20)
                    warn_events = [e for e in events if e[1] == "流量预警"]
                    self.assertEqual(len(warn_events), 1)
                    self.assertIn("160.0 / 188.0 GiB（85%）", warn_events[0][2])
                    self.assertFalse(store1.has_pending_tg_outbox())
                finally:
                    tg1.stop()
                    store1.close()

                # Simulated restart in same month -> still deduplicated in SQLite
                r2, cloud2, store2, tg2 = _make_rotator()
                try:
                    cloud2["A"].traffic_gb = 175.0
                    r2.traffic_job()
                    events = store2.recent_events(20)
                    warn_events = [e for e in events if e[1] == "流量预警"]
                    self.assertEqual(len(warn_events), 1)

                    # Next month -> records a new 流量预警 event once
                    month_now[0] = real_datetime(2026, 12, 15, 12, 0, 0, tzinfo=clock.APP_TZ)
                    r2.traffic_job()
                    r2.traffic_job()
                    events_next = store2.recent_events(20)
                    warn_next = [e for e in events_next if e[1] == "流量预警"]
                    self.assertEqual(len(warn_next), 2)
                    self.assertFalse(store2.has_pending_tg_outbox())
                finally:
                    tg2.stop()
                    store2.close()

    def test_traffic_warning_dedup_rolls_back_atomically_on_event_insert_failure(self):
        with tempfile.TemporaryDirectory() as d:
            db_path = str(Path(d) / "atomic_warn.db")
            rotator, cloud, old_store, state, _ = make_world()
            old_store.close()
            store = m.StateStore(db_path)
            self.addCleanup(store.close)
            rotator.store = store
            rotator.cfg.tg = m.TGCfg(bot_token="", chat_ids=[], enabled=False)
            tg = m.TGClient(rotator.cfg.tg, store=store)
            self.addCleanup(tg.stop)
            rotator.tg = tg
            state.save({"global_state": m.GS_STEADY, "duty_account": "A"})
            cloud["A"].status = "Running"
            cloud["A"].traffic_gb = 160.0  # >= 85% of 188.0 GiB (159.8 GiB)

            # Inject a SQLite failure specifically when inserting the 流量预警 row into events
            store._conn.execute(
                "CREATE TRIGGER fail_warning_event "
                "BEFORE INSERT ON events "
                "WHEN NEW.kind = '流量预警' "
                "BEGIN "
                "  SELECT RAISE(ABORT, 'simulated events insert failure'); "
                "END;"
            )
            store._conn.commit()

            with self.assertLogs("cdt_switcher", level="WARNING"):
                rotator.traffic_job()

            # Both events and traffic_warning_alerts MUST have rolled back
            self.assertEqual([e for e in store.recent_events(20) if e[1] == "流量预警"], [])
            dedup_rows = store._conn.execute("SELECT account, month FROM traffic_warning_alerts").fetchall()
            self.assertEqual(dedup_rows, [])

            # Remove fault -> next cycle retries and succeeds exactly once
            store._conn.execute("DROP TRIGGER fail_warning_event")
            store._conn.commit()

            rotator.traffic_job()
            rotator.traffic_job()

            warn_events = [e for e in store.recent_events(20) if e[1] == "流量预警"]
            self.assertEqual(len(warn_events), 1)
            self.assertIn("160.0 / 188.0 GiB（85%）", warn_events[0][2])
            dedup_rows = store._conn.execute("SELECT account, month FROM traffic_warning_alerts").fetchall()
            self.assertEqual(dedup_rows, [("A", m.current_month())])


if __name__ == "__main__":
    unittest.main()
