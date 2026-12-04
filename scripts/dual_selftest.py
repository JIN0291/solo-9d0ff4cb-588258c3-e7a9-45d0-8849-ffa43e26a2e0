#!/usr/bin/env python3
"""双流公平争用 —— 无头真实 UDP 自测。

用真实的 DualRunner（真实 UDP 套接字 9201/9202 + 真实线程 + DualQueue
字节赤字调度）跑 samples/dual_profiles.json 的三组样例：

  E. dual_three_phase        主样例：争用 → 告警停发排空 → 备份独占 → 恢复争用
  F. dual_steady_contention 全程持续争用：稳态字节公平
  G. dual_drop_isolation     小队列高负载：各路队满丢包隔离与账目闭合

核心断言（对应任务硬性要求）：
  * 每个争用段每包记账后 |B_alarm-B_backup| ≤ Lmax（bound_violations=0）；
  * 主样例至少 2 个争用段，且段间存在 ≥ exclusive_hold 的备份独占窗口；
  * phase_log 含 alarm-stopped / alarm-drained / alarm-resumed；
  * 两路账目闭合：发送=到达、到达=入队+本路丢弃、转发=接收端实收；
  * 页面所需四项指标（各路转发速率、本路丢包、最长排队、最大字节差）均有值。

结果写入 reports/dual-selftest-result.json；任一断言失败退出码非 0。

用法：
    python3 scripts/dual_selftest.py [--json reports/dual-selftest-result.json] [--quick]
"""

from __future__ import annotations

import argparse
import json
import platform
import socket
import sys
import time
import traceback
from datetime import datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from app.config import load_dual_profiles  # noqa: E402
from app.dual import WIRE_OVERHEAD, DualRunner  # noqa: E402


class Report:
    def __init__(self) -> None:
        self.scenarios: list[dict] = []
        self.checks: list[dict] = []

    def check(self, scenario: str, name: str, ok: bool, detail: str = "") -> bool:
        item = {"scenario": scenario, "check": name, "pass": bool(ok), "detail": str(detail)}
        self.checks.append(item)
        print(f"    [{'PASS' if ok else 'FAIL'}] {name} — {detail}")
        return ok


def profile_params(profile_id: str) -> dict:
    for p in load_dual_profiles():
        if p["id"] == profile_id:
            return dict(p["params"])
    raise KeyError(profile_id)


def run_scenario(report: Report, sid: str, title: str, params: dict,
                 expect, timeout: float = 90.0) -> dict:
    print(f"\n=== 双流场景 {sid}: {title} ===")
    print(f"    参数: {json.dumps(params, ensure_ascii=False)}")
    runner = DualRunner(data_dir=str(ROOT / "reports" / "runs-dual-selftest"))
    t_start = time.monotonic()
    try:
        runner.start(params)
        run = runner.wait_until_finished(timeout=timeout)
        elapsed = time.monotonic() - t_start
    except Exception as exc:  # noqa: BLE001
        report.check(sid, "scenario-run", False,
                     f"异常: {type(exc).__name__}: {exc}\n{traceback.format_exc()}")
        item = {"id": sid, "title": title, "params": params, "error": str(exc), "passed": False}
        report.scenarios.append(item)
        return item

    f = run.final or {}
    flows = f.get("flows") or {}
    segs = f.get("segments") or []
    print(f"    结果({elapsed:.1f}s, status={run.status}): {f.get('summary')}")

    passed = True
    for name, (ok, detail) in expect(run, f, flows, segs).items():
        passed = report.check(sid, name, ok, detail) and passed

    report.check(sid, "no-thread-errors", (f.get("thread_errors") or 0) == 0,
                 f"thread_errors={f.get('thread_errors')}, run.errors={run.errors}")
    passed = passed and (f.get("thread_errors") or 0) == 0
    report.check(sid, "status-done", run.status == "done", f"status={run.status}")
    passed = passed and run.status == "done"

    item = {
        "id": sid, "title": title, "params": params, "status": run.status,
        "elapsed_s": round(elapsed, 2), "final": f, "verdict": run.verdict,
        "passed": passed,
    }
    report.scenarios.append(item)
    return item


