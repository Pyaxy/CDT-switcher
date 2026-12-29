"""Offline regression tests for preemption/reboot Komari handling, month rollover, and TG formatting."""

from __future__ import annotations

from contextlib import ExitStack, contextmanager
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from html.parser import HTMLParser
from pathlib import Path
import re
import signal
import sys
import tempfile
import unittest
from unittest.mock import Mock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import cdt_switcher as m
from cdt_switcher import app, billing, clock, rotator as rotator_mod, storage as storage_mod
from cdt_switcher.realtime_traffic import (
    KOMARI_OFFLINE_ERROR,
    KomariTrafficClient,
    NodeTrafficSample,
    compute_next_state,
    parse_sample_time,
)
from cdt_switcher.telegram import FormattedMessage, MessageBuilder, TGClient, escape_html
from cdt_switcher.web.queries import build_tg_outbox_view
from cdt_switcher.web.snapshot import build_snapshot
from tests.mock_e2e import assert_one_running, make_world, ticks


GiB = 1024 ** 3
MiB = 1024 ** 2
ALLOWED_TG_TAGS = frozenset({"b", "i", "u", "s", "code", "pre", "blockquote"})
_RAW_ANGLE_RE = re.compile(r"</?(?:b|i|u|s|code|pre|blockquote)>", re.IGNORECASE)


class _StrictTGHTMLParser(HTMLParser):
    """Validates Telegram HTML tag nesting and ensures no unclosed/mismatched tags."""

    def __init__(self) -> None:
        super().__init__(convert_charrefs=False)
        self.stack: list[str] = []
        self.errors: list[str] = []

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        lower = tag.lower()
        if lower not in ALLOWED_TG_TAGS:
            self.errors.append(f"unexpected tag <{tag}>")
        if attrs:
            self.errors.append(f"unexpected attrs on <{tag}>: {attrs}")
        self.stack.append(lower)

    def handle_endtag(self, tag: str) -> None:
        lower = tag.lower()
        if not self.stack or self.stack[-1] != lower:
            self.errors.append(f"mismatched </{tag}> with stack={self.stack}")
            return
        self.stack.pop()

    def handle_data(self, data: str) -> None:
        if "<" in data or ">" in data:
            self.errors.append(f"unescaped angle bracket in text: {data!r}")


def assert_valid_tg_html(tc: unittest.TestCase, html_text: str) -> None:
    parser = _StrictTGHTMLParser()
    parser.feed(html_text)
    parser.close()
    tc.assertEqual(parser.errors, [], f"Invalid TG HTML: {parser.errors}\n{html_text}")
    tc.assertEqual(parser.stack, [], f"Unclosed TG HTML tags: {parser.stack}\n{html_text}")
    # Also verify no raw unescaped '<' or '>' outside valid tags.
    stripped = _RAW_ANGLE_RE.sub("", html_text)
    tc.assertNotIn("<", stripped, f"Unescaped '<' remained in HTML: {html_text}")
    tc.assertNotIn(">", stripped, f"Unescaped '>' remained in HTML: {html_text}")


class _WallClock:
    def __init__(self, initial: datetime) -> None:
        self.current = initial

    def set(self, dt: datetime) -> None:
        self.current = dt

    def advance(self, **kwargs) -> datetime:
        self.current = self.current + timedelta(**kwargs)
        return self.current


@contextmanager
def freeze_wall_clock(initial: datetime):
    """Freeze datetime.now() consistently across clock, storage, rotator, and billing."""
    wc = _WallClock(initial)

    class _FrozenDatetime(datetime):
        @classmethod
        def now(cls, tz=None):
            if tz is None:
                return wc.current.replace(tzinfo=None)
            return wc.current.astimezone(tz)

    with ExitStack() as stack:
        for mod in (clock, storage_mod, rotator_mod, billing):
            stack.enter_context(patch.object(mod, "datetime", _FrozenDatetime))
        yield wc


def bill_rows(amount: str = "1.00", kind: str = "PayAsYouGoBill", currency: str = "USD"):
    return [billing.BillRow("ECS", kind, currency, Decimal(amount))]


def make_rt_world(
    tc: unittest.TestCase,
    *,
    account_names=("A", "B"),
    instance_names=None,
    seed_traffic: bool = True,
    counter_timezone: str = "Asia/Shanghai",
    billing_cfg: m.BillingCfg | None = None,
):
    r, fakes, store, sj, tg = make_world(
        seed_traffic=seed_traffic,
        account_names=account_names,
        instance_names=instance_names,
    )
    tc.addCleanup(store.close)
    tc.addCleanup(r.wait_for_traffic_refresh)
    for name in account_names:
        r.cfg.accounts[name].komari_uuid = f"uuid-{name.lower()}"
    r.cfg.realtime_traffic = m.RealtimeTrafficCfg(
        enabled=True,
        provider="komari",
        base_url="http://127.0.0.1:25774",
        api_key="komari-secret-token",
        interval_sec=60,
        stale_sec=300,
        max_rate_mbps=1200.0,
        counter_timezone=counter_timezone,
    )
    r._realtime_client = KomariTrafficClient(
        r.cfg.realtime_traffic.base_url, r.cfg.realtime_traffic.api_key
    )
    tc.addCleanup(r.close_realtime_client)
    if billing_cfg is not None:
        r.cfg.billing = billing_cfg
    return r, fakes, store, sj, tg


def poll_komari(r: m.Rotator, samples: dict[str, NodeTrafficSample]) -> None:
    with patch.object(r._realtime_client, "fetch_latest_status", return_value=samples):
        r.realtime_traffic_job()


class KomariMissingNodeTests(unittest.TestCase):
    def test_cold_start_and_repeated_missing_standbys_do_not_use_alert_window(self):
        with freeze_wall_clock(datetime(2026, 12, 29, 15, 44, tzinfo=clock.APP_TZ)) as wc:
            r, cloud, store, _, tg = make_rt_world(self, account_names=("A", "B", "C", "D"))
            cloud["B"].status = "Running"
            cloud["B"].duty = True

            def only_duty(gb):
                return {"uuid-b": NodeTrafficSample("uuid-b", True, gb * GiB, 3600, wc.current.isoformat())}

            # app._run collects counters before the very first ECS observation.
            poll_komari(r, only_duty(10))
            self.assertEqual(store.get_realtime_traffic("B", "2026-12").gb, 10)
            self.assertEqual(tg.messages, [])
            ticks(r)
            assert_one_running(cloud, "B")
            wc.advance(seconds=r.cfg.th.alert_repeat_interval_sec + 1)
            with patch.object(rotator_mod.time, "time", return_value=wc.current.timestamp()):
                r.tick()
                poll_komari(r, only_duty(11))
                self.assertEqual(store.get_realtime_traffic("B", "2026-12").gb, 11)
                r._tg_check()
                r._tg_traffic()
                r.daily_report()
                self.assertFalse(any("Komari 未返回" in msg for msg in tg.messages), tg.messages)
                snap = build_snapshot(r, r._observed_at, wc.current.isoformat())
                for acc in snap["accounts"]:
                    self.assertIsNone(acc["realtime_traffic"]["error"], acc["key"])

                tg.messages.clear()
                cloud["A"].status = "Running"
                r._observe_all()
                poll_komari(r, only_duty(11))
                poll_komari(r, only_duty(11))
                self.assertEqual(len(tg.messages), 1)
                self.assertIn("节点 A Komari 未返回", tg.messages[0])

    def test_first_observation_releases_running_and_unknown_warnings(self):
        r, cloud, _, _, tg = make_rt_world(self, account_names=("A", "B", "C"))
        cloud["A"].status = "Running"
        poll_komari(r, {})
        self.assertEqual(tg.messages, [])
        with patch.object(cloud["B"], "get_instance_obs", side_effect=m.CloudAPIError("timeout")):
            r.tick()
        alerts = [msg for msg in tg.messages if "Komari 未返回" in msg]
        self.assertEqual(len(alerts), 2)
        for name in ("A", "B"):
            self.assertTrue(any(f"节点 {name} Komari 未返回" in msg for msg in alerts))

    def test_recovered_sample_before_first_patrol_cancels_pending_warning(self):
        r, cloud, _, _, tg = make_rt_world(self)
        cloud["A"].status = "Running"
        poll_komari(r, {})
        sample = NodeTrafficSample("uuid-a", True, 0, 10, datetime.now(clock.APP_TZ).isoformat())
        poll_komari(r, {"uuid-a": sample})
        r.tick()
        self.assertFalse(any("Komari 未返回" in msg for msg in tg.messages), tg.messages)

    def test_stop_confirmation_survives_midnight_but_expires_if_patrol_stalls(self):
        with freeze_wall_clock(datetime(2026, 11, 30, 23, 59, 55, tzinfo=clock.APP_TZ)) as wc:
            r, _, _, _, tg = make_rt_world(self)
            r._observe_all()
            wc.advance(seconds=10)
            poll_komari(r, {})
            self.assertEqual(tg.messages, [])
            snap = build_snapshot(r, r._observed_at, wc.current.isoformat())
            self.assertIsNone(snap["accounts"][0]["realtime_traffic"]["error"])
            wc.advance(seconds=3 * r.cfg.th.patrol_interval_sec)
            snap = build_snapshot(r, r._observed_at, wc.current.isoformat())
            self.assertIn("未返回", snap["accounts"][0]["realtime_traffic"]["error"])

    def test_only_fresh_stop_charging_suppresses_missing_and_keeps_counters(self):
        with freeze_wall_clock(datetime(2026, 12, 29, 16, 14, tzinfo=clock.APP_TZ)) as wc:
            r, cloud, store, _, tg = make_rt_world(self, account_names=("A", "B", "C"))
            r._observe_all()
            poll_komari(r, {"uuid-a": NodeTrafficSample("uuid-a", True, 190 * GiB, 3600, wc.current.isoformat())})
            poll_komari(r, {})
            self.assertTrue(r._traffic_exceeded("A", {"A": 10}))
            self.assertEqual(store.get_realtime_traffic("A", "2026-12").last_raw_bytes, 190 * GiB)
            self.assertEqual(tg.messages, [])

            cloud["B"].stopped_mode = "KeepCharging"
            with patch.object(cloud["C"], "get_instance_obs", side_effect=m.CloudAPIError("timeout")):
                r._observe_all()
            poll_komari(r, {})
            self.assertEqual(len(tg.messages), 2)
            self.assertIn("节点 B Komari 未返回", tg.messages[0])
            self.assertIn("节点 C Komari 未返回", tg.messages[1])
            wc.advance(seconds=3 * r.cfg.th.patrol_interval_sec + 1)
            poll_komari(r, {})
            self.assertEqual(len(tg.messages), 3)
            self.assertIn("节点 A Komari 未返回", tg.messages[-1])

    def test_stopped_nodes_still_report_bad_samples_and_rpc_failure(self):
        r, _, _, _, tg = make_rt_world(self)
        r._observe_all()
        resp = Mock(ok=True, json=lambda: {"result": {
            "uuid-a": {"online": True, "net_total_up": "nan"},
            "uuid-b": {"online": True, "net_total_up": 0, "time": "bad"},
        }})
        with patch.object(r._realtime_client._session, "post", return_value=resp):
            r.realtime_traffic_job()
        self.assertEqual(len(tg.messages), 2)
        self.assertIn("节点 A", tg.messages[0])
        self.assertIn("时间戳", tg.messages[1])
        with patch.object(r._realtime_client, "fetch_latest_status", side_effect=m.CloudAPIError("timeout")):
            r.realtime_traffic_job()
        self.assertIn("实时流量源（Komari）查询失败", tg.messages[-1])


