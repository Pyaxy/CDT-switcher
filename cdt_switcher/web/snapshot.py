"""Sanitized status snapshot builder and SQLite singleton persistence for Web UI."""

from __future__ import annotations

import json
import logging
import math
import os
import re
import sqlite3
import threading
import time
from collections.abc import Iterable, Mapping
from datetime import datetime
from decimal import Decimal
from typing import Any
from urllib.parse import quote

from ..clock import APP_TZ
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
    STEP_T5,
    _REASON_UI,
)
from ..realtime_traffic import KOMARI_MISSING_ERROR, KOMARI_OFFLINE_ERROR

LOGGER = logging.getLogger("cdt_switcher.status_snapshot")

DEFAULT_STALE_AFTER_SEC = 180
MAX_EVENTS = 10

_BOT_TOKEN_RE = re.compile(r"bot[0-9]{4,}:[A-Za-z0-9_-]{8,}")
_AK_PREFIX_RE = re.compile(r"\bLTAI[A-Za-z0-9]{10,}\b")
_CRED_KV_RE = re.compile(
    r"(?i)\b(access_key_id|access_key_secret|bot_token|api_key|password|AccessKeyId|SecurityToken|Signature)\s*([:=])\s*['\"]?([^\s,&;\"'<>]+)"
)
_RAW_CLOUD_ERROR_RE = re.compile(
    r"(?i)(Traceback\s*\(|TeaException|RequestId|HostId|SignatureDoesNotMatch|InvalidAccessKeyId|https?://|<Error>|\"Code\"\s*:)"
)
_UTC8_STAMP_RE = re.compile(r"^(\d{4}-\d{2}-\d{2}) (\d{2}:\d{2}:\d{2}) UTC\+8$")
_SECRET_KEYS = frozenset({
    "access_key_id",
    "access_key_secret",
    "bot_token",
    "api_key",
    "password",
    "security_token",
    "signature",
})


def empty_snapshot(stale_after_sec: int = DEFAULT_STALE_AFTER_SEC) -> dict[str, Any]:
    """Return initial unknown snapshot so UI marks it stale until first publish."""
    safe_stale = stale_after_sec if isinstance(stale_after_sec, int) and stale_after_sec > 0 else DEFAULT_STALE_AFTER_SEC
    return {
        "generated_at": None,
        "stale_after_sec": safe_stale,
        "duty": None,
        "state": GS_UNKNOWN,
        "scheduling_strategy": "balanced",
        "transition": None,
        "summary": {
            "total_accounts": 0,
            "eligible_accounts": 0,
            "total_traffic_gb": None,
            "total_traffic_threshold_gb": 0.0,
            "traffic_sampled_accounts": 0,
            "traffic_missing_accounts": 0,
            "traffic_incomplete": False,
            "total_billing_usd": None,
            "billing_sampled_accounts": 0,
            "billing_missing_accounts": 0,
            "billing_incomplete": False,
            "billing_enabled": False,
            "billing_guard_enabled": False,
            "has_stopped_km": False,
        },
        "accounts": [],
        "events": [],
    }


def _now_iso() -> str:
    return datetime.now(APP_TZ).isoformat(timespec="seconds")


def _parse_dt(value: Any) -> datetime | None:
    if not isinstance(value, str):
        return None
    raw = value.strip()
    if not raw:
        return None
    m = _UTC8_STAMP_RE.fullmatch(raw)
    if m:
        raw = f"{m.group(1)}T{m.group(2)}+08:00"
    elif raw.endswith("Z"):
        raw = raw[:-1] + "+00:00"
    try:
        dt = datetime.fromisoformat(raw)
    except ValueError:
        return None
    if dt.tzinfo is None:
        return dt.replace(tzinfo=APP_TZ)
    return dt.astimezone(APP_TZ)


def _format_iso(value: Any) -> str | None:
    dt = _parse_dt(value)
    if dt is None:
        return None
    return dt.isoformat(timespec="seconds")


def _format_epoch_or_iso(value: Any) -> str | None:
    if isinstance(value, bool) or value is None:
        return None
    if isinstance(value, (int, float)):
        try:
            if not math.isfinite(value) or value <= 0:
                return None
            return datetime.fromtimestamp(float(value), tz=APP_TZ).isoformat(timespec="seconds")
        except (OSError, OverflowError, ValueError):
            return None
    return _format_iso(value)