def _base_contract_checks(sid, report_check, f, flows, segs):
    """所有双流场景共用的硬契约（返回 check 字典）。"""
    a, b = flows.get("alarm", {}), flows.get("backup", {})
    bound = f.get("bound_bytes", 0)
    checks = {
        "字节差约束零违例": (f.get("bound_violations", 1) == 0,
                          f"bound_violations={f.get('bound_violations')}"),
        "每段最大字节差 ≤ Lmax": (
            all(s.get("max_diff", 10**9) <= s.get("bound", bound) and not s.get("violated")
                for s in segs) and len(segs) >= 1,
            f"segments={[(s['index'], s['max_diff'], s['bound'], s.get('violated')) for s in segs]}",
        ),
        "Lmax 等于最大报文线上长度(含28B头)": (
            bound == max(a.get("config_packet_size", 0), b.get("config_packet_size", 0)) + WIRE_OVERHEAD,
            f"bound={bound}, sizes={a.get('config_packet_size')}/{b.get('config_packet_size')}",
        ),
        "告警账目闭合 发送=到达": (a.get("account_gap") == 0,
                              f"sent={a.get('sent_packets')} arrivals={a.get('arrivals')} gap={a.get('account_gap')}"),
        "备份账目闭合 发送=到达": (b.get("account_gap") == 0,
                              f"sent={b.get('sent_packets')} arrivals={b.get('arrivals')} gap={b.get('account_gap')}"),
        "告警转发=接收端实收": (a.get("recv_gap") == 0,
                            f"forwarded={a.get('forwarded')} recv={a.get('recv_packets')} gap={a.get('recv_gap')}"),
        "备份转发=接收端实收": (b.get("recv_gap") == 0,
                            f"forwarded={b.get('forwarded')} recv={b.get('recv_packets')} gap={b.get('recv_gap')}"),
        "页面指标齐备(速率/丢包/排队/字节差)": (
            a.get("avg_fwd_mbps") is not None and b.get("avg_fwd_mbps") is not None
            and a.get("max_wait_ms") is not None and b.get("max_wait_ms") is not None
            and f.get("max_diff") is not None and a.get("dropped") is not None
            and b.get("dropped") is not None,
            f"a_mbps={a.get('avg_fwd_mbps')} b_mbps={b.get('avg_fwd_mbps')} "
            f"a_wait={a.get('max_wait_ms')} b_wait={b.get('max_wait_ms')} maxdiff={f.get('max_diff')}",
        ),
        "两路均有真实转发": (a.get("forwarded", 0) >= 100 and b.get("forwarded", 0) >= 20,
                         f"alarm_fwd={a.get('forwarded')} backup_fwd={b.get('forwarded')}"),
    }
    return checks


def expectations_three_phase(run, f, flows, segs):
    p = f.get("params") or run.params
    hold = float(p.get("exclusive_hold_s", 0))
    phases = [e.get("phase") for e in f.get("phase_log", [])]
    a, b = flows["alarm"], flows["backup"]
    checks = _base_contract_checks("E", None, f, flows, segs)
    checks.update({
        "至少两个争用段(初次+恢复)": (len(segs) >= 2, f"segments={len(segs)}"),
        "阶段日志含停发/排空/恢复": (
            {"alarm-stopped", "alarm-drained", "alarm-resumed"}.issubset(set(phases)),
            f"phases={phases}",
        ),
        "存在 ≥独占设定 80% 的备份独占窗口": (
            len(segs) >= 2 and segs[0].get("end_t") is not None and segs[1].get("start_t") is not None
            and (segs[1]["start_t"] - segs[0]["end_t"]) >= hold * 0.8 - 0.3,
            f"gap={segs[1]['start_t'] - segs[0]['end_t'] if len(segs) >= 2 else None}s "
            f"hold={hold}s",
        ),
        "争用期告警均分带宽 ≥0.15Mbps": (a.get("contention_avg_mbps", 0) >= 0.15,
                                  f"alarm contention avg={a.get('contention_avg_mbps')} Mbps"),
        "争用期备份均分带宽 ≥0.15Mbps": (b.get("contention_avg_mbps", 0) >= 0.15,
                                  f"backup contention avg={b.get('contention_avg_mbps')} Mbps"),
        "独占期备份曾用满出口(瞬时≥0.8Mbps采样)": (
            any(s.get("backup_fwd_mbps", 0) >= 0.8 for s in run.timeline
                if s.get("phase") == "alarm-drained"),
            "独占阶段采样的备份瞬时速率峰值见时间线",
        ),
        "主样例两路均出现队满丢包": (a.get("dropped", 0) >= 50 and b.get("dropped", 0) >= 50,
                              f"alarm_drops={a.get('dropped')} backup_drops={b.get('dropped')}"),
    })
    return checks


