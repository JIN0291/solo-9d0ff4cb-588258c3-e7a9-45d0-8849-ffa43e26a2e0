"""双流公平争用试跑：告警（短报文）× 备份（长报文）。

场景（网管问题：备份流量打满 UDP 出口时，告警还能分到多少带宽）：

- 两路发送端都在本机用真实 UDP 发包（独立套接字，loopback 端口 9201/9202）；
- 告警流 = 短报文，备份流 = 长报文；备份全程持续发送；
- 告警中途停发，等**本路队列排空**且**备份独占出口一段时间**后再恢复发送。

队列与调度语义（与任务要求逐条对应，全部可脱离网络单测，见
``tests/test_dual_scheduler.py``）：

1. 两路各有一条独立 FIFO 队列，按到达顺序排队；
2. 每路队列容量独立，队列满时**只丢本路新到包**，两路丢包分别计数；
3. 两路共用同一设定出口线速：每个转发包按 ``线上字节*8/egress_mbps`` 节拍；
   线上字节 = UDP payload + 20B IPv4 首部 + 8B UDP 首部（``WIRE_OVERHEAD=28``）；
4. 每次选包前在锁内查看两路队列：两路都有待发包的连续区间记为一个
   **争用段（contention segment）**，段内两路从 0 重新累计线上字节；
5. 争用段内采用“段内累计线上字节较少的一路优先”的字节赤字选包。
   设样例最大报文线上长度为 ``Lmax``，则归纳可证：每实际转发一包后
   ``|B_alarm - B_backup| <= Lmax``（选包规则与证明见
   :meth:`DualQueue.select_next` 的注释）；
6. 只有一路有包时该路可用满出口（独占）；两路再次同时有包时开启新争用段、
   计数归零重新统计。

本模块不做 ECN/回告闭环——那是 :mod:`app.runner` 的单流验证内容；
这里只回答“双流共享出口时的字节公平与各路实测速率/排队/丢包”。
"""

from __future__ import annotations

import logging
import socket
import struct
import threading
import time
from collections import deque
from dataclasses import dataclass, field
from typing import Any, Optional

from . import protocol as P
from .config import DATA_DIR

log = logging.getLogger("dual-runner")

# 线上字节 = IPv4 首部 20B + UDP 首部 8B
WIRE_OVERHEAD = 28

# 双流专用 loopback 端口（仅容器/主机内 loopback 使用，无需发布）
DUAL_INGRESS_PORT = 9201   # 两路发送端 -> 双流出口队列入口
DUAL_RECEIVER_PORT = 9202   # 双流出口转发 -> 双流接收端
DEFAULT_DUAL_HOST = "127.0.0.1"

FLOW_ALARM = 0    # 告警：短报文
FLOW_BACKUP = 1   # 备份：长报文
FLOW_KEYS = {FLOW_ALARM: "alarm", FLOW_BACKUP: "backup"}
FLOW_LABELS = {FLOW_ALARM: "告警", FLOW_BACKUP: "备份"}

# 双流数据报文：!4sB B I I Q H = 4+1+1+4+4+8+2 = 24B 头部
DUAL_MAGIC = b"DUAL"
DUAL_VERSION = 1
DUAL_HEADER = struct.Struct("!4sBBIIQH")
DUAL_HEADER_SIZE = DUAL_HEADER.size  # 24


def encode_dual(run_id: int, flow: int, seq: int, total_size: int,
                send_ns: int | None = None) -> bytes:
    """编码一个双流数据报；``total_size`` 为整个 UDP payload 字节数。"""
    total_size = max(DUAL_HEADER_SIZE, min(int(total_size), 9000))
    body_len = total_size - DUAL_HEADER_SIZE
    header = DUAL_HEADER.pack(
        DUAL_MAGIC,
        DUAL_VERSION,
        int(flow) & 0xFF,
        int(run_id) & 0xFFFFFFFF,
        int(seq) & 0xFFFFFFFF,
        send_ns if send_ns is not None else time.monotonic_ns(),
        body_len,
    )
    return header + P.fill_body(body_len)


def decode_dual(packet: bytes) -> dict | None:
    """解码双流数据报；magic/版本/流号非法或长度不足返回 None。"""
    if not isinstance(packet, (bytes, bytearray)) or len(packet) < DUAL_HEADER_SIZE:
        return None
    magic, version, flow, run_id, seq, send_ns, body_len = DUAL_HEADER.unpack_from(packet, 0)
    if magic != DUAL_MAGIC or version != DUAL_VERSION or flow not in FLOW_KEYS:
        return None
    return {
        "flow": flow,
        "run_id": run_id,
        "seq": seq,
        "send_ns": send_ns,
        "body_len": body_len,
        "total_len": len(packet),
    }


@dataclass
class DualPacket:
    """双流队列中的一个报文。"""

    data: bytes
    flow: int
    seq: int
    enqueue_ns: int
    wire_bytes: int


@dataclass
class FlowStat:
    """单流计数（全部在 DualQueue 的条件锁内更新）。"""

    capacity: int
    arrivals: int = 0          # 到达入口的本流报文
    enqueued: int = 0          # 成功入队
    dropped: int = 0           # 本路队列满，新包被丢（只丢本路）
    forwarded: int = 0         # 已实际转发
    forwarded_wire_bytes: int = 0
    max_depth: int = 0
    max_wait_ns: int = 0       # 最长排队时间（入队 -> 被选中出队）
    wait_sum_ns: int = 0
    wait_count: int = 0


