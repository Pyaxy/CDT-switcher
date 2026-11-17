"""Optional read-only local HTTP status page for CDT-switcher."""

from __future__ import annotations

import ipaddress
import json
import logging
import re
import socket
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any, Callable
from urllib.parse import urlsplit

LOGGER = logging.getLogger("cdt-switcher.status_page")

_ALLOWED_HOST_IPV4 = ipaddress.IPv4Address("127.0.0.1")
_ALLOWED_HOST_IPV6 = ipaddress.IPv6Address("::1")
_BRACKETED_HOST_RE = re.compile(r"^\[([^\]]+)\](?::([0-9]+))?$")
_BRACKETED_LISTEN_RE = re.compile(r"^\[([^\]]+)\]:([0-9]+)$")
_DIGITS_RE = re.compile(r"^[0-9]+$")

_SECURITY_HEADERS: tuple[tuple[str, str], ...] = (
    ("Cache-Control", "no-store"),
    ("X-Content-Type-Options", "nosniff"),
    ("X-Frame-Options", "DENY"),
    ("Referrer-Policy", "no-referrer"),
    (
        "Content-Security-Policy",
        "default-src 'none'; style-src 'unsafe-inline'; script-src 'unsafe-inline'; "
        "connect-src 'self'; frame-ancestors 'none'",
    ),
)


class _StatusHTTPServer(ThreadingHTTPServer):
    allow_reuse_address = True
    daemon_threads = True


class _StatusHTTPServerV6(_StatusHTTPServer):
    address_family = socket.AF_INET6


def parse_listen_address(listen: str) -> tuple[str, int]:
    """Validate and parse a strictly loopback listen address (127.0.0.1 or ::1)."""
    if not isinstance(listen, str):
        raise ValueError("status_page.listen 必须是字符串")
    if not listen or listen != listen.strip() or any(ch.isspace() for ch in listen):
        raise ValueError(f"status_page.listen 格式无效: {listen!r}")

    if listen.startswith("["):
        match = _BRACKETED_LISTEN_RE.fullmatch(listen)
        if not match:
            raise ValueError(f"status_page.listen 必须为 [::1]:<port> 格式: {listen!r}")
        host_raw, port_raw = match.group(1), match.group(2)
        try:
            ip = ipaddress.ip_address(host_raw)
        except ValueError as exc:
            raise ValueError(f"status_page.listen 包含无效 IPv6 地址: {listen!r}") from exc
        if ip != _ALLOWED_HOST_IPV6:
            raise ValueError(f"status_page.listen 仅允许回环地址 127.0.0.1 或 ::1: {listen!r}")
        canonical_host = "::1"
    else:
        if listen.count(":") != 1:
            raise ValueError(
                f"status_page.listen 必须为 127.0.0.1:<port> 或 [::1]:<port> 格式: {listen!r}"
            )
        host_raw, port_raw = listen.split(":", 1)
        if not host_raw or not _DIGITS_RE.fullmatch(port_raw):
            raise ValueError(f"status_page.listen 格式无效: {listen!r}")
        try:
            ip = ipaddress.ip_address(host_raw)
        except ValueError as exc:
            raise ValueError(f"status_page.listen 仅允许字面回环地址 127.0.0.1 或 ::1: {listen!r}") from exc
        if ip != _ALLOWED_HOST_IPV4:
            raise ValueError(f"status_page.listen 仅允许回环地址 127.0.0.1 或 ::1: {listen!r}")
        canonical_host = "127.0.0.1"

    port = int(port_raw)
    if port < 0 or port > 65535:
        raise ValueError(f"status_page.listen 端口超出范围 (0-65535): {listen!r}")
    return canonical_host, port


def is_allowed_host(host_header: str) -> bool:
    """Validate the HTTP Host header to mitigate DNS rebinding attacks."""
    if not isinstance(host_header, str) or not host_header:
        return False
    if any(
        ch.isspace() or ord(ch) < 0x20 or ord(ch) == 0x7F or ch in "/@\\?#"
        for ch in host_header
    ):
        return False

    if host_header.startswith("["):
        match = _BRACKETED_HOST_RE.fullmatch(host_header)
        if not match:
            return False
        inner_host, port_raw = match.group(1), match.group(2)
        if port_raw is not None:
            port = int(port_raw)
            if port < 1 or port > 65535:
                return False
        try:
            ip = ipaddress.ip_address(inner_host)
        except ValueError:
            return False
        return ip == _ALLOWED_HOST_IPV6

    if host_header.count(":") > 1:
        return False

    host_part, sep, port_raw = host_header.partition(":")
    if sep:
        if not _DIGITS_RE.fullmatch(port_raw):
            return False
        port = int(port_raw)
        if port < 1 or port > 65535:
            return False

    return host_part.lower() in ("127.0.0.1", "localhost")


