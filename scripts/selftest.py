#!/usr/bin/env python3
"""ECN UDP 出口试跑 —— 无头自测。

用真实的 TestRunner（真实 UDP 套接字 + 真实 ECN 位 + 真实队列线程）跑四组：

  A. congested-open  拥塞样例、回告畅通：断言 CE 到达接收端、回告持续、发端降速
  B. blocked          同一拥塞负载、屏蔽回告：断言发端 0 回告、0 降速、速率维持、持续丢包
  C. ecn-off          拥塞负载但关闭 ECN：断言 0 标记、0 CE、仍有尾丢
  D. light            轻载：断言无标记无丢包、报文正常到达

结果打印到 stdout，并写入 JSON 报告（默认 reports/selftest-result.json）。
任一断言失败则进程退出码非 0。

用法：
    python3 scripts/selftest.py [--json reports/selftest-result.json] [--quick]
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

from app.config import load_profiles  # noqa: E402
from app.runner import TestRunner  # noqa: E402


class Report:
    def __init__(self) -> None:
        self.scenarios: list[dict] = []
        self.checks: list[dict] = []

    def check(self, scenario: str, name: str, ok: bool, detail: str = "") -> bool:
        item = {"scenario": scenario, "check": name, "pass": bool(ok), "detail": str(detail)}
        self.checks.append(item)
        flag = "PASS" if ok else "FAIL"
        print(f"    [{flag}] {name} — {detail}")
        return ok

    def scenario(self, item: dict) -> None:
        self.scenarios.append(item)


def profile_params(profile_id: str) -> dict:
    for p in load_profiles():
        if p["id"] == profile_id:
            return dict(p["params"])
    raise KeyError(profile_id)


def run_scenario(report: Report, sid: str, title: str, params: dict,
                 expect: dict, timeout: float = 60.0) -> dict:
    print(f"\n=== 场景 {sid}: {title} ===")
    print(f"    参数: {json.dumps(params, ensure_ascii=False)}")
    runner = TestRunner(data_dir=str(ROOT / "reports" / "runs-selftest"))
    t_start = time.monotonic()
    try:
        runner.start(params)
        run = runner.wait_until_finished(timeout=timeout)
        elapsed = time.monotonic() - t_start
    except Exception as exc:  # noqa: BLE001
        report.check(sid, "scenario-run", False, f"异常: {type(exc).__name__}: {exc}\n{traceback.format_exc()}")
        item = {"id": sid, "title": title, "params": params, "error": str(exc), "passed": False}
        report.scenario(item)
        return item

    f = run.final or {}
    q = f.get("queue") or {}
    c = {k: f.get(k) for k in (
        "sent", "recv", "recv_ce", "fb_sent", "fb_blocked", "fb_received",
        "fb_ce", "reductions", "recoveries", "tail_send_pps", "avg_send_pps",
        "target_pps_final", "initial_pps", "slowdown_ratio", "thread_errors",
    )}
    c["marks"] = q.get("marked", 0)
    c["drops"] = q.get("dropped", 0)
    c["qmax"] = q.get("max_depth", 0)
    c["qlen_end"] = q.get("qlen", 0)

    print(f"    结果({elapsed:.1f}s, status={run.status}): "
          f"标记={c['marks']} 丢包={c['drops']} 收包={c['recv']} CE={c['recv_ce']} "
          f"回告实收={c['fb_received']}(CE {c['fb_ce']}, 发 {c['fb_sent']}, 屏蔽 {c['fb_blocked']}) "
          f"速率 {c['initial_pps']}->{c['tail_send_pps']} pps "
          f"降幅={c['slowdown_ratio']} 降速次数={c['reductions']}")

    passed = True
    for check_name, (ok, detail) in expect(run, f, q, c).items():
        passed = report.check(sid, check_name, ok, detail) and passed

    report.check(sid, "no-thread-errors", (c["thread_errors"] or 0) == 0,
                 f"thread_errors={c['thread_errors']}, run.errors={run.errors}")
    passed = passed and (c["thread_errors"] or 0) == 0
    report.check(sid, "status-done", run.status == "done", f"status={run.status}")
    passed = passed and run.status == "done"

    item = {
        "id": sid, "title": title, "params": params, "status": run.status,
        "elapsed_s": round(elapsed, 2), "metrics": c, "verdict": run.verdict,
        "passed": passed,
    }
    report.scenario(item)
    return item


def expectations_open(run, f, q, c):
    return {
        "出口产生 CE 标记": (c["marks"] >= 20, f"marks={c['marks']}（期望 ≥20）"),
        "标记到达接收端(recv_ce)": (c["recv_ce"] >= 20, f"recv_ce={c['recv_ce']}（期望 ≥20）"),
        "回告畅通(发端实收)": (c["fb_received"] >= 100, f"fb_received={c['fb_received']}（期望 ≥100）"),
        "CE 回告到达发端": (c["fb_ce"] >= 10, f"fb_ce={c['fb_ce']}（期望 ≥10）"),
        "发端发生降速": (c["reductions"] >= 1, f"reductions={c['reductions']}"),
        "末段速率明显低于初值(≥15%)": (c["slowdown_ratio"] >= 0.15,
                                  f"slowdown={c['slowdown_ratio']:.3f}, "
                                  f"tail={c['tail_send_pps']}, initial={c['initial_pps']}"),
        "拥塞期出现尾丢(可选但预期)": (c["drops"] >= 1, f"drops={c['drops']}"),
    }


def expectations_blocked(run, f, q, c):
    initial = c["initial_pps"] or 1
    return {
        "屏蔽后发端 0 回告": (c["fb_received"] == 0, f"fb_received={c['fb_received']}（必须为 0）"),
        "接收端确有回告尝试被闸门丢弃": (c["fb_blocked"] >= 100, f"fb_blocked={c['fb_blocked']}（期望 ≥100）"),
        "发端 0 次降速": (c["reductions"] == 0, f"reductions={c['reductions']}"),
        "控制目标速率始终维持初值": (
            (c["target_pps_final"] or 0) >= initial * 0.98,
            f"target_final={c['target_pps_final']} vs initial={initial}",
        ),
        "全程实际平均速率维持初值 ≥85%": (
            (c["avg_send_pps"] or 0) >= initial * 0.85,
            f"avg_send_pps={c['avg_send_pps']} vs initial={initial}",
        ),
        "末段中位数速率降幅 <20%（抗调度抖动）": (
            c["slowdown_ratio"] < 0.20,
            f"slowdown={c['slowdown_ratio']:.3f}, tail_median={c['tail_send_pps']}",
        ),
        "出口仍在打标": (c["marks"] >= 20, f"marks={c['marks']}"),
        "持续拥塞导致大量丢包": (c["drops"] >= 100, f"drops={c['drops']}（期望 ≥100）"),
        "接收端仍读到 CE（标记本身不受回告影响）": (c["recv_ce"] >= 20, f"recv_ce={c['recv_ce']}"),
    }


def expectations_no_ecn(run, f, q, c):
    return {
        "关闭 ECN 后出口 0 标记": (c["marks"] == 0, f"marks={c['marks']}（必须为 0）"),
        "接收端 0 个 CE": (c["recv_ce"] == 0, f"recv_ce={c['recv_ce']}"),
        "非 ECT 拥塞仍尾丢": (c["drops"] >= 50, f"drops={c['drops']}（期望 ≥50）"),
        "未标记报文仍正常回告": (c["fb_received"] >= 100, f"fb_received={c['fb_received']}"),
        "TOS 分布中 CE 桶为 0": ((f.get("tos_dist") or {}).get("3", 0) == 0,
                              f"tos_dist={f.get('tos_dist')}"),
    }


def expectations_light(run, f, q, c):
    return {
        "轻载不触发标记": (c["marks"] == 0, f"marks={c['marks']}"),
        "轻载不丢包": (c["drops"] == 0, f"drops={c['drops']}"),
        "报文大部分到达接收端": (c["recv"] >= 100, f"recv={c['recv']}"),
        "回告正常": (c["fb_received"] >= 100, f"fb_received={c['fb_received']}"),
    }


def main() -> int:
    parser = argparse.ArgumentParser(description="ECN UDP trial headless self-test")
    parser.add_argument("--json", default=str(ROOT / "reports" / "selftest-result.json"),
                        help="JSON 报告输出路径")
    parser.add_argument("--quick", action="store_true", help="缩短时长，用于快速冒烟")
    args = parser.parse_args()

    print("=" * 72)
    print("ECN UDP 出口试跑 · 无头自测")
    print(f"时间: {datetime.now().isoformat(timespec='seconds')}")
    print(f"Python: {sys.version.split()[0]}  平台: {platform.platform()}")
    print(f"主机名: {socket.gethostname()}")
    print("=" * 72)

    report = Report()

    open_p = profile_params("congested")
    blocked_p = profile_params("blocked")
    noecn_p = profile_params("no_ecn")
    light_p = profile_params("light")
    if args.quick:
        open_p["duration_s"] = 5
        blocked_p["duration_s"] = 5
        noecn_p["duration_s"] = 5
        light_p["duration_s"] = 4
    else:
        # 自测使用略短于页面默认的时长，仍完整覆盖“建队-标记-闭环降速/中断对照”
        open_p["duration_s"] = 8
        blocked_p["duration_s"] = 8
        noecn_p["duration_s"] = 6
        light_p["duration_s"] = 5

    run_scenario(report, "A-open", "拥塞负载 + 回告畅通（ECN 闭环应降速）",
                open_p, expectations_open)
    run_scenario(report, "B-blocked", "同一拥塞负载 + 屏蔽回告（对照：不应降速）",
                 blocked_p, expectations_blocked)
    run_scenario(report, "C-no-ecn", "拥塞负载 + 关闭 ECN（只丢不标）",
                 noecn_p, expectations_no_ecn)
    run_scenario(report, "D-light", "轻载对照（不触标记线）",
                 light_p, expectations_light)

    total = len(report.checks)
    passed = sum(1 for ch in report.checks if ch["pass"])
    scenarios_passed = all(s.get("passed") for s in report.scenarios)
    all_ok = passed == total and scenarios_passed

    print("\n" + "=" * 72)
    print(f"断言合计 {passed}/{total} 通过；场景通过 "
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
