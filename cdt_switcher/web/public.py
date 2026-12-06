"""Strict whitelist projection and masking for public read-only probe endpoints.

Public endpoints must never leak raw public IPs, service ports, ECS instance IDs,
billing amounts, account arrears, recent event logs, internal YAML account keys,
or third-party telemetry provider details. Every field emitted here is explicitly
constructed from a whitelist.
"""

from __future__ import annotations

import ipaddress
import math
import re
from collections.abc import Iterable, Mapping
from typing import Any, Optional

from ..models import (
    GS_BREAKER,
    GS_MULTI,
    GS_STEADY,
    GS_TRANSITION,
    GS_UNKNOWN,
    GS_ZERO,
    OBS_NOT_FOUND,
    OBS_RUNNING,
    OBS_STARTING,
    OBS_STOPPED_KM,
    OBS_STOPPED_SC,
    OBS_STOPPING,
    OBS_UNKNOWN,
)
from .queries import VALID_TRAFFIC_RANGES
from .snapshot import DEFAULT_STALE_AFTER_SEC, _format_iso, _scrub_text

_IPV4_RE = re.compile(r"\b(?:\d{1,3}\.){3}\d{1,3}\b")
_IPV6_RE = re.compile(r"(?i)(?:[0-9a-f]{1,4}:){2,}[0-9a-f:]*")
_ECS_INSTANCE_ID_RE = re.compile(r"\bi-[A-Za-z0-9]{8,}\b")

_ALLOWED_GLOBAL_STATES = frozenset({
    GS_STEADY,
    GS_TRANSITION,
    GS_BREAKER,
    GS_MULTI,
    GS_ZERO,
    GS_UNKNOWN,
})

_ALLOWED_TRANSITION_STEPS = frozenset({"T1", "T2", "T3", "T4", "T5"})

_ALLOWED_OBS_STATUS = frozenset({
    OBS_RUNNING,
    OBS_STARTING,
    OBS_STOPPING,
    OBS_STOPPED_SC,
    OBS_NOT_FOUND,
    OBS_UNKNOWN,
})

_ALLOWED_STRATEGIES = frozenset({"balanced", "priority"})

_PUBLIC_ELIGIBILITY_REASONS: dict[str, str] = {
    "实例观测状态未知": "状态待确认",
    "实例不存在": "节点不可用",
    "实例收到回收预警": "节点维护中",
    "账号欠费": "暂不可接管",
    "本月账单已达保护阈值": "触发保护阈值",
    "暂无流量快照": "暂无流量快照",
    "流量快照已过期": "流量快照已过期",
    "本月流量已达保护阈值": "本月流量已达保护阈值",
    "本月实时流量已达保护阈值": "本月实时流量已达保护阈值",
    "本月运行时长已达上限": "本月运行时长已达上限",
    "目标失败冷却中": "冷却中",
}

_PUBLIC_TRANSITION_REASONS: dict[str, tuple[str, str]] = {
    "quota_multi": ("quota_multi", "多节点触发不同的额度上限"),
    "manual": ("manual", "手动切换"),
    "traffic": ("traffic", "本月流量达到保护阈值"),
    "tmax": ("tmax", "本月运行时长达到上限"),
    "bill_budget": ("quota_limit", "触发保护阈值"),
    "spot_warn": ("node_protect", "节点保护切换"),
    "service_down": ("service_down", "服务连续探测失败"),
    "month_reset": ("month_reset", "月度额度重置后恢复"),
    "resume": ("resume", "恢复服务"),
    "no_eligible": ("no_eligible", "没有符合条件的可用节点"),
    "cleanup_multi": ("cleanup_multi", "检测到多台实例同时在线"),
    "adopt_running": ("adopt_running", "接管已运行节点"),
    "ineligible_running": ("ineligible_running", "已运行节点不符合当班条件"),
    "degraded_zero": ("degraded_zero", "当前没有在线节点"),
    "rollback": ("rollback", "切换失败后恢复原节点"),
    "manual_breaker": ("manual_breaker", "进入全局保护停机"),
}