_STATUS_HTML = """<!DOCTYPE html>
<html lang="zh-CN">
<head>
  <meta charset="utf-8">
  <meta name="viewport" content="width=device-width, initial-scale=1">
  <title>CDT-switcher 只读状态页</title>
  <style>
    :root {
      color-scheme: light dark;
      --bg: #f6f7f9;
      --card: #ffffff;
      --card-muted: #f0f2f5;
      --border: #dfe3e8;
      --text: #1c2128;
      --muted: #59636e;
      --accent: #0969da;
      --ok-bg: #dafbe1;
      --ok-fg: #116329;
      --warn-bg: #fff8c5;
      --warn-fg: #7d4e00;
      --warn-border: #d4a72c;
      --err-bg: #ffebe9;
      --err-fg: #a40e26;
      --err-border: #cf222e;
      --neutral-bg: #eaeef2;
      --neutral-fg: #424a53;
    }
    @media (prefers-color-scheme: dark) {
      :root {
        --bg: #0d1117;
        --card: #161b22;
        --card-muted: #1c2128;
        --border: #30363d;
        --text: #e6edf3;
        --muted: #8b949e;
        --accent: #58a6ff;
        --ok-bg: rgba(46, 160, 67, 0.18);
        --ok-fg: #7ee787;
        --warn-bg: rgba(187, 128, 9, 0.18);
        --warn-fg: #e3b341;
        --warn-border: #9e6a03;
        --err-bg: rgba(248, 81, 73, 0.18);
        --err-fg: #ff7b72;
        --err-border: #da3633;
        --neutral-bg: #21262d;
        --neutral-fg: #c9d1d9;
      }
    }
    * { box-sizing: border-box; }
    body {
      margin: 0;
      padding: 20px 16px 36px;
      background: var(--bg);
      color: var(--text);
      font-family: system-ui, -apple-system, "PingFang SC", "Hiragino Sans GB", "Microsoft YaHei", sans-serif;
      font-size: 14px;
      line-height: 1.5;
    }
    .container {
      max-width: 1120px;
      margin: 0 auto;
    }
    .mono {
      font-family: ui-monospace, SFMono-Regular, Menlo, Monaco, Consolas, monospace;
      font-size: 12.5px;
    }
    .header {
      display: flex;
      flex-wrap: wrap;
      justify-content: space-between;
      align-items: flex-start;
      gap: 12px;
      margin-bottom: 16px;
    }
    .title-group h1 {
      margin: 0 0 4px;
      font-size: 20px;
      font-weight: 650;
      letter-spacing: -0.01em;
    }
    .subtitle {
      color: var(--muted);
      font-size: 13px;
    }
    .header-meta {
      display: flex;
      flex-wrap: wrap;
      align-items: center;
      gap: 8px;
    }
    .pill {
      display: inline-flex;
      align-items: center;
      gap: 4px;
      padding: 2px 9px;
      border-radius: 999px;
      font-size: 12px;
      font-weight: 550;
      background: var(--neutral-bg);
      color: var(--neutral-fg);
      border: 1px solid transparent;
      white-space: nowrap;
    }
    .pill-ok { background: var(--ok-bg); color: var(--ok-fg); }
    .pill-warn { background: var(--warn-bg); color: var(--warn-fg); border-color: var(--warn-border); }
    .pill-err { background: var(--err-bg); color: var(--err-fg); border-color: var(--err-border); }
    .pill-accent { background: rgba(9, 105, 218, 0.12); color: var(--accent); }
    .banner {
      display: none;
      margin-bottom: 14px;
      padding: 11px 14px;
      border-radius: 8px;
      border: 1px solid var(--border);
      font-size: 13px;
    }
    .banner.visible { display: block; }
    .banner-err {
      background: var(--err-bg);
      color: var(--err-fg);
      border-color: var(--err-border);
    }
    .banner-warn {
      background: var(--warn-bg);
      color: var(--warn-fg);
      border-color: var(--warn-border);
    }
    .banner-title {
      font-weight: 650;
      margin-bottom: 2px;
    }
    .summary-grid {
      display: grid;
      grid-template-columns: repeat(auto-fit, minmax(210px, 1fr));
      gap: 12px;
      margin-bottom: 16px;
    }
    .card {
      background: var(--card);
      border: 1px solid var(--border);
      border-radius: 8px;
      padding: 13px 15px;
    }
    .section-card {
      background: var(--card);
      border: 1px solid var(--border);
      border-radius: 8px;
      margin-bottom: 16px;
      overflow: hidden;
    }
    .section-header {
      display: flex;
      flex-wrap: wrap;
      justify-content: space-between;
      align-items: center;
      gap: 8px;
      padding: 12px 15px;
      border-bottom: 1px solid var(--border);
      background: var(--card-muted);
    }
    .section-header h2 {
      margin: 0;
      font-size: 15px;
      font-weight: 620;
    }
    .section-note {
      color: var(--muted);
      font-size: 12px;
    }
    .kv-label {
      color: var(--muted);
      font-size: 12px;
      margin-bottom: 4px;
    }
    .kv-value {
      font-size: 16px;
      font-weight: 620;
      word-break: break-word;
    }
    .kv-sub {
      color: var(--muted);
      font-size: 12px;
      margin-top: 4px;
    }
    .transition-body {
      padding: 13px 15px;
      display: flex;
      flex-wrap: wrap;
      gap: 16px;
      align-items: center;
    }
    .table-wrap {
      overflow-x: auto;
    }
    table {
      width: 100%;
      border-collapse: collapse;
      font-size: 13px;
    }
    th, td {
      padding: 10px 13px;
      text-align: left;
      vertical-align: top;
      border-bottom: 1px solid var(--border);
    }
    th {
      font-weight: 600;
      color: var(--muted);
      font-size: 12px;
      white-space: nowrap;
      background: var(--card);
    }
    tr:last-child td { border-bottom: none; }
    .cell-main { font-weight: 550; }
    .cell-sub {
      margin-top: 3px;
      font-size: 12px;
      color: var(--muted);
    }
    .cell-warn {
      margin-top: 4px;
      font-size: 12px;
      color: var(--warn-fg);
    }
    .cell-err {
      margin-top: 4px;
      font-size: 12px;
      color: var(--err-fg);
    }
    .reason-list {
      margin: 0;
      padding-left: 16px;
    }
    .reason-list li {
      margin: 2px 0;
    }
    .empty-state {
      padding: 18px 15px;
      color: var(--muted);
      font-size: 13px;
    }
    .footer {
      margin-top: 10px;
      color: var(--muted);
      font-size: 12px;
    }
  </style>
</head>
<body>
  <div class="container">
    <header class="header">
      <div class="title-group">
        <h1>CDT-switcher 运行状态</h1>
        <div class="subtitle">只读本地状态快照视图，不触发云端刷新或控制写入</div>
      </div>
      <div class="header-meta">
        <span class="pill">只读模式</span>
        <span class="pill" id="poll-pill">正在加载…</span>
      </div>
    </header>

    <div id="api-error-banner" class="banner banner-err" role="alert">
      <div class="banner-title" id="api-error-title">本地状态接口异常</div>
      <div id="api-error-detail"></div>
    </div>

    <div id="stale-banner" class="banner banner-warn" role="status">
      <div class="banner-title" id="stale-banner-title">快照数据已过期</div>
      <div id="stale-banner-detail"></div>
    </div>

    <section class="summary-grid" aria-label="系统概览">
      <div class="card">
        <div class="kv-label">全局状态</div>
        <div class="kv-value" id="summary-state-wrap">
          <span class="pill" id="summary-state-pill">—</span>
        </div>
        <div class="kv-sub" id="summary-state-desc">等待加载</div>
      </div>
      <div class="card">
        <div class="kv-label">当前当班账号</div>
        <div class="kv-value mono" id="summary-duty">—</div>
        <div class="kv-sub" id="summary-duty-sub">由本地状态快照记录</div>
      </div>
      <div class="card">
        <div class="kv-label">快照生成时间</div>
        <div class="kv-value mono" id="summary-generated-at">—</div>
        <div class="kv-sub" id="summary-generated-age">有效阈值：—</div>
      </div>
      <div class="card">
        <div class="kv-label">本地接口轮询</div>
        <div class="kv-value mono" id="summary-fetched-at">—</div>
        <div class="kv-sub" id="summary-poll-note">每 10 秒请求 /api/status</div>
      </div>
    </section>

    <section class="section-card" aria-label="切换进度">
      <div class="section-header">
        <h2>切换进度</h2>
        <span class="section-note" id="transition-status-note">—</span>
      </div>
      <div class="transition-body" id="transition-body">
        <span class="section-note">等待加载…</span>
      </div>
    </section>

    <section class="section-card" aria-label="受管账号状态">
      <div class="section-header">
        <h2>受管账号与采集快照</h2>
        <span class="section-note" id="accounts-count-note">—</span>
      </div>
      <div class="table-wrap" id="accounts-wrap">
        <div class="empty-state">等待加载…</div>
      </div>
    </section>

    <section class="section-card" aria-label="最近事件">
      <div class="section-header">
        <h2>最近事件</h2>
        <span class="section-note" id="events-count-note">—</span>
      </div>
      <div class="table-wrap" id="events-wrap">
        <div class="empty-state">等待加载…</div>
      </div>
    </section>

    <footer class="footer" id="footer-note">
      提示：页面仅定期拉取本机 /api/status，各字段均显示其本地采集时间；如主服务停止或刷新失败，将保留并标注过期状态。
    </footer>
  </div>

  <script>
    (function () {
      "use strict";

      var POLL_INTERVAL_MS = 10000;
      var STATE_LABELS = {
        STEADY: "稳态（单节点运行）",
        TRANSITION: "切换执行中",
        BREAKER: "全局保护停机",
        DEGRADED_MULTI: "降级：多节点在线",
        DEGRADED_ZERO: "降级：无在线节点",
        UNKNOWN: "未知状态"
      };
      var INSTANCE_LABELS = {
        RUNNING: "运行中",
        STARTING: "启动中",
        STOPPING: "停机中",
        STOPPED_SC: "节省停机",
        STOPPED_KM: "常规停机（未确认节省）",
        NOT_FOUND: "实例不存在",
        UNKNOWN: "状态未知"
      };

      var lastSnapshot = null;
      var lastFetchAtMs = null;
      var lastErrorMsg = null;

      function el(tag, className, text) {
        var node = document.createElement(tag);
        if (className) {
          node.className = className;
        }
        if (text !== undefined && text !== null) {
          node.textContent = String(text);
        }
        return node;
      }

      function isFiniteNumber(value) {
        return typeof value === "number" && Number.isFinite(value);
      }

      function formatTimestamp(isoStr) {
        if (typeof isoStr !== "string" || !isoStr.trim()) {
          return { display: "未知 / 未采集", ms: null };
        }
        var parsed = Date.parse(isoStr);
        if (Number.isNaN(parsed)) {
          return { display: isoStr, ms: null };
        }
        return { display: isoStr, ms: parsed };
      }

      function formatAgeSec(ageSec) {
        if (!isFiniteNumber(ageSec)) {
          return "未知";
        }
        var rounded = Math.max(0, Math.floor(ageSec));
        if (rounded < 60) {
          return rounded + " 秒前";
        }
        var mins = Math.floor(rounded / 60);
        var secs = rounded % 60;
        if (mins < 60) {
          return mins + " 分 " + secs + " 秒前";
        }
        var hours = Math.floor(mins / 60);
        var remMins = mins % 60;
        return hours + " 小时 " + remMins + " 分前";
      }

      function formatLocalClock(ms) {
        if (!isFiniteNumber(ms)) {
          return "—";
        }
        var d = new Date(ms);
        function pad(n) {
          return n < 10 ? "0" + n : String(n);
        }
        return (
          d.getFullYear() + "-" + pad(d.getMonth() + 1) + "-" + pad(d.getDate()) +
          " " + pad(d.getHours()) + ":" + pad(d.getMinutes()) + ":" + pad(d.getSeconds())
        );
      }

      function statePillClass(state) {
        if (state === "STEADY") {
          return "pill pill-ok";
        }
        if (state === "TRANSITION") {
          return "pill pill-accent";
        }
        if (state === "BREAKER" || state === "DEGRADED_ZERO" || state === "UNKNOWN") {
          return "pill pill-err";
        }
        if (state === "DEGRADED_MULTI") {
          return "pill pill-warn";
        }
        return "pill";
      }

      function instancePillClass(status) {
        if (status === "RUNNING") {
          return "pill pill-ok";
        }
        if (status === "STARTING" || status === "STOPPING") {
          return "pill pill-accent";
        }
        if (status === "STOPPED_SC") {
          return "pill";
        }
        if (status === "STOPPED_KM" || status === "NOT_FOUND" || status === "UNKNOWN" || !status) {
          return "pill pill-err";
        }
        return "pill pill-warn";
      }

      function renderBanners() {
        var apiBanner = document.getElementById("api-error-banner");
        var apiDetail = document.getElementById("api-error-detail");
        var staleBanner = document.getElementById("stale-banner");
        var staleDetail = document.getElementById("stale-banner-detail");
        var pollPill = document.getElementById("poll-pill");

        if (lastErrorMsg) {
          apiBanner.className = "banner banner-err visible";
          var suffix = lastSnapshot
            ? "（当前仍展示最近一次成功拉取的快照，数据可能已过期）"
            : "（尚未取得任何可用快照）";
          apiDetail.textContent = lastErrorMsg + " " + suffix;
          pollPill.className = "pill pill-err";
          pollPill.textContent = "接口请求失败";
        } else {
          apiBanner.className = "banner banner-err";
          apiDetail.textContent = "";
        }

        if (!lastSnapshot) {
          staleBanner.className = "banner banner-warn";
          staleDetail.textContent = "";
          if (!lastErrorMsg) {
            pollPill.className = "pill";
            pollPill.textContent = "正在加载…";
          }
          return;
        }

        var genInfo = formatTimestamp(lastSnapshot.generated_at);
        var staleAfter = lastSnapshot.stale_after_sec;
        var hasValidThreshold = isFiniteNumber(staleAfter) && staleAfter > 0;
        var isStale = false;
        var reasonText = "";

        if (!isFiniteNumber(genInfo.ms)) {
          isStale = true;
          reasonText = "快照缺少有效的生成时间（generated_at），无法确认时效性。";
        } else if (!hasValidThreshold) {
          isStale = true;
          reasonText = "快照缺少有效的过期阈值（stale_after_sec），无法确认时效性。";
        } else {
          var ageSec = (Date.now() - genInfo.ms) / 1000;
          if (ageSec > staleAfter) {
            isStale = true;
            reasonText =
              "快照生成于 " + genInfo.display + "（" + formatAgeSec(ageSec) +
              "），已超过阈值 " + staleAfter + " 秒。";
          }
        }

        if (isStale) {
          staleBanner.className = "banner banner-warn visible";
          staleDetail.textContent = reasonText;
          if (!lastErrorMsg) {
            pollPill.className = "pill pill-warn";
            pollPill.textContent = "快照已过期";
          }
        } else {
          staleBanner.className = "banner banner-warn";
          staleDetail.textContent = "";
          if (!lastErrorMsg) {
            pollPill.className = "pill pill-ok";
            pollPill.textContent = "本地快照正常";
          }
        }

        var genAgeEl = document.getElementById("summary-generated-age");
        var ageLabel = isFiniteNumber(genInfo.ms)
          ? formatAgeSec((Date.now() - genInfo.ms) / 1000)
          : "时间未知";
        var thrLabel = hasValidThreshold ? staleAfter + " 秒" : "未知";
        genAgeEl.textContent = ageLabel + " · 过期阈值：" + thrLabel;
      }

      function renderSummary(snap) {
        var stateVal = typeof snap.state === "string" && snap.state ? snap.state : "UNKNOWN";
        var statePill = document.getElementById("summary-state-pill");
        statePill.className = statePillClass(stateVal);
        statePill.textContent = stateVal;

        var stateDesc = document.getElementById("summary-state-desc");
        stateDesc.textContent = STATE_LABELS[stateVal] || "未定义状态";

        var dutyEl = document.getElementById("summary-duty");
        var dutySub = document.getElementById("summary-duty-sub");
        if (typeof snap.duty === "string" && snap.duty.trim()) {
          dutyEl.textContent = snap.duty;
          dutySub.textContent = "当前状态快照记录的当班账号键";
        } else {
          dutyEl.textContent = "无当班节点";
          dutySub.textContent = "当前无当班账号或尚未确定";
        }

        var genInfo = formatTimestamp(snap.generated_at);
        document.getElementById("summary-generated-at").textContent = genInfo.display;
        document.getElementById("summary-fetched-at").textContent = formatLocalClock(lastFetchAtMs);
      }

      function renderTransition(snap) {
        var body = document.getElementById("transition-body");
        var note = document.getElementById("transition-status-note");
        var tr = snap.transition;

        if (!tr || typeof tr !== "object") {
          note.textContent = "空闲";
          body.replaceChildren(el("span", "section-note", "当前无进行中的切换。"));
          return;
        }

        note.textContent = "进行中";
        var stepPill = el("span", "pill pill-accent", "步骤: " + (tr.step || "未知"));
        var routeSpan = el(
          "span",
          "mono",
          "原节点: " + (tr.from || "无") + "  →  目标节点: " + (tr.to || "无")
        );
        body.replaceChildren(stepPill, routeSpan);
      }

      function buildStatusCell(acc) {
        var td = document.createElement("td");
        var rawStatus = typeof acc.status === "string" && acc.status ? acc.status : "UNKNOWN";
        var label = INSTANCE_LABELS[rawStatus] || "未知";
        var pill = el("span", instancePillClass(rawStatus), rawStatus + " · " + label);
        td.appendChild(pill);

        var obsTime = formatTimestamp(acc.observed_at);
        var sub = el("div", "cell-sub mono", "观测时间: " + obsTime.display);
        td.appendChild(sub);
        return td;
      }

      function buildTrafficCell(acc) {
        var td = document.createElement("td");
        var valText = isFiniteNumber(acc.traffic_gb) ? acc.traffic_gb.toFixed(2) + " GB" : "未知 / 未采集";
        var thrText = isFiniteNumber(acc.traffic_threshold_gb)
          ? acc.traffic_threshold_gb + " GB"
          : "未知";
        td.appendChild(el("div", "cell-main mono", valText + " / " + thrText));

        var updTime = formatTimestamp(acc.traffic_updated_at);
        td.appendChild(el("div", "cell-sub mono", "采集时间: " + updTime.display));

        if (acc.traffic_stale === true) {
          td.appendChild(el("div", "cell-warn", "提示：流量快照已过期"));
        } else if (acc.traffic_stale !== false) {
          td.appendChild(el("div", "cell-sub", "时效性：未知"));
        }
        if (acc.traffic_error) {
          td.appendChild(el("div", "cell-err", acc.traffic_error));
        }
        return td;
      }

      function buildRuntimeCell(acc) {
        var td = document.createElement("td");
        var cur = isFiniteNumber(acc.runtime_hours) ? acc.runtime_hours.toFixed(2) + " h" : "未知";
        var lim = isFiniteNumber(acc.runtime_limit_hours) ? acc.runtime_limit_hours + " h" : "未知";
        td.appendChild(el("div", "cell-main mono", cur + " / " + lim));
        return td;
      }

      function buildBillingCell(acc) {
        var td = document.createElement("td");
        var b = acc.billing;
        if (!b || typeof b !== "object") {
          td.appendChild(el("span", "section-note", "未启用或暂无数据"));
          return td;
        }

        var currency = typeof b.currency === "string" && b.currency ? b.currency : "";
        var amountText;
        if (isFiniteNumber(b.amount)) {
          amountText = b.amount.toFixed(2) + (currency ? " " + currency : "");
        } else if (typeof b.amount === "string" && b.amount.trim()) {
          amountText = b.amount.trim() + (currency ? " " + currency : "");
        } else {
          amountText = "金额未知";
        }
        if (b.amount !== null && b.amount !== undefined) {
          td.appendChild(el("div", "cell-main mono", "保护口径：" + amountText));
        } else if (!b.summary) {
          td.appendChild(el("div", "cell-main mono", amountText));
        }
        if (b.summary) {
          var summary = el("div", "cell-sub", b.summary);
          summary.style.whiteSpace = "pre-wrap";
          td.appendChild(summary);
        }

        var qTime = formatTimestamp(b.queried_at);
        td.appendChild(el("div", "cell-sub mono", "查询时间: " + qTime.display));

        if (typeof b.error === "string" && b.error.trim()) {
          td.appendChild(el("div", "cell-err", "账单异常: " + b.error.trim()));
        }
        return td;
      }

      function buildEligibilityCell(acc) {
        var td = document.createElement("td");
        var reasons = Array.isArray(acc.eligibility_reasons) ? acc.eligibility_reasons : null;
        if (!reasons) {
          td.appendChild(el("span", "section-note", "资格说明未知"));
          return td;
        }
        if (reasons.length === 0) {
          td.appendChild(el("span", "pill pill-ok", "满足候选条件"));
          return td;
        }
        var ul = el("ul", "reason-list");
        for (var i = 0; i < reasons.length; i++) {
          ul.appendChild(el("li", null, String(reasons[i])));
        }
        td.appendChild(ul);
        return td;
      }

      function renderAccounts(snap) {
        var wrap = document.getElementById("accounts-wrap");
        var note = document.getElementById("accounts-count-note");
        var accounts = Array.isArray(snap.accounts) ? snap.accounts : [];
        note.textContent = "共 " + accounts.length + " 个账号";

        if (accounts.length === 0) {
          wrap.replaceChildren(el("div", "empty-state", "快照中暂无账号记录。"));
          return;
        }

        var table = document.createElement("table");
        var thead = document.createElement("thead");
        var headRow = document.createElement("tr");
        var headers = [
          "账号",
          "实例状态与观测时间",
          "本月 CDT 流量",
          "本月运行时长",
          "账单",
          "候选资格 / 原因"
        ];
        for (var h = 0; h < headers.length; h++) {
          headRow.appendChild(el("th", null, headers[h]));
        }
        thead.appendChild(headRow);
        table.appendChild(thead);

        var tbody = document.createElement("tbody");
        for (var i = 0; i < accounts.length; i++) {
          var acc = accounts[i] || {};
          var tr = document.createElement("tr");

          var keyTd = document.createElement("td");
          var keyStr = typeof acc.key === "string" && acc.key ? acc.key : "未知";
          var nameStr = typeof acc.name === "string" && acc.name ? acc.name : keyStr;
          var nameLine = el("div", "cell-main", nameStr);
          keyTd.appendChild(nameLine);
          var keyRow = el("div", "cell-sub mono", "键: " + keyStr);
          keyTd.appendChild(keyRow);
          if (typeof snap.duty === "string" && snap.duty && snap.duty === acc.key) {
            var dutyBadgeWrap = el("div", "cell-sub");
            dutyBadgeWrap.appendChild(el("span", "pill pill-accent", "当班"));
            keyTd.appendChild(dutyBadgeWrap);
          }
          tr.appendChild(keyTd);

          tr.appendChild(buildStatusCell(acc));
          tr.appendChild(buildTrafficCell(acc));
          tr.appendChild(buildRuntimeCell(acc));
          tr.appendChild(buildBillingCell(acc));
          tr.appendChild(buildEligibilityCell(acc));

          tbody.appendChild(tr);
        }
        table.appendChild(tbody);
        wrap.replaceChildren(table);
      }

      function renderEvents(snap) {
        var wrap = document.getElementById("events-wrap");
        var note = document.getElementById("events-count-note");
        var events = Array.isArray(snap.events) ? snap.events : [];
        note.textContent = "共 " + events.length + " 条";

        if (events.length === 0) {
          wrap.replaceChildren(el("div", "empty-state", "暂无事件记录。"));
          return;
        }

        var table = document.createElement("table");
        var thead = document.createElement("thead");
        var headRow = document.createElement("tr");
        headRow.appendChild(el("th", null, "时间"));
        headRow.appendChild(el("th", null, "类型"));
        headRow.appendChild(el("th", null, "内容"));
        thead.appendChild(headRow);
        table.appendChild(thead);

        var tbody = document.createElement("tbody");
        for (var i = 0; i < events.length; i++) {
          var ev = events[i] || {};
          var tr = document.createElement("tr");
          var tsInfo = formatTimestamp(ev.ts);
          tr.appendChild(el("td", "mono", tsInfo.display));
          tr.appendChild(el("td", "mono", typeof ev.kind === "string" && ev.kind ? ev.kind : "未知"));
          tr.appendChild(el("td", null, typeof ev.message === "string" && ev.message ? ev.message : "—"));
          tbody.appendChild(tr);
        }
        table.appendChild(tbody);
        wrap.replaceChildren(table);
      }

      function renderAll(snap) {
        renderSummary(snap);
        renderTransition(snap);
        renderAccounts(snap);
        renderEvents(snap);
        renderBanners();
      }

      async function fetchStatus() {
        var controller = new AbortController();
        var timeout = window.setTimeout(function () { controller.abort(); }, 8000);
        try {
          var resp = await fetch("/api/status", {
            method: "GET",
            cache: "no-store",
            credentials: "same-origin",
            signal: controller.signal
          });
          if (!resp.ok) {
            throw new Error("本地接口返回 HTTP " + resp.status);
          }
          var data = await resp.json();
          if (!data || typeof data !== "object" || Array.isArray(data)) {
            throw new Error("本地接口返回的快照格式无效");
          }
          lastSnapshot = data;
          lastFetchAtMs = Date.now();
          lastErrorMsg = null;
          renderAll(lastSnapshot);
        } catch (err) {
          lastErrorMsg = err && err.message ? err.message : "请求 /api/status 失败";
          renderBanners();
        } finally {
          window.clearTimeout(timeout);
          window.setTimeout(fetchStatus, POLL_INTERVAL_MS);
        }
      }

      fetchStatus();
      window.setInterval(renderBanners, 5000);
    })();
  </script>
</body>
</html>
"""

