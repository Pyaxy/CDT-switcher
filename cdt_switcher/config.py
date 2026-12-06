"""Logging setup, YAML configuration loading, env overrides, and validation."""

from __future__ import annotations

import ipaddress
import logging
import math
import os
import re
from dataclasses import fields
from decimal import Decimal, InvalidOperation
from urllib.parse import urlsplit
from zoneinfo import ZoneInfoNotFoundError

import yaml

from . import clock
from .models import (
    AccountCfg,
    BillingCfg,
    Config,
    LOGGER,
    RealtimeTrafficCfg,
    SchedulingCfg,
    TGCfg,
    Thresholds,
    WebUICfg,
)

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
_TOP_LEVEL_KEYS = {
    "accounts", "telegram", "thresholds", "billing", "scheduling", "web_ui", "realtime_traffic",
}
_TG_KEYS = {f.name for f in fields(TGCfg)}
_WEB_UI_KEYS = {f.name for f in fields(WebUICfg)}
_REALTIME_TRAFFIC_KEYS = {f.name for f in fields(RealtimeTrafficCfg)}

_LOOPBACK_IPV4 = ipaddress.IPv4Address("127.0.0.1")
_LOOPBACK_IPV6 = ipaddress.IPv6Address("::1")
_BRACKETED_LISTEN_RE = re.compile(r"^\[([^\]]+)\]:([0-9]+)$")
_BRACKETED_HOST_RE = re.compile(r"^\[([^\]]+)\](?::([0-9]+))?$")
_DIGITS_RE = re.compile(r"^[0-9]+$")
_HOST_LABEL_RE = re.compile(r"^[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?$")


def parse_web_listen_address(listen: str, allow_remote: bool = False) -> tuple[str, int]:
    """Validate and parse web_ui.listen address; defaults to strict loopback only."""
    if not isinstance(listen, str):
        raise ValueError("web_ui.listen 必须是字符串")
    if not listen or listen != listen.strip() or any(ch.isspace() for ch in listen):
        raise ValueError(f"web_ui.listen 格式无效: {listen!r}")

    if listen.startswith("["):
        match = _BRACKETED_LISTEN_RE.fullmatch(listen)
        if not match:
            raise ValueError(f"web_ui.listen 必须为 [<ipv6>]:<port> 格式: {listen!r}")
        host_raw, port_raw = match.group(1), match.group(2)
        try:
            ip = ipaddress.ip_address(host_raw)
        except ValueError as exc:
            raise ValueError(f"web_ui.listen 包含无效 IPv6 地址: {listen!r}") from exc
        if not isinstance(ip, ipaddress.IPv6Address):
            raise ValueError(f"web_ui.listen 方括号内必须是 IPv6 地址: {listen!r}")
        if not allow_remote and ip != _LOOPBACK_IPV6:
            raise ValueError(
                f"web_ui.listen 默认仅允许回环地址 127.0.0.1 或 ::1（需绑定非回环地址请开启 allow_remote）: {listen!r}"
            )
        canonical_host = str(ip)
    else:
        if listen.count(":") != 1:
            raise ValueError(
                f"web_ui.listen 必须为 <ipv4>:<port> 或 [<ipv6>]:<port> 格式: {listen!r}"
            )
        host_raw, port_raw = listen.split(":", 1)
        if not host_raw or not _DIGITS_RE.fullmatch(port_raw):
            raise ValueError(f"web_ui.listen 格式无效: {listen!r}")
        try:
            ip = ipaddress.ip_address(host_raw)
        except ValueError as exc:
            raise ValueError(
                f"web_ui.listen 仅允许字面 IPv4/IPv6 地址: {listen!r}"
            ) from exc
        if not isinstance(ip, ipaddress.IPv4Address):
            raise ValueError(f"web_ui.listen 的 IPv6 地址须使用方括号: {listen!r}")
        if not allow_remote and ip != _LOOPBACK_IPV4:
            raise ValueError(
                f"web_ui.listen 默认仅允许回环地址 127.0.0.1 或 ::1（需绑定非回环地址请开启 allow_remote）: {listen!r}"
            )
        canonical_host = str(ip)

    port = int(port_raw)
    if port < 0 or port > 65535:
        raise ValueError(f"web_ui.listen 端口超出范围 (0-65535): {listen!r}")
    return canonical_host, port


