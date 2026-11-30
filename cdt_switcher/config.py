"""Logging setup, YAML configuration loading, env overrides, and validation."""

from __future__ import annotations

import ipaddress
import logging
import math
import os
import re
from dataclasses import fields
from decimal import Decimal, InvalidOperation

import yaml

from .models import (
    AccountCfg,
    BillingCfg,
    Config,
    LOGGER,
    SchedulingCfg,
    StatusPageCfg,
    TGCfg,
    Thresholds,
)
from .status.page import parse_listen_address

# 环境变量 → Thresholds 字段
_ENV_TYPE_MAP = {
    "PATROL_INTERVAL": ("patrol_interval_sec", int),
    "TRAFFIC_INTERVAL": ("traffic_interval_min", int),
    "TRAFFIC_THRESHOLD_GB": ("traffic_threshold_gb", float),
    "TMAX_HOURS": ("tmax_hours", float),
    "START_TIMEOUT": ("start_timeout_sec", int),
    "QUOTA_HANDOVER_GRACE_SEC": ("quota_handover_grace_sec", int),
    "PROBE_INTERVAL": ("probe_interval_sec", int),
    "PROBE_REQUIRED_SUCCESS": ("probe_required_success", int),
    "PROBE_TIMEOUT": ("probe_timeout_sec", int),
    "STOP_TIMEOUT": ("stop_timeout_sec", int),
    "STOP_RETRY_INTERVAL": ("stop_retry_interval_sec", int),
    "STOP_ALARM_INTERVAL": ("stop_alarm_interval_sec", int),
    "ALERT_REPEAT_INTERVAL": ("alert_repeat_interval_sec", int),
    "OBSERVATION_FAILURE_THRESHOLD": ("observation_failure_threshold", int),
    "TRAFFIC_STALE": ("traffic_stale_sec", int),
    "TRAFFIC_RETENTION_DAYS": ("traffic_retention_days", int),
    "EVENT_RETENTION_DAYS": ("event_retention_days", int),
    "RUNTIME_RETENTION_MONTHS": ("runtime_retention_months", int),
    "AUTO_SWITCH_ON_SERVICE_DOWN": ("auto_switch_on_service_down", bool),
    "ENABLE_EVENTBRIDGE_WEBHOOK": ("enable_eventbridge_webhook", bool),
    "DB_PATH": ("db_path", str),
    "STATE_PATH": ("state_path", str),
}

_BOOL_TRUE = ("1", "true", "yes", "on")
_BOOL_FALSE = ("0", "false", "no", "off")
_REMOVED_THRESHOLD_KEYS = {"dns_retry", "dns_retry_interval_sec"}
_THRESHOLD_KEYS = {f.name for f in fields(Thresholds)}
_TOP_LEVEL_KEYS = {"accounts", "telegram", "thresholds", "billing", "scheduling", "status_page"}


def parse_webhook_listen(listen: str) -> tuple[str, int]:
    if not isinstance(listen, str):
        raise ValueError("thresholds.webhook_listen 必须是字符串")
    host, sep, port = listen.rpartition(":")
    if not sep:
        host, port = "127.0.0.1", listen
    elif host.startswith("[") and host.endswith("]"):
        try:
            host = str(ipaddress.IPv6Address(host[1:-1]))
        except ValueError as exc:
            raise ValueError("thresholds.webhook_listen IPv6 地址无效") from exc
    elif not re.fullmatch(r"[A-Za-z0-9_.-]*", host):
        raise ValueError("thresholds.webhook_listen 格式无效，IPv6 地址须使用方括号")
    if not re.fullmatch(r"[0-9]{1,5}", port) or not 0 <= int(port) <= 65535:
        raise ValueError("thresholds.webhook_listen 端口必须在 0..65535")
    return host or "127.0.0.1", int(port)


def setup_logging(level: str = "INFO") -> None:
    """配置全局 LOGGER。"""
    logging.basicConfig(
        level=getattr(logging, str(level).upper(), logging.INFO),
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
    )
    # 5 秒快速控制任务会让 APScheduler 在 INFO 下每轮打印两行，淹没 T1~T5 业务日志。
    logging.getLogger("apscheduler").setLevel(logging.WARNING)


def _apply_env_overrides(th: Thresholds) -> None:
    """用环境变量覆盖 thresholds 中对应字段。"""
    for env_key, (attr, typ) in _ENV_TYPE_MAP.items():
        raw = os.environ.get(env_key)
        if raw is None:
            continue
        try:
            if typ is bool:
                low = raw.strip().lower()
                if low in _BOOL_TRUE:
                    val = True
                elif low in _BOOL_FALSE:
                    val = False
                else:
                    raise ValueError("布尔值无法识别")
            else:
                val = typ(raw)
        except (ValueError, TypeError):
            raise ValueError(f"环境变量 {env_key} 值无效") from None
        setattr(th, attr, val)


