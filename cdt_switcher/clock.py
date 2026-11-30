"""Timezone, clock, month-key, and control-TTL helpers for CDT-switcher."""

from __future__ import annotations

import time
from datetime import datetime, timedelta, timezone, tzinfo
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

TG_CONTROL_TTL_SEC = 120

try:
    APP_TZ = ZoneInfo("Asia/Shanghai")
except ZoneInfoNotFoundError:  # 极简系统未安装 tzdata 时仍按中国标准时间运行
    APP_TZ = timezone(timedelta(hours=8), name="Asia/Shanghai")


def _tg_control_fresh(timestamp) -> bool:
    """Accept only valid, recent Telegram message timestamps."""
    return (isinstance(timestamp, int) and not isinstance(timestamp, bool)
            and 0 <= time.time() - timestamp <= TG_CONTROL_TTL_SEC)


def now_iso() -> str:
    """上海时区 ISO 字符串（精确到秒，保持无时区后缀以兼容旧数据库）。"""
    return datetime.now(APP_TZ).replace(tzinfo=None).isoformat(timespec="seconds")


def current_month() -> str:
    """返回当前月份 "YYYY-MM"，用作 runtime_counters 的分区键。"""
    return datetime.now(APP_TZ).strftime("%Y-%m")


def monthly_counter_timezone(name: str) -> tzinfo:
    if name in ("UTC", "Etc/UTC"):
        return timezone.utc
    if name == "Asia/Shanghai":
        return APP_TZ
    return ZoneInfo(name)


def month_recovery_ready() -> bool:
    now = datetime.now(APP_TZ)
    return now.day != 1 or (now.hour, now.minute) >= (0, 5)