def _is_fresh_ts(ts_value: Any, ref_dt: datetime, max_age_sec: int) -> bool:
    dt = _parse_dt(ts_value)
    if dt is None:
        return False
    if dt.strftime("%Y-%m") != ref_dt.strftime("%Y-%m"):
        return False
    age = (ref_dt - dt).total_seconds()
    return -300 <= age <= max_age_sec


def collect_secrets(cfg: Any) -> list[str]:
    found: set[str] = set()
    if cfg is not None:
        tg = getattr(cfg, "tg", None)
        bot_token = getattr(tg, "bot_token", "") if tg is not None else ""
        if isinstance(bot_token, str) and bot_token.strip():
            found.add(bot_token.strip())
        rt = getattr(cfg, "realtime_traffic", None)
        api_key = getattr(rt, "api_key", "") if rt is not None else ""
        if isinstance(api_key, str) and api_key.strip():
            found.add(api_key.strip())
        web_ui = getattr(cfg, "web_ui", None)
        web_pw = getattr(web_ui, "password", "") if web_ui is not None else ""
        if isinstance(web_pw, str) and web_pw.strip():
            found.add(web_pw.strip())
        accounts = getattr(cfg, "accounts", {}) or {}
        if isinstance(accounts, Mapping):
            for ac in accounts.values():
                for attr in ("access_key_id", "access_key_secret"):
                    val = getattr(ac, attr, "")
                    if isinstance(val, str) and val.strip():
                        found.add(val.strip())
    expanded: set[str] = set(found)
    for sec in found:
        if len(sec) >= 6:
            enc = quote(sec, safe="")
            if enc and enc != sec:
                expanded.add(enc)
    return sorted(expanded, key=len, reverse=True)


def _scrub_text(text: str, secrets: Iterable[str] = ()) -> str:
    cleaned = "".join(
        ch if (ch == "\n" or ch == "\t" or (ord(ch) >= 0x20 and ord(ch) != 0x7F)) else " "
        for ch in text
    )
    cleaned = _BOT_TOKEN_RE.sub("bot<redacted>", cleaned)
    cleaned = _AK_PREFIX_RE.sub("<redacted>", cleaned)
    cleaned = _CRED_KV_RE.sub(r"\1\2<redacted>", cleaned)
    for sec in secrets:
        if not sec:
            continue
        if len(sec) >= 6:
            cleaned = cleaned.replace(sec, "<redacted>")
        elif len(sec) >= 4:
            cleaned = re.sub(
                rf"(?<![A-Za-z0-9_]){re.escape(sec)}(?![A-Za-z0-9_])",
                "<redacted>",
                cleaned,
            )
    return cleaned


def _sanitize_error(
    err: Any,
    secrets: Iterable[str] = (),
    *,
    generic_error: str = "账单查询异常，请查看本地日志",
) -> str | None:
    if not isinstance(err, str) or not err.strip():
        return None
    scrubbed = _scrub_text(err.strip(), secrets)
    if _RAW_CLOUD_ERROR_RE.search(scrubbed):
        return generic_error
    return scrubbed[:300]


def _sanitize_value(value: Any, secrets: Iterable[str] = ()) -> Any:
    if value is None or isinstance(value, (bool, int)):
        return value
    if isinstance(value, float):
        return value if math.isfinite(value) else None
    if isinstance(value, Decimal):
        return float(value) if value.is_finite() else None
    if isinstance(value, str):
        return _scrub_text(value, secrets)
    if isinstance(value, list):
        return [_sanitize_value(item, secrets) for item in value]
    if isinstance(value, dict):
        out: dict[str, Any] = {}
        for k, v in value.items():
            key_str = str(k)
            if key_str.lower() in _SECRET_KEYS:
                continue
            out[key_str] = _sanitize_value(v, secrets)
        return out
    return _scrub_text(str(value), secrets)


def _finite_float(val: Any) -> float | None:
    if isinstance(val, bool):
        return None
    try:
        num = float(val)
    except (TypeError, ValueError):
        return None
    return num if math.isfinite(num) else None


