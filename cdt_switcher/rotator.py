"""Rotator state machine core."""

from __future__ import annotations

import inspect
import math
import queue
import re
import socket
import threading
import time
from datetime import datetime
from decimal import Decimal
from typing import Optional

from . import billing, clock
from .aliyun import AliyunAccountClient
from .models import (
    ArrearsError,
    BillBudgetSnapshot,
    BillSnapshot,
    CloudAPIError,
    Config,
    GS_BREAKER,
    GS_MULTI,
    GS_STEADY,
    GS_TRANSITION,
    GS_UNKNOWN,
    GS_ZERO,
    InstanceObs,
    LOGGER,
    NoStockError,
    OBS_NOT_FOUND,
    OBS_RUNNING,
    OBS_STARTING,
    OBS_STOPPED_KM,
    OBS_STOPPED_SC,
    OBS_STOPPING,
    OBS_UNKNOWN,
    RealtimeTrafficState,
    STEP_T1,
    STEP_T2,
    STEP_T3,
    STEP_T4,
    STEP_T5,
    SwitcherError,
    TRANSITION_VERSION,
    _NOTIFY_UI,
    _OBS_UI,
    _REASON_UI,
    _STATE_UI,
    _STEP_UI,
)
from .realtime_traffic import (
    KOMARI_MISSING_ERROR,
    KOMARI_OFFLINE_ERROR,
    KomariTrafficClient,
    compute_next_state,
)
from .web.snapshot import StatusSnapshotStore, build_snapshot
from .storage import StateJson, StateStore
from .telegram import FormattedMessage, MessageBuilder, TGClient, escape_html


# ===== Section 5: Rotator 状态机核心 =====
# 单写者单飞：tick 非阻塞获取锁，拿不到直接返回。
# 一切跨 tick 等待都落在 transition 游标的时间戳上（started_at / deadline /
# next_retry_at / t3_last），tick 内绝不长睡。每推进一扇门先 save state.json 再
# 继续（崩溃可幂等续跑）。云侧真实状态是唯一事实来源。

