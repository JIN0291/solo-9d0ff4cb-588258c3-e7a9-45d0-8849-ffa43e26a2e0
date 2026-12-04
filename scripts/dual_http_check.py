#!/usr/bin/env python3
"""对已运行的 Flask 服务做“双流样例”真实 HTTP 验证（与网页按钮同一套 API）。

前置：先启动服务，例如
    PYTHONPATH=/tmp/pylibs python3 -m app.server
或在有 Docker 的机器上：docker compose up --build

用法：
    python3 scripts/dual_http_check.py [BASE_URL] [profile_id]
默认 BASE_URL=http://127.0.0.1:8000，profile=dual_three_phase（三阶段主样例）。

脚本依次：核对页面/静态资源含双流面板 → 取 /api/profiles 中的双流样例参数 →
POST /api/runs 启动（等同网页“▶ 启动双流试跑”）→ 0.5s 轮询打印三阶段秒级数据 →
断言争用/独占/恢复、字节差上界、丢包隔离与指标完整性。
"""

from __future__ import annotations

import json
import sys
import time
import urllib.error
import urllib.request

BASE = sys.argv[1] if len(sys.argv) > 1 else "http://127.0.0.1:8000"
PROFILE_ID = sys.argv[2] if len(sys.argv) > 2 else "dual_three_phase"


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


def raw_get(path: str) -> tuple[int, str]:
    with urllib.request.urlopen(BASE + path, timeout=10) as resp:
        return resp.status, resp.read().decode("utf-8", errors="replace")