def mask_public_ip(raw_eip: Any) -> Optional[str]:
    """Replace any non-empty public IP/host with a zero-bit-leak wildcard mask."""
    if not isinstance(raw_eip, str):
        return None
    s = raw_eip.strip()
    if not s:
        return None
    try:
        ip = ipaddress.ip_address(s)
        if isinstance(ip, ipaddress.IPv6Address) and ip.ipv4_mapped is None:
            return "****:****:****:****"
    except ValueError:
        pass
    return "***.***.***.***"


def _finite_number(value: Any) -> Optional[float]:
    if isinstance(value, bool) or value is None:
        return None
    try:
        num = float(value)
    except (TypeError, ValueError):
        return None
    return num if math.isfinite(num) else None


def _nonneg_int(value: Any) -> Optional[int]:
    if isinstance(value, bool) or not isinstance(value, int):
        return None
    return value if value >= 0 else None


def _clean_iso(value: Any) -> Optional[str]:
    return _format_iso(value)


def _collect_sensitive_account_tokens(cfg: Any) -> list[str]:
    found: set[str] = set()
    cfg_accounts = getattr(cfg, "accounts", None)
    if isinstance(cfg_accounts, Mapping):
        for ac in cfg_accounts.values():
            for attr in ("eip", "instance_id", "komari_uuid"):
                val = getattr(ac, attr, "")
                if isinstance(val, str) and val.strip():
                    found.add(val.strip())
    return sorted(found, key=len, reverse=True)


def _contains_sensitive_identifier(text: str, cfg: Any) -> bool:
    if _IPV4_RE.search(text) or _IPV6_RE.search(text) or _ECS_INSTANCE_ID_RE.search(text):
        return True
    lower = text.lower()
    for token in _collect_sensitive_account_tokens(cfg):
        if len(token) >= 4 and token.lower() in lower:
            return True
    return False


def _build_key_catalog(
    cfg: Any,
    extra_keys: Iterable[str] = (),
) -> tuple[dict[str, str], dict[str, int]]:
    """Map internal account keys deterministically to opaque public IDs (`node-1`, ...)."""
    key_map: dict[str, str] = {}
    index_map: dict[str, int] = {}
    cfg_accounts = getattr(cfg, "accounts", None)
    if isinstance(cfg_accounts, Mapping):
        for real_key in cfg_accounts.keys():
            rk = str(real_key)
            if rk not in key_map:
                idx = len(key_map) + 1
                key_map[rk] = f"node-{idx}"
                index_map[rk] = idx
    for raw_key in extra_keys:
        if not isinstance(raw_key, str) or not raw_key:
            continue
        if raw_key not in key_map:
            idx = len(key_map) + 1
            key_map[raw_key] = f"node-{idx}"
            index_map[raw_key] = idx
    return key_map, index_map


def _public_account_name(
    real_key: str,
    cfg: Any,
    idx: int,
    *,
    snapshot_name: Any = None,
    secrets: Iterable[str] = (),
) -> str:
    """Return configured display name (`instance_name`) or an opaque fallback (`节点 N`)."""
    del snapshot_name  # Never fall back to live ECS InstanceName or stale snapshot strings.
    cfg_accounts = getattr(cfg, "accounts", None)
    ac = cfg_accounts.get(real_key) if isinstance(cfg_accounts, Mapping) else None
    configured = str(getattr(ac, "instance_name", "") or "").strip() if ac is not None else ""
    if configured:
        cleaned = _scrub_text(configured, secrets).strip()
        if cleaned and "<redacted>" not in cleaned and not _contains_sensitive_identifier(cleaned, cfg):
            return cleaned[:160]
    return f"节点 {idx}"


def _public_obs_status(raw_status: Any) -> str:
    s = str(raw_status or "")
    # Mask KeepCharging billing-risk stop mode as standard standby for public visitors.
    if s == OBS_STOPPED_KM:
        return OBS_STOPPED_SC
    return s if s in _ALLOWED_OBS_STATUS else OBS_UNKNOWN