def _display_name(rotator: Any, key: str, ac: Any, instance_names: Mapping[str, str]) -> str:
    raw = (getattr(ac, "instance_name", "") or "") or instance_names.get(key, "") or key
    cleaned = "".join(ch if ch.isprintable() else " " for ch in str(raw)).strip()
    return (cleaned or key)[:160]


_VALID_ORIGIN_STATES = frozenset({GS_STEADY, GS_ZERO, GS_MULTI, GS_BREAKER})


def _build_transition_info(tr: Mapping[str, Any], probe_required: int) -> dict[str, Any]:
    meta = tr.get("meta") if isinstance(tr.get("meta"), Mapping) else {}
    raw_reason = meta.get("reason") if "reason" in meta else tr.get("reason")
    reason = str(raw_reason) if isinstance(raw_reason, str) and raw_reason.strip() else None
    reason_label = _REASON_UI.get(reason, reason) if reason else None
    raw_origin = meta.get("origin_state") if "origin_state" in meta else tr.get("origin_state")
    origin_state = str(raw_origin) if isinstance(raw_origin, str) and raw_origin in _VALID_ORIGIN_STATES else None
    try:
        probe_ok = max(0, int(meta.get("t3_success", 0) or 0))
    except (TypeError, ValueError):
        probe_ok = 0
    try:
        nostock_attempts = max(0, int(meta.get("t2_backoff_idx", 0) or 0))
    except (TypeError, ValueError):
        nostock_attempts = 0
    return {
        "step": tr.get("step"),
        "from": tr.get("from"),
        "to": tr.get("to"),
        "reason": reason,
        "reason_label": reason_label,
        "origin_state": origin_state,
        "started_at": _format_epoch_or_iso(tr.get("started_at")),
        "breaker": bool(tr.get("breaker", False)),
        "probe_ok": probe_ok,
        "probe_required": max(1, int(probe_required)),
        "nostock_attempts": nostock_attempts,
    }


def _derive_state(
    accounts: list[str],
    obs: Mapping[str, Any],
    state_data: Mapping[str, Any],
    *,
    probe_required: int = 3,
) -> tuple[str, str | None, dict[str, Any] | None]:
    raw_tr = state_data.get("transition")
    tr = raw_tr if isinstance(raw_tr, dict) and raw_tr else None
    transition_out = _build_transition_info(tr, probe_required) if tr is not None else None
    breaker_active = bool(state_data.get("breaker_latched")) or state_data.get("global_state") == GS_BREAKER
    duty_raw = state_data.get("duty_account")
    persisted_duty = duty_raw if isinstance(duty_raw, str) and duty_raw in accounts else None

    any_unknown = any(
        a not in obs or getattr(obs[a], "obs", OBS_UNKNOWN) == OBS_UNKNOWN
        for a in accounts
    )
    if any_unknown:
        if breaker_active or (tr is not None and tr.get("breaker")):
            duty = None
        else:
            duty = persisted_duty
        return GS_UNKNOWN, duty, transition_out

    if tr is not None:
        is_breaker_t5 = bool(tr.get("breaker")) and tr.get("step") == STEP_T5
        derived = GS_BREAKER if is_breaker_t5 else GS_TRANSITION
        duty = None if tr.get("breaker") else persisted_duty
        return derived, duty, transition_out

    if breaker_active:
        return GS_BREAKER, None, None

    running = [a for a in accounts if getattr(obs[a], "obs", None) == OBS_RUNNING]
    if not running:
        return GS_ZERO, None, None
    if len(running) > 1:
        duty = persisted_duty if persisted_duty in running else None
        return GS_MULTI, duty, None
    return GS_STEADY, running[0], None


