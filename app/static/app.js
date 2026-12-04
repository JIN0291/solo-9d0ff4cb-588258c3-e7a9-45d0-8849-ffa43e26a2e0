/* ECN UDP 出口试跑台前端：原生 JS，无外部依赖。 */
(function () {
  "use strict";

  var BOOT = window.__BOOTSTRAP__ || { defaults: {}, profiles: [] };
  var $ = function (id) { return document.getElementById(id); };

  var activeStatuses = ["starting", "running", "stopping"];
  var currentRun = null;
  var lastTimeline = [];
  var chartVisible = { send_pps: true, target_pps: true, qlen: true, marks: true, drops: true };

  /* ---------------- 表单 ---------------- */

  function num(id, fallback) {
    var v = parseFloat($(id).value);
    return Number.isFinite(v) ? v : fallback;
  }

  function collectParams() {
    return {
      rate_pps: Math.max(1, parseInt($("rate_pps").value, 10) || 0),
      packet_size: parseInt($("packet_size").value, 10) || 1000,
      duration_s: num("duration_s", 12),
      egress_mbps: num("egress_mbps", 1.0),
      queue_capacity: parseInt($("queue_capacity").value, 10) || 100,
      mark_threshold: parseInt($("mark_threshold").value, 10) || 20,
      control_interval_s: num("control_interval_s", 0.5),
      decrease_factor: num("decrease_factor", 0.6),
      recovery_factor: num("recovery_factor", 1.12),
      ecn_enabled: $("ecn_enabled").checked,
      block_feedback: $("block_feedback").checked
    };
  }

  function fillForm(p) {
    if (!p) return;
    ["rate_pps", "packet_size", "duration_s", "egress_mbps", "queue_capacity",
     "mark_threshold", "control_interval_s", "decrease_factor", "recovery_factor"].forEach(function (k) {
      if (p[k] !== undefined && $(k)) $(k).value = p[k];
    });
    if (p.ecn_enabled !== undefined) $("ecn_enabled").checked = !!p.ecn_enabled;
    if (p.block_feedback !== undefined) $("block_feedback").checked = !!p.block_feedback;
  }

  function initProfiles() {
    var sel = $("profileSelect");
    BOOT.profiles.forEach(function (p) {
      var opt = document.createElement("option");
      opt.value = p.id;
      opt.textContent = p.name;
      sel.appendChild(opt);
    });
    // 页面模板已渲染默认 option（Jinja 循环），这里避免重复：清空后重建
    sel.innerHTML = "";
    BOOT.profiles.forEach(function (p) {
      var opt = document.createElement("option");
      opt.value = p.id;
      opt.textContent = p.name;
      sel.appendChild(opt);
    });
    var custom = document.createElement("option");
    custom.value = "custom";
    custom.textContent = "自定义 / 手动调整";
    sel.appendChild(custom);

    function applySelected() {
      var id = sel.value;
      var prof = BOOT.profiles.find(function (p) { return p.id === id; });
      if (prof) {
        fillForm(prof.params);
        $("profileHint").textContent = prof.description || "";
      } else {
        $("profileHint").textContent = "手动修改参数后点击开始；参数会作为本轮负载。";
      }
    }
    sel.addEventListener("change", applySelected);
    // 默认选中第一个（拥塞样例）并填充
    sel.value = BOOT.profiles[0] ? BOOT.profiles[0].id : "custom";
    applySelected();
  }

  /* ---------------- API 动作 ---------------- */

  function postJSON(url, body) {
    return fetch(url, {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify(body || {})
    }).then(function (res) {
      return res.json().then(function (data) { return { ok: res.ok, status: res.status, data: data }; });
    });
  }

  function startRun() {
    var params = collectParams();
    $("btnStart").disabled = true;
    postJSON("/api/runs", { params: params }).then(function (r) {
      if (!r.ok) {
        alert("启动失败：" + (r.data && r.data.error ? r.data.error : r.status));
        $("btnStart").disabled = false;
        return;
      }
      currentRun = r.data;
      renderRun(currentRun);
      refreshCurrent();
    }).catch(function (e) {
      alert("请求失败：" + e);
      $("btnStart").disabled = false;
    });
  }

  function stopRun() {
    postJSON("/api/runs/stop", {}).then(refreshCurrent).catch(function (e) { alert("停止失败：" + e); });
  }

  function toggleGate() {
    var blocked = !(currentRun && currentRun.feedback_blocked);
    $("btnGate").disabled = true;
    postJSON("/api/runs/gate", { blocked: blocked }).then(function (r) {
      if (!r.ok) alert("闸门操作失败：" + (r.data && r.data.error ? r.data.error : r.status));
      return refreshCurrent();
    }).catch(function (e) { alert("闸门请求失败：" + e); })
      .finally(function () { $("btnGate").disabled = false; });
  }

  /* ---------------- 渲染 ---------------- */

  function fmt(n) {
    if (n === null || n === undefined || Number.isNaN(n)) return "–";
    return Number(n).toLocaleString("zh-CN");
  }

  function setText(id, text) { var el = $(id); if (el) el.textContent = text; }

  function renderRun(run) {
    currentRun = run;
    var active = run && activeStatuses.indexOf(run.status) >= 0;

    // 状态胶囊与按钮
    var pill = $("statusPill");
    var statusMap = { idle: ["空闲", "idle"], starting: ["启动中…", "running"], running: ["试跑中", "running"], stopping: ["收尾排空中…", "running"], done: ["已完成", "done"], stopped: ["已停止", "stopped"], error: ["异常", "error"] };
    var key = run ? run.status : "idle";
    var mapped = statusMap[key] || ["未知", "idle"];
    pill.dataset.status = mapped[1];
    setText("statusText", run && run.run_id ? mapped[0] + " · " + run.run_id : mapped[0]);

    $("btnStart").disabled = !!active;
    $("btnRerun").disabled = !!active;
    $("btnStop").disabled = !active;
    $("btnGate").disabled = !active;

    // 进度
    var dur = run && run.params ? run.params.duration_s : 0;
    var pct = dur > 0 ? Math.min(100, (run.elapsed_s || 0) / dur * 100) : 0;
    $("progressBar").style.width = pct + "%";

    // 回告闸门 UI
    var blocked = !!(run && run.feedback_blocked);
    var gateBtn = $("btnGate");
    gateBtn.textContent = blocked ? "恢复回告" : "屏蔽回告";
    gateBtn.classList.toggle("is-blocking", blocked);
    var gateState = $("gateState");
    gateState.innerHTML = blocked
      ? '回告闸门：<b class="gate-closed">已屏蔽（回告中断）</b>'
      : '回告闸门：<b class="gate-open">畅通</b>';

    if (!run) {
      ["statMarks", "statDrops", "statFb", "statRatePps", "statRecv", "statRecvCe",
       "statQlen", "statTarget"].forEach(function (id) { setText(id, "–"); });
      setText("statMarksSub", "出口队列累计打标");
      setText("statDropsSub", "队列满，新到包被丢");
      setText("statFbSub", "发端回告口实收");
      setText("statRateSub", "瞬时 0 pps · 0.00 Mbps");
      setText("statRecvSub", "从实收报文 IP_TOS 读出");
      setText("statQlenSub", "峰值 – · 降速 0 次 · 屏蔽回告 0");
      renderVerdict(null);
      drawChart([]);
      return;
    }

    var c = run.counters || {};
    var q = run.queue || {};
    var latest = run.latest || {};
    var fin = run.final || {};

    // 四大核心指标
    setText("statMarks", fmt(q.marked != null ? q.marked : 0));
    setText("statMarksSub", "接收端实收 CE：" + fmt(c.recv_ce) + " · ECT 到达 " + fmt(q.ect_arrivals));
    setText("statDrops", fmt(q.dropped != null ? q.dropped : 0));
    setText("statDropsSub", "容量 " + fmt(q.capacity) + " · 峰值深度 " + fmt(q.max_depth));
    setText("statFb", fmt(c.fb_received || 0));
    setText("statFbSub", "接收端发出 " + fmt(c.fb_sent || 0) + " · 被屏蔽 " + fmt(c.fb_blocked || 0));

    var rateVal = fin.tail_send_pps != null ? fin.tail_send_pps : (latest.send_pps || 0);
    setText("statRatePps", fmt(Math.round(rateVal)));
    var mbps = latest.send_mbps != null ? latest.send_mbps : 0;
    var rateSub = "瞬时 " + fmt(Math.round(latest.send_pps || 0)) + " pps · " + Number(mbps).toFixed(2) + " Mbps";
    if (fin.avg_send_pps != null) rateSub += "｜全程均值 " + fmt(Math.round(fin.avg_send_pps)) + " pps";
    setText("statRateSub", rateSub);

    setText("statRecv", fmt(c.recv || 0));
    setText("statRecvCe", fmt(c.recv_ce || 0));
    var dist = c.tos_dist || {};
    setText("statRecvSub", "ECN 分布 Not/ECT1/ECT0/CE：" +
      fmt(dist[0] || 0) + " / " + fmt(dist[1] || 0) + " / " + fmt(dist[2] || 0) + " / " + fmt(dist[3] || 0));

    setText("statQlen", fmt(q.qlen != null ? q.qlen : 0));
    setText("statTarget", fmt(Math.round(run.target_pps || 0)));
    setText("statQlenSub", "标记线 " + fmt(q.mark_threshold) + " · 降速 " + fmt(c.reductions || 0) +
      " 次 · 恢复 " + fmt(c.recoveries || 0) + " 次 · 屏蔽回告 " + fmt(c.fb_blocked || 0));

    // 拓扑节点
    setText("topoSenderRate", "速率 " + fmt(Math.round(run.target_pps || 0)) + " pps（目标）");
    setText("topoSenderReductions", "降速 " + fmt(c.reductions || 0) + " 次");
    setText("topoQlen", "队列 " + fmt(q.qlen || 0) + " / " + fmt(q.capacity || run.params.queue_capacity));
    setText("topoMarks", "CE 标记 " + fmt(q.marked || 0));
    setText("topoDrops", "尾丢 " + fmt(q.dropped || 0));
    setText("topoRecv", "实收 " + fmt(c.recv || 0) + " · CE " + fmt(c.recv_ce || 0));
    setText("topoFbSent", "回告发出 " + fmt(c.fb_sent || 0));
    setText("topoForward", "转发 " + fmt(q.forwarded || 0));
    setText("fbPathLabel", "回告 UDP :9103（每包一条）· 发端实收 " + fmt(c.fb_received || 0) +
      (blocked ? " · 闸门已屏蔽 " + fmt(c.fb_blocked || 0) : ""));
    var fbPath = $("fbPath");
    if (fbPath) fbPath.classList.toggle("is-blocked", blocked);

    renderVerdict(run.verdict);
    lastTimeline = run.timeline || [];
    drawChart(lastTimeline, run.params);
  }

  function renderVerdict(v) {
    var box = $("verdictBanner");
    if (!v) { box.className = "verdict hidden"; box.innerHTML = ""; return; }
    box.className = "verdict " + (v.level || "info");
    var title = document.createElement("h3");
    title.textContent = (v.level === "ok" ? "✅ " : v.level === "warn" ? "⚠️ " : v.level === "error" ? "❌ " : "ℹ️ ") + v.title;
    var ul = document.createElement("ul");
    (v.lines || []).forEach(function (line) {
      var li = document.createElement("li");
      li.textContent = line;
      ul.appendChild(li);
    });
    box.innerHTML = "";
    box.appendChild(title);
    box.appendChild(ul);
  }

  /* ---------------- 历史表 ---------------- */

  function refreshHistory() {
    fetch("/api/runs/history").then(function (r) { return r.json(); }).then(function (data) {
      renderHistory(data.history || []);
    }).catch(function () { /* 轮询静默 */ });
  }

  function esc(s) {
    return String(s == null ? "" : s).replace(/[&<>"']/g, function (ch) {
      return { "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[ch];
    });
  }

  function renderHistory(rows) {
    var body = $("historyBody");
    if (!rows.length) {
      body.innerHTML = '<tr><td colspan="11" class="empty-row">暂无记录，点击“开始试跑”生成第一轮结果。</td></tr>';
      return;
    }
    body.innerHTML = "";
    rows.forEach(function (h) {
      var p = h.params || {};
      var f = h.final || {};
      var tr = document.createElement("tr");

      var time = new Date((h.started_at || 0) * 1000);
      var timeStr = isNaN(time) ? "-" : time.toLocaleTimeString("zh-CN", { hour12: false });
      var load = (p.rate_pps + "pps×" + p.packet_size + "B @ " + p.egress_mbps + "Mbps / q" +
        p.queue_capacity + "+m" + p.mark_threshold);

      var verdictShort = h.verdict ? h.verdict.title : "";
      var rateCell = f.tail_send_pps != null
        ? Math.round(p.rate_pps) + " → " + Math.round(f.tail_send_pps) +
          " <span style='color:" + (f.slowdown_ratio >= 0.15 ? "var(--green)" : "var(--amber)") +
          ";font-weight:700'>-" + Math.round((f.slowdown_ratio || 0) * 100) + "%</span>"
        : "–";

      tr.innerHTML =
        "<td style='font-family:var(--mono);white-space:nowrap'>" + esc(timeStr) + "<br><span style='color:var(--text-faint);font-size:11px'>" + esc(h.run_id) + "</span></td>" +
        "<td title='" + esc(load) + "' style='white-space:nowrap'>" + esc(load) + "</td>" +
        "<td><span class='badge " + (p.ecn_enabled ? "no" : "yes") + "'>" + (p.ecn_enabled ? "ECT" : "关") + "</span></td>" +
        "<td><span class='badge " + (p.block_feedback ? "yes" : "no") + "'>" + (p.block_feedback ? "屏蔽" : "畅通") + "</span></td>" +
        "<td><span class='badge " + esc(h.status) + "'>" + ({ done: "完成", stopped: "停止", error: "异常", running: "进行中" }[h.status] || h.status) + "</span></td>" +
        "<td class='num cell-mark'>" + fmt(f.queue ? f.queue.marked : 0) + "</td>" +
        "<td class='num cell-drop'>" + fmt(f.queue ? f.queue.dropped : 0) + "</td>" +
        "<td class='num cell-fb'>" + fmt(f.fb_received || 0) + "</td>" +
        "<td class='num'>" + rateCell + "</td>" +
        "<td class='cell-verdict' title='" + esc(verdictShort) + "'>" + esc(verdictShort) + "</td>" +
        "<td><button class='btn btn-mini btn-rerun-row' data-rerun='" + esc(h.run_id) + "'>载入参数</button></td>";

      var btn = tr.querySelector("[data-rerun]");
      btn.addEventListener("click", function () {
        fillForm(p);
        var sel = $("profileSelect");
        sel.value = "custom";
        $("profileHint").textContent = "已从历史 " + h.run_id + " 载入同一负载参数，可直接“同负载重跑”。";
        window.scrollTo({ top: 0, behavior: "smooth" });
      });
      body.appendChild(tr);
    });
  }

  /* ---------------- 轮询 ---------------- */

  function refreshCurrent() {
    return fetch("/api/runs/current").then(function (r) { return r.json(); }).then(function (data) {
      renderRun(data.run || null);
    }).catch(function () { /* 网络抖动时保留旧画面 */ });
  }

  /* ---------------- Canvas 曲线 ---------------- */

  function drawChart(timeline, params) {
    var canvas = $("chart");
    if (!canvas) return;
    var dpr = window.devicePixelRatio || 1;
    var cssW = canvas.clientWidth || canvas.parentElement.clientWidth || 800;
    var cssH = 280;
    if (canvas.height !== Math.round(cssH * dpr)) {
      canvas.width = Math.round(cssW * dpr);
      canvas.height = Math.round(cssH * dpr);
    }
    canvas.style.height = cssH + "px";
    var ctx = canvas.getContext("2d");
    ctx.setTransform(dpr, 0, 0, dpr, 0, 0);
    ctx.clearRect(0, 0, cssW, cssH);

    var padL = 54, padR = 54, padT = 14, padB = 28;
    var W = cssW - padL - padR;
    var H = cssH - padT - padB;

    // 背景网格
    ctx.font = "11px " + getComputedStyle(document.body).fontFamily;
    ctx.fillStyle = "#6f86a8";
    ctx.strokeStyle = "rgba(39,64,99,.55)";
    ctx.lineWidth = 1;

    var xMax = Math.max(params && params.duration_s ? params.duration_s : 0,
      timeline.length ? timeline[timeline.length - 1].t : 0, 1);

    var rateKeys = ["send_pps", "target_pps"];
    var countKeys = ["qlen", "marks", "drops"];
    var leftMax = 10, rightMax = 10;
    timeline.forEach(function (s) {
      rateKeys.forEach(function (k) { if (chartVisible[k]) leftMax = Math.max(leftMax, s[k] || 0); });
      countKeys.forEach(function (k) { if (chartVisible[k]) rightMax = Math.max(rightMax, s[k] || 0); });
    });
    leftMax = niceCeil(leftMax * 1.12);
    rightMax = niceCeil(rightMax * 1.12);

    function x(t) { return padL + (t / xMax) * W; }
    function yLeft(v) { return padT + H - (v / leftMax) * H; }
    function yRight(v) { return padT + H - (v / rightMax) * H; }

    // 横向网格 + 左轴（速率）
    var gridN = 4;
    for (var i = 0; i <= gridN; i++) {
      var gy = padT + (H * i) / gridN;
      ctx.beginPath(); ctx.moveTo(padL, gy); ctx.lineTo(padL + W, gy); ctx.stroke();
      var lv = leftMax * (1 - i / gridN);
      ctx.textAlign = "right"; ctx.textBaseline = "middle";
      ctx.fillStyle = "#7dd3fc";
      ctx.fillText(formatAxis(lv), padL - 8, gy);
      var rv = rightMax * (1 - i / gridN);
      ctx.textAlign = "left";
      ctx.fillStyle = "#fcd34d";
      ctx.fillText(formatAxis(rv), padL + W + 8, gy);
    }

    // X 轴时间
    ctx.fillStyle = "#6f86a8";
    ctx.textAlign = "center"; ctx.textBaseline = "top";
    [0, xMax / 2, xMax].forEach(function (t) {
      ctx.fillText(t.toFixed(t === xMax ? 0 : 1) + "s", x(t), padT + H + 8);
    });

    // 轴标题
    ctx.save();
    ctx.fillStyle = "#7dd3fc"; ctx.textAlign = "center"; ctx.textBaseline = "middle";
    ctx.translate(14, padT + H / 2); ctx.rotate(-Math.PI / 2);
    ctx.fillText("速率 pps", 0, 0);
    ctx.restore();
    ctx.save();
    ctx.fillStyle = "#fcd34d"; ctx.textAlign = "center"; ctx.textBaseline = "middle";
    ctx.translate(cssW - 12, padT + H / 2); ctx.rotate(Math.PI / 2);
    ctx.fillText("队列 / 累计计数 包", 0, 0);
    ctx.restore();

    if (!timeline.length) {
      ctx.fillStyle = "#6f86a8";
      ctx.font = "13px sans-serif";
      ctx.textAlign = "center"; ctx.textBaseline = "middle";
      ctx.fillText("等待采样数据（每 0.25s 一个点）…", padL + W / 2, padT + H / 2);
      return;
    }

    function drawSeries(key, color, yFn, dashed, width) {
      if (!chartVisible[key]) return;
      ctx.beginPath();
      timeline.forEach(function (s, idx) {
        var px = x(s.t), py = yFn(s[key] || 0);
        if (idx === 0) ctx.moveTo(px, py); else ctx.lineTo(px, py);
      });
      ctx.strokeStyle = color;
      ctx.lineWidth = width || 2;
      ctx.setLineDash(dashed ? [6, 4] : []);
      ctx.lineJoin = "round";
      ctx.lineCap = "round";
      ctx.stroke();
      ctx.setLineDash([]);
      // 末端点
      var last = timeline[timeline.length - 1];
      ctx.beginPath();
      ctx.arc(x(last.t), yFn(last[key] || 0), 3.2, 0, Math.PI * 2);
      ctx.fillStyle = color;
      ctx.fill();
    }

    // 累计类用阶梯感的实线（直接连线即可，采样密集）
    drawSeries("marks", "#34d399", yRight, false, 2);
    drawSeries("drops", "#f87171", yRight, false, 2);
    drawSeries("qlen", "#fbbf24", yRight, true, 2);
    drawSeries("target_pps", "#818cf8", yLeft, true, 2);
    drawSeries("send_pps", "#38bdf8", yLeft, false, 2.4);
  }

  function niceCeil(v) {
    if (v <= 10) return Math.ceil(v);
    var pow = Math.pow(10, Math.floor(Math.log10(v)));
    var n = v / pow;
    var step = n <= 1 ? 1 : n <= 2 ? 2 : n <= 5 ? 5 : 10;
    return step * pow;
  }
  function formatAxis(v) {
    if (v >= 10000) return (v / 1000).toFixed(v >= 100000 ? 0 : 1) + "k";
    return String(Math.round(v));
  }

  /* ---------------- 事件绑定与启动 ---------------- */

  function bind() {
    initProfiles();
    $("btnStart").addEventListener("click", startRun);
    $("btnRerun").addEventListener("click", startRun);
    $("btnStop").addEventListener("click", stopRun);
    $("btnGate").addEventListener("click", toggleGate);
    $("btnRefreshHistory").addEventListener("click", refreshHistory);
    document.querySelectorAll("#seriesLegend input[type=checkbox]").forEach(function (cb) {
      cb.addEventListener("change", function () {
        chartVisible[cb.dataset.series] = cb.checked;
        drawChart(lastTimeline, currentRun ? currentRun.params : null);
      });
    });
    window.addEventListener("resize", function () {
      drawChart(lastTimeline, currentRun ? currentRun.params : null);
    });
  }

  document.addEventListener("DOMContentLoaded", function () {
    bind();
    refreshCurrent();
    refreshHistory();
    setInterval(refreshCurrent, 600);
    setInterval(refreshHistory, 2500);
  });
})();