class PreemptionAndHandoverTests(unittest.TestCase):
    def test_spot_warning_handover_and_restart_with_komari_persistence_lag(self):
        t0 = datetime(2026, 12, 3, 10, 0, 0, tzinfo=clock.APP_TZ)
        with freeze_wall_clock(t0) as wc:
            r, fakes, store, sj, tg = make_rt_world(self)
            ticks(r)
            assert_one_running(fakes, "A")
            tg.messages.clear()

            # A accumulates 50 GiB before spot warning.
            poll_komari(r, {
                "uuid-a": NodeTrafficSample("uuid-a", True, 50 * GiB, 3600, wc.current.isoformat()),
                "uuid-b": NodeTrafficSample("uuid-b", False, 0, 0, None),
            })
            st_a = store.get_realtime_traffic("A", "2026-12")
            self.assertEqual(st_a.month_bytes, 50 * GiB)

            # Spot warning triggers handover A -> B.
            fakes["A"].lock_recycling = True
            ticks(r)
            assert_one_running(fakes, "B")

            # While A is stopped, Komari reports A offline and B online.
            wc.advance(hours=2)
            poll_komari(r, {
                "uuid-a": NodeTrafficSample("uuid-a", False, 0, 0, None),
                "uuid-b": NodeTrafficSample("uuid-b", True, 10 * GiB, 7200, wc.current.isoformat()),
            })
            self.assertEqual(store.get_realtime_traffic("A", "2026-12").error, KOMARI_OFFLINE_ERROR)

            # Later in same month, B gets spot warning -> A restarts cleanly.
            wc.advance(days=2)
            for acc in ("A", "B"):
                store.add_traffic(acc, 50.0 if acc == "A" else 10.0)
            fakes["B"].lock_recycling = True
            ticks(r)
            assert_one_running(fakes, "A")
            tg.messages.clear()

            # A comes online with Komari agent persistence lag (raw < prev_raw, uptime < prev_uptime).
            lagged_raw = 50 * GiB - 2 * MiB
            poll_komari(r, {
                "uuid-a": NodeTrafficSample("uuid-a", True, lagged_raw, 15, wc.current.isoformat()),
                "uuid-b": NodeTrafficSample("uuid-b", False, 0, 0, None),
            })
            self.assertEqual(tg.messages, [], f"Expected zero rollback alert, got {tg.messages}")
            st_a = store.get_realtime_traffic("A", "2026-12")
            self.assertEqual(st_a.error, "")
            self.assertEqual(st_a.month_bytes, 50 * GiB)
            self.assertEqual(st_a.last_raw_bytes, lagged_raw)

            # Next sample +10 MiB above lagged baseline must be counted accurately (no swallowed catch-up).
            wc.advance(seconds=60)
            poll_komari(r, {
                "uuid-a": NodeTrafficSample("uuid-a", True, lagged_raw + 10 * MiB, 75, wc.current.isoformat()),
                "uuid-b": NodeTrafficSample("uuid-b", False, 0, 0, None),
            })
            self.assertEqual(tg.messages, [])
            st_a = store.get_realtime_traffic("A", "2026-12")
            self.assertEqual(st_a.month_bytes, 50 * GiB + 10 * MiB)
            self.assertEqual(st_a.last_raw_bytes, lagged_raw + 10 * MiB)

    def test_sudden_external_preemption_dec1_to_dec8_production_replay(self):
        t0 = datetime(2026, 12, 1, 8, 15, 0, tzinfo=clock.APP_TZ)
        with freeze_wall_clock(t0) as wc:
            r, fakes, store, sj, tg = make_rt_world(self, counter_timezone="Etc/UTC")
            ticks(r)
            assert_one_running(fakes, "A")

            # Dec 1: A runs briefly (~13.6 MB).
            poll_komari(r, {
                "uuid-a": NodeTrafficSample("uuid-a", True, 13_600_000, 600, wc.current.isoformat()),
                "uuid-b": NodeTrafficSample("uuid-b", False, 0, 0, None),
            })
            self.assertEqual(store.get_realtime_traffic("A", "2026-12").month_bytes, 13_600_000)

            # A dies suddenly without spot warning -> degraded_zero starts B.
            fakes["A"].status = "Stopped"
            fakes["A"].stopped_mode = "StopCharging"
            ticks(r)
            assert_one_running(fakes, "B")

            # 7 days later (Dec 8): B has been running, then dies suddenly -> A cold-starts.
            wc.set(datetime(2026, 12, 8, 5, 0, 0, tzinfo=clock.APP_TZ))
            for acc in ("A", "B"):
                store.add_traffic(acc, 0.1 if acc == "A" else 80.0)
            poll_komari(r, {
                "uuid-a": NodeTrafficSample("uuid-a", False, 0, 0, None),
                "uuid-b": NodeTrafficSample("uuid-b", True, 80 * GiB, 7 * 86400, wc.current.isoformat()),
            })
            fakes["B"].status = "Stopped"
            fakes["B"].stopped_mode = "StopCharging"
            ticks(r)
            assert_one_running(fakes, "A")
            tg.messages.clear()

            # A cold-starts with Komari reporting ~13.52 MB and uptime=6s.
            wc.advance(seconds=30)
            poll_komari(r, {
                "uuid-a": NodeTrafficSample("uuid-a", True, 13_520_000, 6, wc.current.isoformat()),
                "uuid-b": NodeTrafficSample("uuid-b", False, 0, 0, None),
            })
            self.assertEqual(tg.messages, [])
            st_a = store.get_realtime_traffic("A", "2026-12")
            self.assertEqual(st_a.error, "")
            self.assertEqual(st_a.month_bytes, 13_600_000)
            self.assertEqual(st_a.last_raw_bytes, 13_520_000)

            # Subsequent upload accumulates cleanly from the re-anchored baseline.
            wc.advance(seconds=60)
            poll_komari(r, {
                "uuid-a": NodeTrafficSample("uuid-a", True, 23_520_000, 66, wc.current.isoformat()),
                "uuid-b": NodeTrafficSample("uuid-b", False, 0, 0, None),
            })
            self.assertEqual(tg.messages, [])
            st_a = store.get_realtime_traffic("A", "2026-12")
            self.assertEqual(st_a.month_bytes, 23_600_000)

    def test_reboot_with_complete_agent_state_loss_preserves_month_and_no_double_count(self):
        t1 = parse_sample_time("2026-12-03T10:00:00+08:00")
        s1, warn1 = compute_next_state(
            None,
            NodeTrafficSample("u1", True, 80 * GiB, 50_000, t1.isoformat()),
            uuid="u1", now_dt=t1, counter_timezone="Asia/Shanghai",
            stale_sec=300, max_rate_mbps=1200.0,
        )
        self.assertIsNone(warn1)
        self.assertEqual(s1.month_bytes, 80 * GiB)

        # Complete state loss on reboot: raw_up_bytes resets near 0 (1024 bytes).
        t2 = parse_sample_time("2026-12-03T10:05:00+08:00")
        s2, warn2 = compute_next_state(
            s1,
            NodeTrafficSample("u1", True, 1024, 12, t2.isoformat()),
            uuid="u1", now_dt=t2, counter_timezone="Asia/Shanghai",
            stale_sec=300, max_rate_mbps=1200.0,
        )
        self.assertIsNone(warn2)
        self.assertEqual(s2.error, "")
        self.assertEqual(s2.month_bytes, 80 * GiB)
        self.assertEqual(s2.last_raw_bytes, 1024)

        # Next sample adds 2 GiB cleanly without double-counting.
        t3 = parse_sample_time("2026-12-03T10:06:00+08:00")
        s3, warn3 = compute_next_state(
            s2,
            NodeTrafficSample("u1", True, 2 * GiB + 1024, 72, t3.isoformat()),
            uuid="u1", now_dt=t3, counter_timezone="Asia/Shanghai",
            stale_sec=300, max_rate_mbps=1200.0,
        )
        self.assertIsNone(warn3)
        self.assertEqual(s3.month_bytes, 82 * GiB)
        self.assertEqual(s3.last_raw_bytes, 2 * GiB + 1024)

    def test_short_run_reboot_detected_via_elapsed_even_when_uptime_exceeds_last_uptime(self):
        t1 = parse_sample_time("2026-12-01T10:00:00+08:00")
        s1, warn1 = compute_next_state(
            None,
            NodeTrafficSample("u1", True, 500 * MiB, 30, t1.isoformat()),
            uuid="u1", now_dt=t1, counter_timezone="Asia/Shanghai",
            stale_sec=300, max_rate_mbps=1200.0,
        )
        self.assertIsNone(warn1)

        # Restarted 3 days later; new uptime=60 > last_uptime=30, but 60 + 30 < 3 days.
        t2 = parse_sample_time("2026-12-04T10:00:00+08:00")
        s2, warn2 = compute_next_state(
            s1,
            NodeTrafficSample("u1", True, 490 * MiB, 60, t2.isoformat()),
            uuid="u1", now_dt=t2, counter_timezone="Asia/Shanghai",
            stale_sec=300, max_rate_mbps=1200.0,
        )
        self.assertIsNone(warn2)
        self.assertEqual(s2.error, "")
        self.assertEqual(s2.month_bytes, 500 * MiB)
        self.assertEqual(s2.last_raw_bytes, 490 * MiB)

    def test_non_reboot_rollback_rejects_warns_and_preserves_state(self):
        t1 = parse_sample_time("2026-12-02T10:00:00+08:00")
        s1, _ = compute_next_state(
            None,
            NodeTrafficSample("u1", True, 50 * GiB, 1000, t1.isoformat()),
            uuid="u1", now_dt=t1, counter_timezone="Asia/Shanghai",
            stale_sec=300, max_rate_mbps=1200.0,
        )

        # Continuous uptime (1060 >= 1000 and 1060 + 30 >= 60): NOT a reboot -> must reject & warn!
        t2 = parse_sample_time("2026-12-02T10:01:00+08:00")
        s2, warn2 = compute_next_state(
            s1,
            NodeTrafficSample("u1", True, 49 * GiB, 1060, t2.isoformat()),
            uuid="u1", now_dt=t2, counter_timezone="Asia/Shanghai",
            stale_sec=300, max_rate_mbps=1200.0,
        )
        self.assertIsNotNone(warn2)
        self.assertIn("回退", warn2)
        self.assertEqual(s2.month_bytes, 50 * GiB)
        self.assertEqual(s2.last_raw_bytes, 50 * GiB)

        # Missing uptime (None) cannot prove a reboot -> must also reject & warn!
        t2b = parse_sample_time("2026-12-05T10:00:00+08:00")
        s2b, warn2b = compute_next_state(
            s1,
            NodeTrafficSample("u1", True, 49 * GiB, None, t2b.isoformat()),
            uuid="u1", now_dt=t2b, counter_timezone="Asia/Shanghai",
            stale_sec=300, max_rate_mbps=1200.0,
        )
        self.assertIsNotNone(warn2b)
        self.assertIn("回退", warn2b)
        self.assertEqual(s2b.month_bytes, 50 * GiB)
        self.assertEqual(s2b.last_raw_bytes, 50 * GiB)

        # Recovery once raw counter catches up.
        t3 = parse_sample_time("2026-12-02T10:02:00+08:00")
        s3, warn3 = compute_next_state(
            s2,
            NodeTrafficSample("u1", True, 51 * GiB, 1120, t3.isoformat()),
            uuid="u1", now_dt=t3, counter_timezone="Asia/Shanghai",
            stale_sec=300, max_rate_mbps=1200.0,
        )
        self.assertIsNone(warn3)
        self.assertEqual(s3.error, "")
        self.assertEqual(s3.month_bytes, 51 * GiB)

    def test_komari_offline_suppressed_on_stopped_nodes_and_shown_on_running_node(self):
        t0 = datetime(2026, 12, 4, 12, 0, 0, tzinfo=clock.APP_TZ)
        with freeze_wall_clock(t0) as wc:
            r, fakes, store, sj, tg = make_rt_world(self)
            ticks(r)
            assert_one_running(fakes, "A")

            # A (RUNNING) online, B (STOPPED) offline -> zero Komari warnings anywhere.
            poll_komari(r, {
                "uuid-a": NodeTrafficSample("uuid-a", True, 12 * GiB, 3600, wc.current.isoformat()),
                "uuid-b": NodeTrafficSample("uuid-b", False, 0, 0, None),
            })
            self.assertEqual(store.get_realtime_traffic("B", "2026-12").error, KOMARI_OFFLINE_ERROR)

            tg.messages.clear()
            r._tg_check()
            r._tg_traffic()
            r.daily_report()
            self.assertEqual(len(tg.messages), 3)
            for msg in tg.messages:
                self.assertNotIn("离线", msg)
                self.assertNotIn("未上报", msg)
                self.assertNotIn("⚠️", msg)

            snap = build_snapshot(r, {}, wc.current.isoformat())
            by_key = {acc["key"]: acc for acc in snap["accounts"]}
            self.assertIsNone(by_key["A"]["realtime_traffic"]["error"])
            self.assertIsNone(by_key["B"]["realtime_traffic"]["error"])

            # Now A (RUNNING) also goes offline in Komari -> actionable warning shown for A, still none for B.
            wc.advance(seconds=60)
            poll_komari(r, {
                "uuid-a": NodeTrafficSample("uuid-a", False, 0, 0, None),
                "uuid-b": NodeTrafficSample("uuid-b", False, 0, 0, None),
            })
            tg.messages.clear()
            r._tg_check()
            r._tg_traffic()
            r.daily_report()
            for msg in tg.messages:
                self.assertIn("Komari 未上报（节点运行中但 Agent 离线）", msg)
                self.assertEqual(msg.count("Komari 未上报"), 1)

            snap2 = build_snapshot(r, {}, wc.current.isoformat())
            by_key2 = {acc["key"]: acc for acc in snap2["accounts"]}
            self.assertEqual(by_key2["A"]["realtime_traffic"]["error"], KOMARI_OFFLINE_ERROR)
            self.assertIsNone(by_key2["B"]["realtime_traffic"]["error"])