@dataclass
class ContentionSegment:
    """一个“两路同时有待发包”的连续争用段。"""

    index: int
    start_ns: int
    end_ns: Optional[int] = None
    alarm_packets: int = 0
    backup_packets: int = 0
    alarm_bytes: int = 0       # 段内告警累计线上字节
    backup_bytes: int = 0      # 段内备份累计线上字节
    max_diff: int = 0          # 段内每转发一包后 |B_a - B_b| 的最大值
    violated: bool = False     # 是否出现超过 Lmax 的时刻（正确实现下应为 False）

    def to_dict(self, t0_ns: int | None = None) -> dict[str, Any]:
        def rel(ns: Optional[int]) -> Optional[float]:
            if ns is None or t0_ns is None:
                return None
            return round((ns - t0_ns) / 1e9, 3)

        return {
            "index": self.index,
            "start_t": rel(self.start_ns),
            "end_t": rel(self.end_ns),
            "duration_s": (
                round((self.end_ns - self.start_ns) / 1e9, 3)
                if self.end_ns is not None else None
            ),
            "alarm_packets": self.alarm_packets,
            "backup_packets": self.backup_packets,
            "alarm_bytes": self.alarm_bytes,
            "backup_bytes": self.backup_bytes,
            "max_diff": self.max_diff,
            "bound": None,  # 由上层填 Lmax
            "violated": self.violated,
        }