def _build_billing_info(
    rotator: Any,
    key: str,
    ref_dt: datetime,
    secrets: list[str],
    bill_cache: Mapping,
    bill_monthly_totals: Mapping[str, Any] | None = None,
) -> tuple[dict[str, Any] | None, bool]:
    """Return (billing_dict_or_none, bill_exceeded_bool) without cloud calls."""
    cfg_billing = getattr(rotator.cfg, "billing", None)
    if cfg_billing is None or not getattr(cfg_billing, "enabled", False):
        return None, False

    threshold = getattr(cfg_billing, "threshold_usd", None)
    threshold_float = float(threshold) if (threshold is not None and threshold.is_finite()) else None
    guard_enabled = threshold is not None
    cached = bill_cache.get(key)
    cached_summary = (
        _scrub_text(cached.summary, secrets)
        if cached is not None and getattr(cached, "summary", None) is not None
        else None
    )
    cached_products = (
        _scrub_text(cached.products, secrets)
        if cached is not None and getattr(cached, "products", None) is not None
        else None
    )

    if guard_enabled:
        bsnap = rotator.store.get_bill_budget(key)
        if bsnap is None:
            if cached is None:
                return None, False
            return {
                "amount": None,
                "highwater": None,
                "threshold_usd": threshold_float,
                "currency": None,
                "queried_at": _format_iso(getattr(cached, "queried_at", None)),
                "error": _sanitize_error(getattr(cached, "error", ""), secrets),
                "summary": cached_summary,
                "products": cached_products,
            }, False

        raw_highwater = getattr(bsnap, "highwater", None)
        exceeded = raw_highwater is not None and raw_highwater >= threshold
        highwater_float = (
            float(raw_highwater)
            if (raw_highwater is not None and raw_highwater.is_finite())
            else None
        )
        raw_amount = getattr(bsnap, "amount", None)
        amount = float(raw_amount) if (raw_amount is not None and raw_amount.is_finite()) else None
        queried_at = _format_iso(getattr(bsnap, "queried_at", None))
        raw_err = getattr(bsnap, "error", "")
        if raw_err:
            err = _sanitize_error(raw_err, secrets)
        elif amount is None or queried_at is None:
            err = "账单金额未知"
        elif not _is_fresh_ts(queried_at, ref_dt, int(cfg_billing.stale_sec)):
            err = "账单快照已过期"
        else:
            err = None

        info: dict[str, Any] = {
            "amount": amount,
            "highwater": highwater_float,
            "threshold_usd": threshold_float,
            "currency": "USD",
            "queried_at": queried_at,
            "error": err,
            "products": cached_products,
        }
        if cached_summary is not None:
            info["summary"] = cached_summary
        return info, exceeded

    persisted: Mapping[str, Any] | None = None
    if isinstance(bill_monthly_totals, Mapping):
        entry = bill_monthly_totals.get(key)
        if isinstance(entry, Mapping):
            persisted = entry
    else:
        get_monthly = getattr(rotator.store, "get_bill_monthly_total", None)
        if callable(get_monthly):
            entry = get_monthly(key, ref_dt.strftime("%Y-%m"))
            if isinstance(entry, Mapping):
                persisted = entry

    if cached is None and persisted is None:
        return None, False

    raw_amount = persisted.get("amount") if persisted is not None else None
    amount = _finite_float(raw_amount) if raw_amount is not None else None
    raw_currency = persisted.get("currency") if persisted is not None else None
    currency = str(raw_currency).strip().upper() if isinstance(raw_currency, str) and raw_currency.strip() else None

    cached_queried_at = _format_iso(getattr(cached, "queried_at", None)) if cached is not None else None
    persisted_queried_at = _format_iso(persisted.get("queried_at")) if persisted is not None else None
    cached_dt = _parse_dt(cached_queried_at) if cached_queried_at else None
    persisted_dt = _parse_dt(persisted_queried_at) if persisted_queried_at else None
    if cached_dt is not None and persisted_dt is not None:
        queried_at = persisted_queried_at if persisted_dt >= cached_dt else cached_queried_at
    else:
        queried_at = cached_queried_at or persisted_queried_at

    cached_err = getattr(cached, "error", "") if cached is not None else ""
    persisted_err = persisted.get("error", "") if persisted is not None else ""
    raw_err = cached_err or (persisted_err if cached is None else "")
    error = _sanitize_error(raw_err, secrets)
    if not error and not _is_fresh_ts(queried_at, ref_dt, int(cfg_billing.stale_sec)):
        error = "账单快照已过期"

    return {
        "amount": amount,
        "highwater": None,
        "threshold_usd": None,
        "currency": currency,
        "queried_at": queried_at,
        "error": error,
        "summary": cached_summary,
        "products": cached_products,
    }, False