def _public_eligibility_reasons(raw_reasons: Any) -> list[str]:
    if not isinstance(raw_reasons, list):
        return []
    out: list[str] = []
    for item in raw_reasons:
        if not isinstance(item, str) or not item.strip():
            continue
        mapped = _PUBLIC_ELIGIBILITY_REASONS.get(item.strip(), "暂不可接管")
        if mapped not in out:
            out.append(mapped)
    return out


def _project_public_transition(
    raw_transition: Any,
    key_map: Mapping[str, str],
) -> Optional[dict[str, Any]]:
    if not isinstance(raw_transition, Mapping):
        return None
    raw_step = raw_transition.get("step")
    step = raw_step if isinstance(raw_step, str) and raw_step in _ALLOWED_TRANSITION_STEPS else None
    raw_from = raw_transition.get("from")
    raw_to = raw_transition.get("to")
    raw_reason = str(raw_transition.get("reason") or "").strip()
    reason, reason_label = _PUBLIC_TRANSITION_REASONS.get(
        raw_reason,
        ("switching", "调度执行中"),
    )
    raw_origin = raw_transition.get("origin_state")
    origin_state = (
        raw_origin
        if isinstance(raw_origin, str) and raw_origin in _ALLOWED_GLOBAL_STATES
        else None
    )
    return {
        "step": step,
        "from": key_map.get(str(raw_from)) if isinstance(raw_from, str) else None,
        "to": key_map.get(str(raw_to)) if isinstance(raw_to, str) else None,
        "reason": reason,
        "reason_label": reason_label,
        "origin_state": origin_state,
        "started_at": _clean_iso(raw_transition.get("started_at")),
        "breaker": bool(raw_transition.get("breaker", False)),
        "probe_ok": _nonneg_int(raw_transition.get("probe_ok")),
        "probe_required": _nonneg_int(raw_transition.get("probe_required")),
        "nostock_attempts": _nonneg_int(raw_transition.get("nostock_attempts")),
    }