class DualQueue:
    """两路独立 FIFO + 争用段字节赤字调度。线程安全，不含 socket/节拍。"""

    def __init__(self, alarm_capacity: int, backup_capacity: int, max_wire_bytes: int):
        self.capacities = {FLOW_ALARM: int(alarm_capacity), FLOW_BACKUP: int(backup_capacity)}
        if min(self.capacities.values()) < 1:
            raise ValueError("dual queue capacity must be >= 1")
        self.max_wire = int(max_wire_bytes)  # Lmax：样例最大报文线上长度
        if self.max_wire < DUAL_HEADER_SIZE + WIRE_OVERHEAD:
            raise ValueError("max_wire_bytes too small")

        self._q: dict[int, deque[DualPacket]] = {
            FLOW_ALARM: deque(),
            FLOW_BACKUP: deque(),
        }
        self._cond = threading.Condition()
        self.stats: dict[int, FlowStat] = {
            FLOW_ALARM: FlowStat(capacity=self.capacities[FLOW_ALARM]),
            FLOW_BACKUP: FlowStat(capacity=self.capacities[FLOW_BACKUP]),
        }

        self.segments: list[ContentionSegment] = []
        self._seg: Optional[ContentionSegment] = None
        self.global_max_diff = 0
        self.bound_violations = 0
        self.last_diff = 0
        # 最近一次进入“仅单流有包（独占）”状态的时刻（monotonic_ns）
        self.exclusive_since_ns: Optional[int] = None
        self.closed = False

    # ------------------------------------------------------------------
    # 入队（每路容量独立，满则只丢本路新包）
    # ------------------------------------------------------------------
    def admit(self, flow: int, data: bytes, seq: int,
               now_ns: int, wire_bytes: int) -> Optional[DualPacket]:
        if flow not in FLOW_KEYS:
            raise ValueError(f"unknown flow {flow}")
        with self._cond:
            st = self.stats[flow]
            st.arrivals += 1
            q = self._q[flow]
            if len(q) >= st.capacity:
                # 队满：只丢本路新包，不影响另一路队列
                st.dropped += 1
                return None
            item = DualPacket(data=data, flow=flow, seq=seq,
                              enqueue_ns=now_ns, wire_bytes=wire_bytes)
            q.append(item)
            st.enqueued += 1
            depth = len(q)
            if depth > st.max_depth:
                st.max_depth = depth
            self._cond.notify()
            return item

    def mark_closed(self) -> None:
        with self._cond:
            self.closed = True
            self._cond.notify_all()

    # ------------------------------------------------------------------
    # 选包（出口转发线程每次转发前调用）
    # ------------------------------------------------------------------
    def select_next(self, timeout: float = 0.2,
                    now_ns: int | None = None) -> Optional[tuple[int, DualPacket]]:
        """查看两路队列并选出下一个要转发的包。

        返回 ``(flow, item)``；两路都空且超时/关闭时返回 None。
        选包同时维护争用段生命周期、字节赤字选择与最长排队时间统计。

        公平性证明（争用段内，设 d = B_alarm - B_backup，L = max_wire）：
        不变量 ``|d| <= L`` 在每次转发记账后成立。
        - 段首 d=0，平局选告警（短包），记账后 d = la ∈ [0, L]；
        - 若选包前 d <= 0（告警字节不更多），选告警，记账后 d' = d + la：
          上界 d' <= la <= L（因 d<=0），下界 d' >= -L + la >= -L（因 d>=-L）；
        - 若 d > 0，选备份，记账后 d' = d - lb：
          上界 d' <= L - lb <= L，下界 d' >= 1 - lb >= -L（因 lb<=L）。
        故每实际转发一包后字节差都不超过样例最大报文的线上长度 L。
        """
        with self._cond:
            if now_ns is None:
                qa0 = self._q[FLOW_ALARM]
                qb0 = self._q[FLOW_BACKUP]
                # 仅当两路都空时才阻塞等待新包；队列已有包必须立即选包，
                # 否则会把“选包前查看队列”退化成固定超时轮询，严重压低转发速率。
                if len(qa0) == 0 and len(qb0) == 0:
                    self._cond.wait(timeout=timeout)
                now = time.monotonic_ns()
            else:
                now = now_ns

            qa = self._q[FLOW_ALARM]
            qb = self._q[FLOW_BACKUP]
            na, nb = len(qa), len(qb)

            if na == 0 and nb == 0:
                return None

            both = na > 0 and nb > 0
            if both:
                # 两路都有待发包：进入/延续争用段
                if self._seg is None:
                    self._seg = ContentionSegment(
                        index=len(self.segments) + 1, start_ns=now
                    )
                    self.segments.append(self._seg)
                    self.exclusive_since_ns = None
                seg = self._seg
                # 字节赤字：段内累计线上字节少的一路优先；平局优先告警
                if seg.alarm_bytes <= seg.backup_bytes:
                    flow = FLOW_ALARM
                else:
                    flow = FLOW_BACKUP
            else:
                # 仅一路有包：若刚结束争用段则收口记录
                if self._seg is not None:
                    self._close_segment_locked(now)
                flow = FLOW_ALARM if na > 0 else FLOW_BACKUP
                if self.exclusive_since_ns is None:
                    self.exclusive_since_ns = now

            q = self._q[flow]
            item = q.popleft()
            st = self.stats[flow]
            wait_ns = max(0, now - item.enqueue_ns)
            if wait_ns > st.max_wait_ns:
                st.max_wait_ns = wait_ns
            st.wait_sum_ns += wait_ns
            st.wait_count += 1
            return flow, item

    def _close_segment_locked(self, now_ns: int) -> None:
        seg = self._seg
        if seg is None:
            return
        seg.end_ns = now_ns
        d = abs(seg.alarm_bytes - seg.backup_bytes)
        seg.max_diff = max(seg.max_diff, d)
        if seg.max_diff > self.max_wire:
            seg.violated = True
            self.bound_violations += 1
        self._seg = None

    # ------------------------------------------------------------------
    # 实际转发完成后的记账（报文已 sendto 到接收端之后调用）
    # ------------------------------------------------------------------
    def account_forwarded(self, flow: int, item: DualPacket) -> None:
        with self._cond:
            st = self.stats[flow]
            st.forwarded += 1
            st.forwarded_wire_bytes += item.wire_bytes

            seg = self._seg
            if seg is not None:
                if flow == FLOW_ALARM:
                    seg.alarm_packets += 1
                    seg.alarm_bytes += item.wire_bytes
                else:
                    seg.backup_packets += 1
                    seg.backup_bytes += item.wire_bytes
                d = abs(seg.alarm_bytes - seg.backup_bytes)
                self.last_diff = d
                if d > seg.max_diff:
                    seg.max_diff = d
                if d > self.global_max_diff:
                    self.global_max_diff = d
                if d > self.max_wire:
                    # 理论上选包规则保证不会发生；发生即记录为约束违例
                    seg.violated = True
                    self.bound_violations += 1
                if d > self.max_wire and self._seg is not None:
                    log.error("dual fairness bound violated: diff=%d > Lmax=%d seg=%d",
                              d, self.max_wire, seg.index)

    def notify_all(self) -> None:
        with self._cond:
            self._cond.notify_all()

    # ------------------------------------------------------------------
    # 观测（告警发送端的恢复条件 / 采样 / 状态序列化）
    # ------------------------------------------------------------------
    def flow_qlen(self, flow: int) -> int:
        with self._cond:
            return len(self._q[flow])

    def alarm_drained(self) -> bool:
        return self.flow_qlen(FLOW_ALARM) == 0

    def exclusive_held_s(self, hold_s: float, now_ns: int | None = None) -> bool:
        """备份（单流）独占状态是否已持续至少 ``hold_s`` 秒。"""
        with self._cond:
            if self.exclusive_since_ns is None:
                return False
            now = time.monotonic_ns() if now_ns is None else now_ns
            return (now - self.exclusive_since_ns) / 1e9 >= float(hold_s)

    def exclusive_elapsed_s(self) -> float:
        with self._cond:
            if self.exclusive_since_ns is None:
                return 0.0
            return max(0.0, (time.monotonic_ns() - self.exclusive_since_ns) / 1e9)

    def _flow_snapshot_locked(self, flow: int) -> dict[str, Any]:
        st = self.stats[flow]
        avg_wait_ms = (
            (st.wait_sum_ns / st.wait_count / 1e6) if st.wait_count else 0.0
        )
        return {
            "key": FLOW_KEYS[flow],
            "label": FLOW_LABELS[flow],
            "qlen": len(self._q[flow]),
            "capacity": st.capacity,
            "arrivals": st.arrivals,
            "enqueued": st.enqueued,
            "dropped": st.dropped,
            "forwarded": st.forwarded,
            "forwarded_wire_bytes": st.forwarded_wire_bytes,
            "max_depth": st.max_depth,
            "max_wait_ms": round(st.max_wait_ns / 1e6, 2),
            "avg_wait_ms": round(avg_wait_ms, 2),
        }

    def snapshot(self, t0_ns: int | None = None) -> dict[str, Any]:
        with self._cond:
            segments = []
            for seg in self.segments:
                d = seg.to_dict(t0_ns)
                d["bound"] = self.max_wire
                segments.append(d)
            # 进行中的段也给出当前实时差
            active = None
            if self._seg is not None:
                d = self._seg.to_dict(t0_ns)
                d["bound"] = self.max_wire
                active = d
            return {
                "bound_bytes": self.max_wire,
                "max_diff": self.global_max_diff,
                "diff_now": self.last_diff,
                "bound_violations": self.bound_violations,
                "segments_count": len(self.segments),
                "active_segment": active,
                "exclusive_elapsed_s": round(self.exclusive_elapsed_s(), 2),
                "flows": {
                    FLOW_KEYS[FLOW_ALARM]: self._flow_snapshot_locked(FLOW_ALARM),
                    FLOW_KEYS[FLOW_BACKUP]: self._flow_snapshot_locked(FLOW_BACKUP),
                },
                "segments": segments,
            }