def _validate_trusted_hosts(raw: object) -> list[str]:
    """Validate web_ui.trusted_hosts entries (host or host:port, no scheme/path/whitespace)."""
    if not isinstance(raw, list):
        raise ValueError("web_ui.trusted_hosts 必须是主机名字符串列表")
    normalized: list[str] = []
    seen: set[str] = set()
    for item in raw:
        if not isinstance(item, str) or not item:
            raise ValueError("web_ui.trusted_hosts 的每一项必须是非空字符串")
        if any(
            ch.isspace() or ord(ch) < 0x20 or ord(ch) == 0x7F or ch in "/\\?#@,"
            for ch in item
        ):
            raise ValueError(f"web_ui.trusted_hosts 包含非法主机名（不得包含协议、路径或空白）: {item!r}")
        if "://" in item:
            raise ValueError(f"web_ui.trusted_hosts 不得包含协议前缀: {item!r}")

        if item.startswith("["):
            match = _BRACKETED_HOST_RE.fullmatch(item)
            if not match:
                raise ValueError(f"web_ui.trusted_hosts IPv6 格式无效: {item!r}")
            inner, port_raw = match.group(1), match.group(2)
            try:
                ip = ipaddress.ip_address(inner)
            except ValueError as exc:
                raise ValueError(f"web_ui.trusted_hosts IPv6 地址无效: {item!r}") from exc
            if not isinstance(ip, ipaddress.IPv6Address):
                raise ValueError(f"web_ui.trusted_hosts 方括号内必须是 IPv6 地址: {item!r}")
            if port_raw is not None:
                port = int(port_raw)
                if not 1 <= port <= 65535:
                    raise ValueError(f"web_ui.trusted_hosts 端口无效: {item!r}")
                entry = f"[{ip}]:{port}"
            else:
                entry = f"[{ip}]"
        else:
            if item.count(":") > 1:
                raise ValueError(f"web_ui.trusted_hosts 格式无效（IPv6 须使用方括号）: {item!r}")
            host_part, sep, port_raw = item.partition(":")
            if not host_part:
                raise ValueError(f"web_ui.trusted_hosts 主机名为空: {item!r}")
            port_suffix = ""
            if sep:
                if not _DIGITS_RE.fullmatch(port_raw):
                    raise ValueError(f"web_ui.trusted_hosts 端口无效: {item!r}")
                port = int(port_raw)
                if not 1 <= port <= 65535:
                    raise ValueError(f"web_ui.trusted_hosts 端口无效: {item!r}")
                port_suffix = f":{port}"
            try:
                ip = ipaddress.ip_address(host_part)
                if not isinstance(ip, ipaddress.IPv4Address):
                    raise ValueError(f"web_ui.trusted_hosts IPv6 须使用方括号: {item!r}")
                canonical_host = str(ip)
            except ValueError:
                if len(host_part) > 253 or host_part.startswith(".") or host_part.endswith("."):
                    raise ValueError(f"web_ui.trusted_hosts 主机名无效: {item!r}") from None
                labels = host_part.split(".")
                if not all(_HOST_LABEL_RE.fullmatch(label) for label in labels):
                    raise ValueError(f"web_ui.trusted_hosts 主机名无效: {item!r}") from None
                canonical_host = host_part.lower()
            entry = f"{canonical_host}{port_suffix}"

        if entry not in seen:
            seen.add(entry)
            normalized.append(entry)
    return normalized


def _mask_access_key_id(value: str) -> str:
    raw = str(value or "").strip()
    if not raw:
        return ""
    if len(raw) <= 8:
        return "****"
    return f"{raw[:4]}****{raw[-4:]}"


def _mask_chat_id(chat_id: int) -> str:
    s = str(chat_id)
    if len(s) <= 4:
        return "***"
    return f"***{s[-4:]}"


