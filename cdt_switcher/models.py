"""Common constants, UI labels, exceptions, and dataclasses for CDT-switcher."""

from __future__ import annotations

import logging
from dataclasses import dataclass, field
from decimal import Decimal
from typing import Optional

LOGGER = logging.getLogger("cdt_switcher")

# —— 实例观测态（由 Status + StoppedMode 派生）——
OBS_RUNNING = "RUNNING"
OBS_STARTING = "STARTING"
OBS_STOPPING = "STOPPING"
OBS_STOPPED_SC = "STOPPED_SC"      # 节省停机（已确认，合法终态）
OBS_STOPPED_KM = "STOPPED_KM"      # 普通停机（未生效节省停机，计费泄漏）
OBS_NOT_FOUND = "NOT_FOUND"
OBS_UNKNOWN = "UNKNOWN"            # API/网络/权限/新状态导致无法确认，绝不能等同 NOT_FOUND

# —— 全局态 ——
GS_STEADY = "STEADY"
GS_TRANSITION = "TRANSITION"
GS_BREAKER = "BREAKER"
GS_MULTI = "DEGRADED_MULTI"
GS_ZERO = "DEGRADED_ZERO"
GS_UNKNOWN = "UNKNOWN"

# —— 流水步骤游标 ——
STEP_T1 = "T1"
STEP_T2 = "T2"
STEP_T3 = "T3"
STEP_T4 = "T4"  # 停旧机并确认节省停机
STEP_T5 = "T5"  # 写标签并收尾
TRANSITION_VERSION = 2  # v1 含 DNS T4；v2 已移除 DNS，并将后续步骤前移

# OOS 看门狗标签键
DUTY_TAG_KEY = "duty"

_STATE_UI = {
    GS_STEADY: ("🟢", "运行稳定"),
    GS_TRANSITION: ("🔄", "正在切换节点"),
    GS_BREAKER: ("🛑", "全局保护停机"),
    GS_MULTI: ("🟠", "检测到多台在线，正在收敛"),
    GS_ZERO: ("🔴", "当前没有在线节点"),
    GS_UNKNOWN: ("⚪️", "状态确认中"),
}

_OBS_UI = {
    OBS_RUNNING: ("🟢", "运行中"),
    OBS_STARTING: ("🟡", "启动中"),
    OBS_STOPPING: ("🟡", "停止中"),
    OBS_STOPPED_SC: ("⚪️", "节省停机"),
    OBS_STOPPED_KM: ("🟠", "普通停机，可能仍在计费"),
    OBS_NOT_FOUND: ("🔴", "实例不存在或已被回收"),
    OBS_UNKNOWN: ("⚪️", "暂时无法确认"),
}

_STEP_UI = {
    STEP_T1: "检查目标节点资格",
    STEP_T2: "启动目标节点",
    STEP_T3: "确认目标服务可用",
    STEP_T4: "停止原节点并确认",
    STEP_T5: "更新当班标记并收尾",
}

_REASON_UI = {
    "quota_multi": "多节点触发不同的额度上限",
    "manual": "手动切换",
    "traffic": "本月流量达到保护阈值",
    "tmax": "本月运行时长达到上限",
    "bill_budget": "本月账单达到保护阈值",
    "spot_warn": "收到抢占或回收预警",
    "service_down": "服务连续探测失败",
    "month_reset": "月度额度重置后恢复",
    "resume": "手动恢复服务",
    "no_eligible": "没有符合条件的可用节点",
    "cleanup_multi": "检测到多台实例同时在线",
    "adopt_running": "接管已运行节点",
    "ineligible_running": "已运行节点不符合当班条件",
    "degraded_zero": "当前没有在线节点",
    "rollback": "切换失败后恢复原节点",
    "manual_breaker": "手动启动全局保护停机",
}

_NOTIFY_UI = {
    "抢占恢复": ("♻️", "抢占恢复"),
    "超限停机": ("📊", "额度保护切换"),
    "流量预警": ("⚠️", "流量预警"),
    "全局熔断": ("🛑", "全局保护"),
    "切换异常": ("⚠️", "需要注意"),
    "临时调度": ("🔄", "节点调度"),
    "调度完成": ("✅", "切换完成"),
}


class SwitcherError(Exception):
    """所有可预期业务异常的基类。"""


class NoStockError(SwitcherError):
    """拉起实例时库存不足（可退避重试）。"""


class ArrearsError(SwitcherError):
    """账号欠费（账号移出 eligible）。"""


class CloudAPIError(SwitcherError):
    """其它云 API / 外部服务错误。"""