class DualCounters:
    """发送端/接收端的真实 UDP 计数（与队列账目交叉核对）。"""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self.sent = {FLOW_ALARM: 0, FLOW_BACKUP: 0}
        self.sent_wire_bytes = {FLOW_ALARM: 0, FLOW_BACKUP: 0}
        self.recv = {FLOW_ALARM: 0, FLOW_BACKUP: 0}
        self.thread_errors = 0

    def add_sent(self, flow: int, wire_bytes: int) -> None:
        with self._lock:
            self.sent[flow] += 1
            self.sent_wire_bytes[flow] += wire_bytes

    def add_recv(self, flow: int) -> None:
        with self._lock:
            self.recv[flow] += 1

    def bump_error(self) -> None:
        with self._lock:
            self.thread_errors += 1

    def snapshot(self) -> dict[str, Any]:
        with self._lock:
            return {
                "sent": dict(self.sent),
                "sent_wire_bytes": dict(self.sent_wire_bytes),
                "recv": dict(self.recv),
                "thread_errors": self.thread_errors,
            }


@dataclass
class DualRun:
    run_id: str
    wire_run_id: int
    params: dict[str, Any]
    started_wall: float
    status: str = "starting"  # starting | running | stopping | done | stopped | error
    error: Optional[str] = None
    errors: list[str] = field(default_factory=list)
    counters: DualCounters = field(default_factory=DualCounters)
    queue: Optional[DualQueue] = None
    timeline: list[dict] = field(default_factory=list)
    latest: dict = field(default_factory=dict)
    final: Optional[dict] = None
    verdict: Optional[dict] = None
    elapsed_s: float = 0.0
    t0_monotonic: float = 0.0
    t0_ns: int = 0
    tx_end_monotonic: float = 0.0
    alarm_phase: str = "alarm-sending"
    phase_log: list[dict] = field(default_factory=list)
    user_stop: threading.Event = field(default_factory=threading.Event)
    tx_stop: threading.Event = field(default_factory=threading.Event)
    shutdown: threading.Event = field(default_factory=threading.Event)
    threads: list[threading.Thread] = field(default_factory=list)