def mask_config_for_web(cfg: Config) -> dict:
    """Return a JSON-safe, secret-free representation of Config for Web UI /api/config."""
    accounts_out = []
    for key, ac in cfg.accounts.items():
        accounts_out.append({
            "key": key,
            "instance_name": ac.instance_name,
            "region": ac.region,
            "instance_id": ac.instance_id,
            "eip": ac.eip,
            "service_port": ac.service_port,
            "priority": ac.priority,
            "ecs_endpoint": ac.ecs_endpoint,
            "cdt_endpoint": ac.cdt_endpoint,
            "komari_uuid": ac.komari_uuid,
            "access_key_id": _mask_access_key_id(ac.access_key_id),
            "access_key_secret_configured": bool(ac.access_key_secret and ac.access_key_secret.strip()),
        })

    thresholds_out = {
        f.name: (list(getattr(cfg.th, f.name)) if isinstance(getattr(cfg.th, f.name), list) else getattr(cfg.th, f.name))
        for f in fields(Thresholds)
    }

    return {
        "scheduling": {
            "strategy": cfg.scheduling.strategy,
        },
        "accounts": accounts_out,
        "thresholds": thresholds_out,
        "billing": {
            "enabled": bool(cfg.billing.enabled),
            "threshold_usd": (
                float(cfg.billing.threshold_usd)
                if cfg.billing.threshold_usd is not None and cfg.billing.threshold_usd.is_finite()
                else None
            ),
            "refresh_interval_min": cfg.billing.refresh_interval_min,
            "stale_sec": cfg.billing.stale_sec,
        },
        "realtime_traffic": {
            "enabled": bool(cfg.realtime_traffic.enabled),
            "provider": cfg.realtime_traffic.provider,
            "base_url": cfg.realtime_traffic.base_url,
            "api_key_configured": bool(cfg.realtime_traffic.api_key and cfg.realtime_traffic.api_key.strip()),
            "interval_sec": cfg.realtime_traffic.interval_sec,
            "stale_sec": cfg.realtime_traffic.stale_sec,
            "max_rate_mbps": cfg.realtime_traffic.max_rate_mbps,
            "counter_timezone": cfg.realtime_traffic.counter_timezone,
        },
        "telegram": {
            "enabled": bool(cfg.tg.enabled),
            "bot_token_configured": bool(cfg.tg.bot_token and cfg.tg.bot_token.strip()),
            "chat_id_count": len(cfg.tg.chat_ids),
            "chat_ids_masked": [_mask_chat_id(cid) for cid in cfg.tg.chat_ids],
        },
        "web_ui": {
            "enabled": bool(cfg.web_ui.enabled),
            "listen": cfg.web_ui.listen,
            "password_configured": bool(cfg.web_ui.password and cfg.web_ui.password.strip()),
            "password_hashed": bool(cfg.web_ui.password.startswith("scrypt$")),
            "trust_proxy": bool(cfg.web_ui.trust_proxy),
            "trusted_hosts": list(cfg.web_ui.trusted_hosts),
            "allow_remote": bool(cfg.web_ui.allow_remote),
            "session_ttl_hours": cfg.web_ui.session_ttl_hours,
            "read_only": bool(cfg.web_ui.read_only),
            "public_access": bool(cfg.web_ui.public_access),
            "static_path": cfg.web_ui.static_path,
        },
        "env_overrides": dict(cfg.env_overrides),
    }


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


def _apply_env_overrides(th: Thresholds) -> dict[str, str]:
    """用环境变量覆盖 thresholds 中对应字段，返回生效的覆盖映射。"""
    applied: dict[str, str] = {}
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
        applied[f"thresholds.{attr}"] = env_key
    return applied