class Rotator:
    MAX_INTENT_QUEUE_SIZE = 100
    BILL_REUSE_SEC = 300  # 手动查询五分钟内复用本轮成功或失败结果
    TRAFFIC_WARNING_FRACTION = 0.85
    WEB_TRAFFIC_REFRESH_COOLDOWN_SEC = 15.0

    def __init__(self, cfg: Config, store: StateStore, sj: StateJson, tg: TGClient,
                 snapshot_store: Optional[StatusSnapshotStore] = None) -> None:
        self.cfg = cfg
        self._snapshot_store = snapshot_store
        self._observed_at: dict[str, str] = {}
        self._traffic_errors: dict[str, str] = {}
        self.store = store
        self.sj = sj
        self.tg = tg
        self._notify_supports_ttl = self._tg_send_supports_ttl()
        # 每账号一个阿里云客户端
        self.clients = {name: AliyunAccountClient(ac) for name, ac in cfg.accounts.items()}
        # 友好名优先读取配置；未配置时由首次 DescribeInstances 的 InstanceName 补齐。
        self._instance_names = {
            name: ac.instance_name for name, ac in cfg.accounts.items() if ac.instance_name
        }
        # 意图队列（TG 线程 / webhook / traffic_job 入队，tick 串行消费）
        self.intents: "queue.Queue" = queue.Queue(maxsize=self.MAX_INTENT_QUEUE_SIZE)
        self._pending: list = []          # 已出队的待处理意图
        self._probe_fails: dict = {}      # 账号 -> 连续服务探测失败次数
        self._service_probes: dict[str, tuple[bool, float]] = {}
        self._observation_fails: dict[str, int] = {}  # 每账号连续实例观测失败次数
        self._last_obs: dict[str, InstanceObs] = {}
        self._stop_charging_at: dict[str, datetime] = {}
        self._startup_missing: list[str] = []
        self._arrears: set = set()        # 欠费账号（内存态，月重置清空）
        self._cooldown: dict = {}         # 账号/特殊键 -> 退避截止 epoch
        self._target_backoff: dict = {}   # 目标账号 -> (连续失败次数, 退避截止 epoch)
        self._notification_last: dict[str, float] = {}  # 重复告警节流
        self._bill_unknown_last_accounts: frozenset[str] = frozenset()
        self._tick_lock = threading.Lock()
        self._traffic_lock = threading.Lock()
        self._traffic_refresh_lock = threading.Lock()
        self._traffic_refresh_inflight = False
        self._traffic_refresh_notify_tg = False
        self._traffic_refresh_rerun = False
        self._traffic_refresh_thread: Optional[threading.Thread] = None
        self._realtime_traffic_lock = threading.Lock()
        self._realtime_client = (
            KomariTrafficClient(cfg.realtime_traffic.base_url, cfg.realtime_traffic.api_key)
            if cfg.realtime_traffic.enabled else None
        )
        self._billing_lock = threading.Lock()  # 账单查询串行，与控制锁独立
        self._bill_cache_lock = threading.Lock()  # 只保护缓存读写，不覆盖网络请求
        self._bill_command_lock = threading.Lock()  # 仅保护后台任务调度，不持锁请求网络
        self._bill_thread: Optional[threading.Thread] = None
        self._bill_running = False
        self._bill_inflight: dict[Optional[str], bool] = {}  # target -> notify_tg
        self._bill_cache_month = ""
        self._bill_cache: dict[str, BillSnapshot] = {}  # 每账户仅保留当月最近一次汇总
        self._breaker_requested = threading.Event()
        self._snapshot_dirty = threading.Event()
        self._web_control_lock = threading.Lock()
        self._web_traffic_refresh_mono: Optional[float] = None
        self._first_done = False          # 首轮 reconcile 是否完成

    # —— 调度入口（APScheduler 注册）——

    def tick(self) -> None:
        # 单飞：拿到锁才干活，否则直接返回
        if not self._tick_lock.acquire(blocking=False):
            return
        try:
            self._drain_intents()         # 意图入 _pending
            self._consume_traffic_refresh_requests()
            obs = self._observe_all()
            self._account(obs)
            if self._control_safety(obs):
                return
            state = self.sj.load()
            if state.get("transition"):
                # 有流水线游标：推进一扇门并落盘（要求 1）
                self._first_done = True
                ns = self._advance_transition(state["transition"], obs)
                if ns is not None:
                    self.sj.save(ns)
            else:
                # 无流水线：派生态处理（I1-I3 纠偏 / 守卫 / 触发）
                self._derive_and_act(obs)
        except Exception:
            LOGGER.exception("tick 异常")  # 单账号/单 tick 异常不致命
        finally:
            try:
                self._flush_status_snapshot_locked(force=True)
            finally:
                self._tick_lock.release()
            if self._snapshot_dirty.is_set():
                self._publish_status_snapshot()

    def transition_tick(self) -> None:
        """快速消费控制意图并推进流水线；不做运行时记账或稳态巡检。"""
        if not self._tick_lock.acquire(blocking=False):
            return
        publish = False
        try:
            state = self.sj.load()
            now = time.time()
            tr = state.get("transition")
            if (not tr and self.intents.empty() and not self._pending
                    and not self._breaker_requested.is_set()
                    and not any(now >= max(entry["deadline"], entry.get("retry_at", 0),
                                           entry.get("check_at", 0))
                                for entry in self._quota_deadline_entries(state).values())):
                return
            publish = True
            self._drain_intents()
            self._consume_traffic_refresh_requests()
            obs = self._observe_all()
            if self._control_safety(obs):
                return
            state = self.sj.load()
            if not state.get("transition"):
                if not self._first_done or not self._pending:
                    return
                self._consume_intents(obs)
                state = self.sj.load()
                if not state.get("transition"):
                    return
            tr = state["transition"]
            LOGGER.info(
                "快速推进流水线 step=%s from=%s to=%s",
                tr.get("step"), tr.get("from"), tr.get("to"),
            )
            ns = self._advance_transition(tr, obs)
            if ns is not None:
                self.sj.save(ns)
        except Exception:
            LOGGER.exception("transition_tick 异常")
        finally:
            try:
                self._flush_status_snapshot_locked(force=publish)
            finally:
                self._tick_lock.release()
            if self._snapshot_dirty.is_set():
                self._publish_status_snapshot()

    def _save_status_snapshot(self) -> None:
        # Called only under the control lock: readers see one complete published view.
        if self._snapshot_store is None:
            return
        try:
            self._snapshot_store.save(build_snapshot(self, dict(self._observed_at)))
        except Exception:
            LOGGER.exception("状态快照保存失败")

    def _flush_status_snapshot_locked(self, *, force: bool = True) -> None:
        if self._snapshot_store is None:
            return
        if force:
            self._snapshot_dirty.set()
        while self._snapshot_dirty.is_set():
            self._snapshot_dirty.clear()
            self._save_status_snapshot()

    def _publish_status_snapshot(self) -> None:
        """非阻塞发布最新状态快照；若控制锁正被占用则标脏由控制循环收尾补发，绝不死锁。"""
        if self._snapshot_store is None:
            return
        self._snapshot_dirty.set()
        if self._tick_lock.acquire(blocking=False):
            try:
                self._flush_status_snapshot_locked(force=False)
            finally:
                self._tick_lock.release()

    @staticmethod
    def _query_account_traffic_with_timestamp(cli) -> tuple[float, str]:
        """查询单账号 CDT 用量并保留各自采样时间；单次请求横跨午夜月界时在新账期重查一次。"""
        for attempt in range(2):
            start_ts = clock.now_iso()
            gb = cli.get_traffic_gb()
            end_ts = clock.now_iso()
            if not math.isfinite(gb) or gb < 0:
                raise ValueError(f"CDT 返回非法流量值: {gb!r}")
            if start_ts[:7] == end_ts[:7]:
                return gb, end_ts
            if attempt == 0:
                LOGGER.info(
                    "CDT 流量查询横跨月界 (%s -> %s)，将在新账期重查",
                    start_ts[:7], end_ts[:7],
                )
        raise CloudAPIError("CDT 流量查询持续横跨月界，放弃本次模糊样本")

    def _refresh_traffic(self) -> tuple[dict[str, float], dict[str, str]]:
        """串行查询全部账号 CDT 用量并原子落库，保留各自采样时间以防跨午夜错账与半批缺样。"""
        samples: list[tuple[str, float, str]] = []
        errors: dict[str, str] = {}

        def collect(name: str) -> None:
            try:
                gb, sample_ts = self._query_account_traffic_with_timestamp(self.clients[name])
                samples.append((name, gb, sample_ts))
            except Exception as e:
                errors[name] = str(e)
                LOGGER.warning("流量查询 %s 失败: %s", name, e)

        with self._traffic_lock:
            for name in self.clients:
                collect(name)
            # 批次跨月时，先查到的备用节点也需要新月样本。只补查一次，
            # 两个月的样本一并提交，避免选机时只看到当班节点已超额。
            month = clock.current_month()
            previous = [name for name, _, ts in samples if ts[:7] < month]
            for name in previous:
                collect(name)
            if samples:
                self.store.add_traffic_batch(samples)
            self._traffic_errors = dict(errors)
            st = self.sj.load()
            duty = st.get("duty_account")
            month = clock.current_month()
            values = {name: gb for name, gb, ts in samples if ts[:7] == month}
            traffic = self.store.latest_traffic(self.cfg.th.traffic_stale_sec)
            if duty in traffic and traffic[duty] >= self.cfg.th.traffic_threshold_gb:
                self.submit_intent("TRAFFIC", account=duty)
            else:
                self._warn_duty_traffic(st, month, traffic)
        if values:
            summary = ", ".join(f"{name}={gb:.1f}GB" for name, gb in values.items())
            LOGGER.info("CDT 流量刷新完成: %s", summary)
        return values, errors

    def traffic_job(self) -> None:
        # 周期 CDT 查询 -> 快照；当班超阈值 -> 入队重调度意图（要求 1/5）
        try:
            self._refresh_traffic()
        except Exception:
            LOGGER.exception("traffic_job 异常")
        finally:
            self._publish_status_snapshot()

    def _trigger_background_traffic_refresh(self, *, notify_tg: bool = False) -> bool:
        """在独立后台线程单飞执行 CDT 刷新（供跨月补刷、恢复、Web 与 TG 手动刷新共用），绝不阻塞 _tick_lock / 紧急熔断。"""
        with self._traffic_refresh_lock:
            if notify_tg:
                self._traffic_refresh_notify_tg = True
            if self._traffic_refresh_inflight:
                self._traffic_refresh_rerun = True
                return False
            self._traffic_refresh_inflight = True
            self._traffic_refresh_rerun = False

            def run() -> None:
                me = threading.current_thread()
                completed_normally = False
                try:
                    while True:
                        with self._traffic_refresh_lock:
                            send_tg = self._traffic_refresh_notify_tg
                            self._traffic_refresh_notify_tg = False
                            self._traffic_refresh_rerun = False
                        try:
                            values, errors = self._refresh_traffic()
                        except Exception:
                            LOGGER.exception("后台流量刷新异常")
                            values, errors = {}, {}
                        finally:
                            self._publish_status_snapshot()
                        if send_tg:
                            self._tg_traffic(values, errors, title="📡 实时流量报告")
                        with self._traffic_refresh_lock:
                            if not (self._traffic_refresh_notify_tg or self._traffic_refresh_rerun):
                                if self._traffic_refresh_thread is me:
                                    self._traffic_refresh_inflight = False
                                    self._traffic_refresh_thread = None
                                completed_normally = True
                                return
                finally:
                    if not completed_normally:
                        with self._traffic_refresh_lock:
                            if self._traffic_refresh_thread is me:
                                self._traffic_refresh_inflight = False
                                self._traffic_refresh_notify_tg = False
                                self._traffic_refresh_rerun = False
                                self._traffic_refresh_thread = None

            t = threading.Thread(target=run, name="traffic-refresh", daemon=True)
            self._traffic_refresh_thread = t
            try:
                t.start()
            except Exception:
                self._traffic_refresh_inflight = False
                self._traffic_refresh_notify_tg = False
                self._traffic_refresh_rerun = False
                self._traffic_refresh_thread = None
                raise
            return True

    def wait_for_traffic_refresh(self, timeout: Optional[float] = None) -> None:
        with self._traffic_refresh_lock:
            t = self._traffic_refresh_thread
        if t is not None and t.is_alive():
            t.join(timeout=timeout)

    def _realtime_traffic_enabled(self) -> bool:
        cfg = getattr(self, "cfg", None)
        rt = getattr(cfg, "realtime_traffic", None) if cfg is not None else None
        return bool(rt is not None and getattr(rt, "enabled", False))

    def _realtime_traffic_map(self) -> dict[str, RealtimeTrafficState]:
        if not self._realtime_traffic_enabled():
            return {}
        return self.store.get_all_realtime_traffic()

    def _realtime_traffic_gb(
        self, account: str, rt_map: Optional[dict[str, RealtimeTrafficState]] = None
    ) -> Optional[float]:
        if not self._realtime_traffic_enabled():
            return None
        ac = self.cfg.accounts.get(account)
        if ac is None:
            return None
        state = (self._realtime_traffic_map() if rt_map is None else rt_map).get(account)
        if (state is None or state.updated_at is None or not state.matches_source(
                ac.komari_uuid, self.cfg.realtime_traffic.counter_timezone)):
            return None
        return state.gb

    def _traffic_exceeded(
        self,
        account: str,
        cdt_traffic: dict[str, float],
        rt_map: Optional[dict[str, RealtimeTrafficState]] = None,
    ) -> bool:
        thresh = self.cfg.th.traffic_threshold_gb
        if cdt_traffic.get(account, -1) >= thresh:
            return True
        rt_gb = self._realtime_traffic_gb(account, rt_map)
        return rt_gb is not None and rt_gb >= thresh

    def _traffic_warning_text(self, cdt_gb: Optional[float], rt_gb: Optional[float]) -> Optional[str]:
        used = max(cdt_gb or 0.0, rt_gb or 0.0)
        threshold = self.cfg.th.traffic_threshold_gb
        if not threshold * self.TRAFFIC_WARNING_FRACTION <= used < threshold:
            return None
        percent = min(99, int(used / threshold * 100))
        return (f"接近流量保护阈值，已用 {used:.1f} / {threshold:.1f} GiB（{percent}%），"
                f"距流量保护阈值还剩 {threshold - used:.1f} GiB")

    def _warn_duty_traffic(self, state: dict, month: str, cdt_traffic: dict[str, float],
                           rt_map: Optional[dict[str, RealtimeTrafficState]] = None) -> None:
        duty = state.get("duty_account")
        if duty not in self.cfg.accounts or state.get("global_state") == GS_BREAKER or state.get("breaker_latched"):
            return
        warning = self._traffic_warning_text(cdt_traffic.get(duty), self._realtime_traffic_gb(duty, rt_map))
        if warning:
            self._notify(
                "流量预警", f"{month} 当班节点 {self._account_label(duty)}\n{warning}",
                traffic_warning=(duty, month),
            )

    def close_realtime_client(self) -> None:
        client = getattr(self, "_realtime_client", None)
        if client is not None:
            client.close()

    def _recent_stop_charging(self, name: str) -> bool:
        confirmed = self._stop_charging_at.get(name)
        if confirmed is None:
            return False
        age = (datetime.now(clock.APP_TZ) - confirmed).total_seconds()
        return 0 <= age <= 3 * self.cfg.th.patrol_interval_sec

    def _warn_realtime(self, name: str, warning: str) -> None:
        if warning == KOMARI_MISSING_ERROR and self._recent_stop_charging(name):
            return
        LOGGER.warning("节点 %s %s", name, warning)
        self._notify_throttled(
            f"realtime-traffic-anomaly:{name}",
            self.cfg.th.alert_repeat_interval_sec,
            "切换异常",
            f"节点 {self._account_label(name)} {warning}。",
        )

    def realtime_traffic_job(self) -> None:
        """定时拉取 Komari 实时流量并按 UTC+8 自然月累加。"""
        if not self._realtime_traffic_enabled() or self._realtime_client is None:
            return
        try:
            with self._realtime_traffic_lock:
                # 首轮巡检若被推迟，只保留最近一次采集仍然缺报的节点。
                if not self._last_obs:
                    self._startup_missing.clear()
                try:
                    invalid_uuids: set[str] = set()
                    samples = self._realtime_client.fetch_latest_status(invalid_uuids=invalid_uuids)
                except Exception as exc:
                    err = str(exc)
                    month = clock.current_month()
                    for name, ac in self.cfg.accounts.items():
                        if ac.komari_uuid:
                            self.store.record_realtime_traffic_error(name, month, err)
                    LOGGER.warning("Komari 实时流量查询失败: %s", err)
                    self._notify_throttled(
                        "realtime-traffic-error",
                        self.cfg.th.alert_repeat_interval_sec,
                        "切换异常",
                        "实时流量源（Komari）查询失败，当前沿用阿里云 CDT 保护。",
                    )
                    return

                now_dt = datetime.now(clock.APP_TZ)
                month = now_dt.strftime("%Y-%m")
                rt_map: dict[str, RealtimeTrafficState] = {}
                rt_cfg = self.cfg.realtime_traffic
                for name, ac in self.cfg.accounts.items():
                    if not ac.komari_uuid:
                        continue
                    cur = self.store.get_realtime_traffic(name, month)
                    sample = samples.get(ac.komari_uuid)
                    next_state, warning = compute_next_state(
                        cur, sample,
                        uuid=ac.komari_uuid,
                        now_dt=now_dt,
                        counter_timezone=rt_cfg.counter_timezone,
                        stale_sec=rt_cfg.stale_sec,
                        max_rate_mbps=rt_cfg.max_rate_mbps,
                        invalid_sample=ac.komari_uuid in invalid_uuids,
                    )
                    self.store.save_realtime_traffic(name, month, next_state)
                    rt_map[name] = next_state
                    # 启动时先采集再巡检。只延后缺报提醒，流量保护立即生效。
                    if warning == KOMARI_MISSING_ERROR and not self._last_obs:
                        self._startup_missing.append(name)
                    elif warning:
                        self._warn_realtime(name, warning)

                state = self.sj.load()
                duty = state.get("duty_account")
                cdt_traffic = self.store.latest_traffic(self.cfg.th.traffic_stale_sec)
                if duty in self.cfg.accounts and self._traffic_exceeded(duty, cdt_traffic, rt_map):
                    self.submit_intent("TRAFFIC", account=duty)
                else:
                    self._warn_duty_traffic(state, month, cdt_traffic, rt_map)
        except Exception:
            LOGGER.exception("realtime_traffic_job 异常")
        finally:
            self._publish_status_snapshot()

    def _consume_traffic_refresh_requests(self) -> None:
        """将 TG/Web 手动流量刷新交给后台单飞任务，绝不在控制锁内同步等待 CDT 或阻塞紧急熔断。"""
        if self._breaker_requested.is_set():
            return
        refresh_intents = [it for it in self._pending if it.get("type") == "TRAFFIC_REFRESH"]
        if not refresh_intents:
            return
        self._pending = [it for it in self._pending if it.get("type") != "TRAFFIC_REFRESH"]
        want_tg = any(it.get("source") != "web" for it in refresh_intents)
        self._trigger_background_traffic_refresh(notify_tg=want_tg)

    def daily_report(self) -> None:
        # 调度器线程查询账单，不占用 tick 锁；已启用保护时顺便更新预算快照。
        try:
            bill_report: Optional[str] = None
            bill_failed = False
            if self.cfg.billing.enabled:
                try:
                    refreshed = self._billing_report_text(force=True)
                    # 已启用账单保护时，节点汇总行已内含每节点本月美元总额与更新时间，
                    # 不再重复拼接整段冗长账单报告；仅在未启用账单保护时附加简洁账单汇总。
                    if not self._bill_guard_enabled():
                        bill_report = refreshed
                except Exception:
                    bill_failed = True
            summary = self._summary_text("🕘 每日运行报告", include_traffic_warning=True)
            mb = MessageBuilder().extend(summary)
            if bill_failed:
                mb.blank().line("⚠️ 账单查询未完成，金额未知。")
            elif bill_report:
                mb.blank().extend(bill_report)
            self.tg.send(mb.build())
            self.store.log_event("daily", "每日汇总已进入发送队列")
        except Exception:
            LOGGER.exception("daily_report 异常")

    def billing_job(self) -> None:
        """调度器后台刷新预算；云端启停仍由控制循环执行。"""
        if not (self._bill_guard_enabled() or
                (self.cfg.web_ui.enabled and self.cfg.billing.enabled)):
            return
        try:
            self._billing_report_text(force=True)
        except Exception:
            LOGGER.error("账单保护刷新失败，请检查本地数据库和账单配置")
        finally:
            self._publish_status_snapshot()

    @property
    def _bill_requests(self) -> dict[Optional[str], bool]:
        return self._bill_inflight

    @staticmethod
    def _extract_monthly_bill_total(
        rows: list[billing.BillRow],
    ) -> tuple[Optional[Decimal], Optional[str]]:
        """从账单明细提取单一币种正向费用总额；空账单或多币种不强行合并。"""
        if not rows:
            return None, None
        try:
            return billing.budget_amount_usd(rows), "USD"
        except billing.BillingError:
            pass
        currencies = {row.currency for row in rows}
        if len(currencies) != 1:
            return None, None
        if any(row.kind not in billing.BILL_TYPES or not row.pretax.is_finite() for row in rows):
            return None, None
        charges = [row for row in rows if row.kind != "Refund"]
        if not charges:
            return None, None
        total = sum((max(row.pretax, Decimal(0)) for row in charges), Decimal(0))
        return total, next(iter(currencies))

    def billing_cache_snapshot(self, month: str) -> dict[str, BillSnapshot]:
        with self._bill_cache_lock:
            return dict(self._bill_cache) if month == self._bill_cache_month else {}

    def _billing_report_text(self, selected: Optional[str] = None, *, force: bool = False) -> str:
        """汇总与预算共用一次查询；失败保留旧值并明确标记。"""
        if not self.cfg.billing.enabled:
            return "账单功能未启用。"
        requested_at = time.monotonic()
        with self._billing_lock:
            month = datetime.now(billing.BILL_TZ).strftime("%Y-%m")
            with self._bill_cache_lock:
                if month != self._bill_cache_month:
                    self._bill_cache.clear()
                    self._bill_cache_month = month
            mb = MessageBuilder()
            mb.bold(f"💰 本月账单 · {month}")
            names = [selected] if selected is not None else list(self.cfg.accounts)
            batch_mode = selected is None and self._bill_guard_enabled()
            pending_budgets: list[tuple[str, Optional[Decimal], str]] = []
            rendered_entries: list[tuple[str, BillSnapshot, bool]] = []
            for name in names:
                ac = self.cfg.accounts[name]
                cached = self._bill_cache.get(name)
                reuse = cached is not None and (
                    cached.attempted_mono >= requested_at
                    or (not force and time.monotonic() - cached.attempted_mono < self.BILL_REUSE_SEC)
                )
                if not reuse:
                    account = billing.BillingAccount(
                        name, self._account_label(name), ac.access_key_id, ac.access_key_secret,
                    )
                    error = ""
                    budget_error = ""
                    budget_amount = None
                    total_amount: Optional[Decimal] = None
                    total_currency: Optional[str] = None
                    summary = products = None
                    try:
                        rows = billing.query_overview(account, month)
                        summary = billing.format_overview(rows, include_products=False)
                        products = billing.format_overview(rows)
                        total_amount, total_currency = self._extract_monthly_bill_total(rows)
                        if self._bill_guard_enabled():
                            try:
                                budget_amount = billing.budget_amount_usd(rows)
                            except billing.BillingError as exc:
                                budget_error = str(exc)
                    except billing.BillingError as exc:
                        error = str(exc)
                    except Exception:
                        # SDK 异常可能含凭据；不记录原始异常或错误响应。
                        error = "发生未预期错误，请稍后重试。"
                    stamp = datetime.now(billing.BILL_TZ).strftime("%Y-%m-%d %H:%M:%S UTC+8")
                    cached = BillSnapshot(
                        summary=cached.summary if error and cached else summary,
                        products=cached.products if error and cached else products,
                        queried_at=(cached.queried_at if cached else None) if error else stamp,
                        attempted_at=stamp, attempted_mono=time.monotonic(), error=error,
                    )
                    # 跨月完成的旧账期结果可以返回，但不得留在本月缓存。
                    if datetime.now(billing.BILL_TZ).strftime("%Y-%m") == month:
                        if self._bill_guard_enabled():
                            is_exceeded = (
                                budget_amount is not None
                                and not (error or budget_error)
                                and self.cfg.billing.threshold_usd is not None
                                and budget_amount >= self.cfg.billing.threshold_usd
                            )
                            if batch_mode and not is_exceeded:
                                pending_budgets.append((name, budget_amount, error or budget_error))
                            else:
                                self.store.record_bill_budget(
                                    name, month, budget_amount, error or budget_error
                                )
                        self.store.save_bill_monthly_total(
                            name, month, total_amount, total_currency, error=error,
                        )
                        with self._bill_cache_lock:
                            self._bill_cache[name] = cached
                    else:
                        pending_budgets.clear()
                        with self._bill_cache_lock:
                            self._bill_cache.clear()
                rendered_entries.append((name, cached, reuse))
            if pending_budgets and datetime.now(billing.BILL_TZ).strftime("%Y-%m") == month:
                self.store.record_bill_budgets([
                    (b_name, month, b_amount, b_err)
                    for b_name, b_amount, b_err in pending_budgets
                ])
            for name, cached, reuse in rendered_entries:
                mb.blank().bold(self._account_label(name))
                if cached.error:
                    mb.line(f"  查询失败，当前金额未知：{cached.error}")
                    mb.line(f"  最近尝试：{cached.attempted_at}")
                    if cached.queried_at is not None:
                        mb.line(f"  ⚠️ 以下为旧数据，上次成功查询：{cached.queried_at}")
                elif reuse:
                    mb.line(f"  缓存数据 · 查询时间：{cached.queried_at}")
                else:
                    mb.line(f"  查询时间：{cached.queried_at}")
                content = cached.products if selected is not None else cached.summary
                if content is not None:
                    mb.extend(content)
                if self._bill_guard_enabled():
                    mb.line(self._bill_budget_text(name))
            mb.blank()
            mb.line("┄┄┄┄┄┄┄┄┄┄┄┄")
            mb.line("账户级税前费用（非单台 ECS 成本）；账单有延迟，暂无条目不代表零费用。")
            return mb.build()

    def _request_bill(self, selected: Optional[str], *, notify_tg: bool = True) -> None:
        if not self.cfg.billing.enabled:
            return

        def run() -> None:
            try:
                while True:
                    with self._bill_command_lock:
                        if not self._bill_inflight:
                            self._bill_running = False
                            return
                        # 全账户查询优先，使其他详情视图复用同一轮数据。
                        target = (
                            None
                            if None in self._bill_inflight
                            else next(iter(self._bill_inflight))
                        )
                    report: Optional[str] = None
                    failed = False
                    try:
                        report = self._billing_report_text(target)
                    except Exception:
                        failed = True
                    finally:
                        with self._bill_command_lock:
                            should_notify = self._bill_inflight.pop(target, False)
                    if should_notify:
                        try:
                            if failed or report is None:
                                self.tg.send("⚠️ 账单查询未完成，金额未知，请稍后重试。")
                            else:
                                self.tg.send(report)
                        except Exception:
                            LOGGER.warning("账单报告未能进入发送队列")
                    self._publish_status_snapshot()
            except Exception:
                LOGGER.exception("账单查询后台线程异常退出")
                with self._bill_command_lock:
                    self._bill_running = False
                    self._bill_inflight.clear()

        with self._bill_command_lock:
            self._bill_inflight[selected] = self._bill_inflight.get(selected, False) or bool(notify_tg)
            if self._bill_running:
                if notify_tg:
                    self.tg.send("💰 已有账单查询正在进行，已合并请求，完成后会发送所需报告。")
                return
            self._bill_running = True
            try:
                if notify_tg:
                    self.tg.send("💰 正在查询本月账单，五分钟内重复查询会复用最近结果。")
                self._bill_thread = threading.Thread(target=run, name="billing-query", daemon=True)
                self._bill_thread.start()
            except Exception:
                self._bill_running = False
                self._bill_inflight.clear()
                raise

    # —— Web UI 线程安全控制入口 ——

    def web_switch(self, account: Optional[str] = None) -> tuple[bool, str]:
        target = account.strip() if isinstance(account, str) else None
        if target == "":
            target = None
        if target is not None and target not in self.cfg.accounts:
            return False, f"未知节点键：{target}"
        if not self.submit_intent("SWITCH", account=target):
            return False, "系统请求队列已满，请稍后重试"
        label = self._account_label(target) if target else "自动选择"
        self.store.log_event("临时调度", f"[Web] 发起切换请求，目标节点：{label}")
        return True, f"已提交切换请求，目标节点：{label}"

    def web_breaker(self) -> tuple[bool, str]:
        self.submit_intent("BREAKER")
        self.store.log_event("全局熔断", "[Web] 发起全局保护停机")
        return True, "已提交全局保护停机请求，系统将停止所有实例并确认节省停机"

    def web_resume(self) -> tuple[bool, str]:
        if not self.submit_intent("RESUME"):
            return False, "系统请求队列已满，请稍后重试"
        self.store.log_event("临时调度", "[Web] 发起恢复服务请求")
        return True, "已提交恢复服务请求"

    def web_refresh_traffic(self) -> tuple[bool, str]:
        now = time.monotonic()
        with self._web_control_lock:
            if self._web_traffic_refresh_mono is not None:
                remaining = self.WEB_TRAFFIC_REFRESH_COOLDOWN_SEC - (now - self._web_traffic_refresh_mono)
                if remaining > 0:
                    return False, f"刷新过于频繁，请在 {math.ceil(remaining)} 秒后重试"
            if not self.submit_intent("TRAFFIC_REFRESH", source="web"):
                return False, "系统请求队列已满，请稍后重试"
            self._web_traffic_refresh_mono = now
        self.store.log_event("临时调度", "[Web] 发起手动刷新流量")
        return True, "已提交流量刷新请求"

    def web_refresh_billing(self, account: Optional[str] = None) -> tuple[bool, str]:
        if not self.cfg.billing.enabled:
            return False, "账单功能未启用"
        target = account.strip() if isinstance(account, str) else None
        if target == "":
            target = None
        if target is not None and target not in self.cfg.accounts:
            return False, f"未知节点键：{target}"
        self._request_bill(target, notify_tg=False)
        label = self._account_label(target) if target else "全部账号"
        self.store.log_event("临时调度", f"[Web] 发起手动刷新账单（{label}）")
        return True, f"已提交账单刷新请求（{label}）"

    def wait_for_billing(self) -> None:
        if self._bill_thread is not None:
            self._bill_thread.join()

    def maintenance_job(self) -> None:
        """每日清理历史记录，限制长期数据库增长。"""
        try:
            deleted = self.store.cleanup_history(
                self.cfg.th.traffic_retention_days,
                self.cfg.th.event_retention_days,
                self.cfg.th.runtime_retention_months,
            )
            if any(deleted.values()):
                LOGGER.info("历史数据清理完成: %s", deleted)
        except Exception:
            LOGGER.exception("maintenance_job 异常")

    def month_reset(self) -> None:
        """调度器入口只投递意图，实际重置由状态机单写者执行。"""
        self.submit_intent("MONTH_RESET")

    def _perform_month_reset(self) -> None:
        """兼容定时意图；实际月份检测和恢复可在启动后随时补做。"""
        self._reconcile_month()

    def _reconcile_month(self) -> None:
        if not clock.month_recovery_ready():
            return
        st = self.sj.load()
        month = clock.current_month()
        processed = st.get("month_processed")
        if st.get("breaker_latched") and not st.get("breaker_month"):
            # 旧状态缺少触发月份：以当前观察月为基线，保守等待下一次跨月。
            st["breaker_month"] = month
            self.sj.save(st)
        if not processed or processed < month:
            # 首次升级只建立基线；不推断旧保护的触发月份。
            st["month_processed"] = month
            self.sj.save(st)
            self._arrears.clear()
            self._cooldown.pop("_month_refresh", None)
        elif processed > month:
            return  # 时钟回拨时不能重复处理旧月。
        breaker_month = st.get("breaker_month")
        if not (st.get("breaker_latched") and breaker_month and breaker_month < month):
            return
        if st.get("transition") or st.get("global_state") != GS_BREAKER:
            return
        # 首次恢复必须先刷新。后续巡检先消费已完成的结果，避免巡检间隔
        # 长于重试间隔时，每轮都发起新查询却永远无法选机。
        if self._breaker_requested.is_set():
            return
        now = time.time()
        retry_at = self._cooldown.get("_month_refresh")
        if retry_at is not None:
            with self._traffic_refresh_lock:
                if self._traffic_refresh_inflight:
                    return
            to = self._select_target(self.store.get_runtimes())
            if self._breaker_requested.is_set():
                return
            if to is not None:
                self._start_transition(to=to, reason="month_reset", origin_state=GS_BREAKER)
                self._notify("临时调度", f"本月额度已更新，准备恢复节点：{self._account_label(to)}")
                return
            if self._wait_for_cooled_recovery(st):
                return
        if retry_at is None or now >= retry_at:
            self._trigger_background_traffic_refresh()
            self._cooldown["_month_refresh"] = now + max(60, self.cfg.th.stop_retry_interval_sec)

    def handle_tg_command(self, cmd: str, chat_id: int, message_date: Optional[int] = None) -> None:
        # 只入队 / 只读查询，绝不直接调云写 API（要求 8/9，TG 线程安全）
        parts = cmd.strip().split()
        c = parts[0].lstrip("/") if parts else ""
        arg = parts[1] if len(parts) > 1 else ""
        tg_meta = {"tg_date": message_date} if message_date is not None else {}
        if c == "check":
            self._tg_check()
        elif c == "bill" and self.cfg.billing.enabled:
            if len(parts) > 2 or (arg and arg not in self.cfg.accounts):
                self.tg.send(
                    "用法：/bill 查看全部账户；/bill 账号键 展开产品费用。\n"
                    f"可用账户：{self._account_labels(self.cfg.accounts)}"
                )
                return
            self._request_bill(arg or None)
        elif c == "traffic":
            if not self.submit_intent("TRAFFIC_REFRESH"):
                self.tg.send("⚠️ 系统请求较多，请稍后重试。")
                return
            self.tg.send(
                "📡 已收到流量查询请求\n\n"
                "正在从阿里云更新各节点的本月流量，完成后会发送详细报告。"
            )
        elif c == "last":
            self._tg_last()
        elif c == "switch":
            if not self.submit_intent("SWITCH", account=arg or None, **tg_meta):
                self.tg.send("⚠️ 系统请求较多，本次切换请求未进入队列，请稍后重试。")
                return
            target = self._account_label(arg) if arg else "由系统自动选择"
            self.tg.send(
                "🔄 已收到切换请求\n\n"
                f"目标节点：{target}\n"
                "系统会先启动并确认新节点可用，再安全停止原节点。"
            )
        elif c == "breaker":
            if arg == "confirm":
                if not self.submit_intent("BREAKER"):
                    self.tg.send("⚠️ 系统请求较多，本次保护停机请求未进入队列，请稍后重试。")
                    return
                self.tg.send(
                    "🛑 已确认全局保护停机\n\n"
                    "系统将依次停止所有实例，并确认它们进入节省停机状态。"
                )
            else:
                self.tg.send(
                    "⚠️ 请确认高风险操作\n\n"
                    "全局保护停机会停止所有实例，服务将暂时不可用。\n"
                    "确认执行请发送：/breaker confirm"
                )
        elif c == "resume":
            if not self.submit_intent("RESUME", **tg_meta):
                self.tg.send("⚠️ 系统请求较多，本次恢复请求未进入队列，请稍后重试。")
                return
            self.tg.send(
                "▶️ 已收到恢复请求\n\n"
                "系统将检查流量和运行额度，并选择符合条件的节点恢复服务。"
            )
        else:
            bill_help = (
                "• /bill [账号键] — 本月账单，指定账户展开产品费用\n"
                if self.cfg.billing.enabled else ""
            )
            self.tg.send(
                "❓ 无法识别这条命令\n\n"
                "可用命令：\n"
                "• /check — 查看完整运行报告\n"
                "• /traffic — 刷新本月流量\n"
                f"{bill_help}"
                "• /switch [账号键] — 切换节点\n"
                "• /breaker confirm — 全部保护停机\n"
                "• /resume — 恢复服务\n"
                "• /last — 查看最近事件"
            )

    # —— 内部：观测与记账 ——

    def _observe_one(self, name: str) -> InstanceObs:
        # 按实际查询计数；同一快照经过多次安全守卫时不重复累计。
        try:
            observed = self.clients[name].get_instance_obs()
        except Exception as e:
            LOGGER.warning("观测 %s 失败: %s", name, e)
            observed = InstanceObs(exists=None, obs=OBS_UNKNOWN)
        if observed.obs == OBS_UNKNOWN:
            self._observation_fails[name] = self._observation_fails.get(name, 0) + 1
        else:
            self._observation_fails[name] = 0
            if observed.obs != OBS_RUNNING:
                self._service_probes.pop(name, None)
        if observed.instance_name and not self.cfg.accounts[name].instance_name:
            self._instance_names[name] = observed.instance_name
        now = datetime.now(clock.APP_TZ)
        self._observed_at[name] = now.isoformat(timespec="seconds")
        # 实时采集与巡检并发，逐节点更新，避免将上一轮状态和本轮时间拼在一起。
        if observed.obs == OBS_STOPPED_SC:
            self._stop_charging_at[name] = now
        else:
            self._stop_charging_at.pop(name, None)
        return observed

    def _observe_all(self) -> dict:
        obs = {name: self._observe_one(name) for name in self.clients}
        self._last_obs = obs
        if self._startup_missing:
            for name in self._startup_missing:
                self._warn_realtime(name, KOMARI_MISSING_ERROR)
            self._startup_missing.clear()
        return obs

    def _account(self, obs: dict) -> None:
        # 记账：每 tick 对 RUNNING 账号累加 patrol_interval_sec（要求 2）
        runtimes = self.store.get_runtimes()
        existing = [runtimes[a] for a in self.cfg.accounts if a in runtimes]
        mean = sum(existing) // len(existing) if existing else 0
        for name in self.cfg.accounts:
            # 新账号（计数器与 state.json 均无）-> 虚拟起点（要求 10）
            if name not in runtimes:
                self.store.set_runtime(name, mean)
        for name, o in obs.items():
            if o.obs == OBS_RUNNING:
                self.store.add_runtime(name, self.cfg.th.patrol_interval_sec)

    def _drain_intents(self) -> None:
        while True:
            try:
                it = self.intents.get_nowait()
            except queue.Empty:
                break
            # 时间戳不是意图语义的一部分。相同控制意图保留最新有效期限；
            # 内部意图无期限，不能被 TG 命令缩短。
            key = {k: v for k, v in it.items() if k != "tg_date"}
            existing = next((p for p in self._pending
                             if {k: v for k, v in p.items() if k != "tg_date"} == key), None)
            if existing is None:
                self._pending.append(it)
            elif "tg_date" not in it:
                existing.pop("tg_date", None)
            elif "tg_date" in existing:
                existing["tg_date"] = max(existing["tg_date"], it["tg_date"])
        if len(self._pending) > 50:          # 积压上限：只保留最新 50 条
            dropped = len(self._pending) - 50
            self._pending = self._pending[-50:]
            LOGGER.warning("意图积压超限，丢弃最旧 %d 条", dropped)

    def submit_intent(self, itype: str, **kwargs) -> bool:
        # 统一意图入口（TG 命令 / webhook / traffic_job 共用）
        if itype == "BREAKER":
            # 独立紧急通道：满队列、标签重试都不能饿死人工保护请求。
            self._breaker_requested.set()
            return True
        try:
            self.intents.put_nowait({"type": itype, **kwargs})
            return True
        except queue.Full:
            LOGGER.warning(
                "意图队列已达上限 %s，拒绝新意图 type=%s",
                self.MAX_INTENT_QUEUE_SIZE, itype,
            )
            return False

    # —— 内部：派生态处理（无 transition 时） ——

    def _freeze_unknown(self, obs: dict) -> bool:
        unknown = [a for a in self.cfg.accounts
                   if a not in obs or obs[a].obs == OBS_UNKNOWN]
        if not unknown:
            return False
        state = self.sj.load()
        state.setdefault("global_state", GS_UNKNOWN)
        self._sync_accounts_obs(state, obs)
        self.sj.save(state)
        for account in unknown:
            failures = self._observation_fails.get(account, 0)
            if failures >= self.cfg.th.observation_failure_threshold:
                self._notify_throttled(
                    f"observation-unknown:{account}",
                    self.cfg.th.alert_repeat_interval_sec, "切换异常",
                    f"连续 {failures} 次无法确认节点 {self._account_label(account)} 的状态。\n"
                    "系统已暂停自动启停，恢复观测后会继续运行。",
                )
        return True

    @staticmethod
    def _quota_deadline_entries(state: dict) -> dict:
        entries = state.get("quota_deadlines")
        if not isinstance(entries, dict):
            return {}
        return {
            account: entry for account, entry in entries.items()
            if isinstance(entry, dict) and "deadline" in entry
            and all(type(value) is int or (type(value) is float and math.isfinite(value))
                    for value in (entry["deadline"], entry.get("retry_at", 0), entry.get("check_at", 0)))
        }

    def _enforce_quota_deadlines(self, obs: dict, runtimes: dict, traffic: dict) -> None:
        """额度交接期限属于在线实例，独立于可能多次更换的切换游标。"""
        state = self.sj.load()
        previous = self._quota_deadline_entries(state)
        deadlines = {}
        now = time.time()
        month = clock.current_month()
        tr = state.get("transition")
        for account, ob in obs.items():
            instance_id = self.cfg.accounts[account].instance_id
            entry = previous.get(account)
            if entry and (entry.get("month") != month or entry.get("instance_id") != instance_id):
                entry = None
            exceeded = self._quota_exceeded(account, runtimes, traffic)
            if not entry:
                if ob.obs != OBS_RUNNING or not exceeded:
                    continue
                entry = {"month": month, "instance_id": instance_id,
                         "deadline": now + self.cfg.th.quota_handover_grace_sec}
            elif not exceeded and account in traffic and "retry_at" not in entry:
                continue  # 本月新鲜数据已恢复资格
            entry = dict(entry)
            if (now >= entry["deadline"] and ob.obs in (OBS_RUNNING, OBS_STOPPED_KM)
                    and now >= entry.get("retry_at", 0)):
                # 正常 T4 已经提交的停止也计入重试节流。
                stop_retries = (tr or {}).get("meta", {}).get("stop_retry_at", {})
                if now >= stop_retries.get(account, 0):
                    try:
                        self.clients[account].stop_instance_stopcharging()
                    except SwitcherError as exc:
                        LOGGER.warning("超限期限到期，停止 %s 失败: %s", account, exc)
                    entry.pop("check_at", None)
                    entry["retry_at"] = now + self.cfg.th.stop_retry_interval_sec
                    if tr and account in tr.get("stop_list", []):
                        tr["meta"].setdefault("stop_retry_at", {})[account] = entry["retry_at"]
                    self._notify_throttled(
                        f"quota-deadline:{account}", self.cfg.th.stop_alarm_interval_sec,
                        "超限停机", f"节点 {self._account_label(account)} 超限交接期限已到，"
                        "正在强制执行节省停机并回读确认。",
                    )
                    obs[account] = ob = self._observe_one(account)
                else:
                    entry["check_at"] = stop_retries[account]
            elif (now >= max(entry["deadline"], entry.get("check_at", 0))
                    and ob.obs in (OBS_STARTING, OBS_STOPPING, OBS_UNKNOWN)):
                # 无法执行停机时，交给常规巡检复核，避免这个期限独自触发快速观测。
                entry["check_at"] = now + self.cfg.th.patrol_interval_sec
            if ob.obs in (OBS_STOPPED_SC, OBS_NOT_FOUND):
                if "retry_at" in entry:
                    if tr and tr.get("from") == account and tr.get("to") != account:
                        tr["from"] = None  # 交接失败也不能回滚到已停旧机
                    if state.get("duty_account") == account:
                        state["duty_account"] = None
                        if not tr and not state.get("breaker_latched"):
                            state = self._classify(obs, state)
                continue
            deadlines[account] = entry
        if deadlines != state.get("quota_deadlines", {}):
            state["quota_deadlines"] = deadlines
            self.sj.save(state)

    def _control_safety(self, obs: dict) -> bool:
        """两个调度入口共用；先持久化紧急意图，未知态冻结，切换中仍检查额度。"""
        if self._breaker_requested.is_set():
            self._start_transition(breaker=True, reason="manual_breaker", replace=True)
            self._breaker_requested.clear()  # 落盘成功后才确认消费
            self._pending = [it for it in self._pending if it.get("type") == "TRAFFIC_REFRESH"]
        runtimes = self.store.get_runtimes()
        month = clock.current_month()
        traffic = self.store.latest_traffic(self.cfg.th.traffic_stale_sec)
        self._enforce_quota_deadlines(obs, runtimes, traffic)
        if self._freeze_unknown(obs):
            return True
        self._bill_budget_alerts()
        if self._first_done:
            self._reconcile_month()
        state = self.sj.load()
        duty_obs = obs.get(state.get("duty_account"))
        if duty_obs is not None and duty_obs.obs == OBS_RUNNING:
            self._warn_duty_traffic(state, month, traffic)
        tr = state.get("transition")
        if tr and not tr.get("breaker") and tr.get("meta", {}).get("reason") != "rollback":
            if self._missing_target(tr, obs, state) is not None:
                return True
        if not tr or tr.get("breaker") or tr.get("step") == STEP_T1:
            # T1 尚未执行云侧动作，由预检直接拒绝不合格目标；不能悄悄改写手动选择。
            return False
        target = tr.get("to")
        # 回滚必须先确认失败目标已停，不能被超额的保留节点抢占。
        if tr.get("meta", {}).get("reason") == "rollback":
            return False
        # 原节点超限但已在安全切换中时保持原流程；目标超限则重新选目标。
        quota_reason = self._quota_reason(target, runtimes, traffic) if target else None
        if quota_reason:
            meta = tr.get("meta", {})
            if (target != tr.get("from") and obs[target].obs != OBS_RUNNING and
                    (meta.get("t2_submitted") or meta.get("t2_started")
                     or obs[target].obs == OBS_STARTING)):
                self._rollback(tr, state, f"节点 {self._account_label(target)} 已超出额度")
                return False
            candidates = [a for a in self.cfg.accounts
                          if obs[a].obs != OBS_NOT_FOUND and self._eligible(a, runtimes, traffic)
                          and time.time() >= self._target_backoff.get(a, (0, 0))[1]]
            if candidates:
                to = self._pick_candidate(candidates, runtimes)
                self._start_transition(
                    from_=target, to=to,
                    reason=quota_reason, replace=True,
                    stop_list=[a for a in self.cfg.accounts if a != to],
                )
            elif not any(obs[a].obs != OBS_NOT_FOUND and self._eligible(a, runtimes, traffic)
                         for a in self.cfg.accounts):
                self._start_transition(breaker=True, reason="no_eligible", replace=True)
            else:
                # 所有合格候选均在冷却；暂停超额目标，额度期限仍由前面的守卫执行。
                return True
        return False

    def _quota_exceeded(self, account: str, runtimes: dict, traffic: dict) -> bool:
        return self._quota_reason(account, runtimes, traffic) is not None

    def _quota_reason(self, account: str, runtimes: dict, traffic: dict) -> Optional[str]:
        if self._bill_exceeded(account):
            return "bill_budget"
        if runtimes.get(account, 0) >= self.cfg.th.tmax_hours * 3600:
            return "tmax"
        if self._traffic_exceeded(account, traffic):
            return "traffic"
        return None

    def _derive_and_act(self, obs: dict) -> None:
        if self._freeze_unknown(obs):
            return
        state = self.sj.load()
        # 首轮 reconcile：只读不写云侧，仅本地落盘全局态（要求 7，设计 §13.3）
        if not self._first_done or state.get("global_state") == GS_UNKNOWN:
            ns = self._classify(obs, state)
            self.sj.save(ns)
            self._first_done = True
            LOGGER.info("首轮 reconcile 完成，全局态=%s", ns.get("global_state"))
            return
        # 先消费意图（可能启动流水线）；若已启动则本 tick 收手（I5 单飞）
        self._consume_intents(obs)
        st = self.sj.load()
        if st.get("transition"):
            return
        pending_spot = st.get("spot_reselect")
        if isinstance(pending_spot, dict):
            source = pending_spot.get("source")
            duty = st.get("duty_account")
            valid_role = (not st.get("breaker_latched") and
                          ((st.get("global_state") == GS_STEADY and duty == source
                            and source in obs and obs[source].obs == OBS_RUNNING)
                           or (st.get("global_state") == GS_ZERO and duty is None
                               and not any(o.obs in (OBS_RUNNING, OBS_STARTING) for o in obs.values()))))
            if valid_role:
                self._start_spot_handover(source, obs, exclude={pending_spot.get("target")})
                st = self.sj.load()
                if st.get("transition"):
                    return
            st.pop("spot_reselect", None)
            self.sj.save(st)
        gs = st.get("global_state", GS_UNKNOWN)
        if gs == GS_BREAKER:
            # BREAKER 唯一合法形态是全员 STOPPED_SC：任何偏差都是计费泄漏。
            # 普通停机（KM）立即重发纠偏 + 告警；仍在运行（如熔断流水线崩溃恢复后遗留）
            # 同样 level-triggered 重发，按 stop_retry_interval 节流、按 stop_alarm_interval 升级告警
            now = time.time()
            retry_at = st.get("breaker_stop_retry_at")
            if not isinstance(retry_at, dict):
                retry_at = {}  # 兼容旧版本保存的全局时间戳
                st["breaker_stop_retry_at"] = retry_at
            for a, ob in obs.items():
                if ob.obs in (OBS_STOPPED_SC, OBS_NOT_FOUND):
                    continue
                if now < retry_at.get(a, 0):
                    continue
                try:
                    self.clients[a].stop_instance_stopcharging()
                except SwitcherError as e:
                    LOGGER.warning("BREAKER 纠偏停机 %s: %s", a, e)
                retry_at[a] = now + self.cfg.th.stop_retry_interval_sec
                if ob.obs == OBS_STOPPED_KM:
                    self._notify_throttled(
                        f"breaker-stop-mode:{a}",
                        self.cfg.th.alert_repeat_interval_sec,
                        "切换异常",
                        f"发现节点 {self._account_label(a)} 没有进入节省停机。\n"
                        "系统已重新提交节省停机请求。",
                    )
                else:
                    self._notify_throttled(
                        f"breaker-running:{a}",
                        self.cfg.th.stop_alarm_interval_sec,
                        "全局熔断",
                        f"全局保护期间发现节点 {self._account_label(a)} 仍在运行。\n"
                        "系统会继续尝试停止，请留意可能产生的费用。",
                    )
            self._sync_accounts_obs(st, obs)
            self.sj.save(st)
            return
        self._handle_steady(obs, st)

    def _classify(self, obs: dict, state: dict) -> dict:
        # 由云侧真实观测推导全局态（崩溃恢复 / 首轮）
        ns = dict(state)
        duty = state.get("duty_account")
        running = [a for a, o in obs.items() if o.obs == OBS_RUNNING]
        if state.get("transition"):
            ns["global_state"] = GS_TRANSITION
        elif state.get("global_state") == GS_BREAKER or state.get("breaker_latched"):
            ns["global_state"] = GS_BREAKER
            ns["breaker_latched"] = True
            ns["duty_account"] = None
        elif len(running) == 0:
            ns["global_state"] = GS_ZERO
        elif len(running) > 1:
            ns["global_state"] = GS_MULTI
        else:
            ns["global_state"] = GS_STEADY
            if duty not in running:
                ns["duty_account"] = running[0]   # 以观测为准
        self._sync_accounts_obs(ns, obs)
        return ns

    def _consume_intents(self, obs: dict) -> None:
        if self._freeze_unknown(obs):
            return
        if not self._pending:
            return
        state = self.sj.load()
        it = self._pending.pop(0)
        t = it.get("type")
        if t in ("SWITCH", "RESUME") and "tg_date" in it and not clock._tg_control_fresh(it["tg_date"]):
            LOGGER.warning("丢弃排队期间过期的 TG 控制命令 type=%s", t)
            self.tg.send("⚠️ 控制命令在等待执行时已过期，请重新发送。")
            return
        if t == "BREAKER":
            self._start_transition(breaker=True, reason="manual_breaker")
        elif t == "MONTH_RESET":
            self._perform_month_reset()
        elif t == "SWITCH":
            if state.get("global_state") == GS_BREAKER or state.get("breaker_latched"):
                self._notify("切换异常", "当前处于全局保护停机，请先发送 /resume 恢复服务。")
            else:
                self._start_transition(to=it.get("account"), reason="manual")
        elif t == "RESUME":
            if state.get("global_state") == GS_BREAKER:
                to = self._select_target(self.store.get_runtimes())
                if to is None:
                    if self._wait_for_cooled_recovery(state):
                        return
                    self._notify(
                        "切换异常",
                        "无法恢复服务：当前没有同时满足流量、运行时长、账单保护和账号状态要求的节点。",
                    )
                else:
                    self._start_transition(to=to, reason="resume", origin_state=GS_BREAKER)
            else:
                self._notify(
                    "切换异常",
                    "当前系统并未处于全局保护停机状态，无需执行恢复。",
                )
        elif t == "TRAFFIC":
            account = it.get("account")
            traffic = self.store.latest_traffic(self.cfg.th.traffic_stale_sec)
            if (state.get("global_state") != GS_BREAKER
                    and account == state.get("duty_account")
                    and account is not None
                    and self._traffic_exceeded(account, traffic)):
                self._start_transition(reason="traffic")
        elif t == "SPOT_WARN":
            account = it.get("account")
            ob = obs.get(account)
            if (state.get("global_state") != GS_BREAKER
                    and account == state.get("duty_account")
                    and ob is not None and ob.obs == OBS_RUNNING):
                self._start_spot_handover(account, obs)

    def _start_spot_handover(self, source, obs, exclude=()):
        """Prefer another eligible instance, retaining a running source if none exists."""
        running = source in obs and obs[source].obs == OBS_RUNNING
        blocked = set(exclude) | ({source} if running else set())
        candidates = [a for a, ob in obs.items()
                      if a not in blocked and ob.obs != OBS_NOT_FOUND
                      and not (ob.lock_recycling and ob.obs in (OBS_RUNNING, OBS_STARTING))]
        self._last_obs = dict(obs)
        runtimes = self.store.get_runtimes()
        target = self._select_target(runtimes, accounts=candidates)
        if target is None and not running:
            # A stopped/preempted instance remains eligible for a later fresh start.
            target = self._select_target(runtimes, accounts=[a for a, ob in obs.items()
                                         if ob.obs != OBS_NOT_FOUND])
        if target is not None:
            self._start_transition(from_=source if running else None, to=target, reason="spot_warn", obs=obs)
        elif running:
            self._notify_throttled("spot-no-alternative", self.cfg.th.alert_repeat_interval_sec,
                                   "抢占预警", "暂时没有其他可用节点，继续保留当前节点并重试。")

    def _handle_steady(self, obs: dict, state: dict) -> None:
        # 稳态维护 + 漂移纠偏(I2/I3) + STEADY 守卫触发（要求 3/5/6）
        duty = state.get("duty_account")
        # 重新分类，防御性处理 I1 被破坏
        running = [a for a, o in obs.items() if o.obs == OBS_RUNNING]
        if len(running) > 1:
            self._handle_degraded_multi(obs, state)
            return
        if len(running) == 0:
            self._handle_degraded_zero(obs, state)
            return
        if any(o.obs in (OBS_STARTING, OBS_STOPPING) for o in obs.values()):
            self._sync_accounts_obs(state, obs)
            self.sj.save(state)
            return
        if duty != running[0] or state.get("global_state") != GS_STEADY:
            duty = running[0]
            runtimes = self.store.get_runtimes()
            traffic = self.store.latest_traffic(self.cfg.th.traffic_stale_sec)
            if self._eligible(duty, runtimes, traffic):
                # T2 直接回读 Running；后续复用连续探测和标签回读。
                self._start_transition(from_=duty, to=duty, reason="adopt_running")
            elif self._quota_exceeded(duty, runtimes, traffic) or not self._healthy(duty):
                self._start_transition(from_=duty, reason="ineligible_running", obs=obs)
            else:
                self._notify_throttled("adopt-usage:" + duty, self.cfg.th.alert_repeat_interval_sec,
                                       "切换异常", "唯一运行节点缺少新鲜用量数据，等待确认当班资格。")
            return
        o = obs[duty]

        # 非当班账号纠偏：I2 普通停机重发 / I3 标签不符
        for a, ob in obs.items():
            if a == duty:
                continue
            if ob.obs == OBS_STOPPED_KM:
                retry_key = f"standby-stop:{a}"
                if time.time() >= self._cooldown.get(retry_key, 0):
                    try:
                        self.clients[a].stop_instance_stopcharging()
                    except SwitcherError as e:
                        LOGGER.warning("纠偏停机 %s: %s", a, e)
                    self._cooldown[retry_key] = (
                        time.time() + self.cfg.th.stop_retry_interval_sec
                    )
                self._notify_throttled(
                    f"standby-stop-mode:{a}",
                    self.cfg.th.alert_repeat_interval_sec,
                    "切换异常",
                    f"发现备用节点 {self._account_label(a)} 没有进入节省停机。\n"
                    "系统已重新提交节省停机请求。",
                )
            if ob.duty_on:
                try:
                    self.clients[a].set_duty(False)
                except SwitcherError as e:
                    LOGGER.warning("纠偏标签 %s: %s", a, e)

        # I3 当班 duty 标签
        if not o.duty_on:
            try:
                self.clients[duty].set_duty(True)
            except SwitcherError as e:
                LOGGER.warning("写入 duty 标签 %s: %s", duty, e)

        # EIP 未绑定 -> 告警（要求 6）
        if not o.eip_bound:
            self._notify_throttled(
                f"eip-unbound:{duty}",
                self.cfg.th.alert_repeat_interval_sec,
                "切换异常",
                f"节点 {self._account_label(duty)} 未检测到预期的公网 IP 绑定，请检查阿里云控制台。",
            )

        # STEADY 守卫：服务探测（要求 5）
        now = time.time()
        if self._probe_service(duty):
            self._probe_fails[duty] = 0
        else:
            self._probe_fails[duty] = self._probe_fails.get(duty, 0) + 1
            if self._probe_fails[duty] >= 3:
                self._notify_throttled(
                    f"service-down:{duty}",
                    self.cfg.th.alert_repeat_interval_sec,
                    "切换异常",
                    f"节点 {self._account_label(duty)} 连续 3 次无法建立服务连接。\n"
                    + (
                        "系统将尝试切换到其他可用节点。"
                        if self.cfg.th.auto_switch_on_service_down
                        else "自动故障切换当前未启用，请手动检查服务。"
                    ),
                )
                if self.cfg.th.auto_switch_on_service_down:
                    target = self._select_target(self.store.get_runtimes(),
                                                 accounts=[a for a in obs if a != duty])
                    if target is not None:
                        self._start_transition(from_=duty, to=target, reason="service_down")
                        return

        # 退避：避免触发后立刻重入（与 _abort 协同）
        cool = self._cooldown.get(duty, 0)
        if now < cool:
            self._sync_accounts_obs(state, obs)
            self.sj.save(state)
            return

        runtimes = self.store.get_runtimes()
        traffic = self.store.latest_traffic(self.cfg.th.traffic_stale_sec)
        reason = self._quota_reason(duty, runtimes, traffic)
        if reason:
            self._start_transition(from_=duty, reason=reason)
            return
        if duty not in traffic:
            # 跨月刚过 00:00 时，latest_traffic 只保留本月快照，可能导致前几分钟暂时为空；
            # 若最近一次上月快照本身仍在有效期内，异步触发一次后台单飞补刷（绝不阻塞控制锁/紧急熔断），
            # 并在跨月首轮窗口内抑制误报。
            should_alert = True
            now_dt = datetime.now(clock.APP_TZ)
            month = now_dt.strftime("%Y-%m")
            details = self.store.latest_traffic_details()
            prior = details.get(duty)
            if prior is not None:
                _prior_gb, prior_ts = prior
                prior_age = self._ts_age_sec(prior_ts, now_dt)
                if (
                    isinstance(prior_ts, str)
                    and prior_ts[:7] != month
                    and prior_age is not None
                    and -300 <= prior_age <= self.cfg.th.traffic_stale_sec
                ):
                    if now >= self._cooldown.get("_month_traffic_refresh", 0):
                        refresh_cd = max(60, min(300, self.cfg.th.traffic_interval_min * 60 // 2))
                        self._cooldown["_month_traffic_refresh"] = now + refresh_cd
                        self._trigger_background_traffic_refresh()
                    if self._is_in_rollover_grace(
                        now_dt, self.cfg.th.traffic_interval_min * 60 + 300
                    ):
                        should_alert = False
            if should_alert:
                self._notify_throttled(
                    f"traffic-stale:{duty}",
                    self.cfg.th.alert_repeat_interval_sec,
                    "切换异常",
                    f"节点 {self._account_label(duty)} 的流量数据已超过 "
                    f"{self._duration_label(self.cfg.th.traffic_stale_sec)} 没有更新。\n"
                    "系统不会把过期数据用于选择新节点，请检查 CDT 查询和本地日志。",
                )
        # 触发：抢占回收预警 / 实例丢失（要求 5）
        if o.lock_recycling:
            self._start_spot_handover(duty, obs)
            return

        self._sync_accounts_obs(state, obs)
        self.sj.save(state)

    def _handle_degraded_multi(self, obs: dict, state: dict) -> None:
        # 仅在合格的运行节点中按配置策略保留一台，其余进入 T4 停机。
        if any(o.obs in (OBS_STARTING, OBS_STOPPING) for o in obs.values()):
            return
        running = [a for a, o in obs.items() if o.obs == OBS_RUNNING]
        runtimes = self.store.get_runtimes()
        traffic = self.store.latest_traffic(self.cfg.th.traffic_stale_sec)
        cands = [a for a in running if self._eligible(a, runtimes, traffic)]
        if not cands:
            reasons = {self._quota_reason(a, runtimes, traffic) for a in running}
            if reasons and None not in reasons:
                to = self._select_target(runtimes)
                if to is None:
                    if self._select_target(runtimes, include_cooling=True) is None:
                        self._start_transition(breaker=True, reason="no_eligible", origin_state=GS_MULTI)
                else:
                    reason = next(iter(reasons)) if len(reasons) == 1 else "quota_multi"
                    self._start_transition(to=to, reason=reason, stop_list=running, origin_state=GS_MULTI)
            else:
                self._notify_throttled(
                    "multi-quota-unknown", self.cfg.th.alert_repeat_interval_sec, "切换异常",
                    "检测到多台在线，但没有足够的新鲜用量数据安全选机，等待流量查询恢复。",
                )
            return
        winner = self._pick_candidate(cands, runtimes)
        losers = [a for a in running if a != winner]
        self._start_transition(from_=winner, to=winner, reason="cleanup_multi", stop_list=losers, origin_state=GS_MULTI)

    def _wait_for_cooled_recovery(self, state: dict) -> bool:
        """保护解除时额度已恢复，所有可用目标仍处于临时冷却。"""
        if self._select_target(self.store.get_runtimes(), include_cooling=True) is None:
            return False
        state.update(global_state=GS_ZERO, breaker_latched=False, duty_account=None)
        self.sj.save(state)
        self._notify("临时调度", "符合额度要求的节点正在冷却，冷却结束后将自动恢复。")
        return True

    def _handle_degraded_zero(self, obs: dict, state: dict) -> None:
        # DEGRADED_ZERO：按 §3.2 选目标退避拉起（要求 6，设计 §8）
        if any(o.obs in (OBS_STARTING, OBS_STOPPING) for o in obs.values()):
            return
        if state.get("global_state") != GS_ZERO or state.get("duty_account") is not None:
            state.update(global_state=GS_ZERO, duty_account=None)
            self._sync_accounts_obs(state, obs)
            self.sj.save(state)
        now = time.time()
        if now < self._cooldown.get("_zero", 0):
            return
        runtimes = self.store.get_runtimes()
        present = [a for a, o in obs.items() if o.obs != OBS_NOT_FOUND]
        to = self._select_target(runtimes, accounts=present)
        if to is None:
            if self._select_target(runtimes, include_cooling=True, accounts=present) is not None:
                return  # 每次巡检重评，冷却到期即可恢复。
            self._cooldown["_zero"] = now + self.cfg.th.stop_retry_interval_sec
            self._notify_throttled(
                "no-eligible-zero",
                self.cfg.th.alert_repeat_interval_sec,
                "切换异常",
                "当前没有在线节点，也没有符合流量、运行时长、账单保护和账号状态要求的备用节点。\n"
                "系统将在稍后继续检查。",
            )
            return
        self._start_transition(from_=None, to=to, reason="degraded_zero", origin_state=GS_ZERO)

    # —— 内部：TRANSITION 流水线推进 ——

    def _advance_transition(self, tr: dict, obs: dict):
        if self._freeze_unknown(obs):
            return None
        # 推进一扇门；返回更新后的 state（含 transition），tick 负责落盘
        # v1 的 T4/T5/T6 分别是 DNS/停机/收尾。升级时安全迁移：旧 T4 已通过
        # 服务探测，可直接进入停机；旧 T5 仍须继续确认停机，绝不能误当成收尾。
        if tr.get("version", 1) < TRANSITION_VERSION:
            old_step = tr.get("step")
            tr["step"] = {"T4": STEP_T4, "T5": STEP_T4, "T6": STEP_T5}.get(old_step, old_step)
            tr["version"] = TRANSITION_VERSION
            meta = tr.setdefault("meta", {})
            for key in ("t4_retry", "dns_record_id", "target_eip"):
                meta.pop(key, None)
            LOGGER.info("迁移 v1 流水线游标: %s -> %s", old_step, tr.get("step"))
        state = self.sj.load()
        step = tr.get("step")
        target = tr.get("to")
        target_obs = obs.get(target)
        warnings = [it for it in self._pending if it.get("type") == "SPOT_WARN"
                    and it.get("account") == target]
        if warnings:
            self._pending = [it for it in self._pending if it not in warnings]
        if (not tr.get("breaker") and tr.get("meta", {}).get("reason") != "rollback"
                and target is not None and target != tr.get("from")
                and target_obs is not None and target_obs.obs in (OBS_RUNNING, OBS_STARTING)
                and (warnings or target_obs.lock_recycling)):
            # Persist the follow-up with the cleanup cursor; consume only after cleanup.
            state["spot_reselect"] = {"source": tr.get("from"), "target": target}
            return self._rollback(tr, state, f"目标节点 {self._account_label(target)} 收到抢占预警")
        if step == STEP_T1:
            return self._gate_t1(tr, obs, state)
        if step == STEP_T2:
            return self._gate_t2(tr, obs, state)
        if step == STEP_T3:
            return self._gate_t3(tr, obs, state)
        if step == STEP_T4:
            return self._gate_t4(tr, obs, state)
        if step == STEP_T5:
            return self._gate_t5(tr, obs, state)
        return self._abort_transition(tr, state, "遇到无法识别的切换步骤")

    def _missing_target(self, tr, obs, state):
        to = tr.get("to")
        if to is None or to not in obs or obs[to].obs != OBS_NOT_FOUND:
            return None
        frm = tr.get("from")
        source_obs = obs.get(frm)
        running = source_obs is not None and source_obs.obs == OBS_RUNNING
        retained = frm if running else None
        aborted = dict(tr, **{"from": retained})
        reason = f"节点 {self._account_label(to)} 已不存在"
        self._abort_transition(aborted, state, reason)
        meta = tr.get("meta", {})
        if meta.get("explicit_manual"):
            return self.sj.load()
        eligible_accounts = [a for a, o in obs.items() if o.obs != OBS_NOT_FOUND]
        # 已停或收到回收预警的原节点可以自救，但有其他可用节点时先选择其他节点。
        deprioritize = frm is not None and (not running or source_obs.lock_recycling
                                            or meta.get("reason") == "spot_warn")
        preferred = [a for a in eligible_accounts if not (deprioritize and a == frm)]
        runtimes = self.store.get_runtimes()
        replacement = self._select_target(runtimes, accounts=preferred)
        if replacement is None:
            replacement = self._select_target(runtimes, accounts=eligible_accounts)
        if replacement is not None:
            stop_list = [a for a in (tr.get("stop_list") or []) if a != replacement]
            if retained and retained != replacement and retained not in stop_list:
                stop_list.append(retained)
            self._start_transition(from_=retained, to=replacement, stop_list=stop_list,
                                   reason=meta.get("reason", "degraded_zero"), obs=obs,
                                   automatic=True)
        return self.sj.load()

    def _gate_t1(self, tr, obs, state):
        # T1 双门：运行时不超 Tmax 且最近 CDT 快照不超阈值且账号健康（要求 3）
        to = tr.get("to")
        if to is not None:
            runtimes = self.store.get_runtimes()
            traffic = self.store.latest_traffic(self.cfg.th.traffic_stale_sec)
            if not self._eligible(to, runtimes, traffic):
                LOGGER.warning(
                    "T1 目标校验失败 account=%s runtime=%ss traffic=%sGB",
                    to, runtimes.get(to, 0), traffic.get(to, "未知"),
                )
                return self._abort_transition(
                    tr,
                    state,
                    f"节点 {self._account_label(to)} 不满足流量、运行时长、账单保护或账号状态要求",
                )
            LOGGER.info(
                "T1 目标校验通过 account=%s runtime=%ss/%ss traffic=%.1fGB/%.1fGB",
                to, runtimes.get(to, 0), self.cfg.th.tmax_hours * 3600,
                traffic[to], self.cfg.th.traffic_threshold_gb,
            )
        if tr.get("stop_list") is None:
            # 目标机永不在停机列表（from==to 自救拉起场景）
            tr["stop_list"] = ([tr["from"]]
                               if (tr.get("from") and tr.get("from") != tr.get("to")) else [])
        tr["step"] = STEP_T2          # 进入 T2，超时由 started_at 推算
        return self._with_tr(state, tr)

    def _gate_t2(self, tr, obs, state):
        # T2 拉起目标：回读 Running；NoStock 退避，总超 start_timeout -> 告警转 STEADY(旧)/ZERO（要求 3）
        to = tr.get("to")
        if to is None:
            tr["step"] = STEP_T3
            return self._with_tr(state, tr)
        o = obs.get(to)
        if o is not None and o.obs == OBS_RUNNING:
            meta = tr.setdefault("meta", {})
            if to == tr.get("from") and not meta.get("t2_submitted") and not meta.get("t2_started"):
                meta["self_already_running"] = True
            meta.setdefault("t3_started_at", time.time())
            LOGGER.info("T2 目标实例已 Running account=%s，进入 T3 服务探测", to)
            tr["step"] = STEP_T3
            return self._with_tr(state, tr)
        meta = tr.setdefault("meta", {})
        now = time.time()
        # 在 T1 或未知态冻结期间还没试过启动，不消耗目标自己的启动窗口。
        if "t2_started_at" not in meta:
            already_attempted = (meta.get("t2_submitted") or meta.get("t2_started")
                                 or meta.get("t2_backoff_idx") or o and o.obs == OBS_STARTING)
            meta["t2_started_at"] = tr["started_at"] if already_attempted else now
        elapsed = now - meta["t2_started_at"]
        if elapsed > self.cfg.th.start_timeout_sec:
            timeout = self._duration_label(self.cfg.th.start_timeout_sec)
            self._backoff_target(to)
            reason = f"节点 {self._account_label(to)} 在 {timeout} 内未进入运行状态"
            if (meta.get("t2_submitted") or meta.get("t2_started")
                    or (o is not None and o.obs == OBS_STARTING)):
                return self._rollback(tr, state, reason)
            return self._abort_transition(tr, state, reason)
        if o is not None and o.obs == OBS_STARTING:
            LOGGER.info(
                "T2 等待目标实例 Running account=%s status=%s elapsed=%.1fs/%.1fs",
                to, o.obs, elapsed, self.cfg.th.start_timeout_sec,
            )
            return self._with_tr(state, tr)   # 等待轮询
        if o is None or o.obs == OBS_UNKNOWN:
            LOGGER.info(
                "T2 暂时无法确认目标实例状态 account=%s elapsed=%.1fs/%.1fs",
                to, elapsed, self.cfg.th.start_timeout_sec,
            )
            return self._with_tr(state, tr)
        # NoStock 退避未到期不重发（否则退避序列形同虚设，每 tick 重复告警）
        if now < meta.get("next_retry_at", 0):
            LOGGER.info(
                "T2 等待重试 account=%s remaining=%.1fs",
                to, meta["next_retry_at"] - now,
            )
            return self._with_tr(state, tr)
        # 发出 StartInstance（幂等：Running/Starting 直接返回）
        pending_start = bool(meta.get("t2_submitted") or meta.get("t2_started") or meta.get("t2_ambiguous"))
        # 先持久化请求可能发出的事实，崩溃恢复时必须完成清理。
        meta["t2_submitted"] = True
        self.sj.save(self._with_tr(state, tr))
        try:
            LOGGER.info(
                "T2 调用 StartInstance account=%s observed=%s elapsed=%.1fs",
                to, o.obs if o is not None else "NO_OBSERVATION", elapsed,
            )
            self.clients[to].start_instance()
            meta["t2_started"] = True
            LOGGER.info("T2 StartInstance 请求已提交 account=%s", to)
        except NoStockError:
            # 首次明确无库存且观测为停止，尚无可能在途的启动请求。
            if not pending_start:
                meta["t2_submitted"] = False
                if not meta.get("explicit_manual") and o.obs in (OBS_STOPPED_SC, OBS_STOPPED_KM):
                    self._backoff_target(to)
                    self._abort_transition(tr, state, f"节点 {self._account_label(to)} 暂时没有可用库存")
                    if meta.get("reason") == "spot_warn":
                        self._start_spot_handover(tr.get("from"), obs, exclude={to})
                    else:
                        source = tr.get("from")
                        candidates = [a for a, ob in obs.items() if a != to
                                      and ob.obs != OBS_NOT_FOUND
                                      and not (a == source and ob.obs == OBS_RUNNING)]
                        next_to = self._select_target(self.store.get_runtimes(), accounts=candidates)
                        if next_to is not None:
                            pending_stops = tr.get("stop_list")
                            stop_list = (
                                [a for a in pending_stops if a != next_to]
                                if pending_stops is not None else None
                            )
                            self._start_transition(
                                from_=source, to=next_to, stop_list=stop_list,
                                reason=meta.get("reason", "degraded_zero"), obs=obs, automatic=True,
                            )
                    return self.sj.load()
            idx = meta.get("t2_backoff_idx", 0)
            backs = self.cfg.th.nostock_backoff_sec
            wait = backs[min(idx, len(backs) - 1)]
            meta["t2_backoff_idx"] = idx + 1
            meta["next_retry_at"] = time.time() + wait
            self._notify(
                "切换异常",
                f"节点 {self._account_label(to)} 暂时没有可用库存。\n"
                f"系统将在 {self._duration_label(wait)} 后重试。",
            )
        except ArrearsError:
            self._arrears.add(to)
            return self._abort_transition(
                tr, state, f"节点 {self._account_label(to)} 所属账号可能欠费"
            )
        except CloudAPIError as e:
            meta["t2_ambiguous"] = True
            LOGGER.warning("T2 start %s 云API错误: %s", to, e)
        return self._with_tr(state, tr)

    @staticmethod
    def _enter_t4(tr, now):
        tr["step"] = STEP_T4
        meta = tr.setdefault("meta", {})
        meta["t4_started_at"] = now
        meta.pop("last_alarm", None)

    def _gate_t3(self, tr, obs, state):
        # T3 服务探测：连续 probe_required_success 次成功；超时回滚（要求 3）
        to = tr.get("to")
        if to is None:
            self._enter_t4(tr, time.time())
            return self._with_tr(state, tr)
        meta = tr.setdefault("meta", {})
        now = time.time()
        t3_started_at = meta.setdefault("t3_started_at", now)
        elapsed = now - t3_started_at
        if elapsed > self.cfg.th.probe_timeout_sec:
            cfg = self.cfg.accounts[to]
            LOGGER.warning(
                "T3 服务探测超时 account=%s endpoint=%s:%s elapsed=%.1fs/%.1fs",
                to, cfg.eip, cfg.service_port, elapsed, self.cfg.th.probe_timeout_sec,
            )
            self._backoff_target(to)
            return self._rollback(
                tr,
                state,
                f"节点 {self._account_label(to)} 已启动，但服务端口在 "
                f"{self._duration_label(self.cfg.th.probe_timeout_sec)} 内始终未通过连续可用性检查",
            )
        if now - meta.get("t3_last", 0) < self.cfg.th.probe_interval_sec:
            return self._with_tr(state, tr)   # 控制探测频率，跨 tick 等待
        meta["t3_last"] = now
        target_obs = obs.get(to)
        ok = (target_obs is not None and target_obs.obs == OBS_RUNNING
              and target_obs.eip_bound and self._probe_service(to))
        if ok:
            meta["t3_success"] = meta.get("t3_success", 0) + 1
            if meta["t3_success"] >= self.cfg.th.probe_required_success:
                self._enter_t4(tr, now)
        else:
            meta["t3_success"] = 0
        cfg = self.cfg.accounts[to]
        LOGGER.info(
            "T3 TCP 探测 account=%s endpoint=%s:%s result=%s consecutive=%s/%s "
            "elapsed=%.1fs/%.1fs",
            to, cfg.eip, cfg.service_port, "成功" if ok else "失败",
            meta["t3_success"], self.cfg.th.probe_required_success,
            elapsed, self.cfg.th.probe_timeout_sec,
        )
        return self._with_tr(state, tr)

    def _gate_t4(self, tr, obs, state):
        # T4 旧机节省停机。只有 T3 连续探测目标服务成功后才会到达这里。
        # 确认失败持续重发 + 升级告警，NOT_FOUND 视为满足。
        meta = tr.setdefault("meta", {})
        if self._freeze_unknown(obs):
            return self._with_tr(state, tr)
        stop_list = tr.get("stop_list") or []
        stop_done = meta.setdefault("stop_done", {})
        stop_retry_at = meta.setdefault("stop_retry_at", {})
        if not isinstance(stop_retry_at, dict):
            stop_retry_at = {}  # 防御旧/损坏游标
            meta["stop_retry_at"] = stop_retry_at
        now = time.time()
        # Legacy cursors have no T4 entry time: begin a fresh confirmation window.
        if "t4_started_at" not in meta:
            meta["t4_started_at"] = now
            meta.pop("last_alarm", None)
        t4_started_at = meta["t4_started_at"]
        all_done = True
        for acc in stop_list:
            o = obs.get(acc)
            # 每轮重新推导，持久化标记只能记录进度，不能替代当前云侧状态。
            stop_done[acc] = False
            if o is not None and o.obs == OBS_STOPPED_SC:
                stop_done[acc] = True
                LOGGER.info("T4 停机确认完成 account=%s status=%s", acc, o.obs)
                continue
            if o is not None and o.obs == OBS_NOT_FOUND:
                stop_done[acc] = True
                if acc not in meta.setdefault("not_found", []):
                    meta["not_found"].append(acc)
                LOGGER.info("T4 目标已不存在，视为停机完成 account=%s", acc)
                continue
            # 每次实际发送停机前复核目标；熔断没有目标，允许停止所有已确认实例。
            if (now >= stop_retry_at.get(acc, 0) and tr.get("to") is not None
                    and meta.get("reason") != "rollback"):
                to = tr["to"]
                if acc == to:
                    raise ValueError("停机列表包含目标实例，拒绝执行")
                target_obs = self._observe_one(to)
                current = dict(obs)
                current[to] = target_obs
                if self._freeze_unknown(current):
                    return self._with_tr(state, tr)
                if not (target_obs.obs == OBS_RUNNING and target_obs.eip_bound
                        and self._probe_service(to)):
                    # 保留旧机，重新从连续服务检查开始，超时后走已有回滚路径。
                    tr["step"] = STEP_T3
                    meta["t3_started_at"] = now
                    meta["t3_success"] = 0
                    meta["t3_last"] = 0
                    self._notify_throttled(
                        f"pre-stop-unavailable:{to}", self.cfg.th.alert_repeat_interval_sec,
                        "切换异常", "停机前复核发现目标节点不可用，已暂停停止原节点，重新检查服务。",
                    )
                    return self._with_tr(state, tr)
            if o is not None and o.obs == OBS_STOPPED_KM:
                if now >= stop_retry_at.get(acc, 0):
                    try:
                        LOGGER.info("T4 检测到普通停机，重发 StopCharging account=%s", acc)
                        self.clients[acc].stop_instance_stopcharging()   # 重发 StopCharging
                    except SwitcherError as e:
                        LOGGER.warning("T4 重发停机 %s: %s", acc, e)
                    stop_retry_at[acc] = now + self.cfg.th.stop_retry_interval_sec
                all_done = False
                continue
            # RUNNING/STARTING/STOPPING -> 未确认，节流重发
            if now >= stop_retry_at.get(acc, 0):
                try:
                    LOGGER.info(
                        "T4 调用 StopInstance(StopCharging) account=%s observed=%s",
                        acc, o.obs if o is not None else "NO_OBSERVATION",
                    )
                    self.clients[acc].stop_instance_stopcharging()
                except SwitcherError as e:
                    LOGGER.warning("T4 停机 %s: %s", acc, e)
                stop_retry_at[acc] = now + self.cfg.th.stop_retry_interval_sec
            all_done = False
        # 升级告警（持续重试，绝不静默放过，设计原则 4）
        # 过渡期旧机未停属正常：仅确实仍有 RUNNING 未停机时才标 MULTI；告警按周期节流
        if not all_done:
            pending = [a for a in stop_list if not stop_done.get(a)]
            ns = self._with_tr(state, tr)
            still_running = [a for a in pending
                             if obs.get(a) is not None and obs[a].obs == OBS_RUNNING]
            if still_running:
                ns["global_state"] = GS_MULTI   # 双在线，标记 MULTI 直到确认
            la = meta.get("last_alarm")
            due = (t4_started_at + self.cfg.th.stop_timeout_sec if la is None
                   else la + self.cfg.th.stop_alarm_interval_sec)
            if now >= due:
                meta["last_alarm"] = now
                self._notify(
                    "切换异常",
                    "以下原节点尚未确认进入节省停机：\n"
                    + "\n".join(f"• {self._account_label(a)}" for a in pending)
                    + "\n系统会继续重试，请留意可能产生的费用。",
                )
            return ns
        tr["step"] = STEP_T5
        LOGGER.info("T4 全部旧实例已确认节省停机，进入 T5 stop_list=%s", stop_list)
        return self._with_tr(state, tr)

    def _gate_t5(self, tr, obs, state):
        # T5 收尾：写 duty 标签 -> 落盘 -> 发通知
        if self._freeze_unknown(obs):
            return self._with_tr(state, tr)
        to = tr.get("to")
        meta = tr.setdefault("meta", {})
        tag_done = meta.setdefault("tag_done", {})
        tag_retry_at = meta.setdefault("tag_retry_at", {})
        if not isinstance(tag_done, dict):
            tag_done = {}
            meta["tag_done"] = tag_done
        if not isinstance(tag_retry_at, dict):
            tag_retry_at = {}
            meta["tag_retry_at"] = tag_retry_at
        now = time.time()
        retry_interval = max(10, self.cfg.th.probe_interval_sec)

        # T3 与 T5 之间目标仍可能被回收；旧机此时已经确认停机，不能伪装成 STEADY。
        if to is not None:
            target_obs = obs.get(to)
            if target_obs is not None and target_obs.obs not in (
                    OBS_RUNNING, OBS_STARTING, OBS_UNKNOWN):
                ns = dict(state)
                ns["global_state"] = GS_ZERO
                ns["duty_account"] = None
                ns["transition"] = None
                self._sync_accounts_obs(ns, obs)
                self.sj.save(ns)
                self._notify(
                    "切换异常",
                    f"节点 {self._account_label(to)} 在收尾前已不再运行。\n"
                    "系统不会宣布切换成功，下一轮将重新选择可用节点。",
                )
                return ns

        # 停机纠偏不能排在标签成功之后；尤其熔断中标签失败时，OOS 仍可能拉起旧机。
        if self._return_to_stop_confirmation(tr, obs):
            return self._with_tr(state, tr)

        # duty 是 OOS 看门狗的控制接口，必须逐台回读一致后才能宣布完成。
        for account in self.cfg.accounts:
            tag_done[account] = False
            desired = to is not None and account == to
            observed = obs.get(account)
            if observed is not None and observed.obs == OBS_NOT_FOUND:
                # 非目标实例已回收，等同于不再携带有效 duty 标签。
                tag_done[account] = not desired
                continue
            if observed is None or observed.obs == OBS_UNKNOWN or (
                    desired and observed.obs == OBS_STARTING):
                self._notify_throttled(
                    f"t5-observation-unknown:{account}",
                    self.cfg.th.alert_repeat_interval_sec,
                    "切换异常",
                    f"暂时无法确认节点 {self._account_label(account)} 的标签状态。\n"
                    "系统会等待观测恢复，确认前不会宣布切换完成。",
                )
                continue
            if (observed is not None and observed.obs != OBS_UNKNOWN
                    and observed.duty_on == desired):
                tag_done[account] = True
                continue
            if now < tag_retry_at.get(account, 0):
                continue
            try:
                LOGGER.info("T5 写入 duty 标签 account=%s desired=%s", account, desired)
                self.clients[account].set_duty(desired)
                confirmed = self._observe_one(account)
                if confirmed.obs == OBS_UNKNOWN:
                    tag_retry_at[account] = now + retry_interval
                    current = dict(obs)
                    current[account] = confirmed
                    self._freeze_unknown(current)
                    return self._with_tr(state, tr)
                if confirmed.obs == OBS_STARTING:
                    raise CloudAPIError("标签回读时实例状态暂不可确认")
                if desired and confirmed.obs != OBS_RUNNING:
                    ns = dict(state)
                    ns["global_state"] = GS_ZERO
                    ns["duty_account"] = None
                    ns["transition"] = None
                    updated_obs = dict(obs)
                    updated_obs[account] = confirmed
                    self._sync_accounts_obs(ns, updated_obs)
                    self.sj.save(ns)
                    self._notify(
                        "切换异常",
                        f"节点 {self._account_label(account)} 在标签确认时已不再运行。\n"
                        "系统不会宣布切换成功，下一轮将重新选择可用节点。",
                    )
                    return ns
                if (confirmed.obs == OBS_NOT_FOUND and not desired) or confirmed.duty_on == desired:
                    tag_done[account] = True
                    LOGGER.info("T5 duty 标签确认完成 account=%s desired=%s", account, desired)
                    continue
                LOGGER.warning("T5 %s duty 标签回读不一致 desired=%s", account, desired)
            except SwitcherError as e:
                LOGGER.warning("T5 标签写入或回读失败 %s: %s", account, e)
            tag_retry_at[account] = now + retry_interval
            self._notify_throttled(
                f"duty-tag-mismatch:{account}",
                self.cfg.th.alert_repeat_interval_sec,
                "切换异常",
                f"节点 {self._account_label(account)} 的当班标签尚未确认更新。\n"
                f"系统会在 {self._duration_label(retry_interval)} 后重试，"
                "确认前不会宣布切换完成。",
            )

        if not all(tag_done.get(a) for a in self.cfg.accounts):
            return self._with_tr(state, tr)
        # 写标签后再全量读取：OOS/人工操作可能让旧机重新在线或让标签再次漂移。
        final_obs = self._observe_all()
        if self._freeze_unknown(final_obs):
            return self._with_tr(state, tr)
        if self._return_to_stop_confirmation(tr, final_obs):
            return self._with_tr(state, tr)
        if to is not None:
            if final_obs[to].obs in (OBS_STOPPED_SC, OBS_STOPPED_KM, OBS_STOPPING, OBS_NOT_FOUND):
                ns = dict(state)
                ns.update(global_state=GS_ZERO, duty_account=None, transition=None)
                self._sync_accounts_obs(ns, final_obs)
                self.sj.save(ns)
                self._notify("切换异常", "目标节点在最终核验时已停止，系统将重新选择可用节点。")
                return ns
            if final_obs[to].obs != OBS_RUNNING or (meta.get("reason") != "rollback"
                    and not (final_obs[to].eip_bound and self._probe_service(to))):
                return self._with_tr(state, tr)
        for a, ob in final_obs.items():
            tag_done[a] = (ob.obs == OBS_NOT_FOUND and a != to) or ob.duty_on == (a == to)
        if not all(tag_done.values()):
            return self._with_tr(state, tr)
        obs = final_obs
        if tr.get("breaker"):
            ns = dict(state)
            ns["global_state"] = GS_BREAKER
            ns["duty_account"] = None
            ns["transition"] = None
            self._sync_accounts_obs(ns, obs)
            self.sj.save(ns)
            self._notify(
                "全局熔断",
                "所有实例均已确认进入节省停机状态。\n"
                "当前不会自动恢复服务，发送 /resume 可重新启动。",
            )
            return ns
        ns = dict(state)
        ns["global_state"] = GS_STEADY if to is not None else GS_ZERO
        ns["duty_account"] = to
        ns["transition"] = None
        if (to is not None and (to != tr.get("from") or meta.get("t2_started"))
                and meta.get("reason") not in ("rollback", "cleanup_multi")):
            self._target_backoff.pop(to, None)
        self._sync_accounts_obs(ns, obs)
        self.sj.save(ns)
        LOGGER.info(
            "T5 流水线完成 from=%s to=%s reason=%s",
            tr.get("from"), to, meta.get("reason"),
        )
        if meta.get("reason") == "rollback":
            self._notify("切换异常", "失败目标已确认停止，系统将继续检查可用节点。")
            return ns
        if meta.get("reason") == "adopt_running":
            self._notify("调度完成", f"已接管在线节点 {self._account_label(to)}，服务和当班标签均已确认。")
            return ns
        self._notify(
            "调度完成",
            f"当前节点：{self._account_label(to)}\n"
            f"原节点：{self._account_label(tr.get('from'))} · 原因：{self._reason_label(meta.get('reason'))}\n"
            "目标服务已确认可用，原节点已确认节省停机。",
        )
        return ns

    def _return_to_stop_confirmation(self, tr: dict, obs: dict) -> bool:
        to = tr.get("to")
        if all(ob.obs in (OBS_STOPPED_SC, OBS_NOT_FOUND)
               for a, ob in obs.items() if a != to):
            return False
        self._enter_t4(tr, time.time())
        tr["stop_list"] = [a for a in self.cfg.accounts if a != to]
        meta = tr.setdefault("meta", {})
        meta.update(stop_done={}, stop_retry_at={}, tag_done={})
        LOGGER.warning("T5 发现非目标实例未保持节省停机，返回 T4 重新确认")
        return True

    def _abort_transition(self, tr, state, reason):
        # 流水线中止：有旧机则留在旧机（STEADY），无旧机则 DEGRADED_ZERO（要求 3/7）
        frm = tr.get("from")
        ns = dict(state)
        if frm is not None:
            ns["global_state"] = GS_STEADY
            ns["duty_account"] = frm
            ns["transition"] = None
            self._cooldown[frm] = time.time() + self.cfg.th.stop_retry_interval_sec
            self.sj.save(ns)
            self._notify(
                "切换异常",
                "本次切换未完成。\n"
                f"继续使用：{self._account_label(frm)}\n"
                f"原因：{reason}",
            )
        else:
            ns["global_state"] = GS_ZERO
            ns["duty_account"] = None
            ns["transition"] = None
            self.sj.save(ns)
            self._notify(
                "切换异常",
                "本次切换未完成，当前没有在线节点。\n"
                f"原因：{reason}",
            )
        return ns

    def _rollback(self, tr, state, reason):
        # T2/T3 失败可安全回滚：停新机、留旧机。转 cleanup 流水线确认新机已停。
        to = tr.get("to")
        frm = tr.get("from")
        if to is not None:
            if to == frm and tr.get("meta", {}).get("self_already_running"):
                return self._abort_transition(tr, state, reason)
            # 如果目标也是原节点，它未通过启动检查，回滚后不能继续将其视为在线。
            if to == frm:
                frm = None
            prev_origin = tr.get("meta", {}).get("origin_state") if isinstance(tr.get("meta"), dict) else None
            new_tr = {
                "version": TRANSITION_VERSION,
                "from": frm, "to": frm, "step": STEP_T4,
                "started_at": time.time(),
                "attempts": {}, "breaker": False,
                "deadline": time.time() + self.cfg.th.stop_timeout_sec,
                "stop_list": [to],          # 顶层单一事实源（T4 直读；rollback 流水线不过 T1）
                "meta": {
                    "reason": "rollback",
                    "origin_state": prev_origin if prev_origin in (GS_STEADY, GS_ZERO, GS_MULTI, GS_BREAKER) else GS_STEADY,
                    "stop_done": {},
                    "t4_started_at": time.time(),
                },
            }
            ns = self._with_tr(state, new_tr)
            self.sj.save(ns)
            try:
                self.clients[to].stop_instance_stopcharging()
            except SwitcherError as e:
                LOGGER.warning("回滚停新机 %s: %s", to, e)
            self._notify(
                "切换异常",
                "目标节点未通过可用性检查，已启动安全回滚。\n"
                f"停止目标：{self._account_label(to)}\n"
                f"继续使用：{self._account_label(frm)}\n"
                f"原因：{reason}",
            )
            return ns
        return self._abort_transition(tr, state, reason)   # 目标即旧机或无旧机

    # —— 内部：目标选择 / 启动 / 探测 / 通知 ——

    @staticmethod
    def _ts_age_sec(ts: Optional[str], now_dt: datetime) -> Optional[float]:
        if not isinstance(ts, str) or not ts:
            return None
        try:
            dt = datetime.fromisoformat(ts.replace("Z", "+00:00"))
        except ValueError:
            return None
        if dt.tzinfo is not None:
            dt_naive = dt.astimezone(clock.APP_TZ).replace(tzinfo=None)
        else:
            dt_naive = dt
        return (now_dt.astimezone(clock.APP_TZ).replace(tzinfo=None) - dt_naive).total_seconds()

    @staticmethod
    def _is_in_rollover_grace(now_dt: datetime, grace_sec: float) -> bool:
        local = now_dt.astimezone(clock.APP_TZ)
        if local.day != 1:
            return False
        month_start = local.replace(hour=0, minute=0, second=0, microsecond=0)
        return (local - month_start).total_seconds() < grace_sec

    @staticmethod
    def _fmt_short_ts(ts: Optional[str], now_dt: datetime) -> Optional[str]:
        if not isinstance(ts, str) or not ts:
            return None
        raw = ts.strip()
        if raw.endswith(" UTC+8"):
            raw = raw[:-6].replace(" ", "T")
        try:
            dt = datetime.fromisoformat(raw.replace("Z", "+00:00"))
        except ValueError:
            return None
        local_dt = dt.astimezone(clock.APP_TZ) if dt.tzinfo is not None else dt.replace(tzinfo=clock.APP_TZ)
        local_now = now_dt.astimezone(clock.APP_TZ)
        if local_dt.date() == local_now.date():
            return local_dt.strftime("%H:%M")
        return local_dt.strftime("%m-%d %H:%M")

    @staticmethod
    def _fmt_usd(amount: Decimal) -> str:
        return f"${amount:f}"

    def _rt_error_for_display(
        self, name: str, obs_state: Optional[str], rt_st: Optional[RealtimeTrafficState]
    ) -> Optional[str]:
        if rt_st is None or not rt_st.error:
            return None
        if rt_st.error == KOMARI_MISSING_ERROR and self._recent_stop_charging(name):
            return None
        if rt_st.error == KOMARI_OFFLINE_ERROR:
            if obs_state == OBS_RUNNING:
                return "Komari 未上报（节点运行中但 Agent 离线）"
            return None
        return rt_st.error

    def _bill_unknown_reason(
        self, snapshot: Optional[BillBudgetSnapshot], now_dt: datetime
    ) -> Optional[str]:
        """返回需通知的账单未知原因。

        仅在以下正常月初窗口静默，其余情况必须告警：
        1. 每月 1 日首个刷新周期内尚无新月快照（snapshot is None）；
        2. 每月 1 日全天（固定截止到 2 日 00:00）且本月尚未出现过任何有效账单金额/高水位，
           同时最近一次尝试新鲜且返回标准空账单（EMPTY_BILL_ERROR）。
        若本月已出现过有效账单后再次返回空列表，或跨过 1 日仍持续空账单，均视为异常并告警。
        """
        if snapshot is None:
            grace_sec = self.cfg.billing.refresh_interval_min * 60 + 300
            if self._is_in_rollover_grace(now_dt, grace_sec):
                return None
            return "暂无有效账单快照"
        if snapshot.error == billing.EMPTY_BILL_ERROR:
            had_valid_bill = (
                snapshot.amount is not None
                or snapshot.highwater is not None
                or snapshot.queried_at is not None
            )
            if had_valid_bill:
                return snapshot.error
            age = self._ts_age_sec(snapshot.attempted_at, now_dt)
            if age is None or not -300 <= age <= self.cfg.billing.stale_sec:
                return "账单查询快照已过期"
            if now_dt.astimezone(clock.APP_TZ).day == 1:
                return None
            return snapshot.error
        if snapshot.error:
            return snapshot.error
        return "账单快照已过期"

    def _bill_guard_enabled(self) -> bool:
        return self.cfg.billing.enabled and self.cfg.billing.threshold_usd is not None

    def _eval_bill_budget_status(
        self, snapshot: Optional[BillBudgetSnapshot]
    ) -> tuple[str, Optional[BillBudgetSnapshot]]:
        if not self._bill_guard_enabled():
            return "disabled", None
        if snapshot is None:
            return "unknown", None
        if snapshot.highwater is not None and snapshot.highwater >= self.cfg.billing.threshold_usd:
            return "exceeded", snapshot
        if snapshot.error or snapshot.amount is None or snapshot.queried_at is None:
            return "unknown", snapshot
        try:
            age = (datetime.now(clock.APP_TZ).replace(tzinfo=None)
                   - datetime.fromisoformat(snapshot.queried_at).replace(tzinfo=None)).total_seconds()
        except (TypeError, ValueError):
            return "unknown", snapshot
        if not -300 <= age <= self.cfg.billing.stale_sec:
            return "unknown", snapshot
        return "ok", snapshot

    def _bill_budget_status(self, account: str) -> tuple[str, Optional[BillBudgetSnapshot]]:
        """控制路径只读 SQLite，不等待网络查询锁。已知超额不因过期或失败失效。"""
        if not self._bill_guard_enabled():
            return "disabled", None
        return self._eval_bill_budget_status(self.store.get_bill_budget(account))

    def _bill_exceeded(self, account: str) -> bool:
        return self._bill_budget_status(account)[0] == "exceeded"

    def _bill_budget_text(self, account: str) -> str:
        status, snapshot = self._bill_budget_status(account)
        if status == "disabled":
            return "   账单停机保护：未启用"
        limit = self.cfg.billing.threshold_usd
        if status == "unknown":
            detail = snapshot.error if snapshot and snapshot.error else "暂无有效快照或数据已过期"
            old = (f"；上次 USD {snapshot.amount:f}（{snapshot.queried_at}）"
                   if snapshot and snapshot.amount is not None else "")
            return f"   账单保护：金额未知 / USD {limit:f}；{detail}{old}；沿用流量和时长规则"
        if status == "exceeded":
            return (f"   账单保护：本月最高已知 USD {snapshot.highwater:f} / USD {limit:f}；"
                    "已触发，本月禁止自动或手动选入")
        return (f"   账单保护：USD {snapshot.amount:f} / USD {limit:f}；"
                f"查询于 {snapshot.queried_at}（非实时费用）")

    def _bill_budget_alerts(self) -> None:
        if not self._bill_guard_enabled():
            return
        now_dt = datetime.now(clock.APP_TZ)
        month = clock.current_month()
        snapshots = self.store.get_all_bill_budgets(month)
        alertable_unknown: list[tuple[str, str]] = []
        for account in self.cfg.accounts:
            status, snapshot = self._eval_bill_budget_status(snapshots.get(account))
            if status == "exceeded":
                if self.store.claim_bill_budget_alert(account, month):
                    limit = self.cfg.billing.threshold_usd
                    highwater = snapshot.highwater if snapshot and snapshot.highwater is not None else limit
                    self._notify(
                        "切换异常",
                        f"节点：{self._account_label(account)}\n"
                        f"本月账单已超限（最高 {self._fmt_usd(highwater)} / {self._fmt_usd(limit)}），本月禁止选入。\n"
                        "当班节点将按现有流程切换，无候选时执行保护停机。\n"
                        "本账号本月超额仅通知一次，后续状态请查看 /check。",
                    )
            elif status == "unknown":
                reason = self._bill_unknown_reason(snapshot, now_dt)
                if reason is not None:
                    alertable_unknown.append((account, reason))
        if alertable_unknown:
            failing_set = frozenset(acc for acc, _ in alertable_unknown)
            if len(alertable_unknown) == 1:
                acc, reason = alertable_unknown[0]
                text = (
                    f"账单查询异常\n"
                    f"节点：{self._account_label(acc)}\n"
                    f"原因：{reason}\n"
                    "暂沿用流量与时长规则，不会仅因账单未知停止当班节点。"
                )
            else:
                nodes = "、".join(self._account_label(acc) for acc, _ in alertable_unknown)
                reasons = "；".join(dict.fromkeys(r for _, r in alertable_unknown))
                text = (
                    f"账单查询异常（{len(alertable_unknown)} 个节点）\n"
                    f"节点：{nodes}\n"
                    f"原因：{reasons}\n"
                    "暂沿用流量与时长规则，不会仅因账单未知停止当班节点。"
                )
            expanded = bool(failing_set - self._bill_unknown_last_accounts)
            if expanded and self._bill_unknown_last_accounts:
                self._notification_last["bill-budget:unknown"] = time.time()
                self._notify("切换异常", text)
                self._bill_unknown_last_accounts = failing_set
            elif self._notify_throttled(
                "bill-budget:unknown",
                self.cfg.th.alert_repeat_interval_sec,
                "切换异常",
                text,
            ):
                self._bill_unknown_last_accounts = failing_set
        else:
            self._bill_unknown_last_accounts = frozenset()
            self._notification_last.pop("bill-budget:unknown", None)

    def _pick_candidate(self, candidates: list[str], runtimes: dict) -> Optional[str]:
        """只对已筛选的候选择优；完全相同时保持原候选顺序。"""
        if not candidates:
            return None
        if self.cfg.scheduling.strategy == "priority":
            return min(candidates, key=lambda a: (
                self.cfg.accounts[a].priority, runtimes.get(a, 0)))
        return min(candidates, key=lambda a: runtimes.get(a, 0))

    def _select_target(self, runtimes: dict, include_cooling: bool = False,
                       accounts=None) -> Optional[str]:
        # 先按原资格条件筛选，再应用候选选择策略。
        traffic = self.store.latest_traffic(self.cfg.th.traffic_stale_sec)
        now = time.time()
        eligible = [a for a in (self.cfg.accounts if accounts is None else accounts)
                    if (a not in self._last_obs or self._last_obs[a].obs != OBS_NOT_FOUND)
                    and self._eligible(a, runtimes, traffic)
                    and (include_cooling or now >= self._target_backoff.get(a, (0, 0))[1])]
        return self._pick_candidate(eligible, runtimes)

    def _backoff_target(self, account: str) -> None:
        count = self._target_backoff.get(account, (0, 0))[0] + 1
        delay = (900, 1800, 3600)[min(count - 1, 2)]
        self._target_backoff[account] = (count, time.time() + delay)
        LOGGER.warning("目标 %s 失败，冷却 %s 秒 (第 %s 次)", account, delay, count)

    def _eligible(self, a: str, runtimes: dict, traffic: dict) -> bool:
        tmax = self.cfg.th.tmax_hours * 3600
        return (runtimes.get(a, 0) < tmax
                and a in traffic
                and not self._traffic_exceeded(a, traffic)
                and self._healthy(a)
                and not self._bill_exceeded(a))

    def _healthy(self, a: str) -> bool:
        # 欠费账号移出 eligible（ArrearsError 标记，月重置清空）
        return a not in self._arrears

    def _current_duty(self) -> Optional[str]:
        return self.sj.load().get("duty_account")

    def _account_label(self, account: Optional[str]) -> str:
        """TG 优先使用配置友好名，方括号保留 /switch 和 /bill 的账号键。"""
        if account is None:
            return "无"
        ac = self.cfg.accounts.get(account)
        friendly = billing.display(
            (ac.instance_name if ac else "") or self._instance_names.get(account) or account
        )
        key = billing.display(account)
        return f"{friendly} [{key}]" if friendly != key else key

    def _account_labels(self, accounts) -> str:
        return ", ".join(self._account_label(a) for a in accounts)

    @staticmethod
    def _reason_label(reason: Optional[str]) -> str:
        return _REASON_UI.get(reason or "", "系统自动调度")

    @staticmethod
    def _state_label(state: Optional[str]) -> str:
        emoji, text = _STATE_UI.get(state or "", ("⚪️", "状态未知"))
        return f"{emoji} {text}"

    @staticmethod
    def _obs_label(obs: Optional[str]) -> tuple[str, str]:
        return _OBS_UI.get(obs or "", ("⚪️", "尚未取得状态"))

    @staticmethod
    def _step_label(step: Optional[str]) -> str:
        return _STEP_UI.get(step or "", "正在处理中")

    @staticmethod
    def _duration_label(seconds: float) -> str:
        seconds = max(0, int(seconds))
        if seconds >= 3600 and seconds % 3600 == 0:
            return f"{seconds // 3600} 小时"
        if seconds >= 60 and seconds % 60 == 0:
            return f"{seconds // 60} 分钟"
        return f"{seconds} 秒"

    def _resolve_origin_state(self, prev_state: dict, *, origin_state: Optional[str] = None,
                              reason: str = "") -> str:
        valid_origins = (GS_STEADY, GS_ZERO, GS_MULTI, GS_BREAKER)
        if origin_state in valid_origins:
            return origin_state
        prev_gs = prev_state.get("global_state")
        if prev_gs in valid_origins:
            return prev_gs
        prev_tr = prev_state.get("transition")
        if isinstance(prev_tr, dict):
            prev_meta = prev_tr.get("meta")
            if isinstance(prev_meta, dict) and prev_meta.get("origin_state") in valid_origins:
                return prev_meta["origin_state"]
        if prev_state.get("breaker_latched"):
            return GS_BREAKER
        if reason == "degraded_zero":
            return GS_ZERO
        if reason in ("resume", "month_reset"):
            return GS_BREAKER
        if reason in ("cleanup_multi", "quota_multi"):
            return GS_MULTI
        return GS_STEADY

    def _start_transition(self, to=None, reason="manual", from_=None,
                          stop_list=None, breaker=False, replace=False, obs=None,
                          *, automatic=False, origin_state: Optional[str] = None) -> None:
        # 启动一条流水线（单飞守卫 I5）。breaker=True 走熔断流水线（要求 4）
        prev_state = self.sj.load()
        if prev_state.get("transition") and not replace:
            LOGGER.warning("已有流水线在跑，忽略新请求(reason=%s)", reason)
            return
        resolved_origin = self._resolve_origin_state(prev_state, origin_state=origin_state, reason=reason)
        explicit_target = to is not None
        if breaker:
            stop_list = list(self.cfg.accounts.keys())
            to = None
            from_ = None
        else:
            if from_ is None and prev_state.get("global_state") != GS_ZERO:
                from_ = self._current_duty()
            if to is None:
                runtimes = self.store.get_runtimes()
                if obs is not None and any(a not in obs or obs[a].obs == OBS_UNKNOWN
                                           for a in self.cfg.accounts):
                    return
                if obs is not None:
                    self._last_obs = dict(obs)
                present = [a for a in self.cfg.accounts
                           if obs is None or obs[a].obs != OBS_NOT_FOUND]
                # 手动自动轮换优先迁离当前当班节点；若无其他可用备用再回退到全集。
                preferred = [a for a in present if a != from_] if (reason == "manual" and from_) else present
                to = self._select_target(runtimes, accounts=preferred)
                if to is None and preferred is not present:
                    to = self._select_target(runtimes, accounts=present)
                if to is None:
                    if self._select_target(runtimes, include_cooling=True, accounts=present) is None:
                        self._start_transition(breaker=True, reason="no_eligible", origin_state=resolved_origin)
                    return
            if stop_list is None:
                # 目标机永不在停机列表：from==to（被回收账号自救拉起 / /switch 当前账号）
                # 时 stop_list 必须为空，否则 T4 会把刚拉起的当班机停掉，服务中断+启停震荡
                stop_list = [from_] if (from_ and from_ != to) else []
        # 账号名校验：非法账号名不得进入游标（否则 T2 每 tick KeyError 卡死流水线）
        for acc in (from_, to):
            if acc is not None and acc not in self.cfg.accounts:
                self._notify(
                    "切换异常",
                    f"找不到节点键“{acc}”，本次{self._reason_label(reason)}请求已忽略。\n"
                    "请发送 /check 查看可用节点及其方括号内的节点键。",
                )
                return
        now = time.time()
        tr = {
            "version": TRANSITION_VERSION,
            "from": from_, "to": to,
            "step": (STEP_T4 if breaker else STEP_T1),
            "started_at": now, "attempts": {}, "breaker": breaker,
            "deadline": now + (self.cfg.th.stop_timeout_sec if breaker else self.cfg.th.start_timeout_sec),
            "stop_list": stop_list or [],   # 单一事实源在顶层；T4 直读（熔断流水线不过 T1，不可依赖 T1 补丁）
            "meta": {"reason": reason,
                     "origin_state": resolved_origin,
                     "explicit_manual": reason == "manual" and explicit_target and not automatic,
                     "stop_done": {}, "t3_success": 0, "t2_backoff_idx": 0,
                     "next_retry_at": 0, "t3_last": 0,
                     **({"t4_started_at": now} if breaker else {})},
        }
        state = self.sj.load()
        ns = self._with_tr(state, tr)
        # Any new transition supersedes a deferred spot handover, including manual breaker.
        ns.pop("spot_reselect", None)
        if breaker:
            ns["breaker_latched"] = True
            ns["breaker_month"] = clock.current_month()
        elif reason in ("resume", "month_reset"):
            ns["breaker_latched"] = False
            ns.pop("breaker_month", None)
        self.sj.save(ns)
        LOGGER.info("启动流水线 reason=%s from=%s to=%s breaker=%s", reason, from_, to, breaker)
        kind = {"spot_warn": "抢占恢复", "tmax": "超限停机", "traffic": "超限停机",
                "bill_budget": "超限停机", "quota_multi": "超限停机",
                "manual": "临时调度", "month_reset": "临时调度", "resume": "临时调度",
                "no_eligible": "全局熔断", "cleanup_multi": "切换异常"}.get(reason, "临时调度")
        if breaker:
            kind = "全局熔断"
        if breaker:
            message = (
                f"原因：{self._reason_label(reason)}\n"
                "系统将停止所有实例，并逐一确认进入节省停机状态。"
            )
        else:
            message = (
                f"原节点：{self._account_label(from_)}\n"
                f"目标节点：{self._account_label(to)}\n"
                f"原因：{self._reason_label(reason)}\n"
                "顺序：启动目标 → 确认可用 → 停止原节点"
            )
        self._notify(kind, message)

    def _probe_service(self, account: str) -> bool:
        # 服务健康探测：TCP connect eip:service_port（3s 超时），连通即视为存活
        cfg = self.cfg.accounts[account]
        try:
            with socket.create_connection((cfg.eip, cfg.service_port), timeout=3):
                pass
        except OSError as exc:
            LOGGER.info(
                "TCP 连接失败 account=%s endpoint=%s:%s error=%s: %s",
                account, cfg.eip, cfg.service_port, type(exc).__name__, exc,
            )
            ok = False
        else:
            ok = True
        self._service_probes[account] = (ok, time.time())
        return ok

    _CRITICAL_NOTIFY_KINDS = frozenset({
        "全局熔断", "切换异常", "超限停机", "抢占恢复", "抢占预警",
    })

    def _tg_send_supports_ttl(self) -> bool:
        if not isinstance(self.tg, TGClient):
            return False
        try:
            return "ttl_sec" in inspect.signature(self.tg.send).parameters
        except (TypeError, ValueError):
            return False

    def _notify(self, kind: str, text: str, *, traffic_warning: Optional[tuple[str, str]] = None) -> None:
        emoji, title = _NOTIFY_UI.get(kind, ("ℹ️", "系统通知"))
        mb = MessageBuilder()
        mb.bold(f"{emoji} {title}")
        mb.extend(text)
        public_text = mb.build()
        plain_event_text = str(text)
        ttl_sec = (
            TGClient.CRITICAL_TTL_SEC
            if kind in self._CRITICAL_NOTIFY_KINDS
            else None
        )
        try:
            if traffic_warning is not None:
                tg_enabled = getattr(
                    self.tg,
                    "enabled",
                    bool(self.cfg.tg.enabled and self.cfg.tg.bot_token and self.cfg.tg.chat_ids),
                )
                if tg_enabled:
                    if not self.tg.send_traffic_warning(*traffic_warning, public_text):
                        return
                else:
                    account, month = traffic_warning
                    try:
                        self.store.record_traffic_warning_event(account, month, kind, plain_event_text)
                    except Exception as e:
                        LOGGER.warning("事件记录失败: %s", e)
                    return
            elif ttl_sec is not None and self._notify_supports_ttl:
                self.tg.send(public_text, ttl_sec=ttl_sec)
            else:
                self.tg.send(public_text)
        except Exception as e:
            LOGGER.warning("TG 发送失败: %s", e)
            if traffic_warning is not None:
                return
        try:
            self.store.log_event(kind, plain_event_text)
        except Exception as e:
            LOGGER.warning("事件记录失败: %s", e)

    def _notify_throttled(self, key: str, interval_sec: int,
                          kind: str, text: str) -> bool:
        """同类异常在窗口内只记录和发送一次，避免断网时队列与数据库膨胀。"""
        now = time.time()
        last = self._notification_last.get(key, 0.0)
        if now - last < interval_sec:
            return False
        self._notification_last[key] = now
        self._notify(kind, text)
        return True

    # —— 内部：辅助 ——

    def _with_tr(self, state, tr):
        ns = dict(state)
        ns["transition"] = tr
        ns["global_state"] = (GS_BREAKER if (tr.get("breaker") and tr.get("step") == STEP_T5)
                               else GS_TRANSITION)
        return ns

    def _sync_accounts_obs(self, state, obs):
        acc = state.setdefault("accounts", {})
        details = self.store.latest_traffic_details()
        fresh = self.store.latest_traffic(self.cfg.th.traffic_stale_sec)
        rt_enabled = self._realtime_traffic_enabled()
        rt_map = self._realtime_traffic_map() if rt_enabled else {}
        thresh = self.cfg.th.traffic_threshold_gb
        for name, ob in obs.items():
            d = acc.setdefault(name, {})
            d["last_observed"] = ob.obs
            g, ts = details.get(name, (None, None))
            d["traffic_gb"] = g
            d["traffic_ts"] = ts
            d["traffic_stale"] = name in details and name not in fresh
            rt_gb = self._realtime_traffic_gb(name, rt_map) if rt_enabled else None
            if rt_enabled:
                rt_st = rt_map.get(name)
                d["realtime_traffic_gb"] = rt_gb
                d["realtime_traffic_ts"] = rt_st.updated_at if rt_st is not None else None
            fresh_cdt = fresh.get(name)
            if fresh_cdt is not None or rt_gb is not None:
                effective = max(v for v in (fresh_cdt, rt_gb) if v is not None)
                d["quota_exceeded"] = effective >= thresh
            else:
                d["quota_exceeded"] = None

    def _is_realtime_fresh(
        self, rt_st: Optional[RealtimeTrafficState], now_dt: datetime
    ) -> bool:
        if rt_st is None or rt_st.updated_at is None:
            return False
        age = self._ts_age_sec(rt_st.updated_at, now_dt)
        return age is not None and -5 <= age <= self.cfg.realtime_traffic.stale_sec

    def _pool_traffic_summary(
        self,
        fresh_traffic: dict[str, float],
        rt_map: dict[str, RealtimeTrafficState],
        *,
        now_dt: datetime,
    ) -> tuple[dict[str, float], Optional[tuple[str, str]]]:
        """返回节点明细和全池余量共用的 Komari 用量，以及逐台计算余量后的汇总行。"""
        thresh = self.cfg.th.traffic_threshold_gb
        total_accounts = len(self.cfg.accounts)
        reported_rt: dict[str, float] = {}
        sampled_count = 0
        pool_used = 0.0
        pool_rem = 0.0
        for name in self.cfg.accounts:
            fresh_g = fresh_traffic.get(name)
            rt_gb = self._realtime_traffic_gb(name, rt_map)
            # 节省停机时 Agent 离线属正常现象。过期读数仅保留本月已超额证据。
            if rt_gb is not None and (rt_gb >= thresh or self._is_realtime_fresh(rt_map.get(name), now_dt)):
                reported_rt[name] = rt_gb
            trusted_vals = [v for v in (fresh_g, reported_rt.get(name)) if v is not None]
            if trusted_vals:
                eff = max(trusted_vals)
                sampled_count += 1
                pool_used += eff
                pool_rem += max(0.0, thresh - eff)
        if sampled_count == 0:
            return reported_rt, None
        sampled_total = thresh * sampled_count
        if sampled_count == total_accounts:
            plain = f"全池：{pool_used:.1f} / {sampled_total:.1f} GB（余 {pool_rem:.1f} GB）"
            html = (
                f"全池：<code>{pool_used:.1f} / {sampled_total:.1f} GB</code>"
                f"（余 <code>{pool_rem:.1f} GB</code>）"
            )
        else:
            plain = (
                f"已采样（{sampled_count}/{total_accounts} 节点）："
                f"{pool_used:.1f} / {sampled_total:.1f} GB（余 {pool_rem:.1f} GB）"
            )
            html = (
                f"已采样（{sampled_count}/{total_accounts} 节点）："
                f"<code>{pool_used:.1f} / {sampled_total:.1f} GB</code>"
                f"（余 <code>{pool_rem:.1f} GB</code>）"
            )
        return reported_rt, (plain, html)

    def _tg_check(self) -> None:
        self.tg.send(self._summary_text("📋 运行状态"))

    def _summary_text(self, title: str, *, include_traffic_warning: bool = False) -> FormattedMessage:
        """生成 /check 与每日任务共用的高密度状态、用量和阈值汇总。"""
        st = self.sj.load()
        now_dt = datetime.now(clock.APP_TZ)
        runtimes = self.store.get_runtimes()
        traffic = self.store.latest_traffic(current_month_only=True)
        fresh_traffic = self.store.latest_traffic(self.cfg.th.traffic_stale_sec)
        rt_enabled = self._realtime_traffic_enabled()
        rt_map = self._realtime_traffic_map() if rt_enabled else {}
        bill_guard = self._bill_guard_enabled()
        thresh = self.cfg.th.traffic_threshold_gb
        tmax_hours = self.cfg.th.tmax_hours
        tmax = tmax_hours * 3600
        duty = st.get("duty_account")

        reported_rt, pool_line = self._pool_traffic_summary(fresh_traffic, rt_map, now_dt=now_dt)

        mb = MessageBuilder()
        state_lbl = self._state_label(st.get("global_state"))
        mb.line(
            f"{title} · {state_lbl}",
            f"<b>{escape_html(title)}</b> · {escape_html(state_lbl)}",
        )
        duty_lbl = self._account_label(duty)
        if duty:
            mb.line(f"当班：{duty_lbl}", f"当班：<b>{escape_html(duty_lbl)}</b>")
        else:
            mb.line(f"当班：{duty_lbl}")
        if pool_line is not None:
            mb.line(pool_line[0], pool_line[1])

        tr = st.get("transition")
        if tr:
            from_lbl = self._account_label(tr.get("from"))
            to_lbl = self._account_label(tr.get("to"))
            step_lbl = self._step_label(tr.get("step"))
            reason_lbl = self._reason_label(tr.get("meta", {}).get("reason"))
            mb.blank()
            mb.line(
                f"🔄 切换中：{from_lbl} → {to_lbl}",
                f"🔄 <b>切换中</b>：{escape_html(from_lbl)} → {escape_html(to_lbl)}",
            )
            mb.line(f"   {step_lbl} · {reason_lbl}")

        latest_bill_ts: Optional[str] = None
        for name in self.cfg.accounts:
            ob = st.get("accounts", {}).get(name, {})
            obs_state = ob.get("last_observed")
            rt = runtimes.get(name, 0)
            g = fresh_traffic.get(name)
            rt_st = rt_map.get(name) if rt_enabled else None
            rt_gb = reported_rt.get(name)
            eff = max((v for v in (g, rt_gb) if v is not None), default=None)
            icon, status_text = self._obs_label(obs_state)
            is_duty_running = (name == duty and obs_state == OBS_RUNNING)
            badge = "当班" if is_duty_running else status_text
            label = self._account_label(name)

            # 流量片段：双口径一致时省略括号，减少视觉噪音
            if eff is not None:
                if rt_enabled and g is not None and rt_gb is not None:
                    show_split = abs(g - rt_gb) >= 0.1 - 1e-9 or (rt_gb >= thresh and g < thresh)
                    if show_split:
                        t_plain = f"{eff:.1f} GB（CDT {g:.1f} · Komari {rt_gb:.1f}）"
                        t_html = f"<code>{eff:.1f} GB</code>（CDT {g:.1f} · Komari {rt_gb:.1f}）"
                    else:
                        t_plain = f"{eff:.1f} GB"
                        t_html = f"<code>{eff:.1f} GB</code>"
                elif rt_enabled and rt_gb is not None and g is None:
                    t_plain = f"{eff:.1f} GB（Komari {rt_gb:.1f}）"
                    t_html = f"<code>{eff:.1f} GB</code>（Komari {rt_gb:.1f}）"
                else:
                    t_plain = f"{eff:.1f} GB"
                    t_html = f"<code>{eff:.1f} GB</code>"
            else:
                t_plain = "流量暂无"
                t_html = "流量暂无"

            rt_hours_str = f"{rt / 3600:.1f}h"
            metric_plain_parts = [t_plain, rt_hours_str]
            metric_html_parts = [t_html, f"<code>{rt_hours_str}</code>"]

            warnings: list[str] = []
            if (name in fresh_traffic and fresh_traffic[name] >= thresh) or (rt_gb is not None and rt_gb >= thresh):
                warnings.append("本月流量已达到保护阈值")
            elif include_traffic_warning and name == duty:
                warning = self._traffic_warning_text(g, self._realtime_traffic_gb(name, rt_map))
                if warning:
                    warnings.append(warning)
            if name in traffic and g is None:
                warnings.append(f"CDT 流量数据已过期（上次 {traffic[name]:.1f} GB）")
            rt_err = self._rt_error_for_display(name, obs_state, rt_st)
            if rt_err:
                warnings.append(rt_err)
            if rt >= tmax:
                warnings.append("本月运行时长已达到上限")

            if bill_guard:
                b_status, b_snap = self._bill_budget_status(name)
                limit = self.cfg.billing.threshold_usd
                if b_snap is not None and b_snap.queried_at:
                    if latest_bill_ts is None or b_snap.queried_at > latest_bill_ts:
                        latest_bill_ts = b_snap.queried_at
                if b_status == "ok" and b_snap is not None and b_snap.amount is not None:
                    usd_str = self._fmt_usd(b_snap.amount)
                    metric_plain_parts.append(usd_str)
                    metric_html_parts.append(f"<code>{escape_html(usd_str)}</code>")
                elif b_status == "exceeded" and b_snap is not None and b_snap.highwater is not None:
                    hw_str = self._fmt_usd(b_snap.highwater)
                    metric_plain_parts.append(f"最高 {hw_str}")
                    metric_html_parts.append(f"<code>最高 {escape_html(hw_str)}</code>")
                    warnings.append(f"本月账单超限（{hw_str} / {self._fmt_usd(limit)}），本月禁止选入")
                else:
                    if (
                        b_snap is not None
                        and b_snap.error == billing.EMPTY_BILL_ERROR
                        and b_snap.amount is None
                        and b_snap.queried_at is None
                    ):
                        metric_plain_parts.append("账单暂无条目")
                        metric_html_parts.append("账单暂无条目")
                    elif b_snap is not None and b_snap.amount is not None:
                        old_str = self._fmt_usd(b_snap.amount)
                        metric_plain_parts.append(f"账单未知（上次 {old_str}）")
                        metric_html_parts.append(f"账单未知（上次 {escape_html(old_str)}）")
                    else:
                        metric_plain_parts.append("账单未知")
                        metric_html_parts.append("账单未知")
                    unknown_reason = self._bill_unknown_reason(b_snap, now_dt)
                    if unknown_reason is not None:
                        warnings.append(f"账单异常（{unknown_reason}）")

            mb.blank()
            if is_duty_running:
                mb.line(
                    f"{icon} {label} · {badge}",
                    f"{icon} <b>{escape_html(label)}</b> · {escape_html(badge)}",
                )
            else:
                mb.line(f"{icon} {label} · {badge}")
            mb.line(
                "   " + " · ".join(metric_plain_parts),
                "   " + " · ".join(metric_html_parts),
            )
            if warnings:
                warn_text = "；".join(warnings)
                mb.line(f"   ⚠️ {warn_text}")

        # 底部公共脚注（上限与账单更新时间只写一次）
        limit_plain = [f"{thresh:g} GB", f"{tmax_hours:g}h"]
        limit_html = [f"<code>{thresh:g} GB</code>", f"<code>{tmax_hours:g}h</code>"]
        if bill_guard and self.cfg.billing.threshold_usd is not None:
            lim_usd = self._fmt_usd(self.cfg.billing.threshold_usd)
            limit_plain.append(lim_usd)
            limit_html.append(f"<code>{escape_html(lim_usd)}</code>")
        footer_plain = "单机上限 " + " · ".join(limit_plain)
        footer_html = "单机上限 " + " · ".join(limit_html)
        if bill_guard:
            short_ts = self._fmt_short_ts(latest_bill_ts, now_dt)
            if short_ts:
                footer_plain += f" ｜ 账单 {short_ts}（非实时）"
                footer_html += f" ｜ 账单 {escape_html(short_ts)}（非实时）"
            else:
                footer_plain += " ｜ 账单非实时"
                footer_html += " ｜ 账单非实时"
        mb.blank()
        mb.line("┄┄┄┄┄┄┄┄┄┄┄┄")
        mb.line(footer_plain, footer_html)
        return mb.build()

    def _tg_traffic(self, traffic: Optional[dict[str, float]] = None,
                    errors: Optional[dict[str, str]] = None,
                    title: str = "📊 本月流量") -> None:
        using_snapshot = traffic is None
        traffic = self.store.latest_traffic(current_month_only=True) if using_snapshot else traffic
        fresh = (
            self.store.latest_traffic(self.cfg.th.traffic_stale_sec)
            if using_snapshot else traffic
        )
        st = self.sj.load()
        duty = st.get("duty_account")
        rt_enabled = self._realtime_traffic_enabled()
        rt_map = self._realtime_traffic_map() if rt_enabled else {}
        errors = errors or {}
        thresh = self.cfg.th.traffic_threshold_gb

        reported_rt, pool_line = self._pool_traffic_summary(fresh, rt_map, now_dt=datetime.now(clock.APP_TZ))

        mb = MessageBuilder()
        mb.bold(title)
        if pool_line is not None:
            mb.line(pool_line[0], pool_line[1])
        for name in self.cfg.accounts:
            label = self._account_label(name)
            ob = st.get("accounts", {}).get(name, {})
            obs_state = ob.get("last_observed")
            rt_st = rt_map.get(name) if rt_enabled else None
            rt_gb = reported_rt.get(name)
            rt_err = self._rt_error_for_display(name, obs_state, rt_st)
            is_duty = (name == duty)
            g = fresh.get(name)
            cdt_stale = name in traffic and g is None
            if g is not None or rt_gb is not None:
                eff = max(v for v in (g, rt_gb) if v is not None)
                remaining = max(0.0, thresh - eff)
                exceeded = eff >= thresh
                icon = "🔴" if exceeded else ("🟠" if g is None else "🟢")
                mb.blank()
                if is_duty:
                    mb.line(f"{icon} {label} · 当班", f"{icon} <b>{escape_html(label)}</b> · 当班")
                else:
                    mb.line(f"{icon} {label}")
                split_plain = ""
                split_html = ""
                if rt_enabled:
                    if g is not None and rt_gb is not None:
                        if abs(g - rt_gb) >= 0.1 - 1e-9 or (rt_gb >= thresh and g < thresh):
                            split_plain = f"（CDT {g:.1f} · Komari {rt_gb:.1f}）"
                            split_html = split_plain
                    elif rt_gb is not None and g is None:
                        split_plain = f"（Komari {rt_gb:.1f}）"
                        split_html = split_plain
                mb.line(
                    f"   已用 {eff:.1f} GB · 余 {remaining:.1f} GB{split_plain}",
                    f"   已用 <code>{eff:.1f} GB</code> · 余 <code>{remaining:.1f} GB</code>{escape_html(split_html)}",
                )
                warns: list[str] = []
                if exceeded:
                    warns.append("已达到保护阈值")
                if name in errors:
                    warns.append("CDT 查询失败")
                elif cdt_stale:
                    warns.append("CDT 数据已过期")
                if rt_err:
                    warns.append(rt_err)
                if warns:
                    mb.line(f"   ⚠️ {'；'.join(warns)}")
            else:
                mb.blank()
                icon = "🔴" if name in errors else ("🟠" if cdt_stale else "⚪️")
                mb.line(f"{icon} {label}")
                if name in errors:
                    mb.line("   CDT 查询失败，请查看本地日志。")
                elif cdt_stale:
                    mb.line(f"   CDT 数据已过期（上次 {traffic[name]:.1f} GB）")
                else:
                    mb.line("   暂无数据")
                if rt_err:
                    mb.line(f"   ⚠️ {rt_err}")
        mb.blank()
        mb.line("┄┄┄┄┄┄┄┄┄┄┄┄")
        mb.line(f"单机上限 {thresh:g} GB", f"单机上限 <code>{thresh:g} GB</code>")
        self.tg.send(mb.build())

    def _tg_last(self) -> None:
        evs = self.store.recent_events(10)
        mb = MessageBuilder()
        mb.bold("🗂 最近事件")
        if not evs:
            mb.blank().line("暂时没有调度事件。")
        for ts, kind, msg in evs:
            emoji, title = _NOTIFY_UI.get(kind, ("ℹ️", "系统通知"))
            friendly_msg = self._public_event_text(msg)
            short_ts = ts.replace("T", " ")
            mb.blank()
            mb.line(
                f"{emoji} {title} · {short_ts}",
                f"{emoji} <b>{escape_html(title)}</b> · <code>{escape_html(short_ts)}</code>",
            )
            for line in friendly_msg.splitlines():
                mb.line(f"   {line}")
        self.tg.send(mb.build())

    def _public_event_text(self, text: str) -> str:
        """兼容旧数据库事件，避免 /last 再暴露内部状态码和字段名。"""
        if text == "/resume 无可用账号":
            return "无法恢复服务：当前没有符合条件的节点。"
        if text == "/resume 仅 BREAKER 可用":
            return "当前系统并未处于全局保护停机状态，无需执行恢复。"
        legacy_start = re.fullmatch(
            r"启动切换流水线 from=(.*?) to=(.*?) reason=([^ ]+)", text
        )
        if legacy_start:
            frm, to, reason = legacy_start.groups()
            return (
                f"原节点：{self._account_label(None if frm == 'None' else frm)}\n"
                f"目标节点：{self._account_label(None if to == 'None' else to)}\n"
                f"触发原因：{self._reason_label(reason)}"
            )
        result = re.sub(
            r"obs=([A-Z_]+)",
            lambda match: f"状态：{self._obs_label(match.group(1))[1]}",
            text,
        )
        replacements = {
            "STOPPED_SC": "节省停机",
            "STOPPED_KM": "普通停机",
            "RUNNING": "运行中",
            "STARTING": "启动中",
            "STOPPING": "停止中",
            "NOT_FOUND": "实例不存在",
            "DEGRADED_ZERO": "当前没有在线节点",
            "DEGRADED_MULTI": "检测到多台在线",
            "BREAKER": "全局保护停机",
            "eligible": "可用节点列表",
            "duty": "当班",
            "I3": "自动巡检",
        }
        for raw, friendly in replacements.items():
            result = result.replace(raw, friendly)
        for step, friendly in _STEP_UI.items():
            result = re.sub(rf"\b{re.escape(step)}\b", friendly, result)
        result = re.sub(
            r"reason=([a-z_]+)",
            lambda match: f"原因：{self._reason_label(match.group(1))}",
            result,
        )
        result = re.sub(
            r"原因[ ：]([a-z_]+)",
            lambda match: f"原因：{self._reason_label(match.group(1))}",
            result,
        )
        result = re.sub(r"\bfrom=([^\s]+)", r"原节点：\1", result)
        result = re.sub(r"\bto=([^\s]+)", r"目标节点：\1", result)
        result = result.replace("->", " → ").replace("流水线", "切换流程")
        return result
