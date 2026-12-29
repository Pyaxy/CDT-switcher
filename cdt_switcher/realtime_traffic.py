"""Komari real-time traffic client and UTC+8 monthly byte accumulator."""

from __future__ import annotations

import re
from dataclasses import dataclass, replace
from datetime import datetime
from typing import Optional

import requests

from . import clock
from .models import CloudAPIError, LOGGER, RealtimeTrafficState

_FRACTION_RE = re.compile(r"\.(\d+)")
_MAX_SQLITE_INTEGER = (1 << 63) - 1
KOMARI_OFFLINE_ERROR = "Komari 节点离线"
KOMARI_MISSING_ERROR = "Komari 未返回有效节点状态，请检查 UUID、访问权限和 Agent 上报"
_REBOOT_JITTER_SEC = 30.0


@dataclass(frozen=True)
class NodeTrafficSample:
    """Single node telemetry sample fetched from Komari."""

    uuid: str
    online: bool
    raw_up_bytes: int
    uptime_sec: Optional[int]
    sample_time: Optional[str]
    counter_mode: Optional[str] = None


def parse_sample_time(raw: object) -> Optional[datetime]:
    """Parse RFC3339 timestamps (including nanoseconds/Z) into APP_TZ on Python 3.10+."""
    if not isinstance(raw, str):
        return None
    text = raw.strip()
    if not text:
        return None
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    # Go omits trailing zeros, so normalize the fraction for Python 3.10.
    text = _FRACTION_RE.sub(lambda m: "." + m[1][:6].ljust(6, "0"), text, count=1)
    try:
        dt = datetime.fromisoformat(text)
        return dt.astimezone(clock.APP_TZ) if dt.tzinfo is not None else None
    except (ValueError, OverflowError):
        return None


def compute_next_state(
    current: Optional[RealtimeTrafficState],
    sample: Optional[NodeTrafficSample],
    *,
    uuid: str,
    now_dt: datetime,
    counter_timezone: str,
    stale_sec: int,
    max_rate_mbps: float,
    invalid_sample: bool = False,
) -> tuple[RealtimeTrafficState, Optional[str]]:
    """Use day-1 Agent counters to track the portion attributable to the UTC+8 month."""
    now_dt = now_dt.astimezone(clock.APP_TZ)
    attempted_at = now_dt.isoformat(timespec="seconds")
    existing = current or RealtimeTrafficState(0, None, None, None, None, attempted_at)

    def unavailable(reason: str, *, warn: bool = True) -> tuple[RealtimeTrafficState, Optional[str]]:
        return replace(existing, attempted_at=attempted_at, error=reason), reason if warn else None

    if sample is None:
        if invalid_sample:
            return unavailable("Komari 节点状态格式或流量计数无效")
        return unavailable(KOMARI_MISSING_ERROR)
    if not sample.online:
        return unavailable(KOMARI_OFFLINE_ERROR, warn=False)
    if sample.counter_mode not in (None, "agent"):
        return unavailable("Komari 节点使用服务端流量账期，需要使用 Agent 的月重置计数")

    sample_dt = parse_sample_time(sample.sample_time)
    if sample_dt is None:
        return unavailable("Komari 样本缺少有效时间戳")
    cdt_start = now_dt.replace(day=1, hour=0, minute=0, second=0, microsecond=0)
    if (sample_dt.year, sample_dt.month) != (cdt_start.year, cdt_start.month):
        return unavailable("Komari 样本不属于当前 CDT 账期")
    age = (now_dt - sample_dt).total_seconds()
    if not -5 <= age <= stale_sec:
        return unavailable("Komari 样本时间异常或已过期")

    counter_tz = clock.monthly_counter_timezone(counter_timezone)
    local_sample = sample_dt.astimezone(counter_tz)
    counter_start = local_sample.replace(day=1, hour=0, minute=0, second=0, microsecond=0)
    counter_start = counter_start.astimezone(clock.APP_TZ)
    elapsed = (sample_dt - counter_start).total_seconds()

    trusted = current if current is not None and current.matches_source(uuid, counter_timezone) else None
    prev_dt = parse_sample_time(trusted.last_sample_time) if trusted else None
    if prev_dt is not None and prev_dt < cdt_start:
        prev_dt = None

    delta = sample.raw_up_bytes
    month_bytes = 0
    if trusted is not None and prev_dt is not None and trusted.last_raw_bytes is not None:
        if sample_dt < prev_dt:
            return unavailable("Komari 样本时间早于上次采集")
        if sample_dt == prev_dt:
            return replace(existing, attempted_at=attempted_at), None
        month_bytes = trusted.month_bytes
        if prev_dt >= counter_start:
            elapsed_since_prev = (sample_dt - prev_dt).total_seconds()
            if sample.raw_up_bytes < trusted.last_raw_bytes:
                rebooted = (
                    sample.uptime_sec is not None
                    and (
                        (trusted.last_uptime is not None and sample.uptime_sec < trusted.last_uptime)
                        or (sample.uptime_sec + _REBOOT_JITTER_SEC < elapsed_since_prev)
                    )
                )
                if rebooted:
                    LOGGER.info(
                        "Komari 节点 %s 重启后同账期累计值回退，保留已确认用量并重置基线: "
                        "month=%d raw=%d prev_raw=%d gap=%d uptime=%s prev_uptime=%s",
                        uuid,
                        month_bytes,
                        sample.raw_up_bytes,
                        trusted.last_raw_bytes,
                        trusted.last_raw_bytes - sample.raw_up_bytes,
                        sample.uptime_sec,
                        trusted.last_uptime,
                    )
                    delta = 0
                    elapsed = elapsed_since_prev
                else:
                    LOGGER.warning(
                        "Komari 节点 %s 同账期累计值回退(未检测到重启): "
                        "raw=%d prev_raw=%d uptime=%s prev_uptime=%s elapsed=%.1fs",
                        uuid,
                        sample.raw_up_bytes,
                        trusted.last_raw_bytes,
                        sample.uptime_sec,
                        trusted.last_uptime,
                        elapsed_since_prev,
                    )
                    return unavailable("Komari 同一账期的累计值回退，暂保留已确认用量")
            else:
                delta -= trusted.last_raw_bytes
                elapsed = elapsed_since_prev

    if delta > max_rate_mbps * 1_000_000 / 8 * elapsed * 1.5:
        return unavailable("Komari 样本增量超过合理速率，暂保留已确认用量")

    # 若 Agent 账期跨过 CDT 月界，第一份样本只建立基线。之后的差值已确定属于本月。
    if prev_dt is not None or counter_start >= cdt_start:
        month_bytes += delta
    if month_bytes > _MAX_SQLITE_INTEGER:
        return unavailable("Komari 本月累计值超出存储范围，暂保留已确认用量")
    stamp = sample_dt.isoformat()
    return RealtimeTrafficState(
        month_bytes=month_bytes,
        last_raw_bytes=sample.raw_up_bytes,
        last_uptime=sample.uptime_sec,
        last_sample_time=stamp,
        updated_at=stamp,
        attempted_at=attempted_at,
        counter_timezone=counter_timezone,
        source_uuid=uuid,
    ), None