class MonthRolloverTests(unittest.TestCase):
    def test_standby_sampled_before_midnight_is_refetched_before_handover(self):
        t0 = datetime(2026, 11, 30, 23, 59, 58, tzinfo=clock.APP_TZ)
        with freeze_wall_clock(t0) as wc:
            r, fakes, store, sj, tg = make_rt_world(self)
            fakes["B"].status = "Running"
            fakes["B"].duty = True
            ticks(r)
            assert_one_running(fakes, "B")

            def query_duty():
                wc.advance(seconds=3)
                return 195.0

            def query_standby():
                if wc.current.month == 11:
                    return 150.0
                # The current-month duty sample must still be invisible to the scheduler.
                self.assertEqual(store.latest_traffic(3600), {})
                return 0.3

            with patch.object(fakes["A"], "get_traffic_gb", side_effect=query_standby) as a, \
                    patch.object(fakes["B"], "get_traffic_gb", side_effect=query_duty) as b:
                values, errors = r._refresh_traffic()
            self.assertEqual(errors, {})
            self.assertEqual(values, {"A": 0.3, "B": 195.0})
            self.assertEqual((a.call_count, b.call_count), (2, 2))
            self.assertEqual(store.latest_traffic(3600), values)
            history = store._conn.execute(
                "SELECT substr(ts, 1, 7), gb FROM traffic_snapshots WHERE account='A' ORDER BY id"
            ).fetchall()
            self.assertEqual(history[-2:], [("2026-11", 150.0), ("2026-12", 0.3)])
            r.transition_tick()
            self.assertFalse(sj.load().get("breaker_latched"))
            ticks(r)
            assert_one_running(fakes, "A")

    def test_completed_recovery_refresh_is_consumed_even_when_next_refresh_due(self):
        for patrol in (60, 120):
            with self.subTest(patrol=patrol), freeze_wall_clock(
                datetime(2026, 11, 30, 23, 50, tzinfo=clock.APP_TZ)
            ) as wc, patch.object(rotator_mod.time, "time", side_effect=lambda: wc.current.timestamp()):
                r, fakes, store, sj, tg = make_rt_world(self)
                r.cfg.th.patrol_interval_sec = patrol
                r.cfg.th.stop_retry_interval_sec = 60
                r.submit_intent("BREAKER")
                ticks(r)
                self.assertEqual(sj.load()["global_state"], m.GS_BREAKER)
                wc.set(datetime(2026, 12, 1, 0, 5, tzinfo=clock.APP_TZ))
                r.tick()
                r.wait_for_traffic_refresh(timeout=2.0)
                self.assertTrue(sj.load()["breaker_latched"])
                wc.advance(seconds=patrol)
                r.tick()
                r.wait_for_traffic_refresh(timeout=2.0)
                self.assertEqual(fakes["A"].traffic_calls, 1)
                self.assertEqual(sj.load()["transition"]["meta"]["reason"], "month_reset")
                ticks(r)
                assert_one_running(fakes, "A")

    def test_midnight_rollover_proactively_refreshes_cdt_with_zero_false_alerts(self):
        t_before = datetime(2026, 11, 30, 23, 49, 0, tzinfo=clock.APP_TZ)
        with freeze_wall_clock(t_before) as wc:
            r, fakes, store, sj, tg = make_rt_world(
                self,
                billing_cfg=m.BillingCfg(enabled=True, threshold_usd=Decimal("10")),
            )
            for acc in ("A", "B"):
                store.add_traffic(acc, 120.0 if acc == "A" else 50.0)
                store.record_bill_budget(acc, "2026-11", Decimal("2.50"))
            ticks(r)
            assert_one_running(fakes, "A")
            tg.messages.clear()

            # Cross midnight to 00:00:34; new-month bill_budget is None, CDT resets to 0.0 GB.
            wc.set(datetime(2026, 12, 1, 0, 0, 34, tzinfo=clock.APP_TZ))
            fakes["A"].traffic_gb = 0.0
            fakes["B"].traffic_gb = 0.0
            r.tick()
            r.wait_for_traffic_refresh(timeout=2.0)

            self.assertEqual(store.latest_traffic(r.cfg.th.traffic_stale_sec).get("A"), 0.0)
            self.assertEqual(store.latest_traffic(r.cfg.th.traffic_stale_sec).get("B"), 0.0)
            self.assertEqual(tg.messages, [], f"Expected zero rollover alerts, got {tg.messages}")
            assert_one_running(fakes, "A")

    def test_midnight_rollover_transient_cdt_failure_grace_and_eventual_alert(self):
        t_before = datetime(2026, 11, 30, 23, 49, 0, tzinfo=clock.APP_TZ)
        with freeze_wall_clock(t_before) as wc:
            r, fakes, store, sj, tg = make_rt_world(self)
            for acc in ("A", "B"):
                store.add_traffic(acc, 80.0)
            ticks(r)
            assert_one_running(fakes, "A")
            tg.messages.clear()

            # At 00:00:35, CDT transiently fails -> suppressed during grace while prior snapshot < 1h.
            wc.set(datetime(2026, 12, 1, 0, 0, 35, tzinfo=clock.APP_TZ))
            with patch.object(fakes["A"], "get_traffic_gb", side_effect=m.CloudAPIError("transient")):
                r.tick()
                r.wait_for_traffic_refresh(timeout=2.0)
                self.assertEqual(tg.messages, [])

                # Past rollover grace (traffic_interval_min=15 -> grace=20min) with no new-month snapshot -> MUST alert.
                wc.set(datetime(2026, 12, 1, 0, 25, 0, tzinfo=clock.APP_TZ))
                r._cooldown.clear()
                r.tick()
                r.wait_for_traffic_refresh(timeout=2.0)
                self.assertEqual(len(tg.messages), 1)
                self.assertIn("没有更新", tg.messages[0])

        # Separate case: prior-month snapshot is ALREADY > 1h stale at 00:00:35 -> MUST alert immediately.
        t_old = datetime(2026, 11, 30, 22, 30, 0, tzinfo=clock.APP_TZ)
        with freeze_wall_clock(t_old) as wc:
            r2, fakes2, store2, sj2, tg2 = make_rt_world(self)
            ticks(r2)
            assert_one_running(fakes2, "A")
            tg2.messages.clear()

            wc.set(datetime(2026, 12, 1, 0, 0, 35, tzinfo=clock.APP_TZ))
            with patch.object(fakes2["A"], "get_traffic_gb", side_effect=m.CloudAPIError("down")):
                r2.tick()
            self.assertEqual(len(tg2.messages), 1)
            self.assertIn("没有更新", tg2.messages[0])

    def test_new_month_empty_bill_stays_unknown_suppresses_alerts_until_stale(self):
        t0 = datetime(2026, 12, 1, 2, 0, 0, tzinfo=clock.APP_TZ)  # Past 65-min rollover grace
        with freeze_wall_clock(t0) as wc:
            r, fakes, store, sj, tg = make_rt_world(
                self,
                account_names=("A", "B", "C"),
                billing_cfg=m.BillingCfg(enabled=True, threshold_usd=Decimal("10"), stale_sec=14400),
            )
            with patch.object(billing, "query_overview", return_value=[]):
                r.billing_job()
            ticks(r)
            assert_one_running(fakes, "A")
            tg.messages.clear()

            for acc in ("A", "B", "C"):
                status, snap = r._bill_budget_status(acc)
                self.assertEqual(status, "unknown")
                self.assertIsNotNone(snap)
                self.assertEqual(snap.error, billing.EMPTY_BILL_ERROR)
                self.assertIsNone(snap.amount)

            r._bill_budget_alerts()
            r.tick()
            self.assertEqual(tg.messages, [])

            # /check shows 账单暂无条目 without ⚠️ warning and never $0.
            r._tg_check()
            check_msg = tg.messages[-1]
            self.assertEqual(check_msg.count("账单暂无条目"), 3)
            self.assertNotIn("⚠️", check_msg)
            self.assertNotIn("$0", check_msg)

            # Once attempted_at exceeds stale_sec (> 4h), alert MUST fire!
            wc.advance(hours=4, minutes=30)
            tg.messages.clear()
            r._bill_budget_alerts()
            self.assertEqual(len(tg.messages), 1)
            self.assertIn("账单查询快照已过期", tg.messages[0])
            self.assertIn("3 个节点", tg.messages[0])

            r._tg_check()
            self.assertIn("⚠️", tg.messages[-1])
            self.assertIn("账单异常（账单查询快照已过期）", tg.messages[-1])

    def test_real_multi_account_billing_failure_sends_one_aggregated_alert_and_keeps_duty(self):
        t0 = datetime(2026, 12, 5, 12, 0, 0, tzinfo=clock.APP_TZ)
        with freeze_wall_clock(t0):
            r, fakes, store, sj, tg = make_rt_world(
                self,
                account_names=("A", "B", "C", "D"),
                billing_cfg=m.BillingCfg(enabled=True, threshold_usd=Decimal("10")),
            )
            for acc in ("A", "B", "C", "D"):
                store.record_bill_budget(acc, "2026-12", Decimal("1.00"))
            ticks(r)
            assert_one_running(fakes, "A")
            tg.messages.clear()

            with patch.object(billing, "query_overview", side_effect=billing.BillingError("RAM 权限不足")):
                r.billing_job()
            r.tick()

            self.assertEqual(len(tg.messages), 1)
            alert = tg.messages[0]
            self.assertIn("4 个节点", alert)
            for acc in ("A", "B", "C", "D"):
                self.assertIn(acc, alert)
            self.assertIn("RAM 权限不足", alert)
            # Deduplicated reason (not repeated 4 times).
            self.assertEqual(alert.count("RAM 权限不足"), 1)
            assert_one_running(fakes, "A")

    def test_prior_month_breaker_cdt_delay_stays_latched_then_recovers_without_bill_spam(self):
        # Case 1: CDT breaker + lagging CDT at 00:05 + empty new-month bill -> stays latched, then recovers.
        t_nov = datetime(2026, 11, 30, 23, 50, 0, tzinfo=clock.APP_TZ)
        with freeze_wall_clock(t_nov) as wc:
            r, fakes, store, sj, tg = make_rt_world(
                self,
                billing_cfg=m.BillingCfg(enabled=True, threshold_usd=Decimal("10")),
            )
            for acc in ("A", "B"):
                store.record_bill_budget(acc, "2026-11", Decimal("2"))
            ticks(r)
            assert_one_running(fakes, "A")
            for acc in ("A", "B"):
                fakes[acc].traffic_gb = 195.0
                store.add_traffic(acc, 195.0)
            ticks(r)
            self.assertEqual(sj.load()["global_state"], m.GS_BREAKER)
            self.assertTrue(sj.load()["breaker_latched"])
            self.assertEqual(sj.load()["breaker_month"], "2026-11")

            # New month 00:02: billing_job records EMPTY_BILL_ERROR.
            wc.set(datetime(2026, 12, 1, 0, 2, 0, tzinfo=clock.APP_TZ))
            with patch.object(billing, "query_overview", return_value=[]):
                r.billing_job()
            tg.messages.clear()

            # 00:05: CDT still lags at 195.0 GB -> stays safely latched in BREAKER, zero bill spam.
            wc.set(datetime(2026, 12, 1, 0, 5, 0, tzinfo=clock.APP_TZ))
            r.tick()
            r.wait_for_traffic_refresh(timeout=2.0)
            r.tick()
            self.assertEqual(sj.load()["global_state"], m.GS_BREAKER)
            self.assertTrue(sj.load()["breaker_latched"])
            self.assertIsNone(sj.load()["transition"])
            self.assertEqual(tg.messages, [])

            # 00:10: CDT clears to 0.0 GB -> recovers automatically to STEADY without bill alert spam.
            wc.set(datetime(2026, 12, 1, 0, 10, 0, tzinfo=clock.APP_TZ))
            for acc in ("A", "B"):
                fakes[acc].traffic_gb = 0.0
            r._cooldown["_month_refresh"] = 0
            r.tick()
            r.wait_for_traffic_refresh(timeout=2.0)
            ticks(r)
            self.assertEqual(sj.load()["global_state"], m.GS_STEADY)
            self.assertFalse(sj.load()["breaker_latched"])
            assert_one_running(fakes, "A")
            self.assertFalse(any("账单" in msg for msg in tg.messages), f"Unexpected bill alert: {tg.messages}")

        # Case 2: Bill-budget breaker in prior month -> recovers cleanly at 00:05 with empty new-month bill.
        with freeze_wall_clock(t_nov) as wc:
            r2, fakes2, store2, sj2, tg2 = make_rt_world(
                self,
                billing_cfg=m.BillingCfg(enabled=True, threshold_usd=Decimal("10")),
            )
            ticks(r2)
            for acc in ("A", "B"):
                store2.record_bill_budget(acc, "2026-11", Decimal("10.50"))
            ticks(r2)
            self.assertEqual(sj2.load()["global_state"], m.GS_BREAKER)
            self.assertEqual(sj2.load()["breaker_month"], "2026-11")

            wc.set(datetime(2026, 12, 1, 0, 5, 0, tzinfo=clock.APP_TZ))
            with patch.object(billing, "query_overview", return_value=[]):
                r2.billing_job()
            tg2.messages.clear()
            r2.tick()
            r2.wait_for_traffic_refresh(timeout=2.0)
            ticks(r2)
            self.assertEqual(sj2.load()["global_state"], m.GS_STEADY)
            assert_one_running(fakes2, "A")
            self.assertFalse(any("账单" in msg for msg in tg2.messages), f"Unexpected bill alert: {tg2.messages}")

    def test_post_rollover_cdt_zero_lag_komari_realtime_triggers_handover(self):
        t0 = datetime(2026, 12, 1, 0, 5, 0, tzinfo=clock.APP_TZ)
        with freeze_wall_clock(t0) as wc:
            r, fakes, store, sj, tg = make_rt_world(self)
            ticks(r)
            assert_one_running(fakes, "A")

            # Hours later, CDT still lags at 0.0 GB (freshly polled), while Komari hits 195 GiB (>= 190).
            wc.set(datetime(2026, 12, 1, 4, 0, 0, tzinfo=clock.APP_TZ))
            for acc in ("A", "B"):
                fakes[acc].traffic_gb = 0.0
            r.traffic_job()
            self.assertEqual(store.latest_traffic(3600)["A"], 0.0)

            poll_komari(r, {
                "uuid-a": NodeTrafficSample("uuid-a", True, 195 * GiB, 14400, wc.current.isoformat()),
                "uuid-b": NodeTrafficSample("uuid-b", False, 0, 0, None),
            })
            ticks(r)
            assert_one_running(fakes, "B")

    def test_app_registers_month_traffic_and_month_billing_cron_jobs(self):
        for billing_guard in (True, False):
            with self.subTest(billing_guard=billing_guard), tempfile.TemporaryDirectory() as d:
                cfg = m.Config(
                    accounts={"A": m.AccountCfg("A", "cn-hongkong", "k", "s", "i-a", "127.0.0.1", 443)},
                    tg=m.TGCfg(""),
                    th=m.Thresholds(db_path=str(Path(d) / "db"), state_path=str(Path(d) / "state")),
                    billing=m.BillingCfg(
                        enabled=billing_guard,
                        threshold_usd=Decimal("10") if billing_guard else None,
                    ),
                )
                handlers = {}
                scheduler = Mock(running=True)
                scheduler.start.side_effect = lambda: handlers[signal.SIGTERM](signal.SIGTERM, None)
                with ExitStack() as stack:
                    stack.enter_context(patch.object(app, "BackgroundScheduler", return_value=scheduler))
                    stack.enter_context(patch.object(signal, "signal", side_effect=lambda s, h: handlers.update({s: h})))
                    stack.enter_context(patch.object(m.Rotator, "tick"))
                    stack.enter_context(patch.object(m.Rotator, "traffic_job"))
                    stack.enter_context(patch.object(m.Rotator, "billing_job"))
                    app._run(cfg)

                by_id = {call.kwargs.get("id"): call for call in scheduler.add_job.call_args_list}
                self.assertIn("month_traffic", by_id)
                mt_trigger = by_id["month_traffic"].args[1]
                self.assertEqual(str(mt_trigger.fields[2]), "1")   # day
                self.assertEqual(str(mt_trigger.fields[5]), "0")   # hour
                self.assertEqual(str(mt_trigger.fields[6]), "1")   # minute

                if billing_guard:
                    self.assertIn("month_billing", by_id)
                    mb_trigger = by_id["month_billing"].args[1]
                    self.assertEqual(str(mb_trigger.fields[2]), "1")   # day
                    self.assertEqual(str(mb_trigger.fields[5]), "0")   # hour
                    self.assertEqual(str(mb_trigger.fields[6]), "2")   # minute
                else:
                    self.assertNotIn("month_billing", by_id)


