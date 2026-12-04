#!/usr/bin/env python3
"""对已启动的 Flask 服务做真实 HTTP 验证（走 TCP 回环 + JSON API + 轮询）。

前置：先启动服务，例如
    PYTHONPATH=<flask-site> python3 -m app.server
或在容器内 docker compose up。

用法：
    python3 scripts/http_live_check.py [BASE_URL]
默认 BASE_URL=http://127.0.0.1:8000

会依次发起“回告畅通”和“屏蔽回告”两轮短试跑并核对关键数字。
"""

from __future__ import annotations

import json
import sys
import time
import urllib.error
import urllib.request

BASE = sys.argv[1] if len(sys.argv) > 1 else "http://127.0.0.1:8000"


def call(method: str, path: str, body: dict | None = None):
    data = json.dumps(body).encode("utf-8") if body is not None else None
    req = urllib.request.Request(
        BASE + path, data=data, method=method,
        headers={"Content-Type": "application/json"},
    )
    try:
        with urllib.request.urlopen(req, timeout=10) as resp:
            return resp.status, json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:
        return exc.code, json.loads(exc.read().decode("utf-8"))


def run_once(label: str, params: dict) -> dict:
    status, resp = call("POST", "/api/runs", {"params": params})
    if status != 201:
        raise AssertionError(f"[{label}] start failed: {status} {resp}")
    run_id = resp["run_id"]
    print(f"[{label}] 已启动 {run_id}，轮询实时状态 …")

    seen_t = -1.0
    while True:
        _st, cur = call("GET", "/api/runs/current")
        run = cur.get("run")
        if run is None:
            raise AssertionError("current run 为空")
        if run.get("latest") and run["latest"].get("t") != seen_t:
            s = run["latest"]
            print(
                f"  t={s['t']:5.1f}s 实际={s['send_pps']:7.1f}pps "
                f"目标={s['target_pps']:7.1f} 队列={s['qlen']:3d} "
                f"标记={s['marks']:4d} 丢包={s['drops']:4d} "
                f"回告={s['fb']:4d} 实收CE={s['recv_ce']:4d}"
            )
            seen_t = s["t"]
        if run["status"] in ("done", "stopped", "error"):
            return run
        time.sleep(0.5)


def gate_toggle_check() -> None:
    """运行中通过 /api/runs/gate 屏蔽 2s 再恢复，核对回告计数冻结/恢复。"""
    print("\n[C-闸门] 启动一轮 8s 畅通试跑，运行中切换回告闸门 …")
    params = {
        "rate_pps": 300, "packet_size": 1000, "duration_s": 8,
        "egress_mbps": 1.0, "queue_capacity": 100, "mark_threshold": 20,
        "ecn_enabled": True, "block_feedback": False,
    }
    _st, resp = call("POST", "/api/runs", {"params": params})
    assert _st == 201, (_st, resp)

    def current():
        _s, c = call("GET", "/api/runs/current")
        return c["run"]

    # 等到进入拥塞、回告开始流动
    deadline = time.time() + 6
    while time.time() < deadline:
        run = current()
        if run and run["counters"]["fb_received"] >= 50 and run["status"] == "running":
            break
        time.sleep(0.3)
    else:
        raise AssertionError("等待回告流动超时")

    st, g = call("POST", "/api/runs/gate", {"blocked": True})
    assert st == 200 and g["blocked"] is True, (st, g)
    print("[C-闸门] 已屏蔽回告；等待 1s 让在途回告落地 …")
    time.sleep(1.0)
    run = current()
    fb_base = run["counters"]["fb_received"]
    blk_base = run["counters"]["fb_blocked"]
    print(f"[C-闸门] 屏蔽窗口基线: 发端实收回告={fb_base}, 闸门丢弃={blk_base}")

    time.sleep(2.0)
    run = current()
    fb_mid = run["counters"]["fb_received"]
    blk_mid = run["counters"]["fb_blocked"]
    print(f"[C-闸门] 屏蔽 2s 后: 发端实收回告={fb_mid}, 闸门丢弃={blk_mid}")
    assert fb_mid == fb_base, f"屏蔽期间发端不应收到新回告: {fb_base} -> {fb_mid}"
    assert blk_mid > blk_base, "屏蔽期间闸门丢弃计数应增长"

    st, g = call("POST", "/api/runs/gate", {"blocked": False})
    assert st == 200 and g["blocked"] is False, (st, g)
    print("[C-闸门] 已恢复回告；等待 2s …")
    time.sleep(2.0)
    run = current()
    fb_resume = run["counters"]["fb_received"]
    print(f"[C-闸门] 恢复后发端实收回告={fb_resume}")
    assert fb_resume > fb_mid, "恢复后回告应重新到达发端"

    # 等本轮结束
    for _ in range(40):
        run = current()
        if run["status"] in ("done", "stopped", "error"):
            break
        time.sleep(0.5)
    assert run["status"] == "done", run["status"]
    print(f"[C-闸门] 试跑结束: {run['final']['summary']}")
    print("[C-闸门] 运行中屏蔽/恢复回告验证通过 ✅")


def main() -> int:
    _st, health = call("GET", "/api/health")
    assert health.get("ok") is True, health
    print(f"[health] {health}")

    open_params = {
        "rate_pps": 300, "packet_size": 1000, "duration_s": 6,
        "egress_mbps": 1.0, "queue_capacity": 100, "mark_threshold": 20,
        "ecn_enabled": True, "block_feedback": False,
    }
    blocked_params = dict(open_params, block_feedback=True)

    run_open = run_once("A-畅通", open_params)
    f = run_open["final"]
    print(f"[A-畅通] 最终: {f['summary']}")
    print(f"[A-畅通] 结论: {run_open['verdict']['title']}")
    assert run_open["status"] == "done", run_open["status"]
    assert f["queue"]["marked"] > 0, "应有标记"
    assert f["recv_ce"] > 0, "接收端应读到 CE"
    assert f["fb_received"] > 0, "回告应畅通"
    assert f["reductions"] >= 1, "应发生降速"
    assert f["slowdown_ratio"] >= 0.15, f"降幅不足: {f['slowdown_ratio']}"
    print("[A-畅通] 断言全部通过 ✅\n")

    run_blocked = run_once("B-屏蔽", blocked_params)
    f2 = run_blocked["final"]
    print(f"[B-屏蔽] 最终: {f2['summary']}")
    print(f"[B-屏蔽] 结论: {run_blocked['verdict']['title']}")
    assert run_blocked["status"] == "done", run_blocked["status"]
    assert f2["fb_received"] == 0, "屏蔽后发端不应收到回告"
    assert f2["fb_blocked"] > 0, "应有回告被闸门计数"
    assert f2["reductions"] == 0, "不应降速"
    assert f2["target_pps_final"] >= open_params["rate_pps"] * 0.98
    assert f2["queue"]["marked"] > 0 and f2["queue"]["dropped"] > 0
    print("[B-屏蔽] 断言全部通过 ✅\n")

    gate_toggle_check()

    _st, hist = call("GET", "/api/runs/history")
    print(f"\n[history] 服务端保留 {len(hist['history'])} 条历史")
    print("\n真实 HTTP 两轮对照 + 运行中闸门切换验证全部通过 ✅")
    return 0


if __name__ == "__main__":
    sys.exit(main())