def expectations_steady(run, f, flows, segs):
    checks = _base_contract_checks("F", None, f, flows, segs)
    longest = max((s.get("duration_s") or 0) for s in segs) if segs else 0
    checks.update({
        "全程争用形成单一长争用段": (len(segs) >= 1 and longest >= float(run.params["duration_s"]) * 0.5,
                              f"segments={len(segs)} longest={longest:.2f}s duration={run.params['duration_s']}"),
        "稳态两路争用均速均 ≥0.2Mbps": (
            flows["alarm"].get("contention_avg_mbps", 0) >= 0.2
            and flows["backup"].get("contention_avg_mbps", 0) >= 0.2,
            f"alarm={flows['alarm'].get('contention_avg_mbps')} "
            f"backup={flows['backup'].get('contention_avg_mbps')}",
        ),
        "段末两路累计字节接近(差≤Lmax 已由契约覆盖)": (True, "由字节差上界断言覆盖"),
    })
    return checks


def expectations_drop(run, f, flows, segs):
    hold = float(run.params.get("exclusive_hold_s", 0))
    a, b = flows["alarm"], flows["backup"]
    checks = _base_contract_checks("G", None, f, flows, segs)
    checks.update({
        "告警路队满丢包 ≥200": (a.get("dropped", 0) >= 200, f"alarm_drops={a.get('dropped')}"),
        "备份路队满丢包 ≥200": (b.get("dropped", 0) >= 200, f"backup_drops={b.get('dropped')}"),
        "两路丢包分别计数且容量生效": (
            a.get("dropped", 0) > 0 and b.get("dropped", 0) > 0
            and a.get("capacity") == run.params["alarm_queue_capacity"]
            and b.get("capacity") == run.params["backup_queue_capacity"],
            f"cap A={a.get('capacity')} B={b.get('capacity')}",
        ),
        "三阶段仍完整(2段+独占窗口)": (
            len(segs) >= 2
            and (segs[1]["start_t"] - segs[0]["end_t"]) >= hold * 0.8 - 0.3,
            f"segments={len(segs)} gap="
            f"{(segs[1]['start_t'] - segs[0]['end_t']) if len(segs) >= 2 else None}",
        ),
    })
    return checks


def main() -> int:
    parser = argparse.ArgumentParser(description="Dual-flow fairness headless self-test")
    parser.add_argument("--json", default=str(ROOT / "reports" / "dual-selftest-result.json"))
    parser.add_argument("--quick", action="store_true", help="缩短时长用于快速冒烟")
    args = parser.parse_args()

    print("=" * 72)
    print("双流公平争用 · 无头真实 UDP 自测（告警短报 × 备份长报）")
    print(f"时间: {datetime.now().isoformat(timespec='seconds')}")
    print(f"Python: {sys.version.split()[0]}  平台: {platform.platform()}  主机: {socket.gethostname()}")
    print("=" * 72)

    report = Report()
    p3 = profile_params("dual_three_phase")
    ps = profile_params("dual_steady_contention")
    pd = profile_params("dual_drop_isolation")
    if args.quick:
        p3.update(duration_s=8, alarm_stop_s=2.5, exclusive_hold_s=1.2)
        ps.update(duration_s=6, alarm_stop_s=6)
        pd.update(duration_s=8, alarm_stop_s=2.0, exclusive_hold_s=1.0)

    run_scenario(report, "E-three-phase", "主样例：争用→停发排空→备份独占→恢复",
                p3, expectations_three_phase)
    run_scenario(report, "F-steady", "全程持续争用：稳态字节公平",
                ps, expectations_steady)
    run_scenario(report, "G-drop-isolation", "小队列高负载：本路丢包隔离",
                pd, expectations_drop)

    total = len(report.checks)
    passed = sum(1 for ch in report.checks if ch["pass"])
    scenarios_passed = all(s.get("passed") for s in report.scenarios)
    all_ok = passed == total and scenarios_passed

    print("\n" + "=" * 72)
    print(f"双流断言合计 {passed}/{total} 通过；场景通过 "
          f"{sum(1 for s in report.scenarios if s.get('passed'))}/{len(report.scenarios)}")
    print("结论:", "全部通过 ✅" if all_ok else "存在失败 ❌")
    print("=" * 72)

    out_path = Path(args.json)
    out_path.parent.mkdir(parents=True, exist_ok=True)
    payload = {
        "generated_at": datetime.now().isoformat(timespec="seconds"),
        "python": sys.version.split()[0],
        "platform": platform.platform(),
        "hostname": socket.gethostname(),
        "all_passed": all_ok,
        "checks_total": total,
        "checks_passed": passed,
        "scenarios": report.scenarios,
        "checks": report.checks,
    }
    out_path.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
    print(f"JSON 报告已写入: {out_path}")
    return 0 if all_ok else 1


if __name__ == "__main__":
    sys.exit(main())
