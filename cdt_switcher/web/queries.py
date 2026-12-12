"""Read-only analytics, events, and Telegram outbox query builders for Web UI."""

from __future__ import annotations

import html as _html
import math
import re
from collections.abc import Callable, Iterable, Mapping
from datetime import datetime, timedelta
from decimal import Decimal
from typing import Any, Optional

from ..clock import APP_TZ
from .snapshot import _format_epoch_or_iso, _format_iso, _parse_dt, _scrub_text

VALID_TRAFFIC_RANGES = frozenset({"7d", "30d", "month"})
DEFAULT_MAX_SERIES_POINTS = 240


def _account_display_name(key: str, ac: Any) -> str:
    raw = str(getattr(ac, "instance_name", "") or "").strip()
    return raw or key


def _downsample_points(
    points: list[dict[str, Any]],
    max_points: int = DEFAULT_MAX_SERIES_POINTS,
) -> list[dict[str, Any]]:
    """Downsample ordered points while keeping endpoints and per-bucket peaks."""
    if len(points) <= max_points or max_points < 3:
        return points
    first = points[0]
    last = points[-1]
    middle = points[1:-1]
    bucket_count = max_points - 2
    step = len(middle) / bucket_count
    sampled: list[dict[str, Any]] = [first]
    for idx in range(bucket_count):
        start = int(idx * step)
        end = int((idx + 1) * step)
        if end <= start:
            end = start + 1
        bucket = middle[start:end]
        if not bucket:
            continue
        best = max(bucket, key=lambda p: p["gb"])
        sampled.append(best)
    sampled.append(last)
    return sampled


def _traffic_gaps(
    points: list[dict[str, Any]],
    sampled: list[dict[str, Any]],
    max_interval: timedelta,
) -> list[dict[str, str]]:
    """Return a real missing interval per affected plotted segment."""
    kept = iter(sampled)
    next_kept = next(kept, None)
    gaps: list[dict[str, str]] = []
    previous_stamp = ""
    previous_time = None
    has_gap = False
    for point in points:
        stamp = point["ts"]
        current_time = _parse_dt(stamp)
        if current_time is not None:
            if previous_time is not None and not has_gap and current_time - previous_time > max_interval:
                gaps.append({"from": previous_stamp, "to": stamp})
                has_gap = True
            previous_stamp, previous_time = stamp, current_time
        if point is next_kept:
            next_kept = next(kept, None)
            has_gap = False
    return gaps


def build_traffic_analytics(
    store: Any,
    cfg: Any,
    range_key: str = "7d",
    *,
    max_points: int = DEFAULT_MAX_SERIES_POINTS,
) -> dict[str, Any]:
    """Build downsampled per-account traffic trend series for 7d / 30d / month."""
    key_norm = (range_key or "7d").strip().lower()
    if key_norm not in VALID_TRAFFIC_RANGES:
        raise ValueError(f"无效的时间范围: {range_key!r}，仅支持 7d、30d、month")

    now = datetime.now(APP_TZ).replace(tzinfo=None)
    if key_norm == "7d":
        since_dt = now - timedelta(days=7)
    elif key_norm == "30d":
        since_dt = now - timedelta(days=30)
    else:
        since_dt = now.replace(day=1, hour=0, minute=0, second=0, microsecond=0)
    since_iso = since_dt.isoformat(timespec="seconds")

    rows = store.query_traffic_series(since_iso)
    grouped: dict[str, list[dict[str, Any]]] = {acc: [] for acc in cfg.accounts}
    for ts, acc, gb in rows:
        if acc not in grouped:
            continue
        try:
            val = float(gb)
        except (TypeError, ValueError):
            continue
        if not math.isfinite(val):
            continue
        grouped[acc].append({
            "ts": _format_iso(ts) or str(ts),
            "gb": round(val, 4),
        })

    max_interval = timedelta(minutes=3 * cfg.th.traffic_interval_min)
    series = []
    for acc, ac in cfg.accounts.items():
        points = grouped[acc]
        points.sort(key=lambda point: point["ts"])
        sampled = _downsample_points(points, max_points=max_points)
        series.append({
            "account": acc,
            "name": _account_display_name(acc, ac),
            "points": sampled,
            "gaps": _traffic_gaps(points, sampled, max_interval),
        })
    return {
        "range": key_norm,
        "threshold_gb": float(cfg.th.traffic_threshold_gb),
        "series": series,
    }


def _to_finite_float(val: Any) -> Optional[float]:
    if val is None or isinstance(val, bool):
        return None
    if isinstance(val, Decimal):
        return float(val) if val.is_finite() else None
    try:
        num = float(val)
    except (TypeError, ValueError):
        return None
    return num if math.isfinite(num) else None


