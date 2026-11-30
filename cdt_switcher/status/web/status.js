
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
      var lastFetchMonotonicMs = null;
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
        var serverEpoch = lastSnapshot.server_time_epoch;
        var ageSec = isFiniteNumber(serverEpoch) && isFiniteNumber(genInfo.ms)
          ? serverEpoch - genInfo.ms / 1000 + (performance.now() - lastFetchMonotonicMs) / 1000
          : null;
        var hasValidThreshold = isFiniteNumber(staleAfter) && staleAfter > 0;
        var isStale = false;
        var reasonText = "";

        if (!isFiniteNumber(genInfo.ms)) {
          isStale = true;
          reasonText = "快照缺少有效的生成时间（generated_at），无法确认时效性。";
        } else if (!hasValidThreshold) {
          isStale = true;
          reasonText = "快照缺少有效的过期阈值（stale_after_sec），无法确认时效性。";
        } else if (!isFiniteNumber(ageSec)) {
          isStale = true;
          reasonText = "快照缺少服务端时间，无法确认时效性。";
        } else {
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
        var ageLabel = isFiniteNumber(ageSec)
          ? formatAgeSec(ageSec)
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
        var rt = acc.realtime_traffic;
        if (rt && typeof rt === "object") {
          var provider = typeof rt.provider === "string" && rt.provider ? rt.provider : "realtime";
          var rtVal = isFiniteNumber(rt.gb) ? rt.gb.toFixed(2) + " GB" : "暂未采集";
          td.appendChild(el("div", "cell-sub mono", "实时(" + provider + "): " + rtVal));
          if (rt.updated_at) {
            td.appendChild(el("div", "cell-sub mono", "实时更新: " + formatTimestamp(rt.updated_at).display));
          }
          if (rt.stale === true && rt.updated_at) {
            td.appendChild(el("div", "cell-warn", "提示：实时流量快照较旧"));
          }
          if (typeof rt.error === "string" && rt.error.trim()) {
            td.appendChild(el("div", "cell-err", "实时流量异常: " + rt.error.trim()));
          }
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
          lastFetchMonotonicMs = performance.now();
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