def project_public_status(
    snapshot: Mapping[str, Any],
    cfg: Any,
    secrets: Iterable[str] = (),
) -> dict[str, Any]:
    """Build a strictly whitelisted public status payload from a full snapshot."""
    raw_accounts = snapshot.get("accounts")
    acc_list = raw_accounts if isinstance(raw_accounts, list) else []
    extra_keys = [
        str(a.get("key"))
        for a in acc_list
        if isinstance(a, Mapping) and isinstance(a.get("key"), str)
    ]
    key_map, index_map = _build_key_catalog(cfg, extra_keys)

    accounts_out: list[dict[str, Any]] = []
    for raw_acc in acc_list:
        if not isinstance(raw_acc, Mapping):
            continue
        real_key = raw_acc.get("key")
        if not isinstance(real_key, str) or not real_key:
            continue
        pub_key = key_map[real_key]
        idx = index_map[real_key]

        raw_probe = raw_acc.get("service_probe")
        service_probe = None
        if isinstance(raw_probe, Mapping) and isinstance(raw_probe.get("ok"), bool):
            checked_at = _clean_iso(raw_probe.get("checked_at"))
            if checked_at is not None:
                service_probe = {"ok": raw_probe["ok"], "checked_at": checked_at}

        raw_rt = raw_acc.get("realtime_traffic")
        realtime_traffic = None
        if isinstance(raw_rt, Mapping):
            realtime_traffic = {
                "provider": "",
                "gb": _finite_number(raw_rt.get("gb")),
                "updated_at": _clean_iso(raw_rt.get("updated_at")),
                "stale": bool(raw_rt.get("stale", True)),
                "error": None,
            }

        raw_region = raw_acc.get("region")
        region = _scrub_text(raw_region.strip(), secrets)[:64] if isinstance(raw_region, str) and raw_region.strip() else ""

        accounts_out.append({
            "key": pub_key,
            "name": _public_account_name(
                real_key,
                cfg,
                idx,
                snapshot_name=raw_acc.get("name"),
                secrets=secrets,
            ),
            "region": region,
            "eip": mask_public_ip(raw_acc.get("eip")),
            "status": _public_obs_status(raw_acc.get("status")),
            "observed_at": _clean_iso(raw_acc.get("observed_at")),
            "service_probe": service_probe,
            "quota_grace_until": _clean_iso(raw_acc.get("quota_grace_until")),
            "traffic_gb": _finite_number(raw_acc.get("traffic_gb")),
            "traffic_updated_at": _clean_iso(raw_acc.get("traffic_updated_at")),
            "traffic_current_month": (
                raw_acc.get("traffic_current_month")
                if isinstance(raw_acc.get("traffic_current_month"), bool)
                else None
            ),
            "traffic_stale": bool(raw_acc.get("traffic_stale", True)),
            "traffic_error": None,
            "realtime_traffic": realtime_traffic,
            "traffic_threshold_gb": _finite_number(raw_acc.get("traffic_threshold_gb")) or 0.0,
            "runtime_hours": _finite_number(raw_acc.get("runtime_hours")) or 0.0,
            "runtime_limit_hours": _finite_number(raw_acc.get("runtime_limit_hours")) or 0.0,
            "billing": None,
            "eligibility_reasons": _public_eligibility_reasons(raw_acc.get("eligibility_reasons")),
        })

    raw_summary = snapshot.get("summary")
    summary_map = raw_summary if isinstance(raw_summary, Mapping) else {}
    total_accounts = len(accounts_out)
    eligible_accounts = _nonneg_int(summary_map.get("eligible_accounts"))
    if eligible_accounts is None:
        eligible_accounts = sum(1 for a in accounts_out if not a["eligibility_reasons"])
    sampled_accounts = _nonneg_int(summary_map.get("traffic_sampled_accounts")) or 0
    missing_accounts = _nonneg_int(summary_map.get("traffic_missing_accounts"))
    if missing_accounts is None:
        missing_accounts = max(0, total_accounts - sampled_accounts)

    summary_out = {
        "total_accounts": total_accounts,
        "eligible_accounts": min(total_accounts, eligible_accounts),
        "total_traffic_gb": _finite_number(summary_map.get("total_traffic_gb")),
        "total_traffic_threshold_gb": _finite_number(summary_map.get("total_traffic_threshold_gb")) or 0.0,
        "traffic_sampled_accounts": min(total_accounts, sampled_accounts),
        "traffic_missing_accounts": missing_accounts,
        "traffic_incomplete": bool(summary_map.get("traffic_incomplete", missing_accounts > 0)),
        "total_billing_usd": None,
        "billing_sampled_accounts": 0,
        "billing_missing_accounts": 0,
        "billing_incomplete": False,
        "billing_enabled": False,
        "billing_guard_enabled": False,
        "has_stopped_km": False,
    }

    raw_stale = snapshot.get("stale_after_sec")
    stale_after_sec = (
        raw_stale
        if isinstance(raw_stale, int) and not isinstance(raw_stale, bool) and raw_stale > 0
        else DEFAULT_STALE_AFTER_SEC
    )
    raw_state = str(snapshot.get("state") or "")
    state = raw_state if raw_state in _ALLOWED_GLOBAL_STATES else GS_UNKNOWN
    raw_strategy = str(snapshot.get("scheduling_strategy") or "balanced")
    strategy = raw_strategy if raw_strategy in _ALLOWED_STRATEGIES else "balanced"
    raw_duty = snapshot.get("duty")
    duty = key_map.get(raw_duty) if isinstance(raw_duty, str) else None

    return {
        "generated_at": _clean_iso(snapshot.get("generated_at")),
        "stale_after_sec": stale_after_sec,
        "duty": duty,
        "state": state,
        "scheduling_strategy": strategy,
        "transition": _project_public_transition(snapshot.get("transition"), key_map),
        "summary": summary_out,
        "accounts": accounts_out,
        "events": [],
    }