class KomariTrafficClient:
    """Read-only HTTP client for Komari /api/rpc2 common:getNodesLatestStatus."""

    def __init__(
        self,
        base_url: str,
        api_key: str = "",
        timeout: tuple[float, float] = (3.0, 5.0),
    ) -> None:
        self._base_url = base_url.rstrip("/")
        self._api_key = api_key
        self._timeout = timeout
        self._session = requests.Session()

    def _safe_error(self, exc: object) -> str:
        text = f"{type(exc).__name__}: {exc}"
        return text.replace(self._api_key, "<redacted>") if self._api_key else text

    def fetch_latest_status(self, *, invalid_uuids: Optional[set[str]] = None) -> dict[str, NodeTrafficSample]:
        headers = {"Content-Type": "application/json"}
        if self._api_key:
            headers["Authorization"] = f"Bearer {self._api_key}"
        try:
            resp = self._session.post(
                f"{self._base_url}/api/rpc2",
                json={
                    "jsonrpc": "2.0",
                    "id": 1,
                    "method": "common:getNodesLatestStatus",
                    "params": {},
                },
                headers=headers,
                timeout=self._timeout,
            )
        except Exception as exc:
            raise CloudAPIError(f"Komari RPC 请求失败: {self._safe_error(exc)}") from exc

        if not resp.ok:
            raise CloudAPIError(f"Komari RPC 返回 HTTP {resp.status_code}")

        try:
            payload = resp.json()
        except ValueError as exc:
            raise CloudAPIError("Komari RPC 响应不是有效 JSON") from exc

        if not isinstance(payload, dict):
            raise CloudAPIError("Komari RPC 响应格式异常")
        if payload.get("error"):
            err_msg = str(payload["error"])
            if self._api_key:
                err_msg = err_msg.replace(self._api_key, "<redacted>")
            raise CloudAPIError(f"Komari RPC 错误: {err_msg[:200]}")

        result = payload.get("result")
        if not isinstance(result, dict):
            raise CloudAPIError("Komari RPC 缺少 result 对象")

        samples: dict[str, NodeTrafficSample] = {}
        for uuid, entry in result.items():
            if not isinstance(uuid, str) or not isinstance(entry, dict):
                continue
            online = entry.get("online")
            if type(online) is not bool:
                continue
            raw_up = entry.get("net_total_up")
            valid_raw = type(raw_up) is int and 0 <= raw_up <= _MAX_SQLITE_INTEGER
            if online and not valid_raw:
                LOGGER.warning("Komari 节点 %s 在线但 net_total_up 无效", uuid)
                continue
            uptime_raw = entry.get("uptime")
            uptime_sec = (
                uptime_raw if type(uptime_raw) is int and 0 <= uptime_raw <= _MAX_SQLITE_INTEGER else None
            )
            time_raw = entry.get("time")
            sample_time = time_raw.strip() if isinstance(time_raw, str) and time_raw.strip() else None
            samples[uuid] = NodeTrafficSample(
                uuid=uuid,
                online=online,
                raw_up_bytes=raw_up if valid_raw else 0,
                uptime_sec=uptime_sec,
                sample_time=sample_time,
                counter_mode=entry.get("traffic_cycle_mode"),
            )
        # 区分重启后尚未上报的节点和 RPC 已返回但无法解析的节点。
        if invalid_uuids is not None:
            invalid_uuids.update(result.keys() - samples.keys())
        return samples

    def close(self) -> None:
        self._session.close()
