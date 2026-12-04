"""出口队列模型：标记线 + 满队尾丢。

这是对“UDP 出口队列”的可控实现，语义与任务要求逐条对应：

1. 新到报文进入出口队列前先判容量：队列长度已达 ``capacity`` 时，
   直接丢弃这个新到报文（tail drop），计入 ``dropped``。
2. 否则入队；若当前队列长度已达到 ``mark_threshold``（标记线），
   且报文 ECN 字段为 ECT（支持 ECN），则把 TOS 的 ECN 位改写为 CE，
   计入 ``marked``。
3. 不支持 ECN 的报文（ECN=00）即使越过标记线也绝不打标，照常排队转发。

队列本身不碰 socket：它只维护 ``QueuedPacket`` 与计数，由
:mod:`app.runner` 的出口线程负责从 UDP 收包、按出口带宽节拍转发。
这样策略可以脱离网络做单元测试（见 tests/test_queue.py）。
"""

from __future__ import annotations

import threading
from collections import deque
from dataclasses import dataclass
from typing import Optional

from .ecn import is_ecn_capable, mark_congestion_experienced


@dataclass
class QueuedPacket:
    """队列中的一个报文。

    ``forward_tos`` 是出队转发时应使用的 TOS（可能已被改成 CE）；
    ``original_tos`` 是入队时从 IP 首部读到的原始 TOS。
    """

    data: bytes
    original_tos: int
    forward_tos: int
    addr: tuple
    seq: int
    enqueue_ns: int
    wire_bytes: int  # 含 IP/UDP 首部的估算线路字节，用于出口节拍


class EgressQueue:
    def __init__(self, capacity: int, mark_threshold: int):
        capacity = int(capacity)
        mark_threshold = int(mark_threshold)
        if capacity < 1:
            raise ValueError("queue capacity must be >= 1")
        if not (1 <= mark_threshold <= capacity):
            raise ValueError("mark_threshold must be within [1, capacity]")
        self.capacity = capacity
        self.mark_threshold = mark_threshold

        self._q: deque[QueuedPacket] = deque()
        self._cond = threading.Condition()

        # —— 计数器（全部在 _cond 保护下更新，快照也加锁）——
        self.arrivals = 0          # 到达出口队列的报文总数
        self.dropped = 0           # 队列满，新到报文被丢
        self.marked = 0            # 越过标记线且 ECT，被打成 CE
        self.ect_arrivals = 0      # 到达的 ECT 报文数
        self.non_ect_arrivals = 0  # 到达的非 ECT 报文数
        self.forwarded = 0         # 已转发给接收端
        self.ce_forwarded = 0      # 转发时 TOS 为 CE 的报文数
        self.max_depth = 0         # 观测到的最大队列长度

    # ------------------------------------------------------------------
    # 入队 / 丢弃 / 标记
    # ------------------------------------------------------------------
    def admit(self, data: bytes, tos: int, addr: tuple, seq: int,
              now_ns: int, wire_bytes: int) -> Optional[QueuedPacket]:
        """处理一个新到报文。

        返回入队的 :class:`QueuedPacket`；若因队列满被丢弃则返回 None。
        """
        with self._cond:
            self.arrivals += 1

            # 规则 1：队列满 -> 丢新到的包
            if len(self._q) >= self.capacity:
                self.dropped += 1
                return None

            # 规则 2：识别 ECN 能力
            ect = is_ecn_capable(tos)
            if ect:
                self.ect_arrivals += 1
            else:
                self.non_ect_arrivals += 1

            # 规则 3：到达标记线且支持 ECN -> 打 CE；否则原样
            forward_tos = tos
            if len(self._q) >= self.mark_threshold and ect:
                forward_tos = mark_congestion_experienced(tos)
                self.marked += 1

            item = QueuedPacket(
                data=data,
                original_tos=tos,
                forward_tos=forward_tos,
                addr=addr,
                seq=seq,
                enqueue_ns=now_ns,
                wire_bytes=wire_bytes,
            )
            self._q.append(item)
            depth = len(self._q)
            if depth > self.max_depth:
                self.max_depth = depth
            self._cond.notify()
            return item

    # ------------------------------------------------------------------
    # 出队（出口转发线程使用）
    # ------------------------------------------------------------------
    def pop(self, timeout: float = 0.2) -> Optional[QueuedPacket]:
        """阻塞取出队首报文；超时或队列关闭返回 None。"""
        with self._cond:
            if not self._q:
                self._cond.wait(timeout=timeout)
            if not self._q:
                return None
            return self._q.popleft()

    def note_forwarded(self, item: QueuedPacket) -> None:
        with self._cond:
            self.forwarded += 1
            if (item.forward_tos & 0x03) == 0x03:
                self.ce_forwarded += 1

    def notify_all(self) -> None:
        with self._cond:
            self._cond.notify_all()

    # ------------------------------------------------------------------
    # 观测
    # ------------------------------------------------------------------
    def qlen(self) -> int:
        with self._cond:
            return len(self._q)

    def snapshot(self) -> dict:
        with self._cond:
            return {
                "capacity": self.capacity,
                "mark_threshold": self.mark_threshold,
                "qlen": len(self._q),
                "max_depth": self.max_depth,
                "arrivals": self.arrivals,
                "dropped": self.dropped,
                "marked": self.marked,
                "ect_arrivals": self.ect_arrivals,
                "non_ect_arrivals": self.non_ect_arrivals,
                "forwarded": self.forwarded,
                "ce_forwarded": self.ce_forwarded,
                "remaining": len(self._q),
            }
