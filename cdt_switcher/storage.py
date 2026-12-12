"""SQLite StateStore and atomic StateJson persistence layer."""

from __future__ import annotations

import copy
import json
import os
import sqlite3
import threading
import time
from datetime import datetime, timedelta
from decimal import Decimal
from pathlib import Path
from typing import Optional

from . import clock
from .models import BillBudgetSnapshot, LOGGER, RealtimeTrafficState


class StateStore:
    """SQLite 持久化层：时长计数 / 事件流水 / 流量快照。线程安全。"""

    def __init__(self, db_path: str) -> None:
        # check_same_thread=False：TG 轮询线程与 scheduler 线程并发访问同一连接。
        self._conn = sqlite3.connect(db_path, check_same_thread=False)
        # WAL：读写不互斥，崩溃恢复更安全。
        self._conn.execute("PRAGMA journal_mode=WAL")
        self._conn.execute("PRAGMA synchronous=NORMAL")
        self._conn.execute("PRAGMA busy_timeout=5000")
        self._conn.execute("PRAGMA wal_autocheckpoint=1000")
        self._conn.execute("PRAGMA journal_size_limit=16777216")
        self._lock = threading.Lock()
        self._init_schema()

    def _init_schema(self) -> None:
        with self._lock:
            self._conn.execute(
                "CREATE TABLE IF NOT EXISTS runtime_counters ("
                "account TEXT NOT NULL, month TEXT NOT NULL, "
                "runtime_seconds INTEGER NOT NULL DEFAULT 0, "
                "PRIMARY KEY (account, month))"
            )
            self._conn.execute(
                "CREATE TABLE IF NOT EXISTS events ("
                "id INTEGER PRIMARY KEY AUTOINCREMENT, "
                "ts TEXT NOT NULL, kind TEXT NOT NULL, message TEXT)"
            )
            self._conn.execute(
                "CREATE TABLE IF NOT EXISTS traffic_snapshots ("
                "id INTEGER PRIMARY KEY AUTOINCREMENT, "
                "ts TEXT NOT NULL, account TEXT NOT NULL, gb REAL NOT NULL)"
            )
            self._conn.execute(
                "CREATE TABLE IF NOT EXISTS bill_budget ("
                "account TEXT NOT NULL, month TEXT NOT NULL, amount TEXT, highwater TEXT, "
                "queried_at TEXT, attempted_at TEXT NOT NULL, error TEXT NOT NULL, "
                "PRIMARY KEY (account, month))"
            )
            self._conn.execute(
                "CREATE TABLE IF NOT EXISTS bill_monthly_totals ("
                "account TEXT NOT NULL, month TEXT NOT NULL, amount TEXT, currency TEXT, "
                "queried_at TEXT, attempted_at TEXT NOT NULL, error TEXT NOT NULL DEFAULT '', "
                "PRIMARY KEY (account, month))"
            )
            # 旧数据库原地迁移；按账号取最大 id，避免历史增长后相关子查询平方退化。
            self._conn.execute(
                "CREATE TABLE IF NOT EXISTS bill_budget_alerts ("
                "account TEXT NOT NULL, month TEXT NOT NULL, ts TEXT NOT NULL, "
                "PRIMARY KEY (account, month))"
            )
            self._conn.execute(
                "CREATE TABLE IF NOT EXISTS traffic_warning_alerts ("
                "account TEXT NOT NULL, month TEXT NOT NULL, PRIMARY KEY (account, month))"
            )
            self._conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_traffic_account_id "
                "ON traffic_snapshots(account, id DESC)"
            )
            self._conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_traffic_ts "
                "ON traffic_snapshots(ts)"
            )
            self._conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_events_ts ON events(ts)"
            )
            self._conn.execute(
                "CREATE TABLE IF NOT EXISTS tg_outbox ("
                "id INTEGER PRIMARY KEY AUTOINCREMENT, "
                "recipient INTEGER NOT NULL, "
                "text TEXT NOT NULL, "
                "status TEXT NOT NULL DEFAULT 'pending', "
                "attempts INTEGER NOT NULL DEFAULT 0, "
                "due_at REAL NOT NULL, "
                "created_at REAL NOT NULL, "
                "expires_at REAL NOT NULL, "
                "updated_at REAL NOT NULL, "
                "last_error TEXT NOT NULL DEFAULT '', "
                "blocks_recipient INTEGER NOT NULL DEFAULT 0)"
            )
            columns = {col[1] for col in self._conn.execute("PRAGMA table_info(tg_outbox)")}
            if "blocks_recipient" not in columns:
                self._conn.execute(
                    "ALTER TABLE tg_outbox ADD COLUMN blocks_recipient INTEGER NOT NULL DEFAULT 0"
                )
                self._conn.execute(
                    "UPDATE tg_outbox SET blocks_recipient = 1 "
                    "WHERE status = 'pending' AND last_error = 'HTTP 429'"
                )
            self._conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_tg_outbox_status_due "
                "ON tg_outbox(status, due_at, id)"
            )
            self._conn.execute(
                "CREATE TABLE IF NOT EXISTS realtime_traffic ("
                "account TEXT NOT NULL, month TEXT NOT NULL, "
                "month_bytes INTEGER NOT NULL DEFAULT 0, "
                "last_raw_bytes INTEGER, "
                "last_uptime INTEGER, "
                "last_sample_time TEXT, "
                "updated_at TEXT, "
                "attempted_at TEXT NOT NULL, "
                "error TEXT NOT NULL DEFAULT '', "
                "counter_timezone TEXT, "
                "source_uuid TEXT, "
                "PRIMARY KEY (account, month))"
            )
            rt_columns = {col[1] for col in self._conn.execute("PRAGMA table_info(realtime_traffic)")}
            for name in ("counter_timezone", "source_uuid"):
                if name not in rt_columns:
                    self._conn.execute(f"ALTER TABLE realtime_traffic ADD COLUMN {name} TEXT")
            self._conn.execute(
                "CREATE TABLE IF NOT EXISTS web_sessions ("
                "token_hash TEXT PRIMARY KEY, "
                "created_at REAL NOT NULL, "
                "expires_at REAL NOT NULL, "
                "last_seen_at REAL NOT NULL, "
                "ip TEXT NOT NULL DEFAULT '', "
                "ua TEXT NOT NULL DEFAULT '', "
                "cred_version TEXT NOT NULL DEFAULT '')"
            )
            ws_columns = {col[1] for col in self._conn.execute("PRAGMA table_info(web_sessions)")}
            if "cred_version" not in ws_columns:
                self._conn.execute(
                    "ALTER TABLE web_sessions ADD COLUMN cred_version TEXT NOT NULL DEFAULT ''"
                )
            self._conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_web_sessions_expires "
                "ON web_sessions(expires_at)"
            )
            self._conn.commit()

    def add_runtime(self, account: str, seconds: int) -> None:
        """当月行 UPSERT 累加。tick 累计核心入口，缺行则插入初值。"""
        month = clock.current_month()
        with self._lock:
            self._conn.execute(
                "INSERT INTO runtime_counters (account, month, runtime_seconds) "
                "VALUES (?, ?, ?) "
                "ON CONFLICT (account, month) DO UPDATE SET "
                "runtime_seconds = runtime_counters.runtime_seconds + ?",
                (account, month, seconds, seconds),
            )
            self._conn.commit()

    def get_runtimes(self) -> dict[str, int]:
        """返回当月全部账号的累计时长；调用方对缺失账号按 0 处理。"""
        month = clock.current_month()
        with self._lock:
            rows = self._conn.execute(
                "SELECT account, runtime_seconds FROM runtime_counters WHERE month = ?",
                (month,),
            ).fetchall()
        return {acc: sec for acc, sec in rows}

    def set_runtime(self, account: str, seconds: int) -> None:
        """新账号虚拟起点：用现有均值初始化，防止独吞（state-machine.md §3.2）。"""
        month = clock.current_month()
        with self._lock:
            self._conn.execute(
                "INSERT OR REPLACE INTO runtime_counters "
                "(account, month, runtime_seconds) VALUES (?, ?, ?)",
                (account, month, seconds),
            )
            self._conn.commit()

    def add_traffic(self, account: str, gb: float) -> None:
        """写入一条 CDT 用量快照（趋势 / 阈值守卫 / 每日汇总数据源）。"""
        self.add_traffic_batch({account: gb})

    def add_traffic_batch(
        self,
        items: "dict[str, float] | list[tuple[str, float, str]]",
    ) -> None:
        """在同一 SQLite 事务中原子提交一整轮 CDT 快照（异常时自动回滚），保留每笔采样时间。"""
        if not items:
            return
        if isinstance(items, dict):
            stamp = clock.now_iso()
            rows = [(stamp, account, gb) for account, gb in items.items()]
        else:
            rows = [(ts, account, gb) for account, gb, ts in items]
        with self._lock, self._conn:
            self._conn.executemany(
                "INSERT INTO traffic_snapshots (ts, account, gb) VALUES (?, ?, ?)",
                rows,
            )

    def latest_traffic_details(self) -> dict[str, tuple[float, str]]:
        """每账号按自增 id 取唯一最新快照，返回 gb 与采集时间。"""
        with self._lock:
            rows = self._conn.execute(
                "SELECT t.account, t.gb, t.ts FROM traffic_snapshots t "
                "JOIN (SELECT account, MAX(id) AS id FROM traffic_snapshots "
                "GROUP BY account) latest ON latest.id = t.id"
            ).fetchall()
        return {acc: (gb, ts) for acc, gb, ts in rows}

    def latest_traffic(self, max_age_sec: Optional[int] = None, *,
                       current_month_only: bool = False) -> dict[str, float]:
        """返回最新流量；指定有效期时仅返回本月新鲜快照。"""
        details = self.latest_traffic_details()
        if current_month_only or max_age_sec is not None:
            month = clock.current_month()
            details = {acc: (gb, ts) for acc, (gb, ts) in details.items()
                       if isinstance(ts, str) and ts[:7] == month}
        if max_age_sec is None:
            return {acc: gb for acc, (gb, _ts) in details.items()}
        now = datetime.now(clock.APP_TZ).replace(tzinfo=None)
        fresh: dict[str, float] = {}
        for acc, (gb, ts) in details.items():
            try:
                age = (now - datetime.fromisoformat(ts).replace(tzinfo=None)).total_seconds()
            except (TypeError, ValueError):
                continue
            # 少量 NTP 漂移可容忍；明显来自未来的数据不得绕过新鲜度守卫。
            if -300 <= age <= max_age_sec:
                fresh[acc] = gb
        return fresh

    def record_bill_budget(self, account: str, month: str,
                           amount: Optional[Decimal], error: str = "") -> None:
        """保存本次状态及同月最高已知费用；失败不清除历史超额证据。"""
        self.record_bill_budgets([(account, month, amount, error)])

    def record_bill_budgets(
        self, entries: list[tuple[str, str, Optional[Decimal], str]]
    ) -> None:
        """在单一 SQLite 事务中原子写入整批账单预算快照，避免并发巡检读到半批结果。"""
        if not entries:
            return
        for _account, _month, amount, error in entries:
            if amount is not None and not error:
                if not amount.is_finite() or amount < 0:
                    raise ValueError("无效账单保护金额")
        stamp = clock.now_iso()
        with self._lock, self._conn:
            for account, month, amount, error in entries:
                row = self._conn.execute(
                    "SELECT amount, highwater, queried_at FROM bill_budget "
                    "WHERE account = ? AND month = ?", (account, month),
                ).fetchone()
                old_amount, highwater, queried_at = row or (None, None, None)
                if amount is not None and not error:
                    highwater = str(max(amount, Decimal(highwater))) if highwater is not None else str(amount)
                    old_amount, queried_at = str(amount), stamp
                else:
                    error = error or "保护金额未知"
                self._conn.execute(
                    "INSERT OR REPLACE INTO bill_budget "
                    "(account, month, amount, highwater, queried_at, attempted_at, error) "
                    "VALUES (?, ?, ?, ?, ?, ?, ?)",
                    (account, month, old_amount, highwater, queried_at, stamp, error),
                )

    def get_bill_budget(self, account: str) -> Optional[BillBudgetSnapshot]:
        with self._lock:
            row = self._conn.execute(
                "SELECT amount, highwater, queried_at, attempted_at, error "
                "FROM bill_budget WHERE account = ? AND month = ?",
                (account, clock.current_month()),
            ).fetchone()
        if row is None:
            return None
        return BillBudgetSnapshot(
            Decimal(row[0]) if row[0] is not None else None,
            Decimal(row[1]) if row[1] is not None else None, *row[2:])

    def get_all_bill_budgets(self, month: Optional[str] = None) -> dict[str, BillBudgetSnapshot]:
        """一次 SELECT 读取当月全部账号账单预算快照，保证聚合告警读取一致视图。"""
        target_month = month or clock.current_month()
        with self._lock:
            rows = self._conn.execute(
                "SELECT account, amount, highwater, queried_at, attempted_at, error "
                "FROM bill_budget WHERE month = ?",
                (target_month,),
            ).fetchall()
        return {
            row[0]: BillBudgetSnapshot(
                Decimal(row[1]) if row[1] is not None else None,
                Decimal(row[2]) if row[2] is not None else None,
                *row[3:],
            )
            for row in rows
        }

    def claim_bill_budget_alert(self, account: str, month: str) -> bool:
        """每账号每月只认领一次超额通知；独立于可刷新的预算快照。"""
        with self._lock:
            if month != clock.current_month():
                return False
            cursor = self._conn.execute(
                "INSERT OR IGNORE INTO bill_budget_alerts (account, month, ts) VALUES (?, ?, ?)",
                (account, month, clock.now_iso()),
            )
            self._conn.commit()
            return cursor.rowcount == 1

    def save_bill_monthly_total(
        self,
        account: str,
        month: str,
        amount: Optional[Decimal],
        currency: Optional[str] = "USD",
        error: str = "",
        queried_at: Optional[str] = None,
    ) -> None:
        """持久化每月账单金额（无论是否启用预算护栏）；失败时保留上次已知金额。"""
        stamp = clock.now_iso()
        err_text = str(error or "")[:300]
        with self._lock:
            row = self._conn.execute(
                "SELECT amount, currency, queried_at FROM bill_monthly_totals "
                "WHERE account = ? AND month = ?",
                (account, month),
            ).fetchone()
            old_amount, old_currency, old_queried_at = row or (None, None, None)
            if err_text:
                new_amount = old_amount
                new_currency = old_currency
                new_queried_at = old_queried_at
            else:
                new_queried_at = str(queried_at) if queried_at is not None else stamp
                if amount is not None:
                    dec = amount if isinstance(amount, Decimal) else Decimal(str(amount))
                    if not dec.is_finite() or dec < 0:
                        raise ValueError("无效月账单金额")
                    new_amount = str(dec)
                    new_currency = str(currency).strip().upper() if currency else None
                else:
                    new_amount = None
                    new_currency = None
            self._conn.execute(
                "INSERT OR REPLACE INTO bill_monthly_totals "
                "(account, month, amount, currency, queried_at, attempted_at, error) "
                "VALUES (?, ?, ?, ?, ?, ?, ?)",
                (account, month, new_amount, new_currency, new_queried_at, stamp, err_text),
            )
            self._conn.commit()

    @staticmethod
    def _row_to_bill_monthly_total(account: str, month: str, row: tuple) -> dict:
        amount: Optional[Decimal] = None
        if row[0] is not None:
            try:
                dec = Decimal(str(row[0]))
                if dec.is_finite():
                    amount = dec
            except Exception:
                amount = None
        return {
            "account": str(account),
            "month": str(month),
            "amount": amount,
            "currency": str(row[1]) if row[1] is not None else None,
            "queried_at": str(row[2]) if row[2] is not None else None,
            "attempted_at": str(row[3]),
            "error": str(row[4] or ""),
        }

    def get_bill_monthly_total(
        self,
        account: str,
        month: Optional[str] = None,
    ) -> Optional[dict]:
        """返回指定账号某月已持久化的账单总额快照。"""
        target_month = clock.current_month() if month is None else str(month)
        with self._lock:
            row = self._conn.execute(
                "SELECT amount, currency, queried_at, attempted_at, error "
                "FROM bill_monthly_totals WHERE account = ? AND month = ?",
                (account, target_month),
            ).fetchone()
        if row is None:
            return None
        return self._row_to_bill_monthly_total(account, target_month, row)

    def get_all_bill_monthly_totals(self, month: Optional[str] = None) -> dict[str, dict]:
        """返回指定月份全部账号的已持久化账单总额快照。"""
        target_month = clock.current_month() if month is None else str(month)
        with self._lock:
            rows = self._conn.execute(
                "SELECT account, amount, currency, queried_at, attempted_at, error "
                "FROM bill_monthly_totals WHERE month = ?",
                (target_month,),
            ).fetchall()
        return {
            str(r[0]): self._row_to_bill_monthly_total(str(r[0]), target_month, r[1:])
            for r in rows
        }

    @staticmethod
    def _row_to_realtime_traffic(row: tuple) -> RealtimeTrafficState:
        return RealtimeTrafficState(
            month_bytes=int(row[0]),
            last_raw_bytes=int(row[1]) if row[1] is not None else None,
            last_uptime=int(row[2]) if row[2] is not None else None,
            last_sample_time=str(row[3]) if row[3] is not None else None,
            updated_at=str(row[4]) if row[4] is not None else None,
            attempted_at=str(row[5]),
            error=str(row[6] or ""),
            counter_timezone=row[7],
            source_uuid=row[8],
        )

    def get_realtime_traffic(self, account: str,
                             month: Optional[str] = None) -> Optional[RealtimeTrafficState]:
        target_month = clock.current_month() if month is None else month
        with self._lock:
            row = self._conn.execute(
                "SELECT month_bytes, last_raw_bytes, last_uptime, last_sample_time, "
                "updated_at, attempted_at, error, counter_timezone, source_uuid "
                "FROM realtime_traffic WHERE account = ? AND month = ?",
                (account, target_month),
            ).fetchone()
        return self._row_to_realtime_traffic(row) if row is not None else None

    def get_all_realtime_traffic(self, month: Optional[str] = None) -> dict[str, RealtimeTrafficState]:
        target_month = clock.current_month() if month is None else month
        with self._lock:
            rows = self._conn.execute(
                "SELECT account, month_bytes, last_raw_bytes, last_uptime, last_sample_time, "
                "updated_at, attempted_at, error, counter_timezone, source_uuid "
                "FROM realtime_traffic WHERE month = ?",
                (target_month,),
            ).fetchall()
        return {str(row[0]): self._row_to_realtime_traffic(row[1:]) for row in rows}

    def save_realtime_traffic(self, account: str, month: str,
                              state: RealtimeTrafficState) -> None:
        with self._lock:
            self._conn.execute(
                "INSERT OR REPLACE INTO realtime_traffic "
                "(account, month, month_bytes, last_raw_bytes, last_uptime, "
                "last_sample_time, updated_at, attempted_at, error, counter_timezone, source_uuid) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    account,
                    month,
                    int(state.month_bytes),
                    state.last_raw_bytes,
                    state.last_uptime,
                    state.last_sample_time,
                    state.updated_at,
                    state.attempted_at,
                    state.error,
                    state.counter_timezone,
                    state.source_uuid,
                ),
            )
            self._conn.commit()

    def record_realtime_traffic_error(self, account: str, month: str, error: str) -> None:
        """保留已累计的实时月流量，仅更新最近尝试时间和错误说明。"""
        stamp = clock.now_iso()
        err = (error or "实时流量查询失败")[:300]
        with self._lock:
            self._conn.execute(
                "INSERT INTO realtime_traffic (account, month, attempted_at, error) "
                "VALUES (?, ?, ?, ?) ON CONFLICT (account, month) DO UPDATE SET "
                "attempted_at = excluded.attempted_at, error = excluded.error",
                (account, month, stamp, err),
            )
            self._conn.commit()

    def log_event(self, kind: str, message: str) -> None:
        """记录调度 / 熔断 / 抢占 / 恢复 / 告警流水，供 /last 与每日汇总。"""
        with self._lock:
            self._conn.execute(
                "INSERT INTO events (ts, kind, message) VALUES (?, ?, ?)",
                (clock.now_iso(), kind, message),
            )
            self._conn.commit()

    def recent_events(self, n: int = 10) -> list[tuple[str, str, str]]:
        """返回最近 n 条事件 (ts, kind, message)，新→旧。"""
        with self._lock:
            rows = self._conn.execute(
                "SELECT ts, kind, message FROM events ORDER BY id DESC LIMIT ?",
                (n,),
            ).fetchall()
        return [(ts, kind, msg) for ts, kind, msg in rows]

    DEFAULT_OUTBOX_RETENTION_SEC = 7 * 24 * 3600

    def enqueue_tg_outbox(self, recipient: int, text: str, due_at: float,
                          created_at: float, expires_at: float,
                          max_pending: Optional[int] = None) -> bool:
        """持久化待发 TG 消息；先清理已过期 pending 再检查上限。"""
        with self._lock, self._conn:
            return self._enqueue_tg_outbox([(recipient, text)], due_at, created_at, expires_at, max_pending)

    def _enqueue_tg_outbox(self, messages: list[tuple[int, str]], due_at: float,
                           created_at: float, expires_at: float, max_pending: Optional[int]) -> bool:
        """在调用方已持锁的事务中入队。"""
        self._conn.execute(
            "UPDATE tg_outbox SET status = 'dead', updated_at = ?, "
            "last_error = CASE WHEN last_error = '' THEN 'expired' "
            "ELSE 'expired (' || last_error || ')' END "
            "WHERE status = 'pending' AND expires_at <= ?",
            (float(created_at), float(created_at)),
        )
        if max_pending is not None:
            pending, = self._conn.execute(
                "SELECT COUNT(*) FROM tg_outbox WHERE status = 'pending'"
            ).fetchone()
            if pending + len(messages) > max_pending:
                return False
        self._conn.executemany(
            "INSERT INTO tg_outbox "
            "(recipient, text, status, attempts, due_at, created_at, expires_at, updated_at, last_error) "
            "VALUES (?, ?, 'pending', 0, ?, ?, ?, ?, '')",
            [(int(recipient), text, float(due_at), float(created_at), float(expires_at), float(created_at))
             for recipient, text in messages],
        )
        return True

    def claim_traffic_warning(self, account: str, month: str) -> bool:
        """无 Telegram 时也按账号+月份原子去重流量预警，首次认领返回 True。"""
        with self._lock:
            if month != clock.current_month():
                return False
            cursor = self._conn.execute(
                "INSERT OR IGNORE INTO traffic_warning_alerts (account, month) VALUES (?, ?)",
                (account, month),
            )
            self._conn.commit()
            return cursor.rowcount == 1

    def record_traffic_warning_event(
        self, account: str, month: str, kind: str, message: str
    ) -> bool:
        """无 Telegram 时在同一事务内原子写入预警去重标记与事件流水，失败整体回滚。"""
        with self._lock, self._conn:
            if month != clock.current_month():
                return False
            cursor = self._conn.execute(
                "INSERT OR IGNORE INTO traffic_warning_alerts (account, month) VALUES (?, ?)",
                (account, month),
            )
            if cursor.rowcount != 1:
                return False
            self._conn.execute(
                "INSERT INTO events (ts, kind, message) VALUES (?, ?, ?)",
                (clock.now_iso(), kind, message),
            )
            return True

    def enqueue_traffic_warning(self, account: str, month: str, messages: list[tuple[int, str]],
                                now: float, expires_at: float, max_pending: int) -> bool:
        """把本月预警去重标记和所有授权聊天的通知一起提交。"""
        with self._lock, self._conn:
            if month != clock.current_month() or not messages:
                return False
            if self._conn.execute(
                "SELECT 1 FROM traffic_warning_alerts WHERE account = ? AND month = ?", (account, month)
            ).fetchone():
                return False
            claim = self._conn.execute(
                "INSERT OR IGNORE INTO traffic_warning_alerts (account, month) VALUES (?, ?)", (account, month)
            )
            if claim.rowcount == 0:
                return False
            if not self._enqueue_tg_outbox(messages, now, now, expires_at, max_pending):
                self._conn.rollback()
                return False
            return True

    def drop_tg_outbox_for_unlisted(self, allowed_chat_ids) -> int:
        """删除已从配置移除的接收者待发消息。"""
        allowed = sorted({int(cid) for cid in allowed_chat_ids})
        with self._lock:
            if not allowed:
                cur = self._conn.execute("DELETE FROM tg_outbox WHERE status = 'pending'")
            else:
                placeholders = ",".join("?" for _ in allowed)
                cur = self._conn.execute(
                    f"DELETE FROM tg_outbox WHERE status = 'pending' "
                    f"AND recipient NOT IN ({placeholders})",
                    allowed,
                )
            self._conn.commit()
        return max(0, cur.rowcount)

    def expire_tg_outbox(self, now: Optional[float] = None) -> int:
        ts = time.time() if now is None else float(now)
        with self._lock:
            if self._conn.execute(
                "SELECT 1 FROM tg_outbox WHERE status = 'pending' AND expires_at <= ? LIMIT 1",
                (ts,),
            ).fetchone() is None:
                return 0
            cur = self._conn.execute(
                "UPDATE tg_outbox SET status = 'dead', updated_at = ?, "
                "last_error = CASE WHEN last_error = '' THEN 'expired' "
                "ELSE 'expired (' || last_error || ')' END "
                "WHERE status = 'pending' AND expires_at <= ?",
                (ts, ts),
            )
            self._conn.commit()
        return max(0, cur.rowcount)

    def has_pending_tg_outbox(self) -> bool:
        with self._lock:
            row = self._conn.execute(
                "SELECT 1 FROM tg_outbox WHERE status = 'pending' LIMIT 1"
            ).fetchone()
        return row is not None

    def next_tg_outbox_item(self, now: Optional[float] = None) -> tuple[
        Optional[tuple[int, int, str, int, float]], Optional[float]
    ]:
        """返回 (到期单条消息, 下次唤醒时间)；不持有任何锁返回给调用方。"""
        ts = time.time() if now is None else float(now)
        with self._lock:
            row = self._conn.execute(
                "WITH rate_limited AS ("
                "SELECT recipient, MIN(id) AS retry_id FROM tg_outbox "
                "WHERE status = 'pending' AND blocks_recipient = 1 GROUP BY recipient"
                ") "
                "SELECT t.id, t.recipient, t.text, t.attempts, t.expires_at, t.due_at "
                "FROM tg_outbox t LEFT JOIN rate_limited r ON r.recipient = t.recipient "
                "WHERE t.status = 'pending' AND (r.retry_id IS NULL OR t.id = r.retry_id) "
                "ORDER BY MIN(t.due_at, t.expires_at), t.id LIMIT 1"
            ).fetchone()
        if row is None:
            return None, None
        msg_id, recipient, body, attempts, expires_at, due_at = row
        wake_at = min(due_at, expires_at)
        if wake_at > ts:
            return None, wake_at
        return (msg_id, recipient, body, attempts, expires_at), None

    def mark_tg_outbox_sent(self, msg_id: int, now: Optional[float] = None) -> None:
        ts = time.time() if now is None else float(now)
        with self._lock:
            self._conn.execute(
                "UPDATE tg_outbox SET status = 'sent', attempts = attempts + 1, "
                "updated_at = ?, last_error = '' WHERE id = ?",
                (ts, int(msg_id)),
            )
            self._conn.commit()

    def reschedule_tg_outbox(self, msg_id: int, due_at: float, reason: str,
                             now: Optional[float] = None) -> None:
        ts = time.time() if now is None else float(now)
        with self._lock:
            self._conn.execute(
                "UPDATE tg_outbox SET attempts = attempts + 1, due_at = ?, "
                "updated_at = ?, last_error = ?, blocks_recipient = MAX(blocks_recipient, ?) "
                "WHERE id = ? AND status = 'pending'",
                (float(due_at), ts, str(reason), int(reason == "HTTP 429"), int(msg_id)),
            )
            self._conn.commit()

    def mark_tg_outbox_dead(self, msg_id: int, reason: str,
                            now: Optional[float] = None) -> None:
        ts = time.time() if now is None else float(now)
        with self._lock:
            self._conn.execute(
                "UPDATE tg_outbox SET status = 'dead', attempts = attempts + 1, "
                "updated_at = ?, last_error = ? WHERE id = ?",
                (ts, str(reason), int(msg_id)),
            )
            self._conn.commit()

    def delete_tg_outbox(self, msg_id: int) -> None:
        with self._lock:
            self._conn.execute("DELETE FROM tg_outbox WHERE id = ?", (int(msg_id),))
            self._conn.commit()

    def cleanup_tg_outbox(self, retention_sec: float = DEFAULT_OUTBOX_RETENTION_SEC,
                          now: Optional[float] = None) -> int:
        ts = time.time() if now is None else float(now)
        cutoff = ts - max(0.0, float(retention_sec))
        with self._lock:
            cur = self._conn.execute(
                "DELETE FROM tg_outbox WHERE status IN ('sent', 'dead') AND updated_at <= ?",
                (cutoff,),
            )
            self._conn.commit()
        return max(0, cur.rowcount)

    # —— Web UI 会话持久化 ——

    def create_web_session(
        self,
        token_hash: str,
        created_at: float,
        expires_at: float,
        ip: str = "",
        ua: str = "",
        cred_version: str = "",
    ) -> None:
        ts = float(created_at)
        with self._lock:
            self._conn.execute(
                "INSERT OR REPLACE INTO web_sessions "
                "(token_hash, created_at, expires_at, last_seen_at, ip, ua, cred_version) "
                "VALUES (?, ?, ?, ?, ?, ?, ?)",
                (
                    str(token_hash),
                    ts,
                    float(expires_at),
                    ts,
                    str(ip)[:128],
                    str(ua)[:300],
                    str(cred_version or "")[:128],
                ),
            )
            self._conn.commit()

    def get_web_session(self, token_hash: str) -> Optional[dict]:
        with self._lock:
            row = self._conn.execute(
                "SELECT token_hash, created_at, expires_at, last_seen_at, ip, ua, cred_version "
                "FROM web_sessions WHERE token_hash = ?",
                (str(token_hash),),
            ).fetchone()
        if row is None:
            return None
        return {
            "token_hash": str(row[0]),
            "created_at": float(row[1]),
            "expires_at": float(row[2]),
            "last_seen_at": float(row[3]),
            "ip": str(row[4] or ""),
            "ua": str(row[5] or ""),
            "cred_version": str(row[6] or ""),
        }

    def touch_web_session(
        self,
        token_hash: str,
        last_seen_at: Optional[float] = None,
        expires_at: Optional[float] = None,
    ) -> bool:
        ts = time.time() if last_seen_at is None else float(last_seen_at)
        with self._lock:
            if expires_at is not None:
                cur = self._conn.execute(
                    "UPDATE web_sessions SET last_seen_at = ?, expires_at = ? "
                    "WHERE token_hash = ?",
                    (ts, float(expires_at), str(token_hash)),
                )
            else:
                cur = self._conn.execute(
                    "UPDATE web_sessions SET last_seen_at = ? "
                    "WHERE token_hash = ?",
                    (ts, str(token_hash)),
                )
            self._conn.commit()
        return cur.rowcount > 0

    def delete_web_session(self, token_hash: str) -> bool:
        with self._lock:
            cur = self._conn.execute(
                "DELETE FROM web_sessions WHERE token_hash = ?",
                (str(token_hash),),
            )
            self._conn.commit()
        return cur.rowcount > 0

    def delete_all_web_sessions(self) -> int:
        with self._lock:
            cur = self._conn.execute("DELETE FROM web_sessions")
            self._conn.commit()
        return max(0, cur.rowcount)

    def delete_web_sessions_except_version(self, cred_version: str) -> int:
        with self._lock:
            cur = self._conn.execute(
                "DELETE FROM web_sessions WHERE cred_version != ?",
                (str(cred_version or ""),),
            )
            self._conn.commit()
        return max(0, cur.rowcount)

    def cleanup_web_sessions(self, now: Optional[float] = None) -> int:
        ts = time.time() if now is None else float(now)
        with self._lock:
            cur = self._conn.execute(
                "DELETE FROM web_sessions WHERE expires_at <= ?",
                (ts,),
            )
            self._conn.commit()
        return max(0, cur.rowcount)

    # —— Web UI 只读分析与活动查询 ——

    def query_traffic_series(self, since_iso: str) -> list[tuple[str, str, float]]:
        """返回自 since_iso 起的流量快照序列 (ts, account, gb)，按 id 升序。"""
        with self._lock:
            rows = self._conn.execute(
                "SELECT ts, account, gb FROM traffic_snapshots "
                "WHERE ts >= ? ORDER BY id ASC",
                (str(since_iso),),
            ).fetchall()
        return [(str(ts), str(account), float(gb)) for ts, account, gb in rows]

    def query_monthly_runtimes(self, months: list[str]) -> dict[str, dict[str, int]]:
        """返回指定月份列表的累计运行秒数 {month: {account: seconds}}。"""
        unique_months = [str(m) for m in dict.fromkeys(months) if m]
        if not unique_months:
            return {}
        placeholders = ",".join("?" for _ in unique_months)
        with self._lock:
            rows = self._conn.execute(
                f"SELECT month, account, runtime_seconds FROM runtime_counters "
                f"WHERE month IN ({placeholders})",
                unique_months,
            ).fetchall()
        result: dict[str, dict[str, int]] = {m: {} for m in unique_months}
        for month, account, seconds in rows:
            result.setdefault(str(month), {})[str(account)] = int(seconds)
        return result

    def query_monthly_peak_traffic(self, months: list[str]) -> dict[str, dict[str, float]]:
        """返回指定月份列表的各账号月峰值流量（GB） {month: {account: peak_gb}}。"""
        unique_months = [str(m) for m in dict.fromkeys(months) if m]
        if not unique_months:
            return {}
        placeholders = ",".join("?" for _ in unique_months)
        min_month_start = f"{min(unique_months)}-01"
        with self._lock:
            rows = self._conn.execute(
                f"SELECT substr(ts, 1, 7) AS month, account, MAX(gb) "
                f"FROM traffic_snapshots "
                f"WHERE ts >= ? AND substr(ts, 1, 7) IN ({placeholders}) "
                f"GROUP BY substr(ts, 1, 7), account",
                [min_month_start, *unique_months],
            ).fetchall()
        result: dict[str, dict[str, float]] = {m: {} for m in unique_months}
        for month, account, peak in rows:
            if peak is not None:
                result.setdefault(str(month), {})[str(account)] = float(peak)
        return result

    def query_monthly_bills(self, months: list[str]) -> dict[str, dict[str, dict]]:
        """返回指定月份列表的账单快照 {month: {account: {...}}}，合并护栏表与纯查询月度总额表。"""
        unique_months = [str(m) for m in dict.fromkeys(months) if m]
        if not unique_months:
            return {}
        placeholders = ",".join("?" for _ in unique_months)
        with self._lock:
            total_rows = self._conn.execute(
                f"SELECT month, account, amount, currency, queried_at, attempted_at, error "
                f"FROM bill_monthly_totals WHERE month IN ({placeholders})",
                unique_months,
            ).fetchall()
            budget_rows = self._conn.execute(
                f"SELECT month, account, amount, highwater, queried_at, attempted_at, error "
                f"FROM bill_budget WHERE month IN ({placeholders})",
                unique_months,
            ).fetchall()

        def _parse_float(raw: object) -> Optional[float]:
            if raw is None:
                return None
            try:
                d = Decimal(str(raw))
                if d.is_finite():
                    return float(d)
            except Exception:
                return None
            return None

        result: dict[str, dict[str, dict]] = {m: {} for m in unique_months}
        for month, account, amount_raw, currency_raw, queried_at, attempted_at, error in total_rows:
            result.setdefault(str(month), {})[str(account)] = {
                "amount": _parse_float(amount_raw),
                "highwater": None,
                "currency": str(currency_raw) if currency_raw is not None else None,
                "queried_at": str(queried_at) if queried_at is not None else None,
                "attempted_at": str(attempted_at),
                "error": str(error or ""),
            }

        for month, account, amount_raw, highwater_raw, queried_at, attempted_at, error in budget_rows:
            m_key = str(month)
            acc_key = str(account)
            b_amount = _parse_float(amount_raw)
            b_highwater = _parse_float(highwater_raw)
            b_queried = str(queried_at) if queried_at is not None else None
            b_attempted = str(attempted_at)
            b_error = str(error or "")
            existing = result.setdefault(m_key, {}).get(acc_key)
            if existing is None:
                result[m_key][acc_key] = {
                    "amount": b_amount,
                    "highwater": b_highwater,
                    "currency": "USD",
                    "queried_at": b_queried,
                    "attempted_at": b_attempted,
                    "error": b_error,
                }
            else:
                existing["highwater"] = b_highwater
                if (
                    (existing["amount"] is None and b_amount is not None)
                    or (b_attempted > existing["attempted_at"])
                ):
                    existing["amount"] = b_amount
                    existing["currency"] = "USD"
                    existing["queried_at"] = b_queried
                    existing["attempted_at"] = b_attempted
                    existing["error"] = b_error
        return result

    def query_events(
        self,
        limit: int = 50,
        offset: int = 0,
        kind: str = "",
        q: str = "",
    ) -> tuple[list[tuple[int, str, str, str]], int, list[str]]:
        """分页、筛选与检索系统事件，返回 (items, total, kinds)。"""
        safe_limit = max(1, min(int(limit), 500))
        safe_offset = max(0, int(offset))
        kind_filter = str(kind or "").strip()
        q_filter = str(q or "").strip()

        clauses: list[str] = []
        params: list[object] = []
        if kind_filter:
            clauses.append("kind = ?")
            params.append(kind_filter)
        if q_filter:
            clauses.append(
                "(instr(lower(COALESCE(message, '')), lower(?)) > 0 "
                "OR instr(lower(kind), lower(?)) > 0)"
            )
            params.extend([q_filter, q_filter])
        where_sql = f" WHERE {' AND '.join(clauses)}" if clauses else ""

        with self._lock:
            total_row = self._conn.execute(
                f"SELECT COUNT(*) FROM events{where_sql}",
                params,
            ).fetchone()
            rows = self._conn.execute(
                f"SELECT id, ts, kind, message FROM events{where_sql} "
                f"ORDER BY id DESC LIMIT ? OFFSET ?",
                [*params, safe_limit, safe_offset],
            ).fetchall()
            kind_rows = self._conn.execute(
                "SELECT DISTINCT kind FROM events WHERE kind != '' ORDER BY kind ASC"
            ).fetchall()

        items = [
            (int(eid), str(ts), str(k), "" if msg is None else str(msg))
            for eid, ts, k, msg in rows
        ]
        total = int(total_row[0]) if total_row else 0
        kinds = [str(r[0]) for r in kind_rows if r[0]]
        return items, total, kinds

    def query_tg_outbox(
        self,
        status: str = "",
        limit: int = 50,
    ) -> tuple[dict[str, int], list[dict]]:
        """返回 TG 发件箱状态计数与最近记录。"""
        safe_limit = max(1, min(int(limit), 500))
        status_filter = str(status or "").strip()
        with self._lock:
            count_rows = self._conn.execute(
                "SELECT status, COUNT(*) FROM tg_outbox GROUP BY status"
            ).fetchall()
            if status_filter:
                rows = self._conn.execute(
                    "SELECT id, recipient, text, status, attempts, due_at, created_at, "
                    "expires_at, updated_at, last_error FROM tg_outbox "
                    "WHERE status = ? ORDER BY id DESC LIMIT ?",
                    (status_filter, safe_limit),
                ).fetchall()
            else:
                rows = self._conn.execute(
                    "SELECT id, recipient, text, status, attempts, due_at, created_at, "
                    "expires_at, updated_at, last_error FROM tg_outbox "
                    "ORDER BY id DESC LIMIT ?",
                    (safe_limit,),
                ).fetchall()

        counts: dict[str, int] = {"pending": 0, "sent": 0, "dead": 0}
        for st, cnt in count_rows:
            counts[str(st)] = int(cnt)
        items = [
            {
                "id": int(r[0]),
                "recipient": int(r[1]),
                "text": str(r[2] or ""),
                "status": str(r[3] or ""),
                "attempts": int(r[4]),
                "due_at": float(r[5]),
                "created_at": float(r[6]),
                "expires_at": float(r[7]),
                "updated_at": float(r[8]),
                "last_error": str(r[9] or ""),
            }
            for r in rows
        ]
        return counts, items

    def cleanup_history(self, traffic_days: int, event_days: int,
                        runtime_months: int, outbox_days: int = 7) -> dict[str, int]:
        """删除过期历史；SQLite 会复用空闲页，避免数据库无限增长。"""
        now = datetime.now(clock.APP_TZ).replace(tzinfo=None)
        traffic_cutoff = (now - timedelta(days=traffic_days)).isoformat(timespec="seconds")
        event_cutoff = (now - timedelta(days=event_days)).isoformat(timespec="seconds")
        month_index = now.year * 12 + now.month - 1 - runtime_months
        runtime_cutoff = f"{month_index // 12:04d}-{month_index % 12 + 1:02d}"
        now_epoch = time.time()
        outbox_cutoff = now_epoch - max(0, outbox_days) * 86400
        with self._lock:
            t_cur = self._conn.execute(
                "DELETE FROM traffic_snapshots WHERE ts < ?", (traffic_cutoff,)
            )
            e_cur = self._conn.execute(
                "DELETE FROM events WHERE ts < ?", (event_cutoff,)
            )
            r_cur = self._conn.execute(
                "DELETE FROM runtime_counters WHERE month < ?", (runtime_cutoff,)
            )
            b_cur = self._conn.execute(
                "DELETE FROM bill_budget WHERE month < ?", (runtime_cutoff,)
            )
            bm_cur = self._conn.execute(
                "DELETE FROM bill_monthly_totals WHERE month < ?", (runtime_cutoff,)
            )
            self._conn.execute(
                "DELETE FROM bill_budget_alerts WHERE month < ?", (runtime_cutoff,)
            )
            self._conn.execute(
                "DELETE FROM traffic_warning_alerts WHERE month < ?", (runtime_cutoff,)
            )
            rt_cur = self._conn.execute(
                "DELETE FROM realtime_traffic WHERE month < ?", (runtime_cutoff,)
            )
            o_cur = self._conn.execute(
                "DELETE FROM tg_outbox WHERE status IN ('sent', 'dead') AND updated_at <= ?",
                (outbox_cutoff,),
            )
            ws_cur = self._conn.execute(
                "DELETE FROM web_sessions WHERE expires_at <= ?",
                (now_epoch,),
            )
            self._conn.commit()
            self._conn.execute("PRAGMA wal_checkpoint(PASSIVE)")
        return {
            "traffic": max(0, t_cur.rowcount),
            "events": max(0, e_cur.rowcount),
            "runtime": max(0, r_cur.rowcount),
            "billing": max(0, b_cur.rowcount) + max(0, bm_cur.rowcount),
            "realtime_traffic": max(0, rt_cur.rowcount),
            "outbox": max(0, o_cur.rowcount),
            "web_sessions": max(0, ws_cur.rowcount),
        }

    def close(self) -> None:
        with self._lock:
            try:
                self._conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
            finally:
                self._conn.close()


