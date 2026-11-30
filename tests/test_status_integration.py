"""Offline integration of background publication and read-only HTTP snapshots."""
import json
import signal
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch
import cdt_switcher as m
from cdt_switcher import app
from cdt_switcher.status.snapshot import StatusSnapshotStore
from tests.mock_e2e import example_config, make_world

class StatusIntegrationTests(unittest.TestCase):
    def test_control_cycle_publishes_and_reads_never_query_cloud(self):
        r, f, store, sj, tg = make_world()
        self.addCleanup(store.close)
        with tempfile.TemporaryDirectory() as d:
            snapshots = StatusSnapshotStore(str(Path(d) / "snapshot.db"))
            self.addCleanup(snapshots.close)
            r._snapshot_store = snapshots
            r.tick()
            result = snapshots.load()
            self.assertTrue(result["generated_at"])
            self.assertEqual(len(result["accounts"]), 2)
            self.assertTrue(all(a["observed_at"] for a in result["accounts"]))
            with patch.object(r, "_observe_all", side_effect=AssertionError("cloud call")):
                self.assertEqual(snapshots.load(), result)
            r._traffic_errors = {"A": "SECRET RAW ERROR"}
            r._save_status_snapshot()
            result = snapshots.load()
            self.assertIn("查询失败", result["accounts"][0]["traffic_error"])
            self.assertNotIn("SECRET RAW ERROR", json.dumps(result))

    def test_config_defaults_and_loopback_validation(self):
        import yaml
        raw = example_config()
        with tempfile.TemporaryDirectory() as d:
            path = Path(d) / "config.yaml"
            raw.pop("status_page", None)
            path.write_text(yaml.safe_dump(raw))
            self.assertFalse(m.load_config(str(path)).status_page.enabled)
            for section in ({"enabled": "false"}, {"enabled": True, "listen": "0.0.0.0:8788"}):
                raw["status_page"] = section
                path.write_text(yaml.safe_dump(raw))
                with self.assertRaises(ValueError):
                    m.load_config(str(path))
            raw["status_page"] = {"enabled": True, "listen": "127.0.0.1:8788"}
            path.write_text(yaml.safe_dump(raw))
            self.assertTrue(m.load_config(str(path)).status_page.enabled)

    def test_dashboard_billing_refresh_without_budget_guard(self):
        r, f, store, sj, tg = make_world()
        self.addCleanup(store.close)
        r.cfg.billing.enabled = True
        r.cfg.status_page.enabled = True
        self.assertIsNone(r.cfg.billing.threshold_usd)
        with patch.object(r, "_billing_report_text") as refresh:
            r.billing_job()
            refresh.assert_called_once_with(force=True)

    def test_enabled_page_lifecycle_uses_database_callback(self):
        from contextlib import ExitStack
        from unittest.mock import Mock
        with tempfile.TemporaryDirectory() as d:
            cfg = m.Config(
                accounts={"A": m.AccountCfg("A", "cn-hongkong", "key", "secret", "i-a", "127.0.0.1", 443)},
                tg=m.TGCfg(""),
                th=m.Thresholds(db_path=str(Path(d)/"db"), state_path=str(Path(d)/"state"),
                                patrol_interval_sec=23),
                status_page=m.StatusPageCfg(enabled=True),
            )
            handlers = {}
            scheduler = Mock(running=True)
            scheduler.start.side_effect = lambda: handlers[signal.SIGTERM](signal.SIGTERM, None)
            server = Mock()
            server.shutdown.side_effect = OSError("simulated shutdown failure")
            saved_callback = []
            def start_page(listen, callback):
                self.assertEqual(listen, "127.0.0.1:8788")
                self.assertIsNone(callback()["generated_at"])
                self.assertEqual(callback()["stale_after_sec"], 69)
                saved_callback.append(callback)
                return server
            with ExitStack() as stack:
                stack.enter_context(patch.object(app, "BackgroundScheduler", return_value=scheduler))
                stack.enter_context(patch.object(signal, "signal", side_effect=lambda s,h: handlers.update({s:h})))
                stack.enter_context(patch.object(m.Rotator, "tick"))
                stack.enter_context(patch.object(m.Rotator, "traffic_job"))
                stack.enter_context(patch.object(app, "start_status_server", side_effect=start_page))
                with self.assertLogs("cdt_switcher", level="ERROR") as logs:
                    app._run(cfg)
                self.assertIn("状态页服务", logs.output[0])
            server.shutdown.assert_called_once()
            server.server_close.assert_called_once()
            self.assertTrue(saved_callback[0].__self__._closed)
