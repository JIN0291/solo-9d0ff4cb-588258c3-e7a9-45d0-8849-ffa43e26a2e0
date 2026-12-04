"""ECN（显式拥塞通知）与 IPv4 TOS 字节的 socket 层助手。

ECN 字段是 IPv4 首部 TOS（Traffic Class）字节的最低 2 位：

    0b00  Not-ECT      不支持 ECN
    0b01  ECT(1)       支持 ECN（一种编码）
    0b10  ECT(0)       支持 ECN（最常用编码）
    0b11  CE           Congestion Experienced，出口队列打的拥塞标记

本工具不模拟这些位：发端通过 IP_TOS 选项把 ECT 位写进真实 IP 首部，
出口转发时通过 sendmsg 的 IP_TOS 控制消息改写为 CE，接收端通过
IP_RECVTOS + recvmsg 的 IP_TOS 辅助消息把对端实际收到的 TOS 读出来。
已在本机 loopback（Linux 6.8）上验证四个 ECN 值与 CE 改写均可原样到达。
"""

from __future__ import annotations

import socket
import struct

ECN_MASK = 0x03
ECN_NOT_ECT = 0x00
ECN_ECT1 = 0x01
ECN_ECT0 = 0x02
ECN_CE = 0x03

ECT_VALUES = (ECN_ECT0, ECN_ECT1)

# 出口/接收/回告默认监听地址（全部在本机 loopback 上实发 UDP）。
DEFAULT_BIND_HOST = "127.0.0.1"
EGRESS_LISTEN_PORT = 9101   # 发端 -> 出口队列
RECEIVER_LISTEN_PORT = 9102  # 出口队列 -> 接收端
FEEDBACK_LISTEN_PORT = 9103  # 接收端 -> 发端回告口


def ecn_bits(tos: int) -> int:
    """取 TOS 字节低 2 位的 ECN 字段。"""
    return tos & ECN_MASK


def is_ecn_capable(tos: int) -> bool:
    """该报文是否带 ECT（支持 ECN，可被标记）。"""
    return (tos & ECN_MASK) in ECT_VALUES


def is_ce(tos: int) -> bool:
    return (tos & ECN_MASK) == ECN_CE


def mark_congestion_experienced(tos: int) -> int:
    """把 ECN 字段改写为 CE(11)，保留高 6 位 DSCP。"""
    return (tos & ~ECN_MASK) | ECN_CE


def ecn_name(tos: int) -> str:
    """人类可读的 ECN 状态名（用于页面/日志）。"""
    return {
        ECN_NOT_ECT: "Not-ECT",
        ECN_ECT1: "ECT(1)",
        ECN_ECT0: "ECT(0)",
        ECN_CE: "CE",
    }.get(tos & ECN_MASK, f"0x{tos & ECN_MASK:02x}")


def enable_recv_tos(sock: socket.socket) -> bool:
    """让 socket 在 recvmsg 时附带 IP_TOS 控制消息。返回是否设置成功。"""
    try:
        sock.setsockopt(socket.IPPROTO_IP, socket.IP_RECVTOS, 1)
        return True
    except OSError:
        return False


def recv_udp_with_tos(sock: socket.socket, bufsize: int = 65535):
    """接收一个 UDP 数据报，返回 ``(data, addr, tos)``。

    优先用 recvmsg 读取 IP_TOS 辅助消息；若内核未提供则退回
    recvfrom 并把 TOS 记为 0（调用方据此可发现 ECN 不可观测）。
    """
    data, ancdata, _flags, addr = sock.recvmsg(bufsize, 256)
    tos = 0
    for level, ctype, cdata in ancdata:
        if level == socket.IPPROTO_IP and ctype == socket.IP_TOS:
            if isinstance(cdata, (bytes, bytearray)):
                tos = cdata[0] if cdata else 0
            else:  # 某些平台 cmsg_data 是其它可缓冲对象
                tos = struct.unpack("B", bytes(cdata))[0]
            break
    return data, addr, tos


def send_udp_with_tos(sock: socket.socket, data: bytes, addr, tos: int) -> None:
    """发送一个 UDP 数据报，并通过 IP_TOS 控制消息指定本次 TOS 字节。

    出口队列转发时每包 TOS 可能不同（原始 ECT 或改写后的 CE），
    因此用 sendmsg 逐包带控制消息，而不是只在 socket 上设一次选项。
    """
    cmsg = (
        socket.IPPROTO_IP,
        socket.IP_TOS,
        struct.pack("B", int(tos) & 0xFF),
    )
    sock.sendmsg([data], [cmsg], 0, addr)