class TelegramFormattingAndOutboxTests(unittest.TestCase):
    def test_stopped_standby_uses_cdt_and_never_reports_offline_as_a_fault(self):
        with freeze_wall_clock(datetime(2026, 12, 4, 12, tzinfo=clock.APP_TZ)) as wc:
            r, fakes, store, sj, tg = make_rt_world(self)
            ticks(r)
            assert_one_running(fakes, "A")
            poll_komari(r, {
                "uuid-a": NodeTrafficSample("uuid-a", True, 50 * GiB, 3600, wc.current.isoformat()),
                "uuid-b": NodeTrafficSample("uuid-b", True, 20 * GiB, 3600, wc.current.isoformat()),
            })
            wc.advance(hours=2)
            poll_komari(r, {
                "uuid-a": NodeTrafficSample("uuid-a", True, 60 * GiB, 10800, wc.current.isoformat()),
                "uuid-b": NodeTrafficSample("uuid-b", False, 0, 0, None),
            })
            fakes["A"].traffic_gb = 60
            fakes["B"].traffic_gb = 15
            r.handle_tg_command("/traffic", 1)
            r.transition_tick()
            r.wait_for_traffic_refresh(timeout=2.0)
            report = tg.messages[-1]
            self.assertIn("全池：75.0", report)
            self.assertIn("已用 15.0 GB", report)
            self.assertNotIn("Komari", report)
            self.assertNotIn("⚠️", report)

            with patch.object(fakes["B"], "get_traffic_gb", side_effect=m.CloudAPIError("timeout")):
                r.handle_tg_command("/traffic", 1)
                r.transition_tick()
                r.wait_for_traffic_refresh(timeout=2.0)
            report = tg.messages[-1]
            self.assertIn("已采样（1/2 节点）", report)
            self.assertIn("CDT 查询失败", report)
            self.assertNotIn("🟢 B", report)
            self.assertNotIn("余 168.0 GB", report)
            self.assertNotIn("Komari", report)
            self.assertNotIn("离线", report)
            self.assertNotIn("timeout", report)

    def test_formatted_message_escaping_and_balanced_html_across_chunks(self):
        mb = MessageBuilder()
        mb.bold("标题 <A & B>\n第二行 <C>")
        for i in range(60):
            node = f"Node<{i}> & Co > <b>raw</b>"
            mb.line(
                f"🟢 {node} · 10.0 GB",
                f"🟢 <b>{escape_html(node)}</b> · <code>10.0 GB</code>",
            )
        # Also include a single ultra-long line > 1800 chars to exercise fallback splitting.
        mb.line("X<Y>&Z " * 400, f"<b>{escape_html('X<Y>&Z ' * 400)}</b>")
        msg = mb.build()

        self.assertIsInstance(msg, FormattedMessage)
        self.assertNotIn("<b>", str(msg).replace("<b>raw</b>", ""))
        self.assertNotIn("<code>", str(msg))
        self.assertIn("Node<0> & Co > <b>raw</b>", str(msg))

        chunks = list(TGClient._message_chunks(msg))
        self.assertGreaterEqual(len(chunks), 3)
        for chunk in chunks:
            assert_valid_tg_html(self, chunk)
            self.assertNotIn("<0>", chunk)
            self.assertNotIn("<A & B>", chunk)
        joined = "".join(chunks)
        self.assertIn("&lt;A &amp; B&gt;", joined)
        self.assertIn("&lt;b&gt;raw&lt;/b&gt;", joined)
        self.assertIn("<b>Node&lt;0&gt; &amp; Co &gt; &lt;b&gt;raw&lt;/b&gt;</b>", joined)

    def test_store_log_event_stores_plain_text_and_outbox_view_strips_html(self):
        t0 = datetime(2026, 12, 4, 12, 0, 0, tzinfo=clock.APP_TZ)
        with freeze_wall_clock(t0):
            r, fakes, store, sj, _fake_tg = make_rt_world(
                self,
                instance_names={"A": "HK <1> & Main", "B": "SG > Backup"},
                billing_cfg=m.BillingCfg(enabled=True, threshold_usd=Decimal("10")),
            )
            real_tg = TGClient(m.TGCfg(bot_token="123456:TESTTOKEN", chat_ids=[999999]), store=store)
            # Prevent background worker thread from making HTTP requests while still persisting to tg_outbox.
            real_tg._stop_event.set()
            r.tg = real_tg

            ticks(r)
            r._tg_check()
            r._notify("切换异常", "节点 HK <1> & Main 触发测试")

            events = store.recent_events(20)
            self.assertTrue(events)
            for _ts, _kind, ev_msg in events:
                self.assertNotIn("<b>", ev_msg)
                self.assertNotIn("<code>", ev_msg)
                self.assertNotIn("&lt;", ev_msg)
                self.assertNotIn("&amp;", ev_msg)

            _counts, outbox_rows = store.query_tg_outbox(limit=20)
            self.assertTrue(outbox_rows)
            self.assertTrue(any("<b>" in row["text"] for row in outbox_rows))
            for row in outbox_rows:
                assert_valid_tg_html(self, row["text"])

            view = build_tg_outbox_view(store, r.cfg, limit=20)
            self.assertTrue(view["items"])
            for item in view["items"]:
                preview = item["preview"]
                self.assertNotIn("<b>", preview)
                self.assertNotIn("</b>", preview)
                self.assertNotIn("<code>", preview)
                self.assertNotIn("</code>", preview)
                self.assertNotIn("&lt;", preview)
                self.assertNotIn("&amp;", preview)
            self.assertTrue(any("HK <1> & Main" in item["preview"] for item in view["items"]))

    def test_daily_report_deduplicates_billing_when_guard_enabled_and_appends_when_disabled(self):
        t0 = datetime(2026, 12, 4, 23, 58, 0, tzinfo=clock.APP_TZ)
        with freeze_wall_clock(t0):
            # Case 1: bill_guard enabled -> refreshes bill budget, does NOT duplicate "💰 本月账单".
            r, fakes, store, sj, tg = make_rt_world(
                self,
                billing_cfg=m.BillingCfg(enabled=True, threshold_usd=Decimal("10")),
            )
            ticks(r)
            tg.messages.clear()
            with patch.object(billing, "query_overview", return_value=bill_rows("2.50")) as fetch:
                r.daily_report()
            self.assertEqual(fetch.call_count, 2)
            self.assertEqual(len(tg.messages), 1)
            report = tg.messages[0]
            self.assertIsInstance(report, FormattedMessage)
            assert_valid_tg_html(self, report.html)
            self.assertIn("🕘 每日运行报告", report)
            self.assertIn("$2.50", report)
            self.assertNotIn("💰 本月账单", report)

            # Case 2: billing.enabled=True, threshold_usd=None -> appends "💰 本月账单".
            r.cfg.billing = m.BillingCfg(enabled=True, threshold_usd=None)
            tg.messages.clear()
            with patch.object(billing, "query_overview", return_value=bill_rows("3.75")) as fetch2:
                r.daily_report()
            self.assertEqual(fetch2.call_count, 2)
            self.assertEqual(len(tg.messages), 1)
            report2 = tg.messages[0]
            self.assertIsInstance(report2, FormattedMessage)
            assert_valid_tg_html(self, report2.html)
            self.assertIn("🕘 每日运行报告", report2)
            self.assertIn("💰 本月账单", report2)
            self.assertIn("3.75", report2)

    def test_compact_check_and_traffic_split_threshold_and_single_footer(self):
        t0 = datetime(2026, 12, 4, 15, 30, 0, tzinfo=clock.APP_TZ)
        with freeze_wall_clock(t0) as wc:
            r, fakes, store, sj, tg = make_rt_world(
                self,
                account_names=("A", "B", "C"),
                billing_cfg=m.BillingCfg(enabled=True, threshold_usd=Decimal("10")),
            )
            ticks(r)
            assert_one_running(fakes, "A")

            # A: CDT 10.0 vs Komari 10.04 (diff < 0.1) -> no parenthetical
            # B: CDT 10.0 vs Komari 10.10 (diff == 0.1, IEEE-754 edge!) -> shows parenthetical
            # C: CDT 12.0 vs Komari 18.50 (diff == 6.5) -> shows parenthetical
            store.add_traffic("A", 10.0)
            store.add_traffic("B", 10.0)
            store.add_traffic("C", 12.0)
            for acc in ("A", "B", "C"):
                store.record_bill_budget(acc, "2026-12", Decimal("1.25"))
            poll_komari(r, {
                "uuid-a": NodeTrafficSample("uuid-a", True, int(10.04 * GiB), 3600, wc.current.isoformat()),
                "uuid-b": NodeTrafficSample("uuid-b", True, int(10.1 * GiB), 3600, wc.current.isoformat()),
                "uuid-c": NodeTrafficSample("uuid-c", True, int(18.5 * GiB), 3600, wc.current.isoformat()),
            })

            tg.messages.clear()
            r._tg_check()
            r._tg_traffic()
            check_msg, traffic_msg = tg.messages[0], tg.messages[1]

            for label, msg in (("check", check_msg), ("traffic", traffic_msg)):
                with self.subTest(msg=label):
                    self.assertIsInstance(msg, FormattedMessage)
                    assert_valid_tg_html(self, msg.html)
                    # A has no redundant split parenthetical.
                    self.assertNotIn("（CDT 10.0 · Komari 10.0）", msg)
                    # B (exact 0.1 GB diff) and C (6.5 GB diff) DO show split parenthetical.
                    self.assertIn("（CDT 10.0 · Komari 10.1）", msg)
                    self.assertIn("（CDT 12.0 · Komari 18.5）", msg)
                    # Footer appears once.
                    self.assertEqual(msg.count("单机上限"), 1)

            self.assertIn(
                f"单机上限 {r.cfg.th.traffic_threshold_gb:g} GB · {r.cfg.th.tmax_hours:g}h · $10",
                check_msg,
            )
            self.assertIn("账单 15:30（非实时）", check_msg)

    def test_rollover_cdt_refresh_does_not_block_emergency_breaker(self):
        """[CR P1] Month-rollover CDT refresh runs off _tick_lock so manual breaker fires immediately."""
        import threading

        t_before = datetime(2026, 11, 30, 23, 50, 0, tzinfo=clock.APP_TZ)
        with freeze_wall_clock(t_before) as wc:
            r, fakes, store, sj, tg = make_rt_world(self)
            for acc in ("A", "B"):
                store.add_traffic(acc, 40.0)
            ticks(r)
            assert_one_running(fakes, "A")
            tg.messages.clear()

            entered = threading.Event()
            release = threading.Event()

            def hung_cdt():
                entered.set()
                if not release.wait(timeout=3.0):
                    raise RuntimeError("hung CDT test timeout")
                return 0.0

            wc.set(datetime(2026, 12, 1, 0, 0, 34, tzinfo=clock.APP_TZ))
            with patch.object(fakes["A"], "get_traffic_gb", side_effect=hung_cdt):
                try:
                    # tick() triggers background CDT refresh and returns immediately without holding _tick_lock.
                    r.tick()
                    self.assertTrue(entered.wait(timeout=1.5))

                    # Emergency breaker submitted while CDT is STILL hung must execute immediately!
                    r.submit_intent("BREAKER")
                    r.transition_tick()
                    self.assertTrue(sj.load()["breaker_latched"])
                    self.assertEqual(fakes["A"].status, "Stopped")
                finally:
                    release.set()
                    r.wait_for_traffic_refresh(timeout=3.0)

    def test_empty_bill_alerts_after_valid_bill_and_after_day1_cutoff(self):
        """[CR P2] Empty bill after a valid same-month bill OR past Day-1 fixed cutoff MUST alert."""
        # Case A: Mid-month regression after a valid $4 bill -> must alert immediately!
        t_mid = datetime(2026, 12, 15, 10, 0, 0, tzinfo=clock.APP_TZ)
        with freeze_wall_clock(t_mid) as wc:
            r, fakes, store, sj, tg = make_rt_world(
                self,
                billing_cfg=m.BillingCfg(enabled=True, threshold_usd=Decimal("10"), stale_sec=14400),
            )
            store.record_bill_budget("A", "2026-12", Decimal("4"))
            store.record_bill_budget("B", "2026-12", Decimal("1"))
            ticks(r)
            assert_one_running(fakes, "A")
            tg.messages.clear()

            def query_empty_for_a(account, month):
                if account.key == "A":
                    return []
                return [billing.BillRow("ECS", "PayAsYouGoBill", "USD", Decimal("1"))]

            with patch.object(billing, "query_overview", side_effect=query_empty_for_a):
                r.billing_job()
            r._bill_budget_alerts()
            self.assertEqual(len(tg.messages), 1)
            self.assertIn("暂无账单条目", tg.messages[0])
            self.assertIn("A", tg.messages[0])

            r._tg_check()
            check_msg = tg.messages[-1]
            self.assertIn("账单未知（上次 $4）", check_msg)
            self.assertIn("账单异常（暂无账单条目", check_msg)

        # Case B: Fresh empty bill silent on Day 1, MUST alert once crossing into Day 2 (fixed cutoff).
        t_day1 = datetime(2026, 12, 1, 12, 0, 0, tzinfo=clock.APP_TZ)
        with freeze_wall_clock(t_day1) as wc:
            r2, fakes2, store2, sj2, tg2 = make_rt_world(
                self,
                billing_cfg=m.BillingCfg(enabled=True, threshold_usd=Decimal("10"), stale_sec=14400),
            )
            with patch.object(billing, "query_overview", return_value=[]):
                r2.billing_job()
            ticks(r2)
            tg2.messages.clear()
            r2._bill_budget_alerts()
            self.assertEqual(tg2.messages, [])

            # Advance to Day 2 00:05 and refresh empty bill again -> fresh attempted_at, past Day-1 cutoff -> MUST alert!
            wc.set(datetime(2026, 12, 2, 0, 5, 0, tzinfo=clock.APP_TZ))
            with patch.object(billing, "query_overview", return_value=[]):
                r2.billing_job()
            r2._bill_budget_alerts()
            self.assertEqual(len(tg2.messages), 1)
            self.assertIn("2 个节点", tg2.messages[0])
            self.assertIn("暂无账单条目", tg2.messages[0])

    def test_billing_batch_commit_and_expanded_failure_set_alert(self):
        """[CR P2] Full-batch bill commit prevents half-batch race; independent expansion re-notifies immediately."""
        import threading

        t0 = datetime(2026, 12, 5, 12, 0, 0, tzinfo=clock.APP_TZ)
        with freeze_wall_clock(t0):
            r, fakes, store, sj, tg = make_rt_world(
                self,
                account_names=("A", "B", "C", "D"),
                billing_cfg=m.BillingCfg(enabled=True, threshold_usd=Decimal("10")),
            )
            for acc in ("A", "B", "C", "D"):
                store.record_bill_budget(acc, "2026-12", Decimal("1"))
            ticks(r)
            tg.messages.clear()

            b_entered = threading.Event()
            b_release = threading.Event()

            def query_all_fail(account, month):
                if account.key == "B":
                    b_entered.set()
                    if not b_release.wait(timeout=3.0):
                        raise RuntimeError("test timeout")
                raise billing.BillingError("超时")

            worker = threading.Thread(target=r.billing_job)
            with patch.object(billing, "query_overview", side_effect=query_all_fail):
                worker.start()
                try:
                    self.assertTrue(b_entered.wait(timeout=1.5))
                    # While A has failed and B is still mid-batch, tick/_bill_budget_alerts sees NO partial failure!
                    r._bill_budget_alerts()
                    self.assertEqual(tg.messages, [])
                finally:
                    b_release.set()
                    worker.join(timeout=3.0)
            self.assertFalse(worker.is_alive())

            # After batch completes, ONE aggregated alert reports all 4 nodes.
            r._bill_budget_alerts()
            self.assertEqual(len(tg.messages), 1)
            self.assertIn("4 个节点", tg.messages[0])
            for acc in ("A", "B", "C", "D"):
                self.assertIn(acc, tg.messages[0])

            # Sub-case 2: Full recovery clears throttle, so a new account failing within 30m MUST alert immediately,
            # and a subsequent expansion within the same incident also re-notifies immediately!
            for acc in ("A", "B", "C", "D"):
                store.record_bill_budget(acc, "2026-12", Decimal("1"))
            r._bill_budget_alerts()  # Full recovery clears both last_accounts and throttle window
            tg.messages.clear()

            # Without touching r._notification_last, A failing right after recovery MUST alert immediately.
            store.record_bill_budget("A", "2026-12", None, "网络超时")
            r._bill_budget_alerts()
            self.assertEqual(len(tg.messages), 1)
            self.assertIn("A", tg.messages[0])
            self.assertNotIn("B", tg.messages[0])

            # Same set within throttle window -> suppressed
            r._bill_budget_alerts()
            self.assertEqual(len(tg.messages), 1)

            # B also fails within throttle window -> expanded set {A, B} MUST re-notify immediately!
            store.record_bill_budget("B", "2026-12", None, "网络超时")
            r._bill_budget_alerts()
            self.assertEqual(len(tg.messages), 2)
            self.assertIn("2 个节点", tg.messages[1])
            self.assertIn("A", tg.messages[1])
            self.assertIn("B", tg.messages[1])

            # Repeated tick with same {A, B} -> throttled again
            r._bill_budget_alerts()
            self.assertEqual(len(tg.messages), 2)

            # Sub-case 3: Recover again, then a brand-new account C fails within 30m -> MUST alert immediately!
            for acc in ("A", "B", "C", "D"):
                store.record_bill_budget(acc, "2026-12", Decimal("1"))
            r._bill_budget_alerts()
            tg.messages.clear()
            store.record_bill_budget("C", "2026-12", None, "权限异常")
            r._bill_budget_alerts()
            self.assertEqual(len(tg.messages), 1)
            self.assertIn("C", tg.messages[0])

    def test_tg_pool_remaining_clamps_per_node_and_excludes_unsampled_nodes(self):
        """[CR P2] Pool remaining sums per-node clamped remainders over sampled nodes only and labels coverage."""
        t0 = datetime(2026, 12, 8, 12, 0, 0, tzinfo=clock.APP_TZ)
        with freeze_wall_clock(t0):
            r, fakes, store, sj, tg = make_rt_world(self, account_names=("A", "B"))
            r.cfg.th.traffic_threshold_gb = 190.0
            ticks(r)

            # Case A: Only A sampled (100 GB); B has NO snapshot -> must report 1/2 coverage and 90 GB remaining (NOT 280 GB!).
            with store._lock:
                store._conn.execute("DELETE FROM traffic_snapshots")
                store._conn.commit()
            store.add_traffic("A", 100.0)
            tg.messages.clear()
            r._tg_check()
            r._tg_traffic()
            for msg in tg.messages:
                self.assertIn("已采样（1/2 节点）：100.0 / 190.0 GB（余 90.0 GB）", msg)
                self.assertNotIn("280.0", msg)

            # Case B: A over-limit (220 GB > 190 GB), B healthy (30 GB) -> remaining must be 160.0 GB (NOT 130.0 GB!).
            store.add_traffic("A", 220.0)
            store.add_traffic("B", 30.0)
            tg.messages.clear()
            r._tg_check()
            r._tg_traffic()
            for msg in tg.messages:
                self.assertIn("全池：250.0 / 380.0 GB（余 160.0 GB）", msg)
                self.assertNotIn("余 130.0 GB", msg)

    def test_rollover_half_batch_cdt_does_not_latch_false_breaker(self):
        """[CR R2 P1] Rollover CDT commits all accounts atomically so a mid-flight batch never latches false BREAKER."""
        import threading

        t_before = datetime(2026, 11, 30, 23, 50, 0, tzinfo=clock.APP_TZ)
        with freeze_wall_clock(t_before) as wc:
            r, fakes, store, sj, tg = make_rt_world(self, account_names=("A", "B"))
            for acc in ("A", "B"):
                store.add_traffic(acc, 50.0)
            ticks(r)
            assert_one_running(fakes, "A")
            tg.messages.clear()

            b_entered = threading.Event()
            b_release = threading.Event()

            def b_slow_cdt():
                b_entered.set()
                if not b_release.wait(timeout=3.0):
                    raise RuntimeError("test timeout")
                return 0.0

            wc.set(datetime(2026, 12, 1, 0, 0, 34, tzinfo=clock.APP_TZ))
            # A reports exceeded (195 GB) immediately while B is still querying (will return 0.0 GB).
            fakes["A"].traffic_gb = 195.0
            with patch.object(fakes["B"], "get_traffic_gb", side_effect=b_slow_cdt):
                try:
                    r.tick()  # Triggers background rollover CDT refresh
                    self.assertTrue(b_entered.wait(timeout=1.5))

                    # Tick while A finished (195 GB) and B is still querying -> MUST NOT commit partial batch or latch BREAKER!
                    r.tick()
                    self.assertFalse(sj.load().get("breaker_latched"))
                    self.assertNotEqual(sj.load().get("global_state"), m.GS_BREAKER)
                    self.assertEqual(store.latest_traffic(r.cfg.th.traffic_stale_sec), {})
                finally:
                    b_release.set()
                    r.wait_for_traffic_refresh(timeout=3.0)

            # Once batch commits atomically ({A: 195.0, B: 0.0}), scheduler switches cleanly A -> B instead of BREAKER!
            self.assertEqual(store.latest_traffic(r.cfg.th.traffic_stale_sec), {"A": 195.0, "B": 0.0})
            ticks(r)
            self.assertFalse(sj.load().get("breaker_latched"))
            self.assertEqual(sj.load().get("global_state"), m.GS_STEADY)
            assert_one_running(fakes, "B")

    def test_manual_web_traffic_refresh_overlapping_hung_rollover_does_not_block_breaker(self):
        """[CR R2 P1] Web/TG manual TRAFFIC_REFRESH overlapping a hung rollover refresh never blocks emergency BREAKER."""
        import threading

        t_before = datetime(2026, 11, 30, 23, 50, 0, tzinfo=clock.APP_TZ)
        with freeze_wall_clock(t_before) as wc:
            r, fakes, store, sj, tg = make_rt_world(self, account_names=("A", "B"))
            for acc in ("A", "B"):
                store.add_traffic(acc, 40.0)
            ticks(r)
            assert_one_running(fakes, "A")
            tg.messages.clear()

            entered = threading.Event()
            release = threading.Event()

            def hung_cdt():
                entered.set()
                if not release.wait(timeout=3.0):
                    raise RuntimeError("test timeout")
                return 0.0

            wc.set(datetime(2026, 12, 1, 0, 0, 34, tzinfo=clock.APP_TZ))
            with patch.object(fakes["A"], "get_traffic_gb", side_effect=hung_cdt):
                try:
                    r.tick()
                    self.assertTrue(entered.wait(timeout=1.5))

                    # Web triggers manual traffic refresh AND operator submits emergency BREAKER while rollover CDT is hung!
                    ok, _ = r.web_refresh_traffic()
                    self.assertTrue(ok)
                    r.submit_intent("BREAKER")

                    # transition_tick MUST NOT block on _traffic_lock; breaker executes immediately!
                    r.transition_tick()
                    self.assertTrue(sj.load()["breaker_latched"])
                    self.assertEqual(fakes["A"].status, "Stopped")
                finally:
                    release.set()
                    r.wait_for_traffic_refresh(timeout=3.0)

    def test_billing_batch_commit_single_transaction_and_consistent_read(self):
        """[CR R2 P2] Full-batch bill budget commits in ONE SQLite transaction and alerts read ONE snapshot."""
        t0 = datetime(2026, 12, 5, 12, 0, 0, tzinfo=clock.APP_TZ)
        with freeze_wall_clock(t0):
            r, fakes, store, sj, tg = make_rt_world(
                self,
                account_names=("A", "B", "C", "D"),
                billing_cfg=m.BillingCfg(enabled=True, threshold_usd=Decimal("10")),
            )
            for acc in ("A", "B", "C", "D"):
                store.record_bill_budget(acc, "2026-12", Decimal("1"))
            ticks(r)
            tg.messages.clear()

            with patch.object(store, "record_bill_budgets", wraps=store.record_bill_budgets) as batch_write, \
                    patch.object(store, "get_all_bill_budgets", wraps=store.get_all_bill_budgets) as batch_read, \
                    patch.object(billing, "query_overview", side_effect=billing.BillingError("超时")):
                r.billing_job()
                # All 4 accounts committed in a single batch call (1 SQLite transaction).
                self.assertEqual(batch_write.call_count, 1)
                self.assertEqual(len(batch_write.call_args.args[0]), 4)

                r._bill_budget_alerts()
                self.assertEqual(batch_read.call_count, 1)
                self.assertEqual(len(tg.messages), 1)
                self.assertIn("4 个节点", tg.messages[0])

    def test_tg_pool_remaining_excludes_stale_non_breached_komari_but_keeps_breached(self):
        """[CR R2 P2] Stale Komari sample below threshold is excluded from pool remaining; breached stale sample still counts."""
        t0 = datetime(2026, 12, 8, 12, 0, 0, tzinfo=clock.APP_TZ)
        with freeze_wall_clock(t0) as wc:
            r, fakes, store, sj, tg = make_rt_world(self, account_names=("A", "B"))
            r.cfg.th.traffic_threshold_gb = 190.0
            r.cfg.realtime_traffic.stale_sec = 300
            ticks(r)

            # Seed B with a 1-hour-old (stale) Komari sample of 20 GB, and NO CDT snapshot for B.
            stale_ts = datetime(2026, 12, 8, 11, 0, 0, tzinfo=clock.APP_TZ).isoformat()
            store.save_realtime_traffic(
                "B", "2026-12",
                m.RealtimeTrafficState(
                    month_bytes=int(20.0 * GiB),
                    last_raw_bytes=int(20.0 * GiB),
                    last_uptime=3600,
                    last_sample_time=stale_ts,
                    updated_at=stale_ts,
                    attempted_at=wc.current.isoformat(),
                    error=KOMARI_OFFLINE_ERROR,
                    counter_timezone="Asia/Shanghai",
                    source_uuid="uuid-b",
                ),
            )
            with store._lock:
                store._conn.execute("DELETE FROM traffic_snapshots")
                store._conn.commit()
            store.add_traffic("A", 100.0)

            tg.messages.clear()
            r._tg_check()
            r._tg_traffic()
            for msg in tg.messages:
                # B's 1-hour-old 20 GB Komari sample MUST NOT inflate remaining to 260 GB!
                self.assertIn("已采样（1/2 节点）：100.0 / 190.0 GB（余 90.0 GB）", msg)
                self.assertNotIn("260.0", msg)

            # Now B's 1-hour-old Komari sample is 195 GB (breached >= 190 GB) -> counted as breached (0 remaining).
            store.save_realtime_traffic(
                "B", "2026-12",
                m.RealtimeTrafficState(
                    month_bytes=int(195.0 * GiB),
                    last_raw_bytes=int(195.0 * GiB),
                    last_uptime=3600,
                    last_sample_time=stale_ts,
                    updated_at=stale_ts,
                    attempted_at=wc.current.isoformat(),
                    error=KOMARI_OFFLINE_ERROR,
                    counter_timezone="Asia/Shanghai",
                    source_uuid="uuid-b",
                ),
            )
            tg.messages.clear()
            r._tg_check()
            r._tg_traffic()
            for msg in tg.messages:
                self.assertIn("全池：295.0 / 380.0 GB（余 90.0 GB）", msg)

    def test_midnight_straddling_cdt_batch_preserves_sample_months_and_requeries_ambiguous(self):
        """[CR R3 P1] A queried at 23:59 (195 GB) + B failing after 00:00 MUST NOT stamp A into new month or latch BREAKER."""
        t_late = datetime(2026, 11, 30, 23, 59, 58, tzinfo=clock.APP_TZ)
        with freeze_wall_clock(t_late) as wc:
            r, fakes, store, sj, tg = make_rt_world(self, account_names=("A", "B"))
            ticks(r)
            assert_one_running(fakes, "A")

            # A returns 195 GB in Nov; B crosses midnight into Dec and fails.
            def a_nov_query():
                if wc.current.month == 12:
                    raise m.CloudAPIError("new month retry failed")
                wc.set(datetime(2026, 11, 30, 23, 59, 59, tzinfo=clock.APP_TZ))
                return 195.0

            def b_cross_fail():
                wc.set(datetime(2026, 12, 1, 0, 0, 2, tzinfo=clock.APP_TZ))
                raise m.CloudAPIError("midnight timeout")

            with patch.object(fakes["A"], "get_traffic_gb", side_effect=a_nov_query), \
                    patch.object(fakes["B"], "get_traffic_gb", side_effect=b_cross_fail):
                values, errors = r._refresh_traffic()

            self.assertEqual(values, {})  # A belonged to Nov, not Dec!
            self.assertIn("A", errors)
            self.assertIn("B", errors)
            # Stored row for A keeps its 2026-11 timestamp, so Dec latest_traffic does NOT see 195 GB!
            details = store.latest_traffic_details()
            self.assertEqual(details["A"][0], 195.0)
            self.assertTrue(details["A"][1].startswith("2026-11-30T23:59:59"))
            self.assertEqual(store.latest_traffic(r.cfg.th.traffic_stale_sec), {})
            # Scheduler MUST NOT latch December BREAKER!
            r.tick()
            r.wait_for_traffic_refresh(timeout=2.0)
            self.assertFalse(sj.load().get("breaker_latched"))
            self.assertNotEqual(sj.load().get("global_state"), m.GS_BREAKER)

        # Case 2: Individual account query straddling midnight (starts 23:59:59, finishes 00:00:01) -> re-queried in Dec!
        with freeze_wall_clock(datetime(2026, 11, 30, 23, 59, 59, tzinfo=clock.APP_TZ)) as wc:
            r2, fakes2, store2, sj2, tg2 = make_rt_world(self, account_names=("A",))
            calls = []

            def straddling_query():
                calls.append(wc.current.isoformat())
                if len(calls) == 1:
                    wc.set(datetime(2026, 12, 1, 0, 0, 1, tzinfo=clock.APP_TZ))
                    return 195.0  # Ambiguous straddling value (could be Nov!)
                wc.set(datetime(2026, 12, 1, 0, 0, 2, tzinfo=clock.APP_TZ))
                return 0.0  # Clean Dec value

            with patch.object(fakes2["A"], "get_traffic_gb", side_effect=straddling_query):
                values2, errors2 = r2._refresh_traffic()

            self.assertEqual(len(calls), 2)
            self.assertEqual(errors2, {})
            self.assertEqual(values2, {"A": 0.0})
            self.assertEqual(store2.latest_traffic(r2.cfg.th.traffic_stale_sec), {"A": 0.0})

    def test_prior_month_breaker_recovery_does_not_block_manual_breaker_or_auto_recover_over_it(self):
        """[CR R3 P2] Prior-month breaker recovery refreshes CDT off _tick_lock and respects concurrent manual BREAKER."""
        import threading

        t_nov = datetime(2026, 11, 30, 23, 50, 0, tzinfo=clock.APP_TZ)
        with freeze_wall_clock(t_nov) as wc:
            r, fakes, store, sj, tg = make_rt_world(self, account_names=("A", "B"))
            ticks(r)
            for acc in ("A", "B"):
                fakes[acc].traffic_gb = 195.0
                store.add_traffic(acc, 195.0)
            ticks(r)
            self.assertEqual(sj.load()["global_state"], m.GS_BREAKER)
            self.assertEqual(sj.load()["breaker_month"], "2026-11")

            entered = threading.Event()
            release = threading.Event()

            def hung_cdt():
                entered.set()
                if not release.wait(timeout=3.0):
                    raise RuntimeError("hung CDT timeout")
                return 0.0

            wc.set(datetime(2026, 12, 1, 0, 5, 0, tzinfo=clock.APP_TZ))
            with patch.object(fakes["A"], "get_traffic_gb", side_effect=hung_cdt), \
                    patch.object(fakes["B"], "get_traffic_gb", return_value=0.0):
                try:
                    # 00:05 tick triggers background refresh and returns immediately (no _tick_lock stall).
                    r.tick()
                    self.assertTrue(entered.wait(timeout=1.5))

                    # Operator submits THIS MONTH's manual breaker while CDT is still hung!
                    r.submit_intent("BREAKER")
                    r.transition_tick()
                    self.assertEqual(sj.load()["breaker_month"], "2026-12")
                    self.assertTrue(sj.load()["breaker_latched"])
                finally:
                    release.set()
                    r.wait_for_traffic_refresh(timeout=3.0)

            # After CDT finishes with 0.0 GB, December manual breaker MUST remain latched (never auto-recovers!).
            ticks(r)
            self.assertEqual(sj.load()["global_state"], m.GS_BREAKER)
            self.assertEqual(sj.load()["breaker_month"], "2026-12")
            self.assertTrue(all(c.status == "Stopped" for c in fakes.values()))

    def test_batch_writes_rollback_atomically_on_mid_batch_failure(self):
        """[CR R3 P2] Mid-batch SQLite failure rolls back row 1 so subsequent unrelated commits never persist a half batch."""
        r, fakes, store, sj, tg = make_rt_world(self, account_names=("A", "B"))
        with store._lock, store._conn:
            store._conn.execute("DELETE FROM traffic_snapshots")
            store._conn.execute("DELETE FROM bill_budget")
            store._conn.execute(
                "CREATE TRIGGER fail_traffic_b BEFORE INSERT ON traffic_snapshots "
                "WHEN NEW.account = 'B' BEGIN SELECT RAISE(ABORT, 'disk full'); END"
            )
            store._conn.execute(
                "CREATE TRIGGER fail_bill_b BEFORE INSERT ON bill_budget "
                "WHEN NEW.account = 'B' BEGIN SELECT RAISE(ABORT, 'disk full'); END"
            )

        with self.assertRaises(Exception):
            store.add_traffic_batch([
                ("A", 12.3, "2026-12-08T10:00:00"),
                ("B", 45.6, "2026-12-08T10:00:00"),
            ])
        # Unrelated commit on same SQLite connection MUST NOT commit rolled-back row A!
        store.log_event("info", "unrelated event")
        self.assertEqual(store.latest_traffic_details(), {})

        with self.assertRaises(Exception):
            store.record_bill_budgets([
                ("A", "2026-12", Decimal("1.50"), ""),
                ("B", "2026-12", Decimal("2.50"), ""),
            ])
        store.log_event("info", "unrelated event 2")
        self.assertEqual(store.get_all_bill_budgets("2026-12"), {})

    def test_exiting_traffic_refresh_thread_never_clobbers_new_thread_tg_request(self):
        """[CR R3 P2] Exiting background thread releases state atomically and never wipes a newer thread's TG request."""
        import threading

        r, fakes, store, sj, tg = make_rt_world(self, account_names=("A", "B"))
        ticks(r)
        tg.messages.clear()

        # Run rapid interleaved triggers (rollover + TG /traffic) to verify no TG report is dropped.
        first_entered = threading.Event()
        first_release = threading.Event()
        call_count = 0

        orig_refresh = r._refresh_traffic

        def tracked_refresh():
            nonlocal call_count
            call_count += 1
            if call_count == 1:
                first_entered.set()
                first_release.wait(timeout=3.0)
            return orig_refresh()

        with patch.object(r, "_refresh_traffic", side_effect=tracked_refresh):
            r._trigger_background_traffic_refresh(notify_tg=False)
            self.assertTrue(first_entered.wait(timeout=1.5))
            # Trigger TG report while thread 1 is running -> coalesced into rerun with notify_tg=True
            r._trigger_background_traffic_refresh(notify_tg=True)
            first_release.set()
            r.wait_for_traffic_refresh(timeout=3.0)

        self.assertTrue(any("实时流量报告" in msg for msg in tg.messages), f"Missing TG report: {tg.messages}")
        # Thread ownership check: start a fresh TG refresh immediately after previous finishes.
        tg.messages.clear()
        r._trigger_background_traffic_refresh(notify_tg=True)
        r.wait_for_traffic_refresh(timeout=3.0)
        self.assertEqual(len(tg.messages), 1)
        self.assertIn("实时流量报告", tg.messages[0])
        self.assertFalse(r._traffic_refresh_inflight)
        self.assertIsNone(r._traffic_refresh_thread)

    def test_app_shutdown_waits_for_background_traffic_refresh_before_closing_store(self):
        """[CR R3 P2] app._run waits for background traffic refresh BEFORE stopping TG outbox and closing SQLite."""
        order: list[str] = []
        with tempfile.TemporaryDirectory() as d:
            cfg = m.Config(
                accounts={"A": m.AccountCfg("A", "cn-hongkong", "k", "s", "i-a", "127.0.0.1", 443)},
                tg=m.TGCfg(""),
                th=m.Thresholds(db_path=str(Path(d) / "db"), state_path=str(Path(d) / "state")),
            )
            handlers = {}
            scheduler = Mock(running=True)
            scheduler.start.side_effect = lambda: handlers[signal.SIGTERM](signal.SIGTERM, None)
            with ExitStack() as stack:
                stack.enter_context(patch.object(app, "BackgroundScheduler", return_value=scheduler))
                stack.enter_context(patch.object(signal, "signal", side_effect=lambda s, h: handlers.update({s: h})))
                stack.enter_context(patch.object(m.Rotator, "tick"))
                stack.enter_context(patch.object(m.Rotator, "traffic_job"))
                stack.enter_context(
                    patch.object(m.Rotator, "wait_for_traffic_refresh", side_effect=lambda *a, **kw: order.append("wait_traffic"))
                )
                stack.enter_context(
                    patch.object(m.Rotator, "wait_for_billing", side_effect=lambda *a, **kw: order.append("wait_billing"))
                )
                stack.enter_context(
                    patch.object(m.TGClient, "stop", side_effect=lambda *a, **kw: order.append("tg_stop"))
                )
                orig_close = m.StateStore.close
                def tracked_close(self_store):
                    order.append("store_close")
                    return orig_close(self_store)
                stack.enter_context(patch.object(m.StateStore, "close", autospec=True, side_effect=tracked_close))
                app._run(cfg)

        self.assertIn("wait_traffic", order)
        self.assertLess(order.index("wait_traffic"), order.index("tg_stop"))
        self.assertLess(order.index("wait_traffic"), order.index("store_close"))


if __name__ == "__main__":
    unittest.main()