def build_snapshot(
    rotator: Any,
    observed_at: Mapping[str, str] | None = None,
    generated_at: str | None = None,
) -> dict[str, Any]:
    """Build a sanitized, read-only status snapshot from Rotator state."""
    secrets = collect_secrets(rotator.cfg)
    observed_map = observed_at if isinstance(observed_at, Mapping) else {}

    if generated_at is None:
        gen_iso: str | None = _now_iso()
    elif isinstance(generated_at, str) and generated_at.strip():
        gen_iso = _format_iso(generated_at)
    else:
        gen_iso = None
    ref_dt = _parse_dt(gen_iso) or datetime.now(APP_TZ)

    cfg = rotator.cfg
    th = cfg.th
    stale_after_sec = max(1, int(th.patrol_interval_sec)) * 3

    state_data = rotator.sj.load() if hasattr(rotator, "sj") else {}
    if not isinstance(state_data, dict):
        state_data = {}

    obs_map = dict(getattr(rotator, "_last_obs", {}) or {})
    instance_names = dict(getattr(rotator, "_instance_names", {}) or {})
    arrears = set(getattr(rotator, "_arrears", ()) or ())
    target_backoff = dict(getattr(rotator, "_target_backoff", {}) or {})
    service_probes = dict(getattr(rotator, "_service_probes", {}) or {})
    read_quota_deadlines = getattr(rotator, "_quota_deadline_entries", None)
    quota_deadlines = read_quota_deadlines(state_data) if callable(read_quota_deadlines) else {}
    now_epoch = time.time()

    current_month = ref_dt.strftime("%Y-%m")
    runtimes = rotator.store.get_runtimes()
    traffic_details = rotator.store.latest_traffic_details()
    rt_cfg = getattr(cfg, "realtime_traffic", None)
    rt_enabled = bool(rt_cfg is not None and getattr(rt_cfg, "enabled", False))
    rt_map = rotator.store.get_all_realtime_traffic(current_month) if rt_enabled else {}
    read_bill_cache = getattr(rotator, "billing_cache_snapshot", None)
    bill_cache = read_bill_cache(current_month) if callable(read_bill_cache) else {}
    cfg_billing = getattr(cfg, "billing", None)
    billing_enabled = bool(cfg_billing is not None and getattr(cfg_billing, "enabled", False))
    billing_guard_enabled = bool(
        billing_enabled and getattr(cfg_billing, "threshold_usd", None) is not None
    )
    get_all_monthly_bills = getattr(rotator.store, "get_all_bill_monthly_totals", None)
    bill_monthly_totals = (
        get_all_monthly_bills(current_month)
        if (billing_enabled and not billing_guard_enabled and callable(get_all_monthly_bills))
        else {}
    )
    traffic_threshold_gb = float(th.traffic_threshold_gb)
    traffic_stale_sec = int(th.traffic_stale_sec)
    tmax_hours = float(th.tmax_hours)
    tmax_sec = tmax_hours * 3600.0
    scheduling_strategy = str(getattr(getattr(cfg, "scheduling", None), "strategy", "balanced") or "balanced")

    account_keys = list(cfg.accounts.keys())
    derived_state, duty, transition = _derive_state(
        account_keys,
        obs_map,
        state_data,
        probe_required=int(getattr(th, "probe_required_success", 3) or 3),
    )

    accounts_out: list[dict[str, Any]] = []
    total_traffic_gb = 0.0
    traffic_sampled_accounts = 0
    billing_amounts: list[float] = []
    eligible_count = 0
    has_stopped_km = False

    for key in account_keys:
        ac = cfg.accounts[key]
        ob = obs_map.get(key)
        status = getattr(ob, "obs", OBS_UNKNOWN) if ob is not None else OBS_UNKNOWN
        lock_recycling = bool(getattr(ob, "lock_recycling", False)) if ob is not None else False
        eip_bound = bool(getattr(ob, "eip_bound", False)) if ob is not None else False
        duty_on = bool(getattr(ob, "duty_on", False)) if ob is not None else False
        obs_ts = _format_iso(observed_map.get(key))

        service_probe = None
        last_probe = service_probes.get(key)
        if status == OBS_RUNNING and last_probe is not None:
            ok, checked_epoch = last_probe
            checked_at = _format_epoch_or_iso(checked_epoch)
            checked_dt = _parse_dt(checked_at)
            if checked_dt is not None and 0 <= (ref_dt - checked_dt).total_seconds() <= stale_after_sec:
                service_probe = {"ok": ok, "checked_at": checked_at}

        quota_grace_until = None
        deadline = quota_deadlines.get(key)
        if (
            deadline is not None
            and deadline.get("month") == current_month
            and deadline.get("instance_id") == getattr(ac, "instance_id", None)
            and status not in (OBS_STOPPED_SC, OBS_NOT_FOUND)
        ):
            quota_grace_until = _format_epoch_or_iso(deadline["deadline"])

        if status == OBS_STOPPED_KM:
            has_stopped_km = True

        raw_gb, raw_ts = traffic_details.get(key, (None, None))
        traffic_gb = _finite_float(raw_gb) if raw_gb is not None else None
        traffic_updated_at = _format_iso(raw_ts) if raw_ts is not None else None
        traffic_dt = _parse_dt(raw_ts) if raw_ts is not None else None
        traffic_current_month = bool(
            traffic_gb is not None
            and traffic_dt is not None
            and traffic_dt.strftime("%Y-%m") == current_month
        )
        if traffic_gb is None or traffic_updated_at is None:
            traffic_stale = True
        else:
            traffic_stale = not _is_fresh_ts(raw_ts, ref_dt, traffic_stale_sec)

        runtime_sec = float(runtimes.get(key, 0) or 0)
        runtime_hours = round(runtime_sec / 3600.0, 4)

        rt_info = None
        rt_gb = None
        rt_stale = True
        if rt_enabled:
            rt_st = rt_map.get(key)
            rt_provider = str(getattr(rt_cfg, "provider", "komari") or "komari")
            rt_stale_sec = int(getattr(rt_cfg, "stale_sec", 300) or 300)
            if (
                rt_st is not None
                and rt_st.updated_at is not None
                and rt_st.matches_source(ac.komari_uuid, rt_cfg.counter_timezone)
            ):
                rt_gb = _finite_float(rt_st.gb)
                rt_updated_at = _format_iso(rt_st.updated_at)
                rt_stale = not _is_fresh_ts(rt_st.updated_at, ref_dt, rt_stale_sec)
            else:
                rt_updated_at = None
                rt_stale = True
            raw_rt_err = rt_st.error if rt_st is not None else None
            if raw_rt_err == KOMARI_OFFLINE_ERROR and status != OBS_RUNNING:
                raw_rt_err = None
            if raw_rt_err == KOMARI_MISSING_ERROR and status == OBS_STOPPED_SC:
                # ECS 状态可跨月沿用，不能套用流量样本的同月限制。
                observed_dt = _parse_dt(obs_ts)
                if observed_dt and 0 <= (ref_dt - observed_dt).total_seconds() <= stale_after_sec:
                    raw_rt_err = None
            rt_err = _sanitize_error(
                raw_rt_err,
                secrets,
                generic_error="实时流量查询异常，请查看本地日志",
            )
            rt_info = {
                "provider": rt_provider,
                "gb": rt_gb,
                "updated_at": rt_updated_at,
                "stale": rt_stale,
                "error": rt_err,
            }

        eff_gb_candidates = [
            v
            for v in (
                traffic_gb if traffic_current_month else None,
                rt_gb if not rt_stale else None,
            )
            if v is not None
        ]
        if eff_gb_candidates:
            total_traffic_gb += max(eff_gb_candidates)
            traffic_sampled_accounts += 1

        billing_info, bill_exceeded = _build_billing_info(
            rotator, key, ref_dt, secrets, bill_cache, bill_monthly_totals
        )
        if billing_enabled and billing_info is not None:
            amount_val = _finite_float(billing_info.get("amount"))
            ccy = billing_info.get("currency")
            if amount_val is not None and (ccy is None or str(ccy).upper() == "USD"):
                billing_amounts.append(amount_val)

        reasons: list[str] = []
        if status == OBS_UNKNOWN:
            reasons.append("实例观测状态未知")
        elif status == OBS_NOT_FOUND:
            reasons.append("实例不存在")
        if lock_recycling:
            reasons.append("实例收到回收预警")
        if key in arrears:
            reasons.append("账号欠费")
        if traffic_gb is None:
            reasons.append("暂无流量快照")
        else:
            if traffic_stale:
                reasons.append("流量快照已过期")
            elif traffic_gb >= traffic_threshold_gb:
                reasons.append("本月流量已达保护阈值")
        if rt_gb is not None and rt_gb >= traffic_threshold_gb and "本月流量已达保护阈值" not in reasons:
            reasons.append("本月实时流量已达保护阈值")
        if runtime_sec >= tmax_sec:
            reasons.append("本月运行时长已达上限")
        if bill_exceeded:
            reasons.append("本月账单已达保护阈值")

        backoff_until_iso: str | None = None
        backoff_entry = target_backoff.get(key)
        if isinstance(backoff_entry, (tuple, list)) and len(backoff_entry) >= 2:
            until_val = _finite_float(backoff_entry[1])
            if until_val is not None and now_epoch < until_val:
                reasons.append("目标失败冷却中")
                backoff_until_iso = _format_epoch_or_iso(until_val)

        if not reasons:
            eligible_count += 1

        accounts_out.append({
            "key": key,
            "name": _scrub_text(_display_name(rotator, key, ac, instance_names), secrets),
            "region": str(getattr(ac, "region", "") or ""),
            "instance_id": str(getattr(ac, "instance_id", "") or ""),
            "eip": str(getattr(ac, "eip", "") or ""),
            "service_port": getattr(ac, "service_port", None),
            "priority": int(getattr(ac, "priority", 100)),
            "status": status,
            "eip_bound": eip_bound,
            "duty_on": duty_on,
            "lock_recycling": lock_recycling,
            "backoff_until": backoff_until_iso,
            "observed_at": obs_ts,
            "service_probe": service_probe,
            "quota_grace_until": quota_grace_until,
            "traffic_gb": traffic_gb,
            "traffic_updated_at": traffic_updated_at,
            "traffic_current_month": traffic_current_month,
            "traffic_stale": traffic_stale,
            "traffic_error": (
                "最近一次流量查询失败，保留上次快照"
                if getattr(rotator, "_traffic_errors", {}).get(key)
                else None
            ),
            "realtime_traffic": rt_info,
            "traffic_threshold_gb": traffic_threshold_gb,
            "runtime_hours": runtime_hours,
            "runtime_limit_hours": tmax_hours,
            "billing": billing_info,
            "eligibility_reasons": reasons,
        })

    public_fn = getattr(rotator, "_public_event_text", None)
    events_out: list[dict[str, str]] = []
    for ts, kind, msg in rotator.store.recent_events(MAX_EVENTS):
        raw_msg = "" if msg is None else str(msg)
        friendly = public_fn(raw_msg) if callable(public_fn) else raw_msg
        events_out.append({
            "ts": _format_iso(ts) or _scrub_text(str(ts or ""), secrets),
            "kind": _scrub_text(str(kind or ""), secrets),
            "message": _scrub_text(str(friendly or ""), secrets),
        })

    traffic_missing_accounts = max(0, len(accounts_out) - traffic_sampled_accounts)
    billing_sampled_accounts = len(billing_amounts) if billing_enabled else 0
    billing_missing_accounts = (
        max(0, len(accounts_out) - billing_sampled_accounts) if billing_enabled else 0
    )
    billing_incomplete = bool(billing_enabled and billing_missing_accounts > 0)

    summary = {
        "total_accounts": len(accounts_out),
        "eligible_accounts": eligible_count,
        "total_traffic_gb": round(total_traffic_gb, 4) if traffic_sampled_accounts > 0 else None,
        "total_traffic_threshold_gb": round(traffic_threshold_gb * len(accounts_out), 4),
        "traffic_sampled_accounts": traffic_sampled_accounts,
        "traffic_missing_accounts": traffic_missing_accounts,
        "traffic_incomplete": traffic_missing_accounts > 0,
        "total_billing_usd": round(sum(billing_amounts), 4) if billing_sampled_accounts > 0 else None,
        "billing_sampled_accounts": billing_sampled_accounts,
        "billing_missing_accounts": billing_missing_accounts,
        "billing_incomplete": billing_incomplete,
        "billing_enabled": billing_enabled,
        "billing_guard_enabled": billing_guard_enabled,
        "has_stopped_km": has_stopped_km,
    }

    snapshot = {
        "generated_at": gen_iso,
        "stale_after_sec": stale_after_sec,
        "duty": duty,
        "state": derived_state,
        "scheduling_strategy": scheduling_strategy,
        "transition": transition,
        "summary": summary,
        "accounts": accounts_out,
        "events": events_out,
    }
    return _sanitize_value(snapshot, secrets)