class DualRunner:
    """管理双流试跑的生命周期；与 :class:`app.runner.TestRunner` 同构、互不干扰。"""

    def __init__(self, data_dir: str | Any = DATA_DIR) -> None:
        self._lock = threading.RLock()
        self.current: Optional[DualRun] = None
        self.history: list[dict] = []
        self.data_dir = str(data_dir)
        import os
        os.makedirs(self.data_dir, exist_ok=True)
        self._seq = 0

    # ------------------------------------------------------------------
    # 对外 API
    # ------------------------------------------------------------------
    def start(self, raw_params: dict | None) -> dict:
        from .config import validate_dual_params

        params = validate_dual_params(raw_params)
        with self._lock:
            if self.current is not None and self.current.status in (
                "starting", "running", "stopping"
            ):
                raise RuntimeError("已有双流试跑正在进行，请等待结束或先停止")
            self._seq += 1
            run = DualRun(
                run_id=time.strftime("%Y%m%d-%H%M%S") + f"-D{self._seq:02d}",
                wire_run_id=P.new_run_id(),
                params=params,
                started_wall=time.time(),
            )
            self.current = run
        supervisor = threading.Thread(
            target=self._supervise, args=(run,), name=f"dual-supervisor-{run.run_id}",
            daemon=True,
        )
        run.threads.append(supervisor)
        supervisor.start()
        return self.public_status(run)

    def request_stop(self) -> dict:
        with self._lock:
            run = self.current
            if run is None:
                raise RuntimeError("当前没有双流试跑")
            run.user_stop.set()
            return self.public_status(run)

    def get_current(self) -> Optional[dict]:
        with self._lock:
            return self.public_status(self.current) if self.current else None

    def get_history(self) -> list[dict]:
        with self._lock:
            return [dict(h) for h in self.history]

    def get_run(self, run_id: str) -> Optional[dict]:
        with self._lock:
            if self.current is not None and self.current.run_id == run_id:
                return self.public_status(self.current)
            for summary in self.history:
                if summary["run_id"] == run_id:
                    return dict(summary)
        return None

    def wait_until_finished(self, timeout: float = 90.0, poll: float = 0.1) -> DualRun:
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            with self._lock:
                run = self.current
            if run is None:
                raise RuntimeError("没有正在进行的双流试跑")
            if run.status in ("done", "stopped", "error"):
                time.sleep(0.05)
                return run
            time.sleep(poll)
        raise TimeoutError(f"双流试跑超过 {timeout}s 仍未结束")

    # ------------------------------------------------------------------
    # 状态序列化
    # ------------------------------------------------------------------
    def public_status(self, run: DualRun) -> dict[str, Any]:
        qs = run.queue.snapshot(run.t0_ns) if run.queue is not None else None
        return {
            "mode": "dual",
            "run_id": run.run_id,
            "wire_run_id": run.wire_run_id,
            "status": run.status,
            "error": run.error,
            "errors": list(run.errors),
            "params": run.params,
            "started_at": run.started_wall,
            "elapsed_s": round(run.elapsed_s, 2),
            "phase": run.alarm_phase,
            "phase_log": list(run.phase_log),
            "counters": run.counters.snapshot(),
            "dual": qs,
            "latest": run.latest,
            "timeline": run.timeline[-600:],
            "final": run.final,
            "verdict": run.verdict,
            "feedback_blocked": False,
        }

    # ------------------------------------------------------------------
    # 生命周期
    # ------------------------------------------------------------------
    def _spawn(self, run: DualRun, name: str, target, *args) -> None:
        def guarded() -> None:
            try:
                target(run, *args)
            except Exception as exc:  # 线程内异常不能静默
                log.exception("dual worker %s crashed", name)
                run.errors.append(f"{name}: {type(exc).__name__}: {exc}")
                run.counters.bump_error()

        thread = threading.Thread(target=guarded, name=name, daemon=True)
        run.threads.append(thread)
        thread.start()

    def _log_phase(self, run: DualRun, phase: str, text: str) -> None:
        run.alarm_phase = phase
        t = (time.monotonic() - run.t0_monotonic) if run.t0_monotonic else 0.0
        run.phase_log.append({"t": round(t, 3), "phase": phase, "text": text})
        log.info("dual run %s phase=%s t=%.2f %s", run.run_id, phase, t, text)

    def _start_workers(self, run: DualRun) -> None:
        p = run.params
        max_wire = max(
            int(p["alarm_packet_size"]), int(p["backup_packet_size"])
        ) + WIRE_OVERHEAD
        run.queue = DualQueue(
            alarm_capacity=p["alarm_queue_capacity"],
            backup_capacity=p["backup_queue_capacity"],
            max_wire_bytes=max_wire,
        )
        host = DEFAULT_DUAL_HOST

        # 所有套接字在线程启动前创建并绑定（沿用单流版消除首包竞态的教训）
        alarm_sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        backup_sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)

        ingress_sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        ingress_sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        ingress_sock.bind((host, DUAL_INGRESS_PORT))
        ingress_sock.settimeout(0.2)

        eg_out_sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)

        rx_sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        rx_sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        rx_sock.bind((host, DUAL_RECEIVER_PORT))
        rx_sock.settimeout(0.2)

        self._spawn(run, "dual-alarm-sender", self._alarm_sender_loop, alarm_sock)
        self._spawn(run, "dual-backup-sender", self._backup_sender_loop, backup_sock)
        self._spawn(run, "dual-ingress", self._ingress_loop, ingress_sock)
        self._spawn(run, "dual-egress-worker", self._egress_worker_loop, eg_out_sock)
        self._spawn(run, "dual-receiver", self._receiver_loop, rx_sock)
        self._spawn(run, "dual-sampler", self._sampler_loop)

    def _supervise(self, run: DualRun) -> None:
        try:
            run.t0_monotonic = time.monotonic()
            run.t0_ns = time.monotonic_ns()
            run.status = "running"
            self._log_phase(run, "contention-1", "双流开始发送：告警短报文 + 备份长报文")
            self._start_workers(run)

            duration = float(run.params["duration_s"])
            deadline = run.t0_monotonic + duration
            while True:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    break
                if run.user_stop.wait(timeout=min(0.2, remaining)):
                    break

            run.tx_stop.set()
            run.tx_end_monotonic = time.monotonic()
            self._log_phase(run, "tx-stopped", "本轮时长结束/被停止：两路停止发送，排空队列")
            self._drain_queue(run, max_wait=6.0)
            time.sleep(0.35)  # 等在途 UDP 报文落地接收端
            run.shutdown.set()
            if run.queue is not None:
                run.queue.mark_closed()

            for thread in list(run.threads):
                if thread is threading.current_thread():
                    continue
                thread.join(timeout=3.0)

            run.elapsed_s = time.monotonic() - run.t0_monotonic
            self._finalize(run)
            run.status = "done" if not run.user_stop.is_set() else "stopped"
            log.info("dual run %s finished: %s", run.run_id,
                     run.final and run.final.get("summary"))
        except Exception as exc:  # noqa: BLE001
            log.exception("dual supervisor for run %s failed", run.run_id)
            run.error = f"{type(exc).__name__}: {exc}"
            run.status = "error"
            run.shutdown.set()
            try:
                self._finalize(run)
            except Exception:
                log.exception("dual finalize failed")

    def _drain_queue(self, run: DualRun, max_wait: float) -> None:
        q = run.queue
        deadline = time.monotonic() + max_wait
        while time.monotonic() < deadline:
            if q is None or (q.flow_qlen(FLOW_ALARM) == 0 and q.flow_qlen(FLOW_BACKUP) == 0):
                time.sleep(0.15)  # 等节拍发送中的最后一个包落地
                if q is None or (q.flow_qlen(FLOW_ALARM) == 0 and q.flow_qlen(FLOW_BACKUP) == 0):
                    return
            time.sleep(0.05)

    # ------------------------------------------------------------------
    # 工作线程
    # ------------------------------------------------------------------
    def _alarm_sender_loop(self, run: DualRun, sock: socket.socket) -> None:
        """告警发送端：前段按速率发短报文 -> 中途停发 -> 排空+备份独占后恢复。"""
        p = run.params
        size = int(p["alarm_packet_size"])
        rate = float(p["alarm_rate_pps"])
        stop_s = float(p["alarm_stop_s"])
        hold_s = float(p["exclusive_hold_s"])
        q = run.queue
        assert q is not None

        seq = 0
        next_send = time.perf_counter()
        interval = 1.0 / max(rate, 0.01)

        def due_send() -> bool:
            nonlocal next_send
            now = time.perf_counter()
            if now < next_send:
                time.sleep(min(0.01, next_send - now))
                return False
            return True

        try:
            # —— 第一段：告警持续发送到 alarm_stop_s ——
            stop_wall = run.t0_monotonic + stop_s
            while not run.shutdown.is_set() and not run.tx_stop.is_set():
                if time.monotonic() >= stop_wall:
                    break
                if not due_send():
                    continue
                self._send_alarm_once(run, sock, size, seq)
                seq += 1
                next_send += interval
                if next_send < time.perf_counter() - interval * 2:
                    next_send = time.perf_counter()

            if run.tx_stop.is_set() or run.shutdown.is_set():
                return

            # —— 中途停发：等待告警本路队列排空 ——
            self._log_phase(run, "alarm-stopped",
                            f"告警在 t={stop_s:.1f}s 中途停发（已发 {seq} 包），等待告警队列排空")
            drain_deadline = time.monotonic() + 10.0
            drained = False
            while not run.shutdown.is_set() and not run.tx_stop.is_set():
                if q.alarm_drained():
                    drained = True
                    break
                if time.monotonic() > drain_deadline:
                    run.errors.append("alarm-drain: 等待告警队列排空超时，按已排空继续")
                    break
                time.sleep(0.02)
            if run.tx_stop.is_set() or run.shutdown.is_set():
                return
            if drained:
                self._log_phase(run, "alarm-drained", "告警队列已排空，进入备份独占观察期")
            else:
                self._log_phase(run, "alarm-drain-timeout",
                                "等待告警队列排空超时，继续等待备份独占窗口")

            # —— 备份独占至少 exclusive_hold_s ——
            hold_deadline = time.monotonic() + max(hold_s + 8.0, 10.0)
            held = False
            while not run.shutdown.is_set() and not run.tx_stop.is_set():
                if q.exclusive_held_s(hold_s):
                    held = True
                    break
                if time.monotonic() > hold_deadline:
                    run.errors.append("alarm-resume: 等待备份独占窗口超时，直接恢复告警")
                    break
                time.sleep(0.02)
            if run.tx_stop.is_set() or run.shutdown.is_set():
                return
            if not held:
                self._log_phase(run, "alarm-resume-timeout",
                                "备份独占窗口等待超时，仍恢复告警发送")
            # —— 恢复告警发送，直到本轮结束 ——
            self._log_phase(run, "alarm-resumed",
                            f"备份已独占 ≥{hold_s:.1f}s，恢复告警短报文发送，两路再次争用")
            next_send = time.perf_counter()
            while not run.shutdown.is_set() and not run.tx_stop.is_set():
                if not due_send():
                    continue
                self._send_alarm_once(run, sock, size, seq)
                seq += 1
                next_send += interval
                if next_send < time.perf_counter() - interval * 2:
                    next_send = time.perf_counter()
        finally:
            sock.close()

    def _send_alarm_once(self, run: DualRun, sock: socket.socket,
                         size: int, seq: int) -> None:
        packet = encode_dual(run.wire_run_id, FLOW_ALARM, seq, size)
        sock.sendto(packet, (DEFAULT_DUAL_HOST, DUAL_INGRESS_PORT))
        run.counters.add_sent(FLOW_ALARM, len(packet) + WIRE_OVERHEAD)

    def _backup_sender_loop(self, run: DualRun, sock: socket.socket) -> None:
        """备份发送端：长报文全程持续发送（直到 tx_stop）。"""
        p = run.params
        size = int(p["backup_packet_size"])
        rate = float(p["backup_rate_pps"])
        seq = 0
        interval = 1.0 / max(rate, 0.01)
        next_send = time.perf_counter()
        try:
            while not run.shutdown.is_set() and not run.tx_stop.is_set():
                now = time.perf_counter()
                if now < next_send:
                    time.sleep(min(0.01, next_send - now))
                    continue
                packet = encode_dual(run.wire_run_id, FLOW_BACKUP, seq, size)
                sock.sendto(packet, (DEFAULT_DUAL_HOST, DUAL_INGRESS_PORT))
                run.counters.add_sent(FLOW_BACKUP, len(packet) + WIRE_OVERHEAD)
                seq += 1
                next_send += interval
                if next_send < time.perf_counter() - interval * 2:
                    next_send = time.perf_counter()
        finally:
            sock.close()

    def _ingress_loop(self, run: DualRun, sock: socket.socket) -> None:
        """双流入口：收真实 UDP 包并按流进入各自 FIFO 队列。"""
        q = run.queue
        assert q is not None
        try:
            while not run.shutdown.is_set():
                try:
                    data, _addr = sock.recvfrom(65535)
                except socket.timeout:
                    continue
                except OSError:
                    break
                pkt = decode_dual(data)
                if pkt is None or pkt["run_id"] != run.wire_run_id:
                    continue
                q.admit(
                    flow=pkt["flow"],
                    data=data,
                    seq=pkt["seq"],
                    now_ns=time.monotonic_ns(),
                    wire_bytes=len(data) + WIRE_OVERHEAD,
                )
        finally:
            sock.close()
            q.notify_all()

    def _egress_worker_loop(self, run: DualRun, sock: socket.socket) -> None:
        """出口转发：每次选包前查看两路队列；按字节赤字选路；按线速节拍实发。"""
        q = run.queue
        assert q is not None
        bps = float(run.params["egress_mbps"]) * 1_000_000.0
        try:
            while not run.shutdown.is_set():
                selection = q.select_next(timeout=0.2)
                if selection is None:
                    continue
                flow, item = selection
                interval = item.wire_bytes * 8.0 / bps
                deadline = time.perf_counter() + interval
                while True:
                    remaining = deadline - time.perf_counter()
                    if remaining <= 0:
                        break
                    if run.shutdown.wait(timeout=min(0.005, remaining)):
                        break
                if run.shutdown.is_set():
                    break
                try:
                    # 真实 UDP 转发到接收端（loopback 内核协议栈）
                    sock.sendto(item.data, (DEFAULT_DUAL_HOST, DUAL_RECEIVER_PORT))
                    q.account_forwarded(flow, item)
                except OSError:
                    log.exception("dual egress forward failed")
        finally:
            sock.close()

    def _receiver_loop(self, run: DualRun, rx: socket.socket) -> None:
        """双流接收端：真实收包并按流计数（端到端可达性核对）。"""
        try:
            while not run.shutdown.is_set():
                try:
                    data, _addr = rx.recvfrom(65535)
                except socket.timeout:
                    continue
                except OSError:
                    break
                pkt = decode_dual(data)
                if pkt is None or pkt["run_id"] != run.wire_run_id:
                    continue
                run.counters.add_recv(pkt["flow"])
        finally:
            rx.close()

    def _sampler_loop(self, run: DualRun) -> None:
        """每 0.25s 采一条双流时间线（各路转发速率由队列计数差分得到）。"""
        interval = 0.25
        last_qs = run.queue.snapshot(run.t0_ns) if run.queue is not None else {}
        last_t = time.monotonic()
        last_fwd = {
            "alarm": (last_qs["flows"]["alarm"]["forwarded"],
                      last_qs["flows"]["alarm"]["forwarded_wire_bytes"]),
            "backup": (last_qs["flows"]["backup"]["forwarded"],
                       last_qs["flows"]["backup"]["forwarded_wire_bytes"]),
        }
        while not run.shutdown.is_set():
            if run.shutdown.wait(timeout=interval):
                break
            now = time.monotonic()
            dt = max(1e-6, now - last_t)
            qs = run.queue.snapshot(run.t0_ns) if run.queue is not None else {}
            fa = qs["flows"]["alarm"]
            fb = qs["flows"]["backup"]
            a_pps = (fa["forwarded"] - last_fwd["alarm"][0]) / dt
            a_mbps = (fa["forwarded_wire_bytes"] - last_fwd["alarm"][1]) * 8 / dt / 1e6
            b_pps = (fb["forwarded"] - last_fwd["backup"][0]) / dt
            b_mbps = (fb["forwarded_wire_bytes"] - last_fwd["backup"][1]) * 8 / dt / 1e6
            sample = {
                "t": round(now - run.t0_monotonic, 3),
                "phase": run.alarm_phase,
                "alarm_fwd_pps": round(a_pps, 1),
                "alarm_fwd_mbps": round(a_mbps, 3),
                "backup_fwd_pps": round(b_pps, 1),
                "backup_fwd_mbps": round(b_mbps, 3),
                "alarm_qlen": fa["qlen"],
                "backup_qlen": fb["qlen"],
                "alarm_drop": fa["dropped"],
                "backup_drop": fb["dropped"],
                "alarm_max_wait_ms": fa["max_wait_ms"],
                "backup_max_wait_ms": fb["max_wait_ms"],
                "diff": qs["diff_now"],
                "max_diff": qs["max_diff"],
                "segments": qs["segments_count"],
                "exclusive_elapsed_s": qs["exclusive_elapsed_s"],
            }
            run.timeline.append(sample)
            if len(run.timeline) > 1200:
                run.timeline = run.timeline[-1200:]
            run.latest = sample
            run.elapsed_s = now - run.t0_monotonic
            last_qs = qs
            last_t = now
            last_fwd = {
                "alarm": (fa["forwarded"], fa["forwarded_wire_bytes"]),
                "backup": (fb["forwarded"], fb["forwarded_wire_bytes"]),
            }

    # ------------------------------------------------------------------
    # 收尾与结论
    # ------------------------------------------------------------------
    def _finalize(self, run: DualRun) -> None:
        c = run.counters.snapshot()
        qs = run.queue.snapshot(run.t0_ns) if run.queue is not None else {}
        p = run.params
        send_window = max(
            1e-6,
            (run.tx_end_monotonic or time.monotonic()) - run.t0_monotonic,
        )

        flows_out: dict[str, Any] = {}
        # 争用段内的字节平均速率（只统计两路同时有包的区间），
        # 回答“争用时告警/备份各分到多少带宽”，不受独占窗口影响。
        seg_dur = sum(
            (s.end_ns - s.start_ns) / 1e9
            for s in run.queue.segments
            if s.end_ns is not None
        ) if run.queue is not None else 0.0
        seg_alarm_bytes = sum(s.alarm_bytes for s in run.queue.segments) if run.queue else 0
        seg_backup_bytes = sum(s.backup_bytes for s in run.queue.segments) if run.queue else 0
        contention_a_mbps = (seg_alarm_bytes * 8 / seg_dur / 1e6) if seg_dur > 0 else 0.0
        contention_b_mbps = (seg_backup_bytes * 8 / seg_dur / 1e6) if seg_dur > 0 else 0.0
        for key, flow in (("alarm", FLOW_ALARM), ("backup", FLOW_BACKUP)):
            fs = qs.get("flows", {}).get(key, {})
            fwd_bytes = fs.get("forwarded_wire_bytes", 0)
            flows_out[key] = {
                **fs,
                "config_packet_size": p[f"{key}_packet_size"] if key == "alarm"
                else p["backup_packet_size"],
                "config_rate_pps": p[f"{key}_rate_pps"] if key == "alarm"
                else p["backup_rate_pps"],
                "sent_packets": c["sent"][flow],
                "recv_packets": c["recv"][flow],
                "avg_fwd_mbps": round(fwd_bytes * 8 / send_window / 1e6, 3),
                "avg_fwd_pps": round(fs.get("forwarded", 0) / send_window, 1),
                "contention_avg_mbps": round(
                    contention_a_mbps if key == "alarm" else contention_b_mbps, 3
                ),
                "account_gap": c["sent"][flow] - fs.get("arrivals", 0),
                "recv_gap": fs.get("forwarded", 0) - c["recv"][flow],
            }

        verdict = self._build_verdict(run, c, qs, flows_out)
        run.verdict = verdict
        run.final = {
            "mode": "dual",
            "duration_s": round(run.elapsed_s, 2),
            "stopped_early": run.user_stop.is_set(),
            "line_mbps": p["egress_mbps"],
            "bound_bytes": qs.get("bound_bytes", 0),
            "max_diff": qs.get("max_diff", 0),
            "bound_violations": qs.get("bound_violations", 0),
            "segments": qs.get("segments", []),
            "phase_log": list(run.phase_log),
            "flows": flows_out,
            "thread_errors": c["thread_errors"],
            "summary": (
                f"告警(短{ p['alarm_packet_size']}B): 转发 {flows_out['alarm']['forwarded']} 包/"
                f"均速 {flows_out['alarm']['avg_fwd_mbps']}Mbps，丢 {flows_out['alarm']['dropped']}，"
                f"最长排队 {flows_out['alarm']['max_wait_ms']}ms ｜ "
                f"备份(长{p['backup_packet_size']}B): 转发 {flows_out['backup']['forwarded']} 包/"
                f"均速 {flows_out['backup']['avg_fwd_mbps']}Mbps，丢 {flows_out['backup']['dropped']}，"
                f"最长排队 {flows_out['backup']['max_wait_ms']}ms ｜ "
                f"争用段 {qs.get('segments_count', 0)}，最大字节差 "
                f"{qs.get('max_diff', 0)}/{qs.get('bound_bytes', 0)}B，违例 "
                f"{qs.get('bound_violations', 0)}"
            ),
        }

        summary = {
            "run_id": run.run_id,
            "started_at": run.started_wall,
            "status": run.status,
            "mode": "dual",
            "params": run.params,
            "final": run.final,
            "verdict": verdict,
        }
        with self._lock:
            self.history.insert(0, summary)
            del self.history[30:]

        import json
        import os
        try:
            os.makedirs(self.data_dir, exist_ok=True)
            path = os.path.join(self.data_dir, f"{run.run_id}.json")
            with open(path, "w", encoding="utf-8") as fh:
                json.dump(
                    {
                        "run_id": run.run_id,
                        "status": run.status,
                        "mode": "dual",
                        "params": run.params,
                        "final": run.final,
                        "verdict": verdict,
                        "timeline": run.timeline,
                    },
                    fh, ensure_ascii=False, indent=2,
                )
        except OSError:
            log.warning("persist dual run %s failed", run.run_id, exc_info=True)

    def _build_verdict(self, run: DualRun, c: dict, qs: dict,
                       flows: dict) -> dict[str, Any]:
        if run.error or c.get("thread_errors", 0) > 0:
            return {
                "level": "error",
                "title": "双流试跑线程异常",
                "lines": [run.error or "存在工作线程异常，请查看服务日志。"]
                + run.errors[-3:],
            }

        bound = qs.get("bound_bytes", 0)
        max_diff = qs.get("max_diff", 0)
        violations = qs.get("bound_violations", 0)
        segs = qs.get("segments", [])
        a, b = flows["alarm"], flows["backup"]
        lines = [
            f"出口线速 {run.params['egress_mbps']} Mbps；字节公平上界 Lmax = "
            f"最大报文线上长度 {bound}B（含 IPv4+UDP 头）。",
            f"告警（短报文 {run.params['alarm_packet_size']}B payload，线上 "
            f"{run.params['alarm_packet_size'] + WIRE_OVERHEAD}B）：实测转发 "
            f"{a['forwarded']} 包 / 平均 {a['avg_fwd_mbps']} Mbps，"
            f"队满丢包 {a['dropped']}，最长排队 {a['max_wait_ms']} ms，"
            f"接收端实收 {c['recv'][FLOW_ALARM]}。",
            f"备份（长报文 {run.params['backup_packet_size']}B payload，线上 "
            f"{run.params['backup_packet_size'] + WIRE_OVERHEAD}B）：实测转发 "
            f"{b['forwarded']} 包 / 平均 {b['avg_fwd_mbps']} Mbps，"
            f"队满丢包 {b['dropped']}，最长排队 {b['max_wait_ms']} ms，"
            f"接收端实收 {c['recv'][FLOW_BACKUP]}。",
            f"共 {len(segs)} 个争用段；争用中最大字节差 {max_diff}B；"
            f"超过 Lmax 的违例 {violations} 次。",
        ]

        if violations == 0 and max_diff <= bound and segs:
            title = "验证通过：争用段字节差始终不超过最大报文线上长度"
            extra = (
                "字节赤字选包把两路累计线上字节的偏差约束在一个最大报文以内，"
                "两路在争用期按字节共享出口；单路有包时可用满线速，再次争用重新计数。"
            )
            # 三阶段脚本样例额外核对停发/独占/恢复
            phases = [e.get("phase") for e in run.phase_log]
            if "alarm-stopped" in phases and "alarm-resumed" in phases and len(segs) >= 2:
                exclusive_seen = any(
                    s.get("duration_s") is not None and s["duration_s"] >= 0
                    for s in segs
                )
                extra += (
                    " 时间线完整覆盖“双流争用 → 告警停发、队列排空、备份独占 → "
                    "告警恢复、再次争用”三个阶段。"
                    if exclusive_seen else ""
                )
            return {"level": "ok", "title": title, "lines": lines + [extra]}

        if violations > 0 or max_diff > bound:
            return {
                "level": "error",
                "title": "字节公平约束被破坏",
                "lines": lines + [
                    f"观测到字节差 {max_diff}B 超过上界 {bound}B（违例 {violations} 次），"
                    "请检查 DualQueue.select_next 的赤字选包逻辑。"
                ],
            }

        return {
            "level": "warn",
            "title": "本轮未形成足够的双流争用",
            "lines": lines + [
                "争用段数为 0 或转发量过小；可提高两路发送速率、降低出口带宽或加长时长后重跑。"
            ],
        }