def build_monthly_analytics(
    store: Any,
    cfg: Any,
    months: int = 6,
    *,
    include_billing: bool = True,
) -> dict[str, Any]:
    """Build multi-month runtime, peak traffic, and optional billing comparison matrix."""
    count = max(1, min(24, int(months)))
    now = datetime.now(APP_TZ)
    cur_idx = now.year * 12 + (now.month - 1)
    month_list = [
        f"{(cur_idx - offset) // 12:04d}-{(cur_idx - offset) % 12 + 1:02d}"
        for offset in range(count - 1, -1, -1)
    ]

    runtimes = store.query_monthly_runtimes(month_list) or {}
    peaks = store.query_monthly_peak_traffic(month_list) or {}
    bills = (store.query_monthly_bills(month_list) or {}) if include_billing else {}

    accounts = [
        {"key": acc, "name": _account_display_name(acc, ac)}
        for acc, ac in cfg.accounts.items()
    ]

    data: dict[str, dict[str, dict[str, Any]]] = {}
    for month in month_list:
        m_rt = runtimes.get(month) or {}
        m_pk = peaks.get(month) or {}
        m_bl = bills.get(month) or {}
        month_entry: dict[str, dict[str, Any]] = {}
        for acc in cfg.accounts:
            sec = _to_finite_float(m_rt.get(acc))
            runtime_hours = round((sec or 0.0) / 3600.0, 2)

            peak_val = _to_finite_float(m_pk.get(acc))
            peak_gb = round(peak_val, 2) if peak_val is not None else None

            raw_bill = m_bl.get(acc)
            bill_val: Optional[float] = None
            if isinstance(raw_bill, Mapping):
                ccy = raw_bill.get("currency")
                if ccy is None or str(ccy).upper() == "USD":
                    bill_val = _to_finite_float(raw_bill.get("amount"))
                    if bill_val is None:
                        bill_val = _to_finite_float(raw_bill.get("highwater"))
            else:
                bill_val = _to_finite_float(raw_bill)
            billing_usd = round(bill_val, 4) if bill_val is not None else None

            month_entry[acc] = {
                "runtime_hours": runtime_hours,
                "runtime_sampled": sec is not None,
                "peak_traffic_gb": peak_gb,
                "billing_usd": billing_usd,
            }
        data[month] = month_entry

    return {
        "months": month_list,
        "accounts": accounts,
        "data": data,
    }


def build_events_page(
    store: Any,
    cfg: Any,
    secrets: Iterable[str] = (),
    *,
    limit: int = 50,
    offset: int = 0,
    kind: str = "",
    q: str = "",
    public_fn: Optional[Callable[[str], str]] = None,
) -> dict[str, Any]:
    """Build paginated, filtered, and secret-scrubbed events list."""
    safe_limit = max(1, min(200, int(limit)))
    safe_offset = max(0, int(offset))
    safe_kind = str(kind or "").strip()
    safe_q = str(q or "").strip()
    sec_list = list(secrets)

    rows, total, kinds = store.query_events(
        limit=safe_limit,
        offset=safe_offset,
        kind=safe_kind,
        q=safe_q,
    )

    items: list[dict[str, Any]] = []
    for ev_id, ts, ev_kind, msg in rows:
        raw_msg = "" if msg is None else str(msg)
        friendly = public_fn(raw_msg) if callable(public_fn) else raw_msg
        items.append({
            "id": int(ev_id),
            "ts": _format_iso(ts) or _scrub_text(str(ts or ""), sec_list),
            "kind": _scrub_text(str(ev_kind or ""), sec_list),
            "message": _scrub_text(str(friendly or ""), sec_list),
        })

    scrubbed_kinds = [_scrub_text(str(k), sec_list) for k in (kinds or []) if k]
    return {
        "items": items,
        "total": int(total),
        "kinds": scrubbed_kinds,
    }


_TG_HTML_TAG_RE = re.compile(r"</?(?:b|i|u|s|code|pre|blockquote)>", re.IGNORECASE)


def _strip_tg_html(text: str) -> str:
    if not text:
        return ""
    return _html.unescape(_TG_HTML_TAG_RE.sub("", text))


def mask_chat_id(chat_id: Any) -> str:
    """Mask Telegram chat ID keeping only the last 4 digits."""
    raw = str(chat_id if chat_id is not None else "").strip()
    if len(raw) > 4:
        return "***" + raw[-4:]
    return "***"


def build_tg_outbox_view(
    store: Any,
    cfg: Any,
    secrets: Iterable[str] = (),
    *,
    status: str = "",
    limit: int = 50,
) -> dict[str, Any]:
    """Build sanitized Telegram outbox summary and items list."""
    tg_cfg = getattr(cfg, "tg", None)
    enabled = bool(tg_cfg is not None and getattr(tg_cfg, "enabled", False))
    safe_status = str(status or "").strip().lower()
    safe_limit = max(1, min(200, int(limit)))
    sec_list = list(secrets)

    counts_raw, rows = store.query_tg_outbox(status=safe_status, limit=safe_limit)
    counts = {
        "pending": int((counts_raw or {}).get("pending", 0)),
        "sent": int((counts_raw or {}).get("sent", 0)),
        "dead": int((counts_raw or {}).get("dead", 0)),
    }

    items: list[dict[str, Any]] = []
    for row in rows or []:
        text = _strip_tg_html(str(row.get("text", "") or ""))
        preview = _scrub_text(text, sec_list)
        if len(preview) > 200:
            preview = preview[:200] + "..."
        last_error = _scrub_text(str(row.get("last_error", "") or ""), sec_list)
        items.append({
            "id": int(row.get("id", 0)),
            "recipient": mask_chat_id(row.get("recipient", "")),
            "status": str(row.get("status", "")),
            "attempts": int(row.get("attempts", 0)),
            "created_at": _format_epoch_or_iso(row.get("created_at")),
            "updated_at": _format_epoch_or_iso(row.get("updated_at")),
            "last_error": last_error,
            "preview": preview,
        })

    return {
        "enabled": enabled,
        "counts": counts,
        "items": items,
    }