class StatusSnapshotStore:
    """Thread-safe SQLite store holding a singleton sanitized status snapshot."""

    def __init__(
        self,
        db_path: str | os.PathLike[str],
        *,
        stale_after_sec: int = DEFAULT_STALE_AFTER_SEC,
        secrets: Iterable[str] = (),
    ) -> None:
        self._stale_after_sec = (
            stale_after_sec if isinstance(stale_after_sec, int) and stale_after_sec > 0 else DEFAULT_STALE_AFTER_SEC
        )
        self._secrets = sorted(
            {s.strip() for s in secrets if isinstance(s, str) and s.strip()},
            key=len,
            reverse=True,
        )
        self._conn = sqlite3.connect(db_path, check_same_thread=False)
        self._conn.execute("PRAGMA journal_mode=WAL")
        self._conn.execute("PRAGMA synchronous=NORMAL")
        self._conn.execute("PRAGMA busy_timeout=5000")
        self._conn.execute("PRAGMA wal_autocheckpoint=1000")
        self._conn.execute("PRAGMA journal_size_limit=16777216")
        self._lock = threading.Lock()
        self._closed = False
        self._version = 0
        self._cached_snapshot: dict[str, Any] | None = None
        self._init_schema()

    def _init_schema(self) -> None:
        with self._lock:
            self._conn.execute(
                "CREATE TABLE IF NOT EXISTS status_snapshot ("
                "id INTEGER PRIMARY KEY CHECK (id = 1), "
                "payload TEXT NOT NULL, "
                "updated_at TEXT NOT NULL)"
            )
            self._conn.commit()

    @property
    def version(self) -> int:
        with self._lock:
            return self._version

    def load_cached(self) -> tuple[int, dict[str, Any]]:
        """Return (version, snapshot) using the in-memory copy without re-parsing SQLite."""
        with self._lock:
            if self._closed:
                return self._version, empty_snapshot(self._stale_after_sec)
            if self._cached_snapshot is not None:
                return self._version, self._cached_snapshot
        snap = self.load()
        with self._lock:
            if self._cached_snapshot is None and not self._closed:
                self._cached_snapshot = snap
            return self._version, self._cached_snapshot or snap

    def load(self) -> dict[str, Any]:
        with self._lock:
            if self._closed:
                return empty_snapshot(self._stale_after_sec)
            row = self._conn.execute(
                "SELECT payload FROM status_snapshot WHERE id = 1"
            ).fetchone()
        if row is None:
            return empty_snapshot(self._stale_after_sec)
        try:
            data = json.loads(row[0])
        except (TypeError, ValueError) as exc:
            LOGGER.warning("状态快照 JSON 解析失败 (%s)，回退未知快照", type(exc).__name__)
            return empty_snapshot(self._stale_after_sec)
        if not isinstance(data, dict):
            LOGGER.warning("状态快照格式非对象，回退未知快照")
            return empty_snapshot(self._stale_after_sec)
        return data

    def save(self, snapshot: dict[str, Any]) -> None:
        if not isinstance(snapshot, dict):
            raise ValueError("status_snapshot 只能保存字典对象")
        sanitized = _sanitize_value(snapshot, self._secrets)
        payload = json.dumps(sanitized, ensure_ascii=False, allow_nan=False)
        stamp = _now_iso()
        with self._lock:
            self._conn.execute(
                "INSERT OR REPLACE INTO status_snapshot (id, payload, updated_at) "
                "VALUES (1, ?, ?)",
                (payload, stamp),
            )
            self._conn.commit()
            self._cached_snapshot = sanitized
            self._version += 1

    def close(self) -> None:
        with self._lock:
            if self._closed:
                return
            try:
                self._conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
            except sqlite3.OperationalError:
                pass
            self._conn.close()
            self._closed = True