def _validate_config(accounts: dict[str, AccountCfg], th: Thresholds) -> None:
    """启动前拒绝会让调度器失效或导致错误控制目标的配置。"""
    if not accounts:
        raise ValueError("配置中未定义任何账号（accounts 为空）")
    instance_ids: set[str] = set()
    for name, ac in accounts.items():
        if not isinstance(name, str) or not name.strip():
            raise ValueError("accounts 的账号键必须是非空字符串")
        if name != name.strip():
            raise ValueError(f"账号键 {name!r} 不能包含首尾空格")
        if type(ac.priority) is not int or ac.priority < 0:
            raise ValueError(f"账号 {name} 的 priority 必须是非负整数")
        if type(ac.service_port) is not int or not 1 <= ac.service_port <= 65535:
            raise ValueError(f"账号 {name} 的 service_port 必须是 1..65535 的整数")
        for field_name in ("region", "access_key_id", "access_key_secret", "instance_id", "eip"):
            value = getattr(ac, field_name)
            if not isinstance(value, str) or not value.strip():
                raise ValueError(f"账号 {name} 的 {field_name} 必须是非空字符串")
            if value.strip().startswith("YOUR_"):
                raise ValueError(f"账号 {name} 的 {field_name} 仍使用示例占位符")
        if ac.instance_id in instance_ids:
            raise ValueError(f"instance_id 重复: {ac.instance_id}")
        instance_ids.add(ac.instance_id)

    positive_ints = (
        "patrol_interval_sec", "traffic_interval_min", "start_timeout_sec", "quota_handover_grace_sec",
        "probe_interval_sec", "probe_required_success", "probe_timeout_sec",
        "stop_timeout_sec", "stop_retry_interval_sec", "stop_alarm_interval_sec",
        "alert_repeat_interval_sec", "traffic_stale_sec", "traffic_retention_days",
        "event_retention_days", "runtime_retention_months", "observation_failure_threshold",
    )
    for field_name in positive_ints:
        value = getattr(th, field_name)
        if type(value) is not int or value <= 0:
            raise ValueError(f"thresholds.{field_name} 必须是正整数")
    if (not math.isfinite(th.traffic_threshold_gb)
            or not math.isfinite(th.tmax_hours)
            or th.traffic_threshold_gb <= 0 or th.tmax_hours <= 0):
        raise ValueError("流量阈值和运行时长上限必须大于 0")
    if not isinstance(th.nostock_backoff_sec, list) or not th.nostock_backoff_sec:
        raise ValueError("thresholds.nostock_backoff_sec 必须是非空列表")
    if any(type(v) is not int or v < 0 for v in th.nostock_backoff_sec):
        raise ValueError("thresholds.nostock_backoff_sec 只能包含非负整数")
    for key in ("db_path", "state_path"):
        if not getattr(th, key).strip():
            raise ValueError(f"thresholds.{key} 必须是非空路径")
    parse_webhook_listen(th.webhook_listen)
    if os.path.abspath(str(th.db_path)) == os.path.abspath(str(th.state_path)):
        raise ValueError("thresholds.db_path 与 state_path 不能指向同一文件")


