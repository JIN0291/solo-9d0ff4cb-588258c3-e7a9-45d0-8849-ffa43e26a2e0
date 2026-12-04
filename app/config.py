"""试跑参数、默认值与样例负载（samples/profiles.json 的加载）。"""

from __future__ import annotations

import json
import os
from pathlib import Path

# 仓库根目录（app/ 的上一级）。容器内为 /app。
ROOT_DIR = Path(__file__).resolve().parent.parent
SAMPLES_PATH = ROOT_DIR / "samples" / "profiles.json"
DUAL_SAMPLES_PATH = ROOT_DIR / "samples" / "dual_profiles.json"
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
        profiles = []
        for p in data.get("profiles", []):
            try:  # 单个样例写错不应拖垮整组样例
                p["params"] = validate_params(p.get("params"))
                profiles.append(p)
            except ValueError as exc:
                import logging
                logging.getLogger("ecn-config").warning(
                    "跳过非法样例 %s: %s", p.get("id"), exc
                )
        if not profiles:
            raise ValueError("profiles empty or all invalid")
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


# ==========================================================================
# 双流公平争用样例（告警短报文 × 备份长报文）
# ==========================================================================

# 双流参数及取值约束（API 与页面共用）；第三项为转换函数。
DUAL_PARAM_LIMITS = {
    "duration_s": (1, 300, float),               # 本轮总时长（秒）
    "egress_mbps": (0.05, 1000.0, float),       # 两路共用的出口线速
    "alarm_packet_size": (24, 9000, int),       # 告警：UDP payload 字节（短报文）
    "backup_packet_size": (24, 9000, int),       # 备份：UDP payload 字节（长报文）
    "alarm_rate_pps": (1, 20000, int),           # 告警发送速率（包/秒）
    "backup_rate_pps": (1, 20000, int),          # 备份发送速率（包/秒，全程持续）
    "alarm_queue_capacity": (1, 100000, int),    # 告警独立队列容量（包）
    "backup_queue_capacity": (1, 100000, int),  # 备份独立队列容量（包）
    "alarm_stop_s": (0.0, 299.0, float),         # 告警中途停发时刻（相对开跑，秒）
    "exclusive_hold_s": (0.0, 120.0, float),     # 排空后备份独占的最短时长（秒）
}

DEFAULT_DUAL_PARAMS = {
    "mode": "dual",
    "duration_s": 16,
    "egress_mbps": 1.0,
    "alarm_packet_size": 100,    # 告警短报文：线上 128B
    "backup_packet_size": 1400,   # 备份长报文：线上 1428B（= Lmax）
    "alarm_rate_pps": 700,       # 告警 offered ≈ 0.72 Mbps
    "backup_rate_pps": 160,      # 备份 offered ≈ 1.83 Mbps（打满 1 Mbps）
    "alarm_queue_capacity": 200,
    "backup_queue_capacity": 200,
    "alarm_stop_s": 3.5,         # 告警 t=3.5s 停发
    "exclusive_hold_s": 2.5,     # 告警排空 + 备份独占 ≥2.5s 后恢复
}


def validate_dual_params(raw: dict | None) -> dict:
    """校验并补全双流试跑参数，返回干净的参数字典（强制 mode=dual）。"""
    raw = raw or {}
    params = dict(DEFAULT_DUAL_PARAMS)

    for key, (lo, hi, caster) in DUAL_PARAM_LIMITS.items():
        if key in raw and raw[key] is not None and raw[key] != "":
            try:
                value = caster(raw[key])
            except (TypeError, ValueError):
                raise ValueError(f"参数 {key} 不是合法数值: {raw[key]!r}")
            if not (lo <= value <= hi):
                raise ValueError(f"参数 {key} 必须在 [{lo}, {hi}] 之间，收到 {value}")
            params[key] = value

    # alarm_stop_s >= duration_s 表示告警全程不停发（持续争用样例）；
    # 三阶段脚本要求停发时刻落在时长之内，并给恢复后的争用留出时间。
    if params["alarm_stop_s"] > params["duration_s"]:
        raise ValueError(
            f"alarm_stop_s={params['alarm_stop_s']} 不能大于总时长 "
            f"duration_s={params['duration_s']}（相等表示告警全程不停发）"
        )
    if params["exclusive_hold_s"] > params["duration_s"]:
        raise ValueError("exclusive_hold_s 不能超过试跑总时长")
    # 短报文应确实短于长报文（样例语义）；允许相等但给出约束提示性校验
    if params["alarm_packet_size"] > params["backup_packet_size"]:
        raise ValueError("双流样例中告警应使用短报文、备份使用长报文："
                         "alarm_packet_size 不应大于 backup_packet_size")
    params["mode"] = "dual"
    return params


def load_dual_profiles() -> list[dict]:
    """读取 samples/dual_profiles.json 的双流样例组；缺失时回退内置主样例。"""
    try:
        with DUAL_SAMPLES_PATH.open("r", encoding="utf-8") as fh:
            data = json.load(fh)
        profiles = []
        for p in data.get("profiles", []):
            try:  # 单个样例写错不应拖垮整组样例
                p["params"] = validate_dual_params(p.get("params"))
                profiles.append(p)
            except ValueError as exc:
                import logging
                logging.getLogger("dual-config").warning(
                    "跳过非法双流样例 %s: %s", p.get("id"), exc
                )
        if not profiles:
            raise ValueError("dual profiles empty or all invalid")
        return profiles
    except (OSError, ValueError, json.JSONDecodeError):
        return [
            {
                "id": "dual_three_phase",
                "group": "dual",
                "name": "双流样例 · 告警短报 vs 备份长报（内置回退）",
                "description": "争用→告警停发排空→备份独占→恢复争用；字节差受 Lmax 约束。",
                "params": dict(DEFAULT_DUAL_PARAMS),
            }
        ]