def main() -> int:
    st, health = call("GET", "/api/health")
    assert st == 200 and health.get("ok") is True, (st, health)
    print(f"[health] {health}")

    st, html = raw_get("/")
    assert st == 200 and "dualPanel" in html and "dualProfileSelect" in html, "页面缺少双流面板"
    print("[page] GET / 200，含 dualPanel / dualProfileSelect / 双流说明")
    st, js = raw_get("/static/app.js")
    assert st == 200 and "renderDual" in js and "drawDualChart" in js, "app.js 缺少双流逻辑"
    print(f"[static] GET /static/app.js 200（{len(js)} 字符，含 renderDual/drawDualChart）")
    st, css = raw_get("/static/styles.css")
    assert st == 200 and "dual-stat-grid" in css, "styles.css 缺少双流样式"
    print(f"[static] GET /static/styles.css 200（{len(css)} 字符，含双流样式）")

    st, prof = call("GET", "/api/profiles")
    assert st == 200
    dual_profiles = prof.get("dual_profiles", [])
    target = next((p for p in dual_profiles if p["id"] == PROFILE_ID), None)
    assert target is not None, f"找不到双流样例 {PROFILE_ID}；可用：{[p['id'] for p in dual_profiles]}"
    params = dict(target["params"])
    print(f"[profile] 选用 {target['id']}：{target['name']}")
    print(f"[profile] 参数：{json.dumps(params, ensure_ascii=False)}")
    print(f"[profile] 说明：{target.get('description', '')[:120]}…")

    st, resp = call("POST", "/api/runs", {"params": params})
    assert st == 201, (st, resp)
    run_id = resp["run_id"]
    assert resp.get("mode") == "dual"
    print(f"[start] 双流试跑已启动 {run_id}（网页轮询同一 /api/runs/current）\n")

    seen_t = -1.0
    run = None
    while True:
        _st, cur = call("GET", "/api/runs/current")
        run = cur.get("run")
        assert run is not None, "current run 为空"
        s = run.get("latest") or {}
        if s and s.get("t") != seen_t:
            seen_t = s["t"]
            d = run.get("dual") or {}
            fa, fb = d.get("flows", {}).get("alarm", {}), d.get("flows", {}).get("backup", {})
            print(
                f"  t={s['t']:5.2f} {s.get('phase',''):18s} "
                f"告警 {s.get('alarm_fwd_mbps',0):5.2f}Mbps/{s.get('alarm_fwd_pps',0):6.1f}pps "
                f"q={fa.get('qlen',0):3d} 丢={fa.get('dropped',0):5d} 等={fa.get('max_wait_ms',0):7.1f}ms | "
                f"备份 {s.get('backup_fwd_mbps',0):5.2f}Mbps/{s.get('backup_fwd_pps',0):6.1f}pps "
                f"q={fb.get('qlen',0):3d} 丢={fb.get('dropped',0):5d} 等={fb.get('max_wait_ms',0):8.1f}ms | "
                f"Δ={s.get('diff',0):5d}/{d.get('bound_bytes',0)} max={d.get('max_diff',0):5d} "
                f"段={d.get('segments_count',0)} 独占={d.get('exclusive_elapsed_s',0):4.1f}s"
            )
        if run["status"] in ("done", "stopped", "error"):
            break
        time.sleep(0.5)

    print("\n" + "=" * 78)
    f = run.get("final") or {}
    dq = run.get("dual") or {}
    print("[final]", f.get("summary"))
    print("[verdict]", (run.get("verdict") or {}).get("title"))
    for e in f.get("phase_log", []):
        print(f"  phase t={e['t']:6.2f} {e['phase']:18s} {e['text']}")
    for s in f.get("segments", []):
        print(f"  segment #{s['index']}: {s['start_t']}–{s['end_t']}s "
              f"A {s['alarm_packets']}p/{s['alarm_bytes']}B  B {s['backup_packets']}p/{s['backup_bytes']}B "
              f"maxdiff={s['max_diff']}/{s['bound']} violated={s['violated']}")

    # ---------------- 断言（网页三阶段核对的机器固化） ----------------
    assert run["status"] == "done", (run["status"], run.get("error"), run.get("errors"))
    assert f.get("thread_errors", 0) == 0, run.get("errors")
    assert dq.get("bound_violations", 0) == 0, "存在字节差越界"
    segs = f.get("segments", [])
    bound = f.get("bound_bytes")
    assert segs and all(s["max_diff"] <= bound and not s["violated"] for s in segs), "争用字节差超 Lmax"
    phases = [e["phase"] for e in f.get("phase_log", [])]
    assert "alarm-stopped" in phases and "alarm-drained" in phases and "alarm-resumed" in phases, phases
    assert len(segs) >= 2, f"应至少两个争用段（初次+恢复），实际 {len(segs)}"
    hold = float(params.get("exclusive_hold_s", 0))
    gap = segs[1]["start_t"] - segs[0]["end_t"]
    assert gap >= hold * 0.8 - 0.3, f"备份独占窗口不足: gap={gap:.2f}s hold={hold}"
    fl = f.get("flows", {})
    assert fl["alarm"]["forwarded"] > 100 and fl["backup"]["forwarded"] > 20
    assert fl["alarm"]["dropped"] >= 0 and fl["backup"]["dropped"] >= 0
    assert fl["alarm"]["max_wait_ms"] >= 0 and fl["backup"]["max_wait_ms"] >= 0
    assert fl["alarm"]["account_gap"] == 0 and fl["backup"]["account_gap"] == 0
    assert fl["alarm"]["recv_gap"] == 0 and fl["backup"]["recv_gap"] == 0
    print("\n[assert] 两路争用 / 告警停发排空 / 备份独占(%.2fs) / 恢复争用 三阶段完整 ✅" % gap)
    print(f"[assert] 最大字节差 {f.get('max_diff')} ≤ Lmax {bound}B，违例 0 ✅")
    print(f"[assert] 各路转发速率/丢包/最长排队齐备；账目闭合（gap=0）✅")

    st, hist = call("GET", "/api/runs/history")
    assert any(h["run_id"] == run_id and h.get("mode") == "dual" for h in hist["history"]), "历史缺少本轮双流"
    print(f"[history] 合并历史 {len(hist['history'])} 条，含双流 {run_id}")
    print("\n真实 HTTP 双流页面流程验证全部通过 ✅")
    return 0


if __name__ == "__main__":
    sys.exit(main())