def load_config(path: str = "config.yaml") -> Config:
    """从 YAML 加载配置；thresholds 缺省用默认，环境变量二次覆盖。"""
    try:
        with open(path, "r", encoding="utf-8") as f:
            data = yaml.safe_load(f) or {}
    except FileNotFoundError as e:
        raise ValueError(f"配置文件不存在: {path}") from e

    # 账号映射
    if not isinstance(data, dict):
        raise ValueError("配置文件根节点必须是对象")
    for key in data.keys() - _TOP_LEVEL_KEYS:
        LOGGER.warning("未知顶层配置字段: %s，已忽略", key)
    accounts_raw = data.get("accounts") or {}
    if not isinstance(accounts_raw, dict):
        raise ValueError("accounts 必须是对象映射")
    accounts: dict[str, AccountCfg] = {}
    for name, ac in accounts_raw.items():
        if not isinstance(name, str) or not name.strip():
            raise ValueError("accounts 的账号键必须是非空字符串")
        ac = ac or {}
        if not isinstance(ac, dict):
            raise ValueError(f"账号 {name} 的配置必须是对象")
        try:
            accounts[name] = AccountCfg(
                name=name,
                region=ac["region"],
                access_key_id=ac["access_key_id"],
                access_key_secret=ac["access_key_secret"],
                instance_id=ac["instance_id"],
                eip=ac["eip"],
                service_port=ac["service_port"],
                instance_name=str(ac.get("instance_name", "") or "").strip(),
                ecs_endpoint=ac.get("ecs_endpoint", ""),
                cdt_endpoint=ac.get("cdt_endpoint", "cdt.aliyuncs.com"),
                priority=ac.get("priority", 100),
            )
        except KeyError as e:
            raise ValueError(f"账号 {name} 缺少必填字段: {e}") from e
    if not accounts:
        raise ValueError("配置中未定义任何账号（accounts 为空）")

    # Telegram
    tg_raw = data.get("telegram") or {}
    if not isinstance(tg_raw, dict):
        raise ValueError("telegram 必须是对象")
    chat_ids = tg_raw.get("chat_ids", [])
    if not isinstance(chat_ids, list) or any(type(chat_id) is not int for chat_id in chat_ids):
        raise ValueError("telegram.chat_ids 必须是整数列表")
    bot_token = tg_raw.get("bot_token", "")
    if not isinstance(bot_token, str) or bot_token.strip().startswith("YOUR_"):
        raise ValueError("telegram.bot_token 必须为有效配置或空字符串")
    tg = TGCfg(bot_token=bot_token, chat_ids=chat_ids)

    # Thresholds（yaml 覆盖默认，再叠加环境变量）
    th_raw = data.get("thresholds", {})
    if th_raw is None:
        th_raw = {}
    if not isinstance(th_raw, dict):
        raise ValueError("thresholds 必须是对象")
    th = Thresholds()
    for k, v in th_raw.items():
        if k in _REMOVED_THRESHOLD_KEYS:
            continue  # 兼容旧 config.yaml；DNS 模块已移除
        if k not in _THRESHOLD_KEYS:
            LOGGER.warning("未知 thresholds 字段: %s，已忽略", k)
            continue
        cur = getattr(th, k)
        if type(cur) is float and type(v) in (int, float):
            try:
                v = float(v)
            except OverflowError:
                raise ValueError(f"thresholds.{k} 超出数值范围") from None
        if type(v) is not type(cur):
            raise ValueError(f"thresholds.{k} 类型无效，应为 {type(cur).__name__}")
        setattr(th, k, v)
    _apply_env_overrides(th)

    _validate_config(accounts, th)

    billing_raw = data.get("billing", {})
    if not isinstance(billing_raw, dict):
        raise ValueError("billing 必须是对象")
    enabled = billing_raw.get("enabled", False)
    if not isinstance(enabled, bool):
        raise ValueError("billing.enabled 必须是布尔值 true 或 false")
    bill_cfg = BillingCfg(enabled=enabled)
    raw_threshold = billing_raw.get("threshold_usd")
    if raw_threshold is not None:
        try:
            bill_cfg.threshold_usd = Decimal(str(raw_threshold))
        except (InvalidOperation, ValueError) as exc:
            raise ValueError("billing.threshold_usd 必须为正数或 null") from exc
        if not bill_cfg.threshold_usd.is_finite() or bill_cfg.threshold_usd <= 0:
            raise ValueError("billing.threshold_usd 必须为正数或 null")
        if not enabled:
            raise ValueError("设置 billing.threshold_usd 时必须启用 billing.enabled")
    for key in ("refresh_interval_min", "stale_sec"):
        value = billing_raw.get(key, getattr(bill_cfg, key))
        if type(value) is not int or value <= 0:
            raise ValueError(f"billing.{key} 必须为正整数")
        setattr(bill_cfg, key, value)
    if bill_cfg.stale_sec < bill_cfg.refresh_interval_min * 60:
        raise ValueError("billing.stale_sec 不能小于账单刷新间隔")
    scheduling_raw = data.get("scheduling", {})
    if not isinstance(scheduling_raw, dict):
        raise ValueError("scheduling 必须是对象")
    strategy = scheduling_raw.get("strategy", "balanced")
    if strategy not in ("balanced", "priority"):
        raise ValueError("scheduling.strategy 必须是 balanced 或 priority")
    page_raw = data.get("status_page", {})
    if not isinstance(page_raw, dict) or type(page_raw.get("enabled", False)) is not bool:
        raise ValueError("status_page 必须是对象，enabled 必须为布尔值")
    page_cfg = StatusPageCfg(**{k: page_raw[k] for k in ("enabled", "listen") if k in page_raw})
    parse_listen_address(page_cfg.listen)
    return Config(accounts=accounts, tg=tg, th=th, billing=bill_cfg,
                  scheduling=SchedulingCfg(strategy=strategy), status_page=page_cfg)