def _validate_config(accounts: dict[str, AccountCfg], th: Thresholds) -> None:
    """启动前拒绝会让调度器失效或导致错误控制目标的配置。"""
    if not accounts:
        raise ValueError("配置中未定义任何账号（accounts 为空）")
    instance_ids: set[str] = set()
    komari_uuids: set[str] = set()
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
        if not isinstance(ac.komari_uuid, str):
            raise ValueError(f"账号 {name} 的 komari_uuid 必须是字符串")
        ac.komari_uuid = ac.komari_uuid.strip()
        if ac.komari_uuid:
            if ac.komari_uuid.startswith("YOUR_"):
                raise ValueError(f"账号 {name} 的 komari_uuid 仍使用示例占位符")
            if ac.komari_uuid in komari_uuids:
                raise ValueError(f"komari_uuid 重复: {ac.komari_uuid}")
            komari_uuids.add(ac.komari_uuid)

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
    if "status_page" in data:
        sp_raw = data.get("status_page")
        if isinstance(sp_raw, dict) and bool(sp_raw.get("enabled")):
            LOGGER.warning(
                "检测到旧配置节 status_page（且已启用），该功能已移除并由 web_ui 取代；"
                "原状态页不会自动启动，请尽快将配置迁移至 web_ui（本次启动已忽略 status_page）"
            )
        else:
            LOGGER.warning(
                "检测到已废弃的旧配置节 status_page，该功能已移除并由 web_ui 取代；"
                "本次启动已忽略 status_page，建议从配置文件中删除或迁移至 web_ui"
            )
    for key in data.keys() - _TOP_LEVEL_KEYS - {"status_page"}:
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
                komari_uuid=ac.get("komari_uuid", ""),
            )
        except KeyError as e:
            raise ValueError(f"账号 {name} 缺少必填字段: {e}") from e
    if not accounts:
        raise ValueError("配置中未定义任何账号（accounts 为空）")

    # Telegram（一等可选模块）
    if "telegram" not in data or data.get("telegram") is None:
        tg = TGCfg(bot_token="", chat_ids=[], enabled=False)
    else:
        tg_raw = data.get("telegram")
        if not isinstance(tg_raw, dict):
            raise ValueError("telegram 必须是对象")
        for k in tg_raw:
            if k not in _TG_KEYS:
                LOGGER.warning("未知 telegram 字段: %s，已忽略", k)
        raw_bot_token = tg_raw.get("bot_token", "")
        if "enabled" in tg_raw:
            tg_enabled = tg_raw["enabled"]
            if type(tg_enabled) is not bool:
                raise ValueError("telegram.enabled 必须是布尔值 true 或 false")
        else:
            if not isinstance(raw_bot_token, str):
                raise ValueError("telegram.bot_token 必须是字符串")
            tg_enabled = bool(raw_bot_token.strip())
        if not tg_enabled:
            tg = TGCfg(bot_token="", chat_ids=[], enabled=False)
        else:
            if not isinstance(raw_bot_token, str):
                raise ValueError("telegram.bot_token 必须是字符串")
            bot_token = raw_bot_token.strip()
            if not bot_token or bot_token.startswith("YOUR_"):
                raise ValueError("启用 telegram 时，telegram.bot_token 必须为有效配置且不能使用示例占位符")
            chat_ids = tg_raw.get("chat_ids", [])
            if not isinstance(chat_ids, list) or any(type(chat_id) is not int for chat_id in chat_ids):
                raise ValueError("telegram.chat_ids 必须是整数列表")
            tg = TGCfg(bot_token=bot_token, chat_ids=list(chat_ids), enabled=True)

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
    env_overrides = _apply_env_overrides(th)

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
    web_raw = data.get("web_ui", {})
    if web_raw is None:
        web_raw = {}
    if not isinstance(web_raw, dict):
        raise ValueError("web_ui 必须是对象")
    for k in web_raw:
        if k not in _WEB_UI_KEYS:
            LOGGER.warning("未知 web_ui 字段: %s，已忽略", k)
    web_enabled = web_raw.get("enabled", False)
    web_trust_proxy = web_raw.get("trust_proxy", False)
    web_allow_remote = web_raw.get("allow_remote", False)
    web_read_only = web_raw.get("read_only", False)
    web_public_access = web_raw.get("public_access", False)
    for bname, bval in (
        ("enabled", web_enabled),
        ("trust_proxy", web_trust_proxy),
        ("allow_remote", web_allow_remote),
        ("read_only", web_read_only),
        ("public_access", web_public_access),
    ):
        if type(bval) is not bool:
            raise ValueError(f"web_ui.{bname} 必须是布尔值 true 或 false")
    web_listen = web_raw.get("listen", WebUICfg.listen)
    parse_web_listen_address(web_listen, allow_remote=web_allow_remote)
    web_trusted_hosts = _validate_trusted_hosts(web_raw.get("trusted_hosts", []))
    web_session_ttl = web_raw.get("session_ttl_hours", WebUICfg.session_ttl_hours)
    if type(web_session_ttl) is not int or not 1 <= web_session_ttl <= 8760:
        raise ValueError("web_ui.session_ttl_hours 必须是 1..8760 的整数")
    web_static_path = web_raw.get("static_path", "")
    if not isinstance(web_static_path, str):
        raise ValueError("web_ui.static_path 必须是字符串")
    web_static_path = web_static_path.strip()
    web_password = web_raw.get("password", "")
    if not isinstance(web_password, str):
        raise ValueError("web_ui.password 必须是字符串")
    env_web_password = os.environ.get("WEB_UI_PASSWORD")
    if env_web_password is not None and env_web_password != "":
        web_password = env_web_password
        env_overrides["web_ui.password"] = "WEB_UI_PASSWORD"
    if web_enabled:
        if web_password.strip().startswith("YOUR_"):
            raise ValueError("web_ui.password 仍使用示例占位符")
        if (not web_read_only) or bool(web_trusted_hosts) or web_allow_remote or web_trust_proxy or web_public_access:
            if not web_password.strip():
                raise ValueError(
                    "启用 web_ui（非只读、开启 public_access、配置了 trusted_hosts、开启 allow_remote 或 trust_proxy）时必须设置 web_ui.password 或环境变量 WEB_UI_PASSWORD"
                )
    web_cfg = WebUICfg(
        enabled=web_enabled,
        listen=web_listen,
        password=web_password,
        trust_proxy=web_trust_proxy,
        trusted_hosts=web_trusted_hosts,
        allow_remote=web_allow_remote,
        session_ttl_hours=web_session_ttl,
        read_only=web_read_only,
        public_access=web_public_access,
        static_path=web_static_path,
    )

    rt_raw = data.get("realtime_traffic", {})
    if rt_raw is None:
        rt_raw = {}
    if not isinstance(rt_raw, dict):
        raise ValueError("realtime_traffic 必须是对象")
    for k in rt_raw:
        if k not in _REALTIME_TRAFFIC_KEYS:
            LOGGER.warning("未知 realtime_traffic 字段: %s，已忽略", k)
    rt_enabled = rt_raw.get("enabled", False)
    if type(rt_enabled) is not bool:
        raise ValueError("realtime_traffic.enabled 必须是布尔值 true 或 false")
    rt_provider = rt_raw.get("provider", "komari")
    if not isinstance(rt_provider, str) or rt_provider != "komari":
        raise ValueError("realtime_traffic.provider 目前仅支持 komari")
    rt_base_url = rt_raw.get("base_url", "http://127.0.0.1:25774")
    if not isinstance(rt_base_url, str) or not rt_base_url.strip():
        raise ValueError("realtime_traffic.base_url 必须是非空 URL 字符串")
    rt_base_url = rt_base_url.strip().rstrip("/")
    try:
        parsed_url = urlsplit(rt_base_url)
        port = parsed_url.port
    except ValueError:
        raise ValueError("realtime_traffic.base_url 必须是有效的 http/https URL") from None
    if (parsed_url.scheme not in ("http", "https") or not parsed_url.hostname
            or parsed_url.username is not None or port == 0 or "?" in rt_base_url or "#" in rt_base_url
            or any(ch.isspace() for ch in rt_base_url)):
        raise ValueError("realtime_traffic.base_url 必须是有效的 http/https 基址")
    rt_api_key = rt_raw.get("api_key", "")
    if not isinstance(rt_api_key, str):
        raise ValueError("realtime_traffic.api_key 必须是字符串")
    rt_api_key = rt_api_key.strip()
    if rt_api_key.startswith("YOUR_"):
        raise ValueError("realtime_traffic.api_key 仍使用示例占位符")
    rt_interval = rt_raw.get("interval_sec", 60)
    if type(rt_interval) is not int or rt_interval <= 0:
        raise ValueError("realtime_traffic.interval_sec 必须是正整数")
    rt_stale = rt_raw.get("stale_sec", 300)
    if type(rt_stale) is not int or rt_stale <= 0:
        raise ValueError("realtime_traffic.stale_sec 必须是正整数")
    if rt_stale < rt_interval:
        raise ValueError("realtime_traffic.stale_sec 不能小于 interval_sec")
    raw_rate = rt_raw.get("max_rate_mbps", 1200.0)
    if type(raw_rate) not in (int, float):
        raise ValueError("realtime_traffic.max_rate_mbps 必须是正数")
    try:
        rt_rate = float(raw_rate)
    except OverflowError as exc:
        raise ValueError("realtime_traffic.max_rate_mbps 超出数值范围") from exc
    if not math.isfinite(rt_rate) or rt_rate <= 0:
        raise ValueError("realtime_traffic.max_rate_mbps 必须是有限正数")
    if rt_enabled:
        missing_uuids = [name for name, ac in accounts.items() if not ac.komari_uuid]
        if missing_uuids:
            raise ValueError(
                f"启用 realtime_traffic 时，以下账号缺少 komari_uuid: {', '.join(missing_uuids)}"
            )
        if "counter_timezone" not in rt_raw:
            raise ValueError("启用 realtime_traffic 时，必须配置 realtime_traffic.counter_timezone")
    rt_timezone = rt_raw.get("counter_timezone", RealtimeTrafficCfg.counter_timezone)
    if not isinstance(rt_timezone, str) or not rt_timezone.strip():
        raise ValueError("realtime_traffic.counter_timezone 必须是有效的 IANA 时区")
    rt_timezone = rt_timezone.strip()
    try:
        clock.monthly_counter_timezone(rt_timezone)
    except (ValueError, ZoneInfoNotFoundError):
        raise ValueError("realtime_traffic.counter_timezone 必须是有效的 IANA 时区") from None
    rt_cfg = RealtimeTrafficCfg(
        enabled=rt_enabled,
        provider=rt_provider,
        base_url=rt_base_url,
        api_key=rt_api_key,
        interval_sec=rt_interval,
        stale_sec=rt_stale,
        max_rate_mbps=rt_rate,
        counter_timezone=rt_timezone,
    )
    return Config(
        accounts=accounts,
        tg=tg,
        th=th,
        billing=bill_cfg,
        scheduling=SchedulingCfg(strategy=strategy),
        web_ui=web_cfg,
        realtime_traffic=rt_cfg,
        env_overrides=env_overrides,
    )
