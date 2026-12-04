"""试跑所用 UDP 报文的二进制协议（小而固定的头部，便于真实压包）。

数据报文（发端 -> 出口队列 -> 接收端），UDP payload 布局：

    偏移  长度  字段
    0     4     magic = b'ECN1'
    4     1     version = 1
    5     1     flags（bit0 = 发端是否请求 ECN/ECT）
    6     4     run_id（本次试跑编号，uint32 网络序）
    10    4     seq（本次试跑内从 0 递增）
    14    8     send_ns（发端 monotonic 纳秒）
    22    2     body_len（头部之后的填充字节数，uint16）
    24    N     body（确定性填充，长度 = body_len）

回告报文（接收端 -> 发端）：

    0     4     magic = b'FBK1'
    4     1     version
    5     1     flags（bit0 = 该数据报实收 ECN 字段为 CE）
    6     4     run_id
    10    4     seq（被回告的数据报序号）
    14    1     tos（接收端 recvmsg 读到的原始 TOS 字节）
    15    8     recv_ns（接收端 monotonic 纳秒）

回告是“每收到一个数据报就回一条”，因此拥塞持续时 CE 回告会持续到达；
发端控制环只依据本轮收到的回告计数决定降速。
"""

from __future__ import annotations

import struct
import time

DATA_MAGIC = b"ECN1"
FEEDBACK_MAGIC = b"FBK1"
PROTOCOL_VERSION = 1

FLAG_ECT = 0x01   # 数据报文：发端启用了 ECN
FLAG_CE = 0x01    # 回告报文：对应数据报被标记为 CE

DATA_HEADER = struct.Struct("!4sBBIIQH")
FEEDBACK_HEADER = struct.Struct("!4sBBIIBQ")

DATA_HEADER_SIZE = DATA_HEADER.size          # 24
FEEDBACK_HEADER_SIZE = FEEDBACK_HEADER.size  # 23

MAX_BODY_LEN = 0xFFFF
MIN_PACKET_SIZE = DATA_HEADER_SIZE
MAX_PACKET_SIZE = 9000  # 不依赖分片的稳妥上限

# 确定性填充 pattern（循环），让负载内容稳定、可复现。
_PATTERN = b"ECN-UDP-TRIAL-PAYLOAD-0123456789-abcdefghijklmnopqrstuvwxyz"


def fill_body(body_len: int) -> bytes:
    if body_len <= 0:
        return b""
    repeats = (body_len + len(_PATTERN) - 1) // len(_PATTERN)
    return (_PATTERN * repeats)[:body_len]


def new_run_id() -> int:
    """生成 uint32 范围内的试跑编号（时间戳低 32 位）。"""
    return time.time_ns() & 0xFFFFFFFF


def encode_data(run_id: int, seq: int, ecn_enabled: bool, total_size: int,
                send_ns: int | None = None) -> bytes:
    """编码一个数据报文；``total_size`` 为整个 UDP payload 字节数。"""
    total_size = max(MIN_PACKET_SIZE, min(int(total_size), MAX_PACKET_SIZE))
    body_len = total_size - DATA_HEADER_SIZE
    header = DATA_HEADER.pack(
        DATA_MAGIC,
        PROTOCOL_VERSION,
        FLAG_ECT if ecn_enabled else 0,
        int(run_id) & 0xFFFFFFFF,
        int(seq) & 0xFFFFFFFF,
        send_ns if send_ns is not None else time.monotonic_ns(),
        body_len,
    )
    return header + fill_body(body_len)


def decode_data(packet: bytes) -> dict | None:
    """解码数据报文；magic/版本不符或长度不足时返回 None。"""
    if not isinstance(packet, (bytes, bytearray)):
        return None
    if len(packet) < DATA_HEADER_SIZE:
        return None
    magic, version, flags, run_id, seq, send_ns, body_len = DATA_HEADER.unpack_from(packet, 0)
    if magic != DATA_MAGIC or version != PROTOCOL_VERSION:
        return None
    return {
        "magic": magic,
        "version": version,
        "ect_requested": bool(flags & FLAG_ECT),
        "run_id": run_id,
        "seq": seq,
        "send_ns": send_ns,
        "body_len": body_len,
        "total_len": len(packet),
        "body": packet[DATA_HEADER_SIZE:],
    }


def encode_feedback(run_id: int, seq: int, tos: int, recv_ns: int | None = None) -> bytes:
    """编码一条回告；``tos`` 是接收端实际读到的 TOS 字节。"""
    flags = FLAG_CE if (tos & 0x03) == 0x03 else 0
    return FEEDBACK_HEADER.pack(
        FEEDBACK_MAGIC,
        PROTOCOL_VERSION,
        flags,
        int(run_id) & 0xFFFFFFFF,
        int(seq) & 0xFFFFFFFF,
        int(tos) & 0xFF,
        recv_ns if recv_ns is not None else time.monotonic_ns(),
    )


def decode_feedback(packet: bytes) -> dict | None:
    """解码回告报文；非法时返回 None。"""
    if not isinstance(packet, (bytes, bytearray)):
        return None
    if len(packet) < FEEDBACK_HEADER_SIZE:
        return None
    magic, version, flags, run_id, seq, tos, recv_ns = FEEDBACK_HEADER.unpack_from(packet, 0)
    if magic != FEEDBACK_MAGIC or version != PROTOCOL_VERSION:
        return None
    return {
        "run_id": run_id,
        "seq": seq,
        "ce": bool(flags & FLAG_CE),
        "tos": tos,
        "ecn": tos & 0x03,
        "recv_ns": recv_ns,
    }
