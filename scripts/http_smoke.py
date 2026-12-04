#!/usr/bin/env python3
"""Flask HTTP 层冒烟：用 test_client 验证页面与 API 能完成一轮真实试跑。

需要已安装 Flask（本地: PYTHONPATH=<flask-site-packages> python3 scripts/http_smoke.py；
容器内直接可用）。
"""

from __future__ import annotations

import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from app.server import create_app  # noqa: E402


def main() -> int:
    app = create_app()
    client = app.test_client()

    r = client.get("/")
    assert r.status_code == 200, r.status_code
    assert "UDP ECN 出口试跑台".encode("utf-8") in r.data
    assert "dualPanel".encode("utf-8") in r.data
    assert "dualProfileSelect".encode("utf-8") in r.data
    assert "双流公平争用".encode("utf-8") in r.data
    print("[PASS] GET / 200，ECN 标题与双流面板元素均存在")

    r = client.get("/api/health")
    assert r.status_code == 200 and r.get_json()["ok"] is True
    print("[PASS] GET /api/health", r.get_json())

    r = client.get("/api/profiles")
    payload = r.get_json()
    profiles = payload["profiles"]
    dual_profiles = payload.get("dual_profiles", [])
    assert len(profiles) >= 4, len(profiles)
    assert len(dual_profiles) >= 3, dual_profiles
    print(f"[PASS] GET /api/profiles ECN {len(profiles)} 个: "
          + ", ".join(p["id"] for p in profiles))
    print(f"[PASS] 双流样例组 {len(dual_profiles)} 个: "
          + ", ".join(p["id"] for p in dual_profiles))

    # 非法参数应 400
    r = client.post("/api/runs", json={"params": {"rate_pps": -5}})
    assert r.status_code == 400, (r.status_code, r.data)
    print("[PASS] 非法参数返回 400:", r.get_json()["error"])

    params = {
        "rate_pps": 260, "packet_size": 1000, "duration_s": 5,
        "egress_mbps": 1.0, "queue_capacity": 80, "mark_threshold": 15,
        "ecn_enabled": True, "block_feedback": False,
    }
    r = client.post("/api/runs", json={"params": params})
    assert r.status_code == 201, (r.status_code, r.data)
    run_id = r.get_json()["run_id"]
    print(f"[PASS] POST /api/runs 启动 {run_id}")

    final_run = None
    for _ in range(80):
        time.sleep(0.5)
        cur = client.get("/api/runs/current").get_json()["run"]
        if cur and cur["status"] in ("done", "stopped", "error"):
            final_run = cur
            break
    assert final_run is not None, "轮询超时"
    assert final_run["status"] == "done", f"status={final_run['status']} error={final_run.get('error')}"
    f = final_run["final"]
    print("[PASS] 试跑完成:", f["summary"])
    assert f["queue"]["marked"] > 0, "HTTP 一轮中应产生标记"
    assert f["fb_received"] > 0, "HTTP 一轮中回告应畅通"
    assert f["reductions"] >= 1, "应发生降速"

    r = client.get(f"/api/runs/{run_id}")
    assert r.status_code == 200 and r.get_json()["run"]["run_id"] == run_id
    print("[PASS] GET /api/runs/<id> 可查详情")

    r = client.get("/api/runs/history")
    ids = [h["run_id"] for h in r.get_json()["history"]]
    assert run_id in ids
    print(f"[PASS] GET /api/runs/history 含本轮（共 {len(ids)} 条）")

    # 运行中闸门接口在无运行时应 409
    # （本轮已结束，runner.current 仍指向 done 的 run；闸门接口只看 current 是否存在……
    #  实现上 current 保留最后一轮，因此这里仅验证接口返回 200 且状态可切换）
    r = client.post("/api/runs/gate", json={"blocked": True})
    assert r.status_code == 200 and r.get_json()["blocked"] is True
    r = client.post("/api/runs/gate", json={"blocked": False})
    assert r.status_code == 200 and r.get_json()["blocked"] is False
    print("[PASS] POST /api/runs/gate 切换回告闸门")

    # ---- 双流公平争用：页面同款 API 启动一轮短三阶段样例 ----
    dual_params = {
        "mode": "dual",
        "duration_s": 7, "egress_mbps": 1.0,
        "alarm_packet_size": 100, "backup_packet_size": 1400,
        "alarm_rate_pps": 500, "backup_rate_pps": 140,
        "alarm_queue_capacity": 120, "backup_queue_capacity": 120,
        "alarm_stop_s": 2.0, "exclusive_hold_s": 1.2,
    }
    r = client.post("/api/runs", json={"params": dual_params})
    assert r.status_code == 201, (r.status_code, r.data)
    dual_id = r.get_json()["run_id"]
    assert r.get_json()["mode"] == "dual"
    print(f"[PASS] POST /api/runs 启动双流 {dual_id}")

    dual_final = None
    for _ in range(80):
        time.sleep(0.5)
        cur = client.get("/api/runs/current").get_json()["run"]
        if cur and cur.get("mode") == "dual" and cur["status"] in ("done", "stopped", "error"):
            dual_final = cur
            break
    assert dual_final is not None, "双流轮询超时"
    assert dual_final["status"] == "done", (dual_final["status"], dual_final.get("error"),
                                            dual_final.get("errors"))
    df = dual_final["final"]
    dq = dual_final["dual"]
    assert dq["bound_violations"] == 0, dq
    assert all(s["max_diff"] <= s["bound"] and not s["violated"] for s in dq["segments"]), dq["segments"]
    assert df["flows"]["alarm"]["forwarded"] > 100, df["flows"]["alarm"]
    assert df["flows"]["backup"]["forwarded"] > 20, df["flows"]["backup"]
    assert df["flows"]["alarm"]["max_wait_ms"] is not None
    assert df["flows"]["backup"]["max_wait_ms"] is not None
    phases = [e["phase"] for e in df["phase_log"]]
    assert "alarm-resumed" in phases, phases
    print("[PASS] 双流试跑完成:", df["summary"])
    print(f"[PASS] 双流契约：{len(dq['segments'])} 争用段，最大字节差 {dq['max_diff']}/{dq['bound_bytes']}B，"
          f"违例 0；阶段 {phases}")

    r = client.get(f"/api/runs/{dual_id}")
    assert r.status_code == 200 and r.get_json()["run"]["mode"] == "dual"
    print("[PASS] GET /api/runs/<dual_id> 可查双流详情")

    r = client.get("/api/runs/history")
    modes = [(h["run_id"], h.get("mode")) for h in r.get_json()["history"]]
    assert any(rid == dual_id and mode == "dual" for rid, mode in modes), modes
    print(f"[PASS] 历史合并 ECN/双流共 {len(modes)} 条")

    print("\nHTTP 冒烟（ECN + 双流）全部通过 ✅")
    return 0


if __name__ == "__main__":
    sys.exit(main())