@dataclass
class AccountCfg:
    name: str                                      # 状态机内部账号键（如 A/B），需保持稳定
    region: str
    access_key_id: str
    access_key_secret: str
    instance_id: str
    eip: str
    service_port: int
    instance_name: str = ""                       # TG 友好显示名；空则采用 ECS InstanceName
    ecs_endpoint: str = ""                          # 空则默认 f"ecs.{region}.aliyuncs.com"
    cdt_endpoint: str = "cdt.aliyuncs.com"
    priority: int = 100                           # priority 策略使用；数值越小越优先
    komari_uuid: str = ""                         # 可选 Komari 节点 UUID，用于实时流量融合


@dataclass
class TGCfg:
    bot_token: str = field(default="", repr=False)
    chat_ids: list[int] = field(default_factory=list)
    enabled: bool = True


@dataclass
class Thresholds:
    patrol_interval_sec: int = 60
    traffic_interval_min: int = 20
    traffic_threshold_gb: float = 188.0
    tmax_hours: float = 360.0
    start_timeout_sec: int = 600
    nostock_backoff_sec: list[int] = field(default_factory=lambda: [60, 120, 240, 480])  # 封顶循环
    probe_interval_sec: int = 5
    probe_required_success: int = 3
    probe_timeout_sec: int = 240
    stop_timeout_sec: int = 600
    stop_retry_interval_sec: int = 300
    stop_alarm_interval_sec: int = 1800
    alert_repeat_interval_sec: int = 1800
    observation_failure_threshold: int = 3
    traffic_stale_sec: int = 3600
    traffic_retention_days: int = 180
    event_retention_days: int = 180
    runtime_retention_months: int = 24
    auto_switch_on_service_down: bool = False
    enable_eventbridge_webhook: bool = False
    webhook_listen: str = "127.0.0.1:8787"
    db_path: str = "rotator.db"
    state_path: str = "state.json"
    quota_handover_grace_sec: int = 1800


@dataclass
class BillingCfg:
    enabled: bool = False
    threshold_usd: Optional[Decimal] = None  # null 默认关闭停机保护；每账号统一阈值
    refresh_interval_min: int = 60
    stale_sec: int = 10800


@dataclass
class WebUICfg:
    enabled: bool = False
    listen: str = "127.0.0.1:8788"
    password: str = field(default="", repr=False)
    trust_proxy: bool = False
    trusted_hosts: list[str] = field(default_factory=list)
    allow_remote: bool = False
    session_ttl_hours: int = 168
    read_only: bool = False
    public_access: bool = False
    static_path: str = ""


@dataclass
class SchedulingCfg:
    strategy: str = "balanced"


@dataclass
class RealtimeTrafficCfg:
    enabled: bool = False
    provider: str = "komari"
    base_url: str = "http://127.0.0.1:25774"
    api_key: str = field(default="", repr=False)
    interval_sec: int = 60
    stale_sec: int = 300
    max_rate_mbps: float = 1200.0
    counter_timezone: str = "Asia/Shanghai"


@dataclass(frozen=True)
class RealtimeTrafficState:
    month_bytes: int
    last_raw_bytes: Optional[int]
    last_uptime: Optional[int]
    last_sample_time: Optional[str]
    updated_at: Optional[str]
    attempted_at: str
    error: str = ""
    counter_timezone: Optional[str] = None
    source_uuid: Optional[str] = None

    @property
    def gb(self) -> float:
        return self.month_bytes / (1024 ** 3)

    def matches_source(self, uuid: str, counter_timezone: str) -> bool:
        return self.source_uuid == uuid and self.counter_timezone == counter_timezone


@dataclass(frozen=True)
class BillSnapshot:
    summary: Optional[str]
    products: Optional[str]
    queried_at: Optional[str]
    attempted_at: str
    attempted_mono: float
    error: str = ""


@dataclass(frozen=True)
class BillBudgetSnapshot:
    amount: Optional[Decimal]
    highwater: Optional[Decimal]
    queried_at: Optional[str]
    attempted_at: str
    error: str


@dataclass
class Config:
    accounts: dict[str, AccountCfg]
    tg: TGCfg
    th: Thresholds
    billing: BillingCfg = field(default_factory=BillingCfg)
    scheduling: SchedulingCfg = field(default_factory=SchedulingCfg)
    web_ui: WebUICfg = field(default_factory=WebUICfg)
    realtime_traffic: RealtimeTrafficCfg = field(default_factory=RealtimeTrafficCfg)
    env_overrides: dict[str, str] = field(default_factory=dict)


@dataclass
class InstanceObs:
    exists: Optional[bool] = None
    obs: str = OBS_UNKNOWN                         # OBS_* 之一（由 Status+StoppedMode 派生）
    status: str = ""                               # 原始 Status
    stopped_mode: str = ""                         # 原始 StoppedMode
    lock_recycling: bool = False                   # OperationLocks 含 LockReason=Recycling
    eip_bound: bool = False                        # 期望 EIP 出现在实例上
    duty_on: bool = False                          # 标签 duty=on
    instance_name: str = ""                       # ECS InstanceName（TG 显示名兜底来源）
