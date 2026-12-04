/* UDP 出口试跑台前端：原生 JS，无外部依赖。
 * 包含两组实验：
 *   ① ECN 单流标记/回告闭环（mode 缺省/ecn）——原有逻辑；
 *   ② 双流公平争用（mode=dual：告警短报 × 备份长报）——新增面板与曲线。
 * 轮询 /api/runs/current 得到的 run 带 mode 字段，renderRun 据此分流。
 */
(function () {
  "use strict";

  var BOOT = window.__BOOTSTRAP__ || { defaults: {}, profiles: [], dual_profiles: [], dual_defaults: {} };
  var $ = function (id) { return document.getElementById(id); };

  var activeStatuses = ["starting", "running", "stopping"];
  var currentRun = null;
  var lastTimeline = [];
  var chartVisible = { send_pps: true, target_pps: true, qlen: true, marks: true, drops: true };

  var dualRun = null;
  var dualTimeline = [];

  var DUAL_PHASE_LABELS = {
    "starting": "启动中",
    "contention-1": "① 双流争用",
    "alarm-stopped": "告警停发 · 等待排空",
    "alarm-drained": "② 告警已排空 · 备份独占",
    "alarm-drain-timeout": "告警排空超时",
    "alarm-resumed": "③ 告警恢复 · 再次争用",
    "alarm-resume-timeout": "恢复超时",
    "tx-stopped": "停止发送 · 排空收尾",
    "done": "已完成",
    "stopped": "已停止",
    "error": "异常"
  };

  /* ---------------- 通用工具 ---------------- */

  function num(id, fallback) {
    var v = parseFloat($(id).value);
    return Number.isFinite(v) ? v : fallback;
  }

  function fmt(n) {
    if (n === null || n === undefined || Number.isNaN(n)) return "–";
    return Number(n).toLocaleString("zh-CN");
  }

  function mbps(n) {
    if (n === null || n === undefined || Number.isNaN(n)) return "–";
    return Number(n).toFixed(2);
  }

  function setText(id, text) { var el = $(id); if (el) el.textContent = text; }

  function postJSON(url, body) {
    return fetch(url, {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify(body || {})
    }).then(function (res) {
      return res.json().then(function (data) { return { ok: res.ok, status: res.status, data: data }; });
    });
  }

  /* ---------------- ① ECN 单流表单 ---------------- */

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
    var custom = document.createElement("option");
    custom.value = "custom";
    custom.textContent = "自定义 / 手动调整";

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
    // 模板已渲染默认 option（Jinja 循环），这里清空后按 bootstrap 重建，避免重复
    sel.innerHTML = "";
    BOOT.profiles.forEach(function (p) {
      var opt = document.createElement("option");
      opt.value = p.id;
      opt.textContent = p.name;
      sel.appendChild(opt);
    });
    sel.appendChild(custom);
    sel.value = BOOT.profiles[0] ? BOOT.profiles[0].id : "custom";
    applySelected();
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

  /* ---------------- ② 双流表单 ---------------- */

  function collectDualParams() {
    return {
      mode: "dual",
      duration_s: num("d_duration_s", 16),
      egress_mbps: num("d_egress_mbps", 1.0),
      alarm_packet_size: parseInt($("d_alarm_size").value, 10) || 100,
      backup_packet_size: parseInt($("d_backup_size").value, 10) || 1400,
      alarm_rate_pps: Math.max(1, parseInt($("d_alarm_pps").value, 10) || 700),
      backup_rate_pps: Math.max(1, parseInt($("d_backup_pps").value, 10) || 160),
      alarm_queue_capacity: parseInt($("d_alarm_qcap").value, 10) || 200,
      backup_queue_capacity: parseInt($("d_backup_qcap").value, 10) || 200,
      alarm_stop_s: num("d_alarm_stop", 3.5),
      exclusive_hold_s: num("d_exclusive_hold", 2.5)
    };
  }

  function fillDualForm(p) {
    if (!p) return;
    var map = {
      duration_s: "d_duration_s", egress_mbps: "d_egress_mbps",
      alarm_packet_size: "d_alarm_size", backup_packet_size: "d_backup_size",
      alarm_rate_pps: "d_alarm_pps", backup_rate_pps: "d_backup_pps",
      alarm_queue_capacity: "d_alarm_qcap", backup_queue_capacity: "d_backup_qcap",
      alarm_stop_s: "d_alarm_stop", exclusive_hold_s: "d_exclusive_hold"
    };
    Object.keys(map).forEach(function (k) {
      if (p[k] !== undefined && $(map[k])) $(map[k]).value = p[k];
    });
  }

  function initDualProfiles() {
    var sel = $("dualProfileSelect");
    if (!sel) return;
    sel.innerHTML = "";
    (BOOT.dual_profiles || []).forEach(function (p) {
      var opt = document.createElement("option");
      opt.value = p.id;
      opt.textContent = p.name;
      sel.appendChild(opt);
    });
    var custom = document.createElement("option");
    custom.value = "dual-custom";
    custom.textContent = "自定义 / 手动调整";
    sel.appendChild(custom);

    function applySelected() {
      var id = sel.value;
      var prof = (BOOT.dual_profiles || []).find(function (p) { return p.id === id; });
      if (prof) {
        fillDualForm(prof.params);
        $("dualProfileHint").textContent = prof.description || "";
      } else {
        $("dualProfileHint").textContent = "手动调整双流参数后点击“启动双流试跑”。";
      }
    }
    sel.addEventListener("change", applySelected);
    sel.value = (BOOT.dual_profiles && BOOT.dual_profiles[0]) ? BOOT.dual_profiles[0].id : "dual-custom";
    applySelected();
  }

  function startDualRun() {
    var params = collectDualParams();
    $("btnDualStart").disabled = true;
    postJSON("/api/runs", { params: params }).then(function (r) {
      if (!r.ok) {
        alert("双流启动失败：" + (r.data && r.data.error ? r.data.error : r.status));
        $("btnDualStart").disabled = false;
        return;
      }
      renderRun(r.data);
      refreshCurrent();
    }).catch(function (e) {
      alert("请求失败：" + e);
      $("btnDualStart").disabled = false;
    });
  }

  function stopDualRun() {
    postJSON("/api/runs/stop", {}).then(refreshCurrent).catch(function (e) { alert("停止失败：" + e); });
  }

  /* ---------------- 结论横幅（ECN / 双流共用） ---------------- */

  function renderVerdict(v, boxId) {
    var box = $(boxId || "verdictBanner");
    if (!box) return;
    if (!v) { box.className = "verdict hidden" + (boxId ? "" : " ecn-only"); box.innerHTML = ""; return; }
    box.className = "verdict " + (v.level || "info") + (boxId ? "" : " ecn-only");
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

  /* ---------------- 运行状态分流 ---------------- */

  var STATUS_MAP = {
    idle: ["空闲", "idle"], starting: ["启动中…", "running"], running: ["试跑中", "running"],
    stopping: ["收尾排空中…", "running"], done: ["已完成", "done"],
    stopped: ["已停止", "stopped"], error: ["异常", "error"]
  };

  function paintPill(run) {
    var pill = $("statusPill");
    var key = run ? run.status : "idle";
    var mapped = STATUS_MAP[key] || ["未知", "idle"];
    pill.dataset.status = mapped[1];
    setText("statusText", run && run.run_id ? mapped[0] + " · " + run.run_id : mapped[0]);
  }

  function renderRun(run) {
    currentRun = run;
    if (run && run.mode === "dual") {
      renderDual(run);
      return;
    }
    renderEcn(run);
    renderDualIdle();
  }

  /* ---------------- ① ECN 渲染（原逻辑） ---------------- */

  function renderEcn(run) {
    var active = run && activeStatuses.indexOf(run.status) >= 0;

    paintPill(run);

    $("btnStart").disabled = !!active;
    $("btnRerun").disabled = !!active;
    $("btnStop").disabled = !active;
    $("btnGate").disabled = !active;
    // 当前轮是 ECN（或空闲）：双流卡片的启动在 ECN 运行时禁用，
    // 双流停止按钮始终禁用——ECN 轮由①号卡片自己的“停止”控制。
    $("btnDualStart").disabled = !!active;
    $("btnDualStop").disabled = true;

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
    var mbpsVal = latest.send_mbps != null ? latest.send_mbps : 0;
    var rateSub = "瞬时 " + fmt(Math.round(latest.send_pps || 0)) + " pps · " + Number(mbpsVal).toFixed(2) + " Mbps";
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

  /* ---------------- ② 双流渲染 ---------------- */

  function dualIsActive(run) { return !!run && activeStatuses.indexOf(run.status) >= 0; }

  function renderDualIdle() {
    if (!dualRun) return;
    dualRun = null;
    dualTimeline = [];
    document.body.dataset.mode = "ecn";
    var panel = $("dualPanel");
    if (panel) panel.hidden = true;
    ["dAlarmMbps", "dBackupMbps", "dDiffNow", "dBound", "dMaxDiff", "dSegCount", "dExclusive",
     "dAlarmFwd", "dAlarmDrop", "dAlarmWait", "dAlarmQ", "dAlarmRecv",
     "dBackupFwd", "dBackupDrop", "dBackupWait", "dBackupQ", "dBackupRecv",
     "dFairVerdict", "dualPhaseText", "dualPhaseBadge", "topoDualAlarm", "topoDualBackup",
     "topoDualScheduler", "topoDualRx"].forEach(function (id) { setText(id, "–"); });
    setText("dAlarmRateSub", "实测转发瞬时速率");
    setText("dBackupRateSub", "实测转发瞬时速率");
    var bar = $("dDiffBar"); if (bar) bar.style.width = "0%";
    var segBody = $("dualSegBody");
    if (segBody) segBody.innerHTML = '<tr><td colspan="9" class="empty-row">尚无争用段，启动双流样例后在此逐段核对。</td></tr>';
    renderVerdict(null, "dualVerdictBanner");
    drawDualChart([]);
    var track = $("dualPhaseTrack");
    if (track) track.innerHTML = "";
  }

  function renderDual(run) {
    dualRun = run;
    dualTimeline = run.timeline || [];
    document.body.dataset.mode = "dual";
    var panel = $("dualPanel");
    if (panel) panel.hidden = false;

    var active = dualIsActive(run);
    paintPill(run);

    // 按钮状态：双流控件随本轮；ECN 控件在双流运行期间禁用（服务端也有 409 约束）
    $("btnDualStart").disabled = active;
    $("btnDualStop").disabled = !active;
    $("btnStart").disabled = active;
    $("btnRerun").disabled = active;
    $("btnStop").disabled = true;
    $("btnGate").disabled = true;

    var dur = run.params ? Number(run.params.duration_s) || 0 : 0;
    var pct = dur > 0 ? Math.min(100, (run.elapsed_s || 0) / dur * 100) : 0;
    $("dualProgressBar").style.width = pct + "%";

    var d = run.dual || {};
    var flows = d.flows || {};
    var ca = flows.alarm || {};
    var cb = flows.backup || {};
    var latest = run.latest || {};
    var fin = run.final || {};
    var ff = fin.flows || {};
    var counters = run.counters || {};
    var recv = counters.recv || {};
    var recvA = recv["0"] != null ? recv["0"] : (recv[0] || 0);
    var recvB = recv["1"] != null ? recv["1"] : (recv[1] || 0);

    // 阶段徽章
    var phaseLabel = DUAL_PHASE_LABELS[run.phase] || run.phase || "–";
    setText("dualPhaseText", phaseLabel);
    var badge = $("dualPhaseBadge");
    if (badge) {
      badge.textContent = phaseLabel + (active ? " · 进行中" : " · " + (STATUS_MAP[run.status] ? STATUS_MAP[run.status][0] : "结束"));
      badge.className = "dual-phase-badge phase-" + (run.phase || "idle") + (active ? " is-live" : "");
    }

    // 各路实测转发速率：运行中显示瞬时 Mbps；结束后显示全程平均与争用段均速
    var aBig = active ? (latest.alarm_fwd_mbps || 0) : (ff.alarm ? ff.alarm.avg_fwd_mbps : (latest.alarm_fwd_mbps || 0));
    var bBig = active ? (latest.backup_fwd_mbps || 0) : (ff.backup ? ff.backup.avg_fwd_mbps : (latest.backup_fwd_mbps || 0));
    setText("dAlarmMbps", mbps(aBig));
    setText("dBackupMbps", mbps(bBig));
    if (active) {
      setText("dAlarmRateSub", "瞬时 " + fmt(Math.round(latest.alarm_fwd_pps || 0)) + " pps · 累计转发 " + fmt(ca.forwarded || 0) + " 包");
      setText("dBackupRateSub", "瞬时 " + fmt(Math.round(latest.backup_fwd_pps || 0)) + " pps · 累计转发 " + fmt(cb.forwarded || 0) + " 包");
    } else if (ff.alarm && ff.backup) {
      setText("dAlarmRateSub", "全程平均 " + mbps(ff.alarm.avg_fwd_mbps) + " Mbps · 争用段均速 " + mbps(ff.alarm.contention_avg_mbps) + " Mbps");
      setText("dBackupRateSub", "全程平均 " + mbps(ff.backup.avg_fwd_mbps) + " Mbps · 争用段均速 " + mbps(ff.backup.contention_avg_mbps) + " Mbps");
    }

    setText("dAlarmFwd", fmt(ca.forwarded || 0) + " 包");
    setText("dBackupFwd", fmt(cb.forwarded || 0) + " 包");
    setText("dAlarmDrop", fmt(ca.dropped || 0));
    setText("dBackupDrop", fmt(cb.dropped || 0));
    setText("dAlarmWait", (ca.max_wait_ms != null ? Number(ca.max_wait_ms).toFixed(1) : "–") + " ms");
    setText("dBackupWait", (cb.max_wait_ms != null ? Number(cb.max_wait_ms).toFixed(1) : "–") + " ms");
    setText("dAlarmQ", fmt(ca.qlen || 0) + " / " + fmt(ca.capacity || (run.params && run.params.alarm_queue_capacity)));
    setText("dBackupQ", fmt(cb.qlen || 0) + " / " + fmt(cb.capacity || (run.params && run.params.backup_queue_capacity)));
    setText("dAlarmRecv", fmt(recvA));
    setText("dBackupRecv", fmt(recvB));

    // 字节差约束卡
    var bound = d.bound_bytes || (run.params ? Math.max(run.params.alarm_packet_size || 0, run.params.backup_packet_size || 0) + 28 : 0);
    var diffNow = latest.diff != null ? latest.diff : (d.diff_now || 0);
    var maxDiff = d.max_diff != null ? d.max_diff : (fin.max_diff || 0);
    var violations = d.bound_violations != null ? d.bound_violations : (fin.bound_violations || 0);
    setText("dDiffNow", fmt(diffNow));
    setText("dBound", fmt(bound));
    setText("dMaxDiff", fmt(maxDiff) + " B");
    setText("dSegCount", fmt(d.segments_count != null ? d.segments_count : (fin.segments || []).length));
    setText("dExclusive", Number(d.exclusive_elapsed_s || 0).toFixed(1) + " s");
    var fair = $("dFairVerdict");
    var okFair = violations === 0 && maxDiff <= bound && (d.segments_count || 0) > 0;
    if (fair) {
      fair.textContent = okFair ? "✅ 满足（" + fmt(maxDiff) + " ≤ " + fmt(bound) + "）" : (violations > 0 ? "❌ 违例 " + violations + " 次" : "等待争用…");
      fair.className = okFair ? "text-ce" : (violations > 0 ? "text-drop" : "");
    }
    var bar = $("dDiffBar");
    if (bar) {
      var ratio = bound > 0 ? Math.min(100, diffNow / bound * 100) : 0;
      bar.style.width = ratio + "%";
      bar.className = ratio > 90 ? "diff-bar-danger" : (ratio > 60 ? "diff-bar-warn" : "");
    }

    // 拓扑小图
    setText("topoDualAlarm", "告警 " + mbps(latest.alarm_fwd_mbps) + "Mbps · q" + fmt(ca.qlen || 0));
    setText("topoDualBackup", "备份 " + mbps(latest.backup_fwd_mbps) + "Mbps · q" + fmt(cb.qlen || 0));
    setText("topoDualScheduler", "线速 " + (run.params.egress_mbps || "–") + " Mbps · 字节差 " + fmt(diffNow) + "/" + fmt(bound));
    setText("topoDualRx", "实收 告警" + fmt(recvA) + " / 备份" + fmt(recvB));

    renderDualPhaseTrack(run, dur);
    renderDualSegments(d.segments || fin.segments || [], run);
    renderVerdict(run.verdict, "dualVerdictBanner");
    drawDualChart(dualTimeline, run.params);
  }

  function renderDualPhaseTrack(run, xMax) {
    var track = $("dualPhaseTrack");
    if (!track) return;
    track.innerHTML = "";
    var dur = xMax || (run.params ? run.params.duration_s : 0) || (run.elapsed_s || 1);
    var segs = (run.dual && run.dual.segments) || (run.final && run.final.segments) || [];
    var elapsed = run.elapsed_s || 0;

    function pct(t) { return Math.max(0, Math.min(100, (t / dur) * 100)); }

    // 底轨
    var base = document.createElement("span");
    base.className = "phase-track-base";
    track.appendChild(base);

    // 争用段色带（段之间的空隙即备份独占）
    segs.forEach(function (s) {
      var start = s.start_t != null ? s.start_t : 0;
      var end = s.end_t != null ? s.end_t : Math.max(elapsed, start);
      var band = document.createElement("span");
      band.className = "phase-band phase-band-contention";
      band.style.left = pct(start) + "%";
      band.style.width = Math.max(0.6, pct(end) - pct(start)) + "%";
      band.title = "争用段 #" + s.index + "：" + start.toFixed(2) + "–" + end.toFixed(2) +
        "s，最大字节差 " + s.max_diff + "/" + s.bound + "B";
      track.appendChild(band);
    });

    // 停发 / 恢复事件标记
    (run.phase_log || []).forEach(function (e) {
      var cls = null, label = null;
      if (e.phase === "alarm-stopped") { cls = "phase-marker-stop"; label = "停发"; }
      else if (e.phase === "alarm-resumed") { cls = "phase-marker-resume"; label = "恢复"; }
      if (!cls) return;
      var m = document.createElement("span");
      m.className = "phase-marker " + cls;
      m.style.left = pct(e.t) + "%";
      m.title = e.t + "s " + e.text;
      var lab = document.createElement("span");
      lab.className = "phase-marker-label";
      lab.textContent = label + " " + e.t.toFixed(1) + "s";
      m.appendChild(lab);
      track.appendChild(m);
    });

    // 当前时间游标
    if (dualIsActive(run)) {
      var head = document.createElement("span");
      head.className = "phase-head";
      head.style.left = pct(elapsed) + "%";
      track.appendChild(head);
    }
  }

  function renderDualSegments(segs, run) {
    var body = $("dualSegBody");
    if (!body) return;
    if (!segs.length) {
      body.innerHTML = '<tr><td colspan="9" class="empty-row">尚无争用段，启动双流样例后在此逐段核对。</td></tr>';
      return;
    }
    body.innerHTML = "";
    var elapsed = run ? (run.elapsed_s || 0) : 0;
    segs.forEach(function (s) {
      var ok = !s.violated && s.max_diff <= (s.bound || 0);
      var endTxt = s.end_t != null ? s.end_t.toFixed(2) : "进行中";
      var durTxt = s.duration_s != null ? s.duration_s.toFixed(2)
        : (s.start_t != null ? Math.max(0, elapsed - s.start_t).toFixed(2) : "–");
      var tr = document.createElement("tr");
      tr.innerHTML =
        "<td class='num'><b>#" + fmt(s.index) + "</b></td>" +
        "<td class='num'>" + (s.start_t != null ? s.start_t.toFixed(2) : "–") + "</td>" +
        "<td class='num'>" + endTxt + "</td>" +
        "<td class='num'>" + durTxt + "</td>" +
        "<td class='num cell-alarm'>" + fmt(s.alarm_packets) + " / " + fmt(s.alarm_bytes) + "</td>" +
        "<td class='num cell-backup'>" + fmt(s.backup_packets) + " / " + fmt(s.backup_bytes) + "</td>" +
        "<td class='num'>" + fmt(s.max_diff) + "</td>" +
        "<td class='num'>" + fmt(s.bound) + "</td>" +
        "<td><span class='badge " + (ok ? "done" : "error") + "'>" + (ok ? "≤ Lmax ✓" : "超界 ✗") + "</span></td>";
      body.appendChild(tr);
    });
  }

  /* ---------------- 历史表（ECN / 双流混合） ---------------- */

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
      var timeCell = "<td style='font-family:var(--mono);white-space:nowrap'>" + esc(timeStr) +
        "<br><span style='color:var(--text-faint);font-size:11px'>" + esc(h.run_id) + "</span></td>";
      var statusBadge = "<td><span class='badge " + esc(h.status) + "'>" +
        ({ done: "完成", stopped: "停止", error: "异常", running: "进行中" }[h.status] || h.status) + "</span></td>";
      var verdictShort = h.verdict ? h.verdict.title : "";
      var verdictCell = "<td class='cell-verdict' title='" + esc(verdictShort) + "'>" + esc(verdictShort) + "</td>";

      if (h.mode === "dual") {
        var fl = f.flows || {};
        var ha = fl.alarm || {}, hb = fl.backup || {};
        var threePhase = (p.alarm_stop_s != null && p.alarm_stop_s < (p.duration_s || 0));
        var load = "告警" + p.alarm_packet_size + "B@" + p.alarm_rate_pps + " / 备份" +
          p.backup_packet_size + "B@" + p.backup_rate_pps + " @ " + p.egress_mbps + "Mbps";
        tr.innerHTML =
          timeCell +
          "<td title='" + esc(load) + "' style='white-space:nowrap'>" + esc(load) + "</td>" +
          "<td><span class='badge dual-badge'>双流</span></td>" +
          "<td><span class='badge " + (threePhase ? "yes" : "no") + "'>" + (threePhase ? "三阶段" : "全程争用") + "</span></td>" +
          statusBadge +
          "<td class='num cell-alarm'>" + fmt(ha.dropped || 0) + "</td>" +
          "<td class='num cell-backup'>" + fmt(hb.dropped || 0) + "</td>" +
          "<td class='num'>" + fmt((f.segments || []).length) + "</td>" +
          "<td class='num dual-rate-cell'>" + mbps(ha.avg_fwd_mbps) + " / " + mbps(hb.avg_fwd_mbps) +
            " <small>Mbps</small></td>" +
          verdictCell +
          "<td><button class='btn btn-mini btn-dual-rerun-row' data-dual-rerun='" + esc(h.run_id) + "'>载入双流参数</button></td>";
        body.appendChild(tr);
        var dbtn = tr.querySelector("[data-dual-rerun]");
        dbtn.addEventListener("click", function () {
          fillDualForm(p);
          var sel = $("dualProfileSelect");
          sel.value = "dual-custom";
          $("dualProfileHint").textContent = "已从历史 " + h.run_id + " 载入双流参数，可直接“启动双流试跑”。";
          $("dualPanel") && ($("dualPanel").hidden = false);
          document.body.dataset.mode = "dual";
          window.scrollTo({ top: 0, behavior: "smooth" });
        });
        return;
      }

      var loadEcn = (p.rate_pps + "pps×" + p.packet_size + "B @ " + p.egress_mbps + "Mbps / q" +
        p.queue_capacity + "+m" + p.mark_threshold);
      var rateCell = f.tail_send_pps != null
        ? Math.round(p.rate_pps) + " → " + Math.round(f.tail_send_pps) +
          " <span style='color:" + (f.slowdown_ratio >= 0.15 ? "var(--green)" : "var(--amber)") +
          ";font-weight:700'>-" + Math.round((f.slowdown_ratio || 0) * 100) + "%</span>"
        : "–";

      tr.innerHTML =
        timeCell +
        "<td title='" + esc(loadEcn) + "' style='white-space:nowrap'>" + esc(loadEcn) + "</td>" +
        "<td><span class='badge " + (p.ecn_enabled ? "no" : "yes") + "'>" + (p.ecn_enabled ? "ECT" : "关") + "</span></td>" +
        "<td><span class='badge " + (p.block_feedback ? "yes" : "no") + "'>" + (p.block_feedback ? "屏蔽" : "畅通") + "</span></td>" +
        statusBadge +
        "<td class='num cell-mark'>" + fmt(f.queue ? f.queue.marked : 0) + "</td>" +
        "<td class='num cell-drop'>" + fmt(f.queue ? f.queue.dropped : 0) + "</td>" +
        "<td class='num cell-fb'>" + fmt(f.fb_received || 0) + "</td>" +
        "<td class='num'>" + rateCell + "</td>" +
        verdictCell +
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

  /* ---------------- ECN Canvas 曲线（原逻辑） ---------------- */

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

    ctx.fillStyle = "#6f86a8";
    ctx.textAlign = "center"; ctx.textBaseline = "top";
    [0, xMax / 2, xMax].forEach(function (t) {
      ctx.fillText(t.toFixed(t === xMax ? 0 : 1) + "s", x(t), padT + H + 8);
    });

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
      var last = timeline[timeline.length - 1];
      ctx.beginPath();
      ctx.arc(x(last.t), yFn(last[key] || 0), 3.2, 0, Math.PI * 2);
      ctx.fillStyle = color;
      ctx.fill();
    }

    drawSeries("marks", "#34d399", yRight, false, 2);
    drawSeries("drops", "#f87171", yRight, false, 2);
    drawSeries("qlen", "#fbbf24", yRight, true, 2);
    drawSeries("target_pps", "#818cf8", yLeft, true, 2);
    drawSeries("send_pps", "#38bdf8", yLeft, false, 2.4);
  }

  /* ---------------- ② 双流 Canvas 曲线 ---------------- */

  function drawDualChart(timeline, params) {
    var canvas = $("dualChart");
    if (!canvas) return;
    var dpr = window.devicePixelRatio || 1;
    var cssW = canvas.clientWidth || canvas.parentElement.clientWidth || 800;
    var cssH = 260;
    if (canvas.height !== Math.round(cssH * dpr)) {
      canvas.width = Math.round(cssW * dpr);
      canvas.height = Math.round(cssH * dpr);
    }
    canvas.style.height = cssH + "px";
    var ctx = canvas.getContext("2d");
    ctx.setTransform(dpr, 0, 0, dpr, 0, 0);
    ctx.clearRect(0, 0, cssW, cssH);

    var padL = 52, padR = 56, padT = 14, padB = 28;
    var W = cssW - padL - padR;
    var H = cssH - padT - padB;

    ctx.font = "11px " + getComputedStyle(document.body).fontFamily;
    ctx.strokeStyle = "rgba(39,64,99,.55)";
    ctx.lineWidth = 1;

    var bound = params ? Math.max(params.alarm_packet_size || 0, params.backup_packet_size || 0) + 28 : 1428;
    var xMax = Math.max(params && params.duration_s ? params.duration_s : 0,
      timeline.length ? timeline[timeline.length - 1].t : 0, 1);
    var leftMax = 0.5, rightMax = bound;
    timeline.forEach(function (s) {
      leftMax = Math.max(leftMax, s.alarm_fwd_mbps || 0, s.backup_fwd_mbps || 0);
      rightMax = Math.max(rightMax, s.diff || 0, s.max_diff || 0);
    });
    leftMax = niceCeil(leftMax * 1.25);
    rightMax = niceCeil(rightMax * 1.12);

    function x(t) { return padL + (t / xMax) * W; }
    function yMb(v) { return padT + H - (v / leftMax) * H; }
    function yByte(v) { return padT + H - (v / rightMax) * H; }

    var gridN = 4;
    for (var i = 0; i <= gridN; i++) {
      var gy = padT + (H * i) / gridN;
      ctx.beginPath(); ctx.moveTo(padL, gy); ctx.lineTo(padL + W, gy); ctx.stroke();
      var lv = leftMax * (1 - i / gridN);
      ctx.textAlign = "right"; ctx.textBaseline = "middle";
      ctx.fillStyle = "#7dd3fc";
      ctx.fillText(lv.toFixed(1), padL - 8, gy);
      var rv = rightMax * (1 - i / gridN);
      ctx.textAlign = "left";
      ctx.fillStyle = "#fca5a5";
      ctx.fillText(formatAxis(rv), padL + W + 8, gy);
    }

    // Lmax 上界线（右轴）
    if (bound <= rightMax) {
      var yb = yByte(bound);
      ctx.setLineDash([5, 4]);
      ctx.strokeStyle = "rgba(248,113,113,.75)";
      ctx.lineWidth = 1.4;
      ctx.beginPath(); ctx.moveTo(padL, yb); ctx.lineTo(padL + W, yb); ctx.stroke();
      ctx.setLineDash([]);
      ctx.fillStyle = "#f87171";
      ctx.textAlign = "left"; ctx.textBaseline = "bottom";
      ctx.fillText("Lmax " + formatAxis(bound) + "B", padL + 6, yb - 2);
    }

    ctx.fillStyle = "#6f86a8";
    ctx.textAlign = "center"; ctx.textBaseline = "top";
    [0, xMax / 2, xMax].forEach(function (t) {
      ctx.fillText(t.toFixed(t === xMax ? 0 : 1) + "s", x(t), padT + H + 8);
    });
    ctx.save();
    ctx.fillStyle = "#7dd3fc"; ctx.textAlign = "center"; ctx.textBaseline = "middle";
    ctx.translate(14, padT + H / 2); ctx.rotate(-Math.PI / 2);
    ctx.fillText("实测转发 Mbps", 0, 0);
    ctx.restore();
    ctx.save();
    ctx.fillStyle = "#fca5a5"; ctx.textAlign = "center"; ctx.textBaseline = "middle";
    ctx.translate(cssW - 12, padT + H / 2); ctx.rotate(Math.PI / 2);
    ctx.fillText("段内字节差 B", 0, 0);
    ctx.restore();

    if (!timeline.length) {
      ctx.fillStyle = "#6f86a8";
      ctx.font = "13px sans-serif";
      ctx.textAlign = "center"; ctx.textBaseline = "middle";
      ctx.fillText("等待双流采样数据（每 0.25s 一个点）…", padL + W / 2, padT + H / 2);
      return;
    }

    function drawDualSeries(key, color, yFn, dashed, width) {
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
      var last = timeline[timeline.length - 1];
      ctx.beginPath();
      ctx.arc(x(last.t), yFn(last[key] || 0), 3.2, 0, Math.PI * 2);
      ctx.fillStyle = color;
      ctx.fill();
    }

    drawDualSeries("diff", "#f87171", yByte, true, 1.8);
    drawDualSeries("backup_fwd_mbps", "#fbbf24", yMb, false, 2.4);
    drawDualSeries("alarm_fwd_mbps", "#38bdf8", yMb, false, 2.4);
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
    initDualProfiles();
    $("btnStart").addEventListener("click", startRun);
    $("btnRerun").addEventListener("click", startRun);
    $("btnStop").addEventListener("click", stopRun);
    $("btnGate").addEventListener("click", toggleGate);
    $("btnDualStart").addEventListener("click", startDualRun);
    $("btnDualStop").addEventListener("click", stopDualRun);
    $("btnRefreshHistory").addEventListener("click", refreshHistory);
    document.querySelectorAll("#seriesLegend input[type=checkbox]").forEach(function (cb) {
      cb.addEventListener("change", function () {
        chartVisible[cb.dataset.series] = cb.checked;
        drawChart(lastTimeline, currentRun ? currentRun.params : null);
      });
    });
    window.addEventListener("resize", function () {
      drawChart(lastTimeline, currentRun ? currentRun.params : null);
      if (document.body.dataset.mode === "dual") drawDualChart(dualTimeline, dualRun ? dualRun.params : null);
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
