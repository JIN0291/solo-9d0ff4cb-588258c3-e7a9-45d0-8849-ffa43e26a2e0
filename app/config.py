"""试跑参数、默认值与样例负载（samples/profiles.json 的加载）。"""

from __future__ import annotations

import json
import os
from pathlib import Path

# 仓库根目录（app/ 的上一级）。容器内为 /app。
ROOT_DIR = Path(__file__).resolve().parent.parent
SAMPLES_PATH = ROOT_DIR / "samples" / "profiles.json"
DATA_DIR = Path(os.environ.get("ECN_DATA_DIR", str(ROOT_DIR / "data" / "runs")))

# 所有可调参数及取值约束（API 与页面共用）；第三项为转换函数。
PARAM_LIMITS = {
    "rate_pps": (1, 20000, int),          # 发端初始发送速率（包/秒）
    "packet_size": (24, 9000, int),      # 单个 UDP payload 总字节数
    "duration_s": (1, 300, float),        # 本轮试跑时长（秒）
    "egress_mbps": (0.05, 1000.0, float),  # 出口队列后的链路带宽
    "queue_capacity": (1, 100000, int),  # 出口队列容量（包）
    "mark_threshold": (1, 100000, int),  # ECN 标记线（队列长度，包）
    "control_interval_s": (0.05, 5.0, float),  # 发端降速控制周期
    "decrease_factor": (0.1, 0.99, float),  # 收到 CE 回告后的速率乘子
    "recovery_factor": (1.0, 2.0, float),  # 持续无 CE 后的缓慢恢复乘子
}

DEFAULT_PARAMS = {
    "rate_pps": 300,
    "packet_size": 1000,
    "duration_s": 12,
    "egress_mbps": 1.0,
    "queue_capacity": 100,
    "mark_threshold": 20,
    "ecn_enabled": True,
    "block_feedback": False,
    "control_interval_s": 0.5,
    "decrease_factor": 0.6,
    "recovery_factor": 1.12,
}


def validate_params(raw: dict | None) -> dict:
    """校验并补全前端/API 传入的参数，返回干净的参数字典。"""
    raw = raw or {}
    params = dict(DEFAULT_PARAMS)

    for key, (lo, hi, caster) in PARAM_LIMITS.items():
        if key in raw and raw[key] is not None and raw[key] != "":
            try:
                value = caster(raw[key])
            except (TypeError, ValueError):
                raise ValueError(f"参数 {key} 不是合法数值: {raw[key]!r}")
            if not (lo <= value <= hi):
                raise ValueError(f"参数 {key} 必须在 [{lo}, {hi}] 之间，收到 {value}")
            params[key] = value

    for key in ("ecn_enabled", "block_feedback"):
        if key in raw and raw[key] is not None:
            value = raw[key]
            if isinstance(value, str):
                params[key] = value.lower() in ("1", "true", "yes", "on", "是")
            else:
                params[key] = bool(value)

    # 标记线不得高于队列容量
    if params["mark_threshold"] > params["queue_capacity"]:
        raise ValueError(
            f"标记线 {params['mark_threshold']} 不能大于队列容量 "
            f"{params['queue_capacity']}"
        )
    # 降速乘子必须小于 1，恢复乘子必须大于等于 1（约束已覆盖，再保险）
    if params["decrease_factor"] >= 1.0:
        raise ValueError("decrease_factor 必须小于 1")
    return params


def load_profiles() -> list[dict]:
    """读取 samples/profiles.json 中的样例负载；文件缺失时回退内置样例。"""
    try:
        with SAMPLES_PATH.open("r", encoding="utf-8") as fh:
            data = json.load(fh)
        profiles = data.get("profiles", [])
        # 顺手校验，避免样例文件写错导致页面报错
        for p in profiles:
            p["params"] = validate_params(p.get("params"))
        return profiles
    except (OSError, ValueError, json.JSONDecodeError):
        return [
            {
                "id": "congested",
                "name": "拥塞样例（内置回退）",
                "description": "高发送速率 + 窄出口，必然触发标记线与满队丢包。",
                "params": dict(DEFAULT_PARAMS),
            }
        ]