def project_public_traffic(
    raw_traffic: Mapping[str, Any],
    cfg: Any,
    secrets: Iterable[str] = (),
) -> dict[str, Any]:
    """Build a strictly whitelisted public traffic trend payload."""
    raw_series = raw_traffic.get("series")
    series_list = raw_series if isinstance(raw_series, list) else []
    extra_keys = [
        str(item.get("account"))
        for item in series_list
        if isinstance(item, Mapping) and isinstance(item.get("account"), str)
    ]
    key_map, index_map = _build_key_catalog(cfg, extra_keys)

    series_out: list[dict[str, Any]] = []
    for item in series_list:
        if not isinstance(item, Mapping):
            continue
        real_key = item.get("account")
        if not isinstance(real_key, str) or not real_key:
            continue
        pub_key = key_map[real_key]
        idx = index_map[real_key]

        points_out: list[dict[str, Any]] = []
        raw_points = item.get("points")
        if isinstance(raw_points, list):
            for pt in raw_points:
                if not isinstance(pt, Mapping):
                    continue
                ts = _clean_iso(pt.get("ts"))
                gb = _finite_number(pt.get("gb"))
                if ts is not None and gb is not None:
                    points_out.append({"ts": ts, "gb": gb})

        gaps_out: list[dict[str, str]] = []
        raw_gaps = item.get("gaps")
        if isinstance(raw_gaps, list):
            for gap in raw_gaps:
                if not isinstance(gap, Mapping):
                    continue
                g_from = _clean_iso(gap.get("from"))
                g_to = _clean_iso(gap.get("to"))
                if g_from is not None and g_to is not None:
                    gaps_out.append({"from": g_from, "to": g_to})

        series_out.append({
            "account": pub_key,
            "name": _public_account_name(
                real_key,
                cfg,
                idx,
                snapshot_name=item.get("name"),
                secrets=secrets,
            ),
            "points": points_out,
            "gaps": gaps_out,
        })

    raw_range = str(raw_traffic.get("range") or "7d").strip().lower()
    safe_range = raw_range if raw_range in VALID_TRAFFIC_RANGES else "7d"
    return {
        "range": safe_range,
        "threshold_gb": _finite_number(raw_traffic.get("threshold_gb")) or 0.0,
        "series": series_out,
    }


def project_public_monthly(
    raw_monthly: Mapping[str, Any],
    cfg: Any,
    secrets: Iterable[str] = (),
) -> dict[str, Any]:
    """Build a strictly whitelisted public monthly analytics payload (billing stripped)."""
    raw_accounts = raw_monthly.get("accounts")
    acc_list = raw_accounts if isinstance(raw_accounts, list) else []
    extra_keys = [
        str(item.get("key"))
        for item in acc_list
        if isinstance(item, Mapping) and isinstance(item.get("key"), str)
    ]
    key_map, index_map = _build_key_catalog(cfg, extra_keys)

    accounts_out: list[dict[str, str]] = []
    real_keys_ordered: list[str] = []
    for item in acc_list:
        if not isinstance(item, Mapping):
            continue
        real_key = item.get("key")
        if not isinstance(real_key, str) or not real_key:
            continue
        real_keys_ordered.append(real_key)
        accounts_out.append({
            "key": key_map[real_key],
            "name": _public_account_name(
                real_key,
                cfg,
                index_map[real_key],
                snapshot_name=item.get("name"),
                secrets=secrets,
            ),
        })

    raw_months = raw_monthly.get("months")
    months_out = [str(m) for m in raw_months if isinstance(m, str)] if isinstance(raw_months, list) else []
    raw_data = raw_monthly.get("data")
    data_map = raw_data if isinstance(raw_data, Mapping) else {}

    data_out: dict[str, dict[str, dict[str, Any]]] = {}
    for month in months_out:
        m_raw = data_map.get(month)
        m_map = m_raw if isinstance(m_raw, Mapping) else {}
        month_entry: dict[str, dict[str, Any]] = {}
        for real_key in real_keys_ordered:
            pub_key = key_map[real_key]
            rec = m_map.get(real_key)
            rec_map = rec if isinstance(rec, Mapping) else {}
            month_entry[pub_key] = {
                "runtime_hours": _finite_number(rec_map.get("runtime_hours")) or 0.0,
                "runtime_sampled": bool(rec_map.get("runtime_sampled", False)),
                "peak_traffic_gb": _finite_number(rec_map.get("peak_traffic_gb")),
                "billing_usd": None,
            }
        data_out[month] = month_entry

    return {
        "months": months_out,
        "accounts": accounts_out,
        "data": data_out,
    }