class StateJson:
    """流水线游标 + 全局态落盘（崩溃恢复依据，state-machine.md §4 / §13）。"""

    def __init__(self, path: str) -> None:
        self._path = path
        self._lock = threading.RLock()
        self._last_good: Optional[dict] = None
        self._last_signature: Optional[tuple[int, ...]] = None
        self._last_read_warning_at = 0.0
        self._missing_at_start_logged = False

    @staticmethod
    def _signature(stat: os.stat_result) -> tuple[int, ...]:
        return stat.st_dev, stat.st_ino, stat.st_size, stat.st_mtime_ns, stat.st_ctime_ns

    def load(self) -> dict:
        """读取有效字典；运行中损坏时返回最后一次有效状态，避免误判为空。"""
        with self._lock:
            try:
                if (self._last_good is not None and self._last_signature is not None
                        and self._signature(os.stat(self._path)) == self._last_signature):
                    return copy.deepcopy(self._last_good)
                with open(self._path, "r", encoding="utf-8") as fh:
                    signature = self._signature(os.fstat(fh.fileno()))
                    payload = json.load(fh)
                if not isinstance(payload, dict):
                    raise ValueError("根节点不是对象")
                self._last_good = copy.deepcopy(payload)
                self._last_signature = signature
                return payload
            except (FileNotFoundError, json.JSONDecodeError, OSError, ValueError) as exc:
                self._last_signature = None
                if isinstance(exc, FileNotFoundError) and self._last_good is None:
                    if not self._missing_at_start_logged:
                        LOGGER.info("首次启动，state.json 尚未创建")
                        self._missing_at_start_logged = True
                    return {}
                now = time.time()
                if now - self._last_read_warning_at >= 60:
                    fallback = "最后有效状态" if self._last_good is not None else "空状态"
                    LOGGER.warning(
                        "state.json 读取失败（%s），使用%s: %s",
                        type(exc).__name__, fallback, exc,
                    )
                    self._last_read_warning_at = now
                return copy.deepcopy(self._last_good) if self._last_good is not None else {}

    def save(self, data: dict) -> None:
        """原子写：先写临时文件再 os.replace 改名，避免半截文件；自动补 updated_at。"""
        if not isinstance(data, dict):
            raise ValueError("state.json 只能保存字典状态")
        with self._lock:
            payload = copy.deepcopy(data)
            payload.pop("dns", None)  # v1 遗留字段；v2 不再维护 DNS
            payload["updated_at"] = clock.now_iso()
            tmp = f"{self._path}.tmp"
            try:
                with open(tmp, "w", encoding="utf-8") as fh:
                    json.dump(payload, fh, ensure_ascii=False, indent=2)
                    fh.flush()
                    os.fsync(fh.fileno())
                    os.replace(tmp, self._path)
                    signature = self._signature(os.fstat(fh.fileno()))
                parent = str(Path(self._path).resolve().parent)
                dir_fd = os.open(parent, os.O_RDONLY)
                try:
                    os.fsync(dir_fd)
                finally:
                    os.close(dir_fd)
                self._last_good = copy.deepcopy(payload)
                self._last_signature = signature
            except (OSError, TypeError, ValueError) as exc:
                LOGGER.error("state.json 写入失败，已停止本轮状态推进: %s", exc)
                try:
                    os.remove(tmp)
                except OSError:
                    pass
                raise
