"""持久化 Telegram outbox 队列：重启续发、退避重试、永久失败、过期清理与锁安全测试。"""
import os
import signal
import sqlite3
import tempfile
import threading
import time
import unittest
from unittest.mock import Mock, patch
import requests

import cdt_switcher as m
from cdt_switcher import app


def _wait_until(predicate, timeout=3.0, interval=0.01):
    deadline = time.time() + timeout
    while time.time() < deadline:
        if predicate():
            return True
        time.sleep(interval)
    return predicate()


def _fetch_outbox(db_path):
    conn = sqlite3.connect(db_path)
    conn.row_factory = sqlite3.Row
    try:
        return [
            dict(row)
            for row in conn.execute("SELECT * FROM tg_outbox ORDER BY id ASC").fetchall()
        ]
    finally:
        conn.close()


class NotificationOutboxTests(unittest.TestCase):
    def setUp(self):
        self.tmpdir = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmpdir.cleanup)
        self.db_path = os.path.join(self.tmpdir.name, "rotator.db")
        self.state_path = os.path.join(self.tmpdir.name, "state.json")

    def _make_cfg(self, chat_ids=(101,)):
        return m.TGCfg(bot_token="123456:SECRET_TOKEN", chat_ids=list(chat_ids))

    def test_schema_ttl_defaults_and_mock_send_compatibility(self):
        store = m.StateStore(self.db_path)
        self.addCleanup(store.close)
        cfg = self._make_cfg()
        tg = m.TGClient(cfg, store=store)
        tg._stop_event.set()  # 仅入队不启动发送线程

        t0 = time.time()
        tg.send("ordinary message")
        tg.send("critical message", ttl_sec=m.TGClient.CRITICAL_TTL_SEC)
        rows = _fetch_outbox(self.db_path)
        self.assertEqual(len(rows), 2)
        for key in (
            "recipient", "text", "status", "attempts",
            "due_at", "created_at", "expires_at", "updated_at", "last_error",
        ):
            self.assertIn(key, rows[0])

        ordinary, critical = rows
        self.assertEqual(ordinary["recipient"], 101)
        self.assertEqual(ordinary["status"], "pending")
        self.assertEqual(ordinary["attempts"], 0)
        self.assertLessEqual(ordinary["due_at"], ordinary["created_at"] + 1.0)
        self.assertAlmostEqual(
            ordinary["expires_at"] - ordinary["created_at"],
            m.TGClient.DEFAULT_TTL_SEC,
            delta=5.0,
        )
        self.assertAlmostEqual(
            critical["expires_at"] - critical["created_at"],
            m.TGClient.CRITICAL_TTL_SEC,
            delta=5.0,
        )
        self.assertGreaterEqual(ordinary["created_at"], t0 - 1.0)

        # Rotator._notify 关键告警使用更长 TTL，普通调度使用默认 TTL
        acc = m.AccountCfg(
            name="A", region="cn-hongkong", access_key_id="k",
            access_key_secret="s", instance_id="i-a", eip="1.1.1.1", service_port=443,
        )
        full_cfg = m.Config(accounts={"A": acc}, tg=cfg, th=m.Thresholds())
        rot = m.Rotator(full_cfg, store, m.StateJson(self.state_path), tg)
        rot._notify("调度完成", "普通通知")
        rot._notify("全局熔断", "关键告警")
        rows = _fetch_outbox(self.db_path)
        self.assertEqual(len(rows), 4)
        self.assertAlmostEqual(
            rows[2]["expires_at"] - rows[2]["created_at"],
            m.TGClient.DEFAULT_TTL_SEC,
            delta=5.0,
        )
        self.assertAlmostEqual(
            rows[3]["expires_at"] - rows[3]["created_at"],
            m.TGClient.CRITICAL_TTL_SEC,
            delta=5.0,
        )

        # Mock / 仅接收单参数 send(text) 的 FakeTG 必须保持兼容
        class SingleArgFakeTG:
            def __init__(self):
                self.messages = []

            def send(self, text):
                self.messages.append(text)

        fake_tg = SingleArgFakeTG()
        rot_mock = m.Rotator(full_cfg, store, m.StateJson(self.state_path), fake_tg)
        rot_mock._notify("全局熔断", "兼容单参数 mock")
        self.assertEqual(len(fake_tg.messages), 1)
        self.assertIn("兼容单参数 mock", fake_tg.messages[0])

    def test_store_reopen_resumes_pending_without_new_send(self):
        cfg = self._make_cfg()
        store1 = m.StateStore(self.db_path)
        tg1 = m.TGClient(cfg, store=store1)
        tg1._stop_event.set()
        tg1.send("persist across restart")
        tg1.stop()
        store1.close()

        sent = []

        class OkResp:
            ok = True
            status_code = 200

        def fake_post(url, **kwargs):
            sent.append((kwargs["json"]["chat_id"], kwargs["json"]["text"]))
            return OkResp()

        store2 = m.StateStore(self.db_path)
        self.addCleanup(store2.close)
        with patch.object(requests.Session, "post", side_effect=fake_post):
            tg2 = m.TGClient(cfg, store=store2)
            self.addCleanup(tg2.stop)
            self.assertTrue(_wait_until(lambda: _fetch_outbox(self.db_path)[0]["status"] == "sent"))

        self.assertEqual(sent, [(101, "persist across restart")])
        rows = _fetch_outbox(self.db_path)
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["status"], "sent")
        self.assertEqual(rows[0]["attempts"], 1)

    def test_transient_retry_uses_existing_helpers_then_succeeds(self):
        cfg = self._make_cfg()
        store = m.StateStore(self.db_path)
        self.addCleanup(store.close)

        attempts = []

        class Resp:
            def __init__(self, status_code, ok=False):
                self.status_code = status_code
                self.ok = ok

            def json(self):
                return {}

        def flaky_post(url, **kwargs):
            attempts.append(kwargs["json"]["text"])
            if len(attempts) == 1:
                raise requests.ConnectionError("transient network drop")
            if len(attempts) == 2:
                return Resp(503, ok=False)
            return Resp(200, ok=True)

        orig_retry_base = m.TGClient.RETRY_BASE_SEC
        orig_retry_max = m.TGClient.RETRY_MAX_SEC
        m.TGClient.RETRY_BASE_SEC = 0.01
        m.TGClient.RETRY_MAX_SEC = 0.02
        try:
            with patch.object(requests.Session, "post", side_effect=flaky_post):
                tg = m.TGClient(cfg, store=store)
                self.addCleanup(tg.stop)
                with patch.object(tg, "_send_once", wraps=tg._send_once) as send_once_spy, \
                        patch.object(tg, "_retry_delay", wraps=tg._retry_delay) as retry_delay_spy:
                    tg.send("retry me")
                    self.assertTrue(_wait_until(lambda: len(attempts) == 3))
                    self.assertTrue(
                        _wait_until(lambda: _fetch_outbox(self.db_path)[0]["status"] == "sent")
                    )
                    self.assertEqual(send_once_spy.call_count, 3)
                    self.assertEqual(retry_delay_spy.call_count, 2)
        finally:
            m.TGClient.RETRY_BASE_SEC = orig_retry_base
            m.TGClient.RETRY_MAX_SEC = orig_retry_max

        rows = _fetch_outbox(self.db_path)
        self.assertEqual(rows[0]["status"], "sent")
        self.assertEqual(rows[0]["attempts"], 3)

    def test_permanent_failure_marks_terminal_dead(self):
        cfg = self._make_cfg()
        store = m.StateStore(self.db_path)
        self.addCleanup(store.close)
        calls = []

        class BadResp:
            ok = False
            status_code = 400

            def json(self):
                return {"description": f"invalid message at {cfg.bot_token}"}

        def bad_post(url, **kwargs):
            calls.append(kwargs["json"]["chat_id"])
            return BadResp()

        with patch.object(requests.Session, "post", side_effect=bad_post):
            tg = m.TGClient(cfg, store=store)
            self.addCleanup(tg.stop)
            tg.send("bad request")
            self.assertTrue(
                _wait_until(lambda: _fetch_outbox(self.db_path)[0]["status"] == "dead")
            )

        time.sleep(0.05)
        self.assertEqual(len(calls), 1)
        rows = _fetch_outbox(self.db_path)
        self.assertEqual(rows[0]["status"], "dead")
        self.assertEqual(rows[0]["attempts"], 1)
        self.assertIn("HTTP 400", rows[0]["last_error"])
        self.assertIn("invalid message at <redacted>", rows[0]["last_error"])
        self.assertNotIn(cfg.bot_token, rows[0]["last_error"])

    def test_rate_limited_message_blocks_only_its_chat_across_reopen(self):
        store = m.StateStore(self.db_path)
        for recipient, text in ((101, "first"), (101, "second"), (202, "independent")):
            store.enqueue_tg_outbox(recipient, text, 10, 10, 100)
        first, _ = store.next_tg_outbox_item(10)
        store.reschedule_tg_outbox(first[0], due_at=30, reason="HTTP 429", now=10)
        store.close()

        store = m.StateStore(self.db_path)
        self.addCleanup(store.close)
        other, _ = store.next_tg_outbox_item(11)
        self.assertEqual(other[2], "independent")
        store.mark_tg_outbox_sent(other[0], now=11)
        self.assertEqual(store.next_tg_outbox_item(11), (None, 30))
        retry, _ = store.next_tg_outbox_item(30)
        self.assertEqual(retry[:4], (first[0], 101, "first", 1))
        store.reschedule_tg_outbox(retry[0], due_at=40, reason="HTTP 503", now=30)
        self.assertEqual(store.next_tg_outbox_item(31), (None, 40))
        retry, _ = store.next_tg_outbox_item(40)
        self.assertEqual(retry[:4], (first[0], 101, "first", 2))
        store.mark_tg_outbox_sent(retry[0], now=40)
        following, _ = store.next_tg_outbox_item(40)
        self.assertEqual(following[2], "second")

    def test_chunked_delivery_keeps_order_after_rate_limit_then_transient_failure(self):
        bodies = {"first": "A" * 1800, "second": "B" * 100}
        for persisted in (False, True):
            with self.subTest(persisted=persisted):
                store = m.StateStore(":memory:") if persisted else None
                tg = m.TGClient(self._make_cfg(), store=store)
                calls = []

                def send(_url, *, json, **_kwargs):
                    calls.append(json["text"])
                    status = {1: 429, 2: 503}.get(len(calls), 200)
                    return Mock(ok=status == 200, status_code=status,
                                json=lambda: {"parameters": {"retry_after": 1}})

                try:
                    with (
                        patch.object(requests.Session, "post", side_effect=send),
                        patch.object(tg, "_retry_delay", return_value=0.03),
                    ):
                        tg.send(bodies["first"] + bodies["second"])
                        self.assertTrue(_wait_until(lambda: len(calls) == 4))
                finally:
                    tg.stop()
                    if store is not None:
                        store.close()
                self.assertEqual(calls, [bodies["first"]] * 3 + [bodies["second"]])

    def test_removed_recipient_pending_dropped_on_restart(self):
        store1 = m.StateStore(self.db_path)
        tg1 = m.TGClient(self._make_cfg(chat_ids=(101, 202)), store=store1)
        tg1._stop_event.set()
        tg1.send("multi recipient")
        tg1.stop()
        store1.close()

        delivered = []

        class OkResp:
            ok = True
            status_code = 200

        def fake_post(url, **kwargs):
            delivered.append(kwargs["json"]["chat_id"])
            return OkResp()

        store2 = m.StateStore(self.db_path)
        self.addCleanup(store2.close)
        with patch.object(requests.Session, "post", side_effect=fake_post):
            tg2 = m.TGClient(self._make_cfg(chat_ids=(101,)), store=store2)
            self.addCleanup(tg2.stop)
            self.assertTrue(
                _wait_until(lambda: len(delivered) == 1 and _fetch_outbox(self.db_path)[0]["status"] == "sent")
            )

        self.assertEqual(delivered, [101])
        rows = _fetch_outbox(self.db_path)
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["recipient"], 101)

    def test_expiration_marks_dead_and_never_sends(self):
        store1 = m.StateStore(self.db_path)
        tg1 = m.TGClient(self._make_cfg(), store=store1)
        tg1._stop_event.set()
        tg1.send("short lived", ttl_sec=0.05)
        tg1.stop()
        store1.close()

        time.sleep(0.08)

        calls = []

        class OkResp:
            ok = True
            status_code = 200

        def fake_post(url, **kwargs):
            calls.append(kwargs)
            return OkResp()

        store2 = m.StateStore(self.db_path)
        self.addCleanup(store2.close)
        with patch.object(requests.Session, "post", side_effect=fake_post):
            tg2 = m.TGClient(self._make_cfg(), store=store2)
            self.addCleanup(tg2.stop)
            time.sleep(0.05)

        self.assertEqual(calls, [])
        rows = _fetch_outbox(self.db_path)
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["status"], "dead")
        self.assertEqual(rows[0]["attempts"], 0)
        self.assertIn("expired", rows[0]["last_error"])

    def test_no_sqlite_lock_held_during_send(self):
        cfg = self._make_cfg()
        store = m.StateStore(self.db_path)
        self.addCleanup(store.close)
        observed = {}

        class OkResp:
            ok = True
            status_code = 200

        def checking_post(url, **kwargs):
            observed["python_lock_held"] = store._lock.locked()
            # 同一线程可调用 StateStore（不会死锁），另一连接也可立即写入 SQLite
            store.log_event("test", "inside send")
            conn2 = sqlite3.connect(self.db_path, timeout=0.05)
            try:
                conn2.execute("BEGIN IMMEDIATE")
                conn2.execute(
                    "INSERT INTO events (ts, kind, message) VALUES (?, ?, ?)",
                    (m.now_iso(), "test", "concurrent writer"),
                )
                conn2.commit()
                observed["db_writable"] = True
            finally:
                conn2.close()
            return OkResp()

        with patch.object(requests.Session, "post", side_effect=checking_post):
            tg = m.TGClient(cfg, store=store)
            self.addCleanup(tg.stop)
            tg.send("lock free send")
            self.assertTrue(
                _wait_until(lambda: _fetch_outbox(self.db_path)[0]["status"] == "sent")
            )

        self.assertFalse(observed["python_lock_held"])
        self.assertTrue(observed["db_writable"])

    def test_bounded_retention_cleans_sent_and_dead_records(self):
        store = m.StateStore(self.db_path)
        self.addCleanup(store.close)
        now = time.time()
        old = now - 8 * 24 * 3600
        with store._lock:
            store._conn.executemany(
                "INSERT INTO tg_outbox "
                "(recipient, text, status, attempts, due_at, created_at, expires_at, updated_at, last_error) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
                [
                    (101, "old sent", "sent", 1, old, old, old + 86400, old, ""),
                    (101, "old dead", "dead", 1, old, old, old + 86400, old, "HTTP 400"),
                    (101, "fresh sent", "sent", 1, now, now, now + 86400, now, ""),
                    (101, "fresh dead", "dead", 1, now, now, now + 86400, now, "HTTP 400"),
                    (101, "pending", "pending", 0, now + 3600, now, now + 86400, now, ""),
                ],
            )
            store._conn.commit()

        tg = m.TGClient(self._make_cfg(), store=store)
        tg._stop_event.set()
        tg.stop()
        texts = {row["text"] for row in _fetch_outbox(self.db_path)}
        self.assertEqual(texts, {"fresh sent", "fresh dead", "pending"})

        # cleanup_history 也应按 outbox_days 清理已完成的旧记录
        with store._lock:
            store._conn.execute(
                "UPDATE tg_outbox SET updated_at = ? WHERE text = 'fresh sent'",
                (old,),
            )
            store._conn.commit()
        deleted = store.cleanup_history(180, 180, 24, outbox_days=7)
        self.assertEqual(deleted["outbox"], 1)
        texts = {row["text"] for row in _fetch_outbox(self.db_path)}
        self.assertEqual(texts, {"fresh dead", "pending"})

    def test_shutdown_stops_worker_before_store_closes(self):
        cfg = self._make_cfg()
        store = m.StateStore(self.db_path)
        send_started = threading.Event()
        allow_finish = threading.Event()

        class OkResp:
            ok = True
            status_code = 200

        def slow_post(url, **kwargs):
            send_started.set()
            self.assertTrue(allow_finish.wait(timeout=2.0))
            return OkResp()

        with patch.object(requests.Session, "post", side_effect=slow_post):
            tg = m.TGClient(cfg, store=store)
            tg.send("inflight shutdown")
            self.assertTrue(send_started.wait(timeout=1.0))

            stop_done = threading.Event()

            def do_stop():
                tg.stop()
                stop_done.set()

            stopper = threading.Thread(target=do_stop, daemon=True)
            stopper.start()
            # 在途发送未结束前，stop() 必须等待 worker 退出
            time.sleep(0.05)
            self.assertFalse(stop_done.is_set())
            self.assertTrue(tg._send_thread.is_alive())

            allow_finish.set()
            stopper.join(timeout=2.0)
            self.assertTrue(stop_done.is_set())
            self.assertFalse(tg._send_thread.is_alive())

        store.close()
        rows = _fetch_outbox(self.db_path)
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["status"], "sent")

    def test_run_wires_store_into_tgclient_and_stops_tg_before_store_close(self):
        acc = m.AccountCfg(
            name="A", region="cn-hongkong", access_key_id="k",
            access_key_secret="s", instance_id="i-a", eip="1.1.1.1", service_port=443,
        )
        th = m.Thresholds(db_path=self.db_path, state_path=self.state_path)
        cfg = m.Config(accounts={"A": acc}, tg=self._make_cfg(), th=th)

        order = []
        created_tg = {}

        class FakeScheduler:
            running = True

            def __init__(self, **kwargs):
                pass

            def add_job(self, *args, **kwargs):
                pass

            def start(self):
                order.append("scheduler.start")

            def pause(self):
                pass

            def shutdown(self, wait=True):
                order.append("scheduler.shutdown")

        real_tg_cls = m.TGClient

        def make_tg(tg_cfg, store=None):
            tg = real_tg_cls(tg_cfg, store=store)
            created_tg["tg"] = tg
            orig_stop = tg.stop

            def wrapped_stop(*args, **kwargs):
                order.append("tg.stop")
                return orig_stop(*args, **kwargs)

            tg.stop = wrapped_stop
            return tg

        sig_handlers = {}

        def capture_signal(signum, handler):
            sig_handlers[signum] = handler

        orig_close = m.StateStore.close

        def wrapped_close(self_store):
            order.append("store.close")
            return orig_close(self_store)

        class TriggerExitScheduler(FakeScheduler):
            def start(self):
                order.append("scheduler.start")
                sig_handlers[signal.SIGTERM](signal.SIGTERM, None)

        with patch.object(app, "BackgroundScheduler", TriggerExitScheduler), \
                patch.object(app, "TGClient", side_effect=make_tg), \
                patch.object(real_tg_cls, "register_commands"), \
                patch.object(real_tg_cls, "start_polling"), \
                patch.object(m.Rotator, "traffic_job"), \
                patch.object(m.Rotator, "tick"), \
                patch.object(signal, "signal", side_effect=capture_signal), \
                patch.object(m.StateStore, "close", wrapped_close):
            app._run(cfg)

        self.assertIsNotNone(created_tg["tg"]._store)
        self.assertLess(order.index("tg.stop"), order.index("store.close"))

    def test_long_poll_discards_response_after_shutdown_begins(self):
        tg = m.TGClient(self._make_cfg())
        callback = Mock()
        in_poll = threading.Event()

        def finish_poll(*_args, **_kwargs):
            in_poll.set()
            self.assertTrue(tg._poll_stop.wait(2))
            return Mock(ok=True, json=lambda: {"result": [{
                "update_id": 100, "message": {"chat": {"id": 101}, "text": "/check"},
            }]})

        with patch.object(requests.Session, "get", side_effect=finish_poll) as poll:
            tg.start_polling(callback)
            self.assertTrue(in_poll.wait(2))
            tg.stop()
        poll.assert_called_once_with(tg._api_url("getUpdates"),
                                     params={"timeout": 10, "offset": 0}, timeout=(5, 15))
        callback.assert_not_called()
        self.assertFalse(tg._poll_thread.is_alive())


if __name__ == "__main__":
    unittest.main()