_STATUS_HTML_BYTES = _STATUS_HTML.encode("utf-8")


def _make_status_handler(load_snapshot: Callable[[], dict[str, Any]]) -> type[BaseHTTPRequestHandler]:
    class StatusRequestHandler(BaseHTTPRequestHandler):
        def _send_common_headers(self) -> None:
            for name, value in _SECURITY_HEADERS:
                self.send_header(name, value)

        def _send_bytes(
            self,
            status_code: int,
            content_type: str,
            body: bytes,
            *,
            head_only: bool = False,
            extra_headers: tuple[tuple[str, str], ...] = (),
        ) -> None:
            self.send_response(status_code)
            self.send_header("Content-Type", content_type)
            self.send_header("Content-Length", str(len(body)))
            self._send_common_headers()
            for name, value in extra_headers:
                self.send_header(name, value)
            self.end_headers()
            if not head_only and body:
                self.wfile.write(body)

        def _send_json(
            self,
            status_code: int,
            payload: Any,
            *,
            head_only: bool = False,
            extra_headers: tuple[tuple[str, str], ...] = (),
        ) -> None:
            body = json.dumps(payload, ensure_ascii=False, allow_nan=False).encode("utf-8")
            self._send_bytes(
                status_code,
                "application/json; charset=utf-8",
                body,
                head_only=head_only,
                extra_headers=extra_headers,
            )

        def _validate_host(self) -> bool:
            hosts = self.headers.get_all("Host") or []
            if len(hosts) != 1:
                self._send_json(400, {"error": "invalid_host"})
                return False
            if not is_allowed_host(hosts[0]):
                self._send_json(403, {"error": "forbidden_host"})
                return False
            return True

        def _handle_read(self, *, head_only: bool) -> None:
            self.connection.settimeout(5)
            if not self._validate_host():
                return

            path = urlsplit(self.path).path
            if path == "/":
                self._send_bytes(
                    200,
                    "text/html; charset=utf-8",
                    _STATUS_HTML_BYTES,
                    head_only=head_only,
                )
                return

            if path == "/api/status":
                try:
                    snapshot = load_snapshot()
                    if not isinstance(snapshot, dict):
                        raise TypeError("snapshot must be a dict")
                    body = json.dumps(snapshot, ensure_ascii=False, allow_nan=False).encode("utf-8")
                except Exception as exc:
                    LOGGER.error("生成状态快照失败 (%s)", type(exc).__name__)
                    self._send_json(500, {"error": "snapshot_unavailable"}, head_only=head_only)
                    return

                self._send_bytes(
                    200,
                    "application/json; charset=utf-8",
                    body,
                    head_only=head_only,
                )
                return

            self._send_json(404, {"error": "not_found"}, head_only=head_only)

        def _reject_unsupported(self) -> None:
            self.connection.settimeout(5)
            if not self._validate_host():
                return
            self._send_json(
                405,
                {"error": "method_not_allowed"},
                extra_headers=(("Allow", "GET, HEAD"),),
            )

        def do_GET(self) -> None:
            self._handle_read(head_only=False)

        def do_HEAD(self) -> None:
            self._handle_read(head_only=True)

        def do_POST(self) -> None:
            self._reject_unsupported()

        def do_PUT(self) -> None:
            self._reject_unsupported()

        def do_PATCH(self) -> None:
            self._reject_unsupported()

        def do_DELETE(self) -> None:
            self._reject_unsupported()

        def do_OPTIONS(self) -> None:
            self._reject_unsupported()

        def do_TRACE(self) -> None:
            self._reject_unsupported()

        def do_CONNECT(self) -> None:
            self._reject_unsupported()

        def log_message(self, format: str, *args: Any) -> None:
            return

    return StatusRequestHandler


def start_status_server(
    listen: str,
    load_snapshot: Callable[[], dict[str, Any]],
) -> ThreadingHTTPServer:
    """Start the read-only status page HTTP server on a strictly loopback address."""
    if not callable(load_snapshot):
        raise TypeError("load_snapshot 必须可调用")

    host, port = parse_listen_address(listen)
    server_cls = _StatusHTTPServerV6 if ":" in host else _StatusHTTPServer
    server = server_cls((host, port), _make_status_handler(load_snapshot))

    thread = threading.Thread(
        target=server.serve_forever,
        name="status-page",
        daemon=True,
    )
    thread.start()
    return server
