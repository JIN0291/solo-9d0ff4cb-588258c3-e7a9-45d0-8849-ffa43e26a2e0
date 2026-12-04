"""试跑编排：在本机用真实 UDP socket 跑通完整 ECN 闭环。

拓扑（全部走 127.0.0.1 上的真实 UDP/IP 报文，ECN 位是真实 IP 首部位）::

    发端(Sender)                出口队列(EgressQueue 线程)         接收端(Receiver)
    速率控制环                  收包 -> 准入/标记/尾丢             收包 -> IP_TOS 读 ECN
    按回告降速  --UDP:9101-->  有界队列 + 标记线                   统计 CE
      ^                         按出口带宽节拍转发 --UDP:9102-->   每包回告
      |                                                              |
      +---------------- 回告 UDP:9103 <--- 回告屏蔽闸门 <-----------+

“本轮”指一次 Run：参数与计数器从零开始，发端速率回到配置初值；
发端速率只在控制周期里依据“本轮到目前为止收到的 CE 回告增量”调整，
收不到回告（被屏蔽）时速率严格不变。
"""

from __future__ import annotations

import json
import logging
import os
import socket
import threading
import time
from dataclasses import dataclass, field
from typing import Any, Optional

from . import protocol as P
from .config import DATA_DIR
from .ecn import (
    DEFAULT_BIND_HOST,
    EGRESS_LISTEN_PORT,
    FEEDBACK_LISTEN_PORT,
    RECEIVER_LISTEN_PORT,
    ECN_ECT0,
    enable_recv_tos,
    recv_udp_with_tos,
    send_udp_with_tos,
)
from .queue import EgressQueue

log = logging.getLogger("ecn-runner")

WIRE_OVERHEAD = 28  # 20B IPv4 首部 + 8B UDP 首部，用于出口节拍/带宽统计


class Counters:
    """跨线程共享的报文/回告计数（每个方法加锁）。"""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self.sent = 0
        self.sent_payload_bytes = 0
        self.sent_wire_bytes = 0
        self.recv = 0
        self.recv_ce = 0
        self.tos_dist = {0: 0, 1: 0, 2: 0, 3: 0}
        self.fb_sent = 0       # 接收端已发回告数
        self.fb_blocked = 0    # 回告被屏蔽闸门丢弃数
        self.fb_received = 0   # 发端回告口实收数
        self.fb_ce = 0         # 实收 CE 回告数
        self.reductions = 0    # 发端降速次数
        self.recoveries = 0    # 发端缓慢恢复次数
        self.thread_errors = 0

    def add_sent(self, payload_len: int, wire_len: int) -> None:
        with self._lock:
            self.sent += 1
            self.sent_payload_bytes += payload_len
            self.sent_wire_bytes += wire_len

    def add_recv(self, tos: int) -> None:
        ecn = tos & 0x03
        with self._lock:
            self.recv += 1
            self.tos_dist[ecn] = self.tos_dist.get(ecn, 0) + 1
            if ecn == 0x03:
                self.recv_ce += 1

    def add_feedback_sent(self) -> None:
        with self._lock:
            self.fb_sent += 1

    def add_feedback_blocked(self) -> None:
        with self._lock:
            self.fb_blocked += 1

    def add_feedback_recv(self, ce: bool) -> None:
        with self._lock:
            self.fb_received += 1
            if ce:
                self.fb_ce += 1

    def bump(self, name: str) -> None:
        with self._lock:
            setattr(self, name, getattr(self, name) + 1)

    def snapshot(self) -> dict[str, Any]:
        with self._lock:
            out = {}
            for key, value in self.__dict__.items():
                if key.startswith("_lock"):
                    continue
                out[key] = dict(value) if isinstance(value, dict) else value
            return out


@dataclass
class Run:
    run_id: str
    wire_run_id: int
    params: dict[str, Any]
    started_wall: float
    initial_pps: float
    target_pps: float
    status: str = "starting"  # starting | running | stopping | done | stopped | error
    error: Optional[str] = None
    errors: list[str] = field(default_factory=list)
    counters: Counters = field(default_factory=Counters)
    queue: Optional[EgressQueue] = None
    timeline: list[dict] = field(default_factory=list)
    latest: dict = field(default_factory=dict)
    final: Optional[dict] = None
    verdict: Optional[dict] = None
    elapsed_s: float = 0.0
    t0_monotonic: float = 0.0
    tx_end_monotonic: float = 0.0
    user_stop: threading.Event = field(default_factory=threading.Event)
    tx_stop: threading.Event = field(default_factory=threading.Event)
    shutdown: threading.Event = field(default_factory=threading.Event)
    feedback_blocked: threading.Event = field(default_factory=threading.Event)
    threads: list[threading.Thread] = field(default_factory=list)


class TestRunner:
    """管理同一时刻至多一个试跑；历史结果保留在内存并落盘 JSON。"""

    def __init__(self, data_dir: str | os.PathLike = DATA_DIR) -> None:
        self._lock = threading.RLock()
        self.current: Optional[Run] = None
        self.history: list[dict] = []
        self.data_dir = str(data_dir)
        os.makedirs(self.data_dir, exist_ok=True)
        self._seq = 0

    # ------------------------------------------------------------------
    # 对外 API（Flask 路由 / 自测脚本使用）
    # ------------------------------------------------------------------
    def start(self, raw_params: dict | None) -> dict:
        from .config import validate_params

        params = validate_params(raw_params)
        with self._lock:
            if self.current is not None and self.current.status in (
                "starting", "running", "stopping"
            ):
                raise RuntimeError("已有试跑正在进行，请等待结束或先停止")
            self._seq += 1
            run = Run(
                run_id=time.strftime("%Y%m%d-%H%M%S") + f"-{self._seq:02d}",
                wire_run_id=P.new_run_id(),
                params=params,
                started_wall=time.time(),
                initial_pps=float(params["rate_pps"]),
                target_pps=float(params["rate_pps"]),
            )
            if params["block_feedback"]:
                run.feedback_blocked.set()
            self.current = run

        supervisor = threading.Thread(
            target=self._supervise, args=(run,), name=f"supervisor-{run.run_id}", daemon=True
        )
        run.threads.append(supervisor)
        supervisor.start()
        return self.public_status(run)

    def request_stop(self) -> dict:
        with self._lock:
            run = self.current
            if run is None:
                raise RuntimeError("当前没有试跑")
            run.user_stop.set()
            return self.public_status(run)

    def set_feedback_blocked(self, blocked: bool) -> dict:
        """运行中实时屏蔽/恢复回告闸门（对应页面上的回告开关）。"""
        with self._lock:
            run = self.current
            if run is None:
                raise RuntimeError("当前没有试跑")
            if blocked:
                run.feedback_blocked.set()
            else:
                run.feedback_blocked.clear()
            return {"blocked": run.feedback_blocked.is_set()}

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

    def wait_until_finished(self, timeout: float = 60.0, poll: float = 0.1) -> Run:
        """供自测脚本使用：阻塞等待当前试跑结束，返回 Run 对象。"""
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            with self._lock:
                run = self.current
            if run is None:
                raise RuntimeError("没有正在进行的试跑")
            if run.status in ("done", "stopped", "error"):
                # 再等一小会儿让 final/history 落定
                time.sleep(0.05)
                return run
            time.sleep(poll)
        raise TimeoutError(f"试跑超过 {timeout}s 仍未结束")

    # ------------------------------------------------------------------
    # 状态序列化
    # ------------------------------------------------------------------
    def public_status(self, run: Run) -> dict[str, Any]:
        return {
            "run_id": run.run_id,
            "wire_run_id": run.wire_run_id,
            "status": run.status,
            "error": run.error,
            "errors": list(run.errors),
            "params": run.params,
            "started_at": run.started_wall,
            "elapsed_s": round(run.elapsed_s, 2),
            "initial_pps": run.initial_pps,
            "target_pps": round(run.target_pps, 2),
            "feedback_blocked": run.feedback_blocked.is_set(),
            "counters": run.counters.snapshot(),
            "queue": run.queue.snapshot() if run.queue is not None else None,
            "latest": run.latest,
            "timeline": run.timeline[-600:],
            "final": run.final,
            "verdict": run.verdict,
        }

    # ------------------------------------------------------------------
    # 生命周期监督
    # ------------------------------------------------------------------
    def _spawn(self, run: Run, name: str, target, *args) -> None:
        def guarded() -> None:
            try:
                target(run, *args)
            except Exception as exc:  # 线程内异常不能静默吞掉
                log.exception("worker thread %s crashed", name)
                run.errors.append(f"{name}: {type(exc).__name__}: {exc}")
                run.counters.bump("thread_errors")

        thread = threading.Thread(target=guarded, name=name, daemon=True)
        run.threads.append(thread)
        thread.start()

    def _start_workers(self, run: Run) -> None:
        run.queue = EgressQueue(
            capacity=run.params["queue_capacity"],
            mark_threshold=run.params["mark_threshold"],
        )
        host = DEFAULT_BIND_HOST

        # 所有 UDP 套接字在工作线程启动“之前”创建并绑定完成，
        # 消除“发端首包早于出口/接收 socket bind”导致的首个报文丢失竞态。
        sender_sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        # ECN 能力通过真实 IP_TOS 的 ECT(0) 位声明
        sender_sock.setsockopt(
            socket.IPPROTO_IP, socket.IP_TOS,
            ECN_ECT0 if run.params["ecn_enabled"] else 0,
        )

        fb_listen_sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        fb_listen_sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        fb_listen_sock.bind((host, FEEDBACK_LISTEN_PORT))
        fb_listen_sock.settimeout(0.2)

        eg_in_sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        eg_in_sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        enable_recv_tos(eg_in_sock)
        eg_in_sock.bind((host, EGRESS_LISTEN_PORT))
        eg_in_sock.settimeout(0.2)

        eg_out_sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)

        rx_sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        rx_sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        enable_recv_tos(rx_sock)
        rx_sock.bind((host, RECEIVER_LISTEN_PORT))
        rx_sock.settimeout(0.2)

        fb_tx_sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)

        self._spawn(run, "sender", self._sender_loop, sender_sock)
        self._spawn(run, "feedback-listener", self._feedback_listener_loop, fb_listen_sock)
        self._spawn(run, "egress-ingress", self._egress_ingress_loop, eg_in_sock)
        self._spawn(run, "egress-worker", self._egress_worker_loop, eg_out_sock)
        self._spawn(run, "receiver", self._receiver_loop, rx_sock, fb_tx_sock)
        self._spawn(run, "sampler", self._sampler_loop)

    def _supervise(self, run: Run) -> None:
        try:
            run.t0_monotonic = time.monotonic()
            run.status = "running"
            self._start_workers(run)

            duration = float(run.params["duration_s"])
            deadline = run.t0_monotonic + duration
            while True:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    break
                if run.user_stop.wait(timeout=min(0.2, remaining)):
                    break

            # 1) 停止发端；2) 排空出口队列；3) 等在途回告；4) 关停线程
            run.tx_stop.set()
            run.tx_end_monotonic = time.monotonic()
            self._drain_queue(run, max_wait=5.0)
            time.sleep(0.35)
            run.shutdown.set()

            for thread in list(run.threads):
                if thread is threading.current_thread():
                    continue
                thread.join(timeout=3.0)

            run.elapsed_s = time.monotonic() - run.t0_monotonic
            self._finalize(run)
            run.status = "done" if not run.user_stop.is_set() else "stopped"
            log.info("run %s finished: %s", run.run_id, run.final and run.final.get("summary"))
        except Exception as exc:
            log.exception("supervisor for run %s failed", run.run_id)
            run.error = f"{type(exc).__name__}: {exc}"
            run.status = "error"
            run.shutdown.set()
            try:
                self._finalize(run)
            except Exception:
                log.exception("finalize failed")

    def _drain_queue(self, run: Run, max_wait: float) -> None:
        q = run.queue
        deadline = time.monotonic() + max_wait
        while time.monotonic() < deadline:
            if q is None or q.qlen() == 0:
                time.sleep(0.15)  # 等正在节拍发送中的最后一个包落地
                if q is None or q.qlen() == 0:
                    return
            time.sleep(0.05)

    def _finalize(self, run: Run) -> None:
        c = run.counters.snapshot()
        qs = run.queue.snapshot() if run.queue is not None else {}
        # 末段速率只取“发端仍在发送”期间的最后 4 个采样（约最后 1s），
        # 排除时长结束/停止后排空阶段的 0 速率采样，避免把“停发”误算成“降速”。
        tail_end_t = (
            run.tx_end_monotonic - run.t0_monotonic
            if run.tx_end_monotonic and run.t0_monotonic
            else float(run.params["duration_s"])
        )
        active_samples = [s for s in run.timeline if s["t"] <= tail_end_t + 0.1]
        tail_window = active_samples[-6:] if active_samples else run.timeline[-6:]
        # 用中位数概括末段实际速率，避免宿主调度抖动造成的单个异常采样点
        # 把“未降速”误判成大幅降速。
        tail_rates = sorted(s["send_pps"] for s in tail_window)
        if tail_rates:
            mid = len(tail_rates) // 2
            if len(tail_rates) % 2:
                tail_pps = tail_rates[mid]
            else:
                tail_pps = (tail_rates[mid - 1] + tail_rates[mid]) / 2.0
        else:
            tail_pps = 0.0
        active_dt = max(1e-6, (run.tx_end_monotonic or time.monotonic()) - run.t0_monotonic)
        avg_pps = c["sent"] / active_dt
        slowdown = (1.0 - tail_pps / run.initial_pps) if run.initial_pps > 0 else 0.0

        verdict = self._build_verdict(run, c, qs, tail_pps, slowdown)
        run.verdict = verdict
        run.final = {
            "duration_s": round(run.elapsed_s, 2),
            "stopped_early": run.user_stop.is_set(),
            "sent": c["sent"],
            "avg_send_pps": round(avg_pps, 1),
            "tail_send_pps": round(tail_pps, 1),
            "initial_pps": run.initial_pps,
            "target_pps_final": round(run.target_pps, 1),
            "slowdown_ratio": round(max(0.0, slowdown), 3),
            "recv": c["recv"],
            "recv_ce": c["recv_ce"],
            "tos_dist": c["tos_dist"],
            "queue": qs,
            "fb_sent": c["fb_sent"],
            "fb_blocked": c["fb_blocked"],
            "fb_received": c["fb_received"],
            "fb_ce": c["fb_ce"],
            "reductions": c["reductions"],
            "recoveries": c["recoveries"],
            "thread_errors": c["thread_errors"],
            "summary": (
                f"标记 {qs.get('marked', 0)} / 丢包 {qs.get('dropped', 0)} / "
                f"回告实收 {c['fb_received']}（CE {c['fb_ce']}）/ "
                f"末段速率 {tail_pps:.0f}pps（初值 {run.initial_pps:.0f}）/ "
                f"降速 {c['reductions']} 次"
            ),
        }

        summary = {
            "run_id": run.run_id,
            "started_at": run.started_wall,
            "status": run.status,
            "params": run.params,
            "final": run.final,
            "verdict": verdict,
        }
        with self._lock:
            self.history.insert(0, summary)
            del self.history[30:]

        try:
            path = os.path.join(self.data_dir, f"{run.run_id}.json")
            with open(path, "w", encoding="utf-8") as fh:
                json.dump(
                    {
                        "run_id": run.run_id,
                        "status": run.status,
                        "params": run.params,
                        "final": run.final,
                        "verdict": verdict,
                        "timeline": run.timeline,
                    },
                    fh,
                    ensure_ascii=False,
                    indent=2,
                )
        except OSError:
            log.warning("persist run %s failed", run.run_id, exc_info=True)

    # ------------------------------------------------------------------
    # 结论判定（给页面横幅与自测报告用）
    # ------------------------------------------------------------------
    def _build_verdict(self, run, c: dict, qs: dict, tail_pps: float,
                       slowdown: float) -> dict:
        p = run.params
        marks = qs.get("marked", 0)
        drops = qs.get("dropped", 0)
        recv_ce = c["recv_ce"]
        fb = c["fb_received"]
        fb_ce = c["fb_ce"]
        reductions = c["reductions"]
        blocked = c["fb_blocked"] > 0 or p["block_feedback"]

        if run.error or c["thread_errors"] > 0:
            return {
                "level": "error",
                "title": "试跑线程异常",
                "lines": [run.error or "存在工作线程异常，请查看服务日志。"]
                + run.errors[-3:],
            }

        lines = [
            f"出口标记 CE：{marks} 个；队列尾丢：{drops} 个；"
            f"接收端实收 CE：{recv_ce} 个。",
            f"回告：接收端发出 {c['fb_sent']}，发端实收 {fb}"
            f"（其中 CE 回告 {fb_ce}），被屏蔽 {c['fb_blocked']}。",
            f"发端速率：初值 {run.initial_pps:.0f} pps → "
            f"末段约 {tail_pps:.0f} pps（变化 {slowdown * 100:.1f}%），"
            f"累计降速 {reductions} 次。",
        ]

        if not p["ecn_enabled"]:
            return {
                "level": "info",
                "title": "ECN 关闭对照：出口不会给非 ECT 包打标",
                "lines": lines + [
                    "发端未置 ECT，按队列策略即使越过标记线也不打 CE；"
                    + ("队列满后出现尾丢，符合预期。" if drops > 0 else "本次负载未把队列填满。")
                ],
            }

        if fb == 0 and (blocked or c["fb_blocked"] > 0):
            level = "warn" if marks > 0 else "info"
            title = "回告中断：标记无法驱动发端降速"
            extra = (
                "回告路径被屏蔽，发端本轮未收到任何回告，速率维持初值；"
                "这正是“屏蔽回告重跑”的对照结果——ECN 标记即使到达接收端，"
                "没有回告闭环也无法让发端降速。"
                if marks > 0
                else "回告被屏蔽且本次未产生标记。"
            )
            return {"level": level, "title": title, "lines": lines + [extra]}

        if marks > 0 and recv_ce > 0 and fb > 0 and reductions > 0 and slowdown >= 0.15:
            return {
                "level": "ok",
                "title": "验证通过：ECN 标记端到端到达，发端已按回告降速",
                "lines": lines
                + [
                    "出口在标记线处把 ECT 包改写为 CE，CE 随真实 UDP 报文到达接收端，"
                    "接收端持续回告，发端仅凭本轮回告多次降速，闭环成立。"
                ],
            }

        if marks > 0 and recv_ce == 0:
            return {
                "level": "error",
                "title": "异常：出口产生了 CE 标记，但接收端未读到 CE",
                "lines": lines + ["请检查 IP_TOS/IP_RECVTOS 与转发路径。"],
            }

        if marks > 0 and fb > 0 and (reductions == 0 or slowdown < 0.15):
            return {
                "level": "warn",
                "title": "标记与回告存在，但降速不明显",
                "lines": lines
                + ["可尝试提高发送速率、降低出口带宽或延长时长后重跑。"],
            }

        return {
            "level": "info",
            "title": "本次负载未触发队列标记线",
            "lines": lines
            + ["队列峰值未达到标记线（或负载低于出口带宽）；请选用“拥塞样例”。"],
        }

    # ------------------------------------------------------------------
    # 工作线程
    # ------------------------------------------------------------------
    def _sender_loop(self, run: Run, sock: socket.socket) -> None:
        """发端：按当前目标速率节拍发送；控制环只按实收回告增量降速。"""
        p = run.params
        dst = (DEFAULT_BIND_HOST, EGRESS_LISTEN_PORT)

        rate = float(p["rate_pps"])
        run.target_pps = rate
        ctrl_interval = float(p["control_interval_s"])
        decrease = float(p["decrease_factor"])
        recovery = float(p["recovery_factor"])
        min_rate = max(1.0, rate * 0.05)

        seq = 0
        next_send = time.perf_counter()
        next_ctrl = next_send + ctrl_interval
        last_fb = 0
        last_ce = 0
        clean_windows = 0

        try:
            while not run.shutdown.is_set() and not run.tx_stop.is_set():
                now = time.perf_counter()
                if now < next_send:
                    time.sleep(min(0.01, next_send - now))
                    continue

                # —— 速率控制环：仅依据本轮实收回告 ——
                if now >= next_ctrl:
                    c = run.counters.snapshot()
                    fb_delta = c["fb_received"] - last_fb
                    ce_delta = c["fb_ce"] - last_ce
                    last_fb = c["fb_received"]
                    last_ce = c["fb_ce"]
                    if ce_delta > 0:
                        # 收到 CE 回告（拥塞信号）-> 乘性降速
                        rate = max(min_rate, rate * decrease)
                        run.counters.bump("reductions")
                        clean_windows = 0
                    elif fb_delta > 0:
                        # 有回告但本周期无 CE -> 连续两个干净周期后缓慢恢复
                        clean_windows += 1
                        if clean_windows >= 2:
                            new_rate = min(run.initial_pps, rate * recovery)
                            if new_rate > rate + 1e-9:
                                rate = new_rate
                                run.counters.bump("recoveries")
                            clean_windows = 0
                    # fb_delta == 0：回告中断/缺失，速率保持不变（关键语义）
                    run.target_pps = rate
                    next_ctrl = now + ctrl_interval

                packet = P.encode_data(
                    run.wire_run_id, seq, p["ecn_enabled"], p["packet_size"]
                )
                sock.sendto(packet, dst)
                run.counters.add_sent(len(packet), len(packet) + WIRE_OVERHEAD)
                seq += 1

                interval = 1.0 / max(rate, 0.01)
                next_send += interval
                if next_send < time.perf_counter() - interval * 2:
                    next_send = time.perf_counter()  # 避免调度积压后的突发
        finally:
            sock.close()

    def _feedback_listener_loop(self, run: Run, sock: socket.socket) -> None:
        """发端回告口：接收接收端回告并计数（控制环读这些计数）。"""
        try:
            while not run.shutdown.is_set():
                try:
                    data, _addr = sock.recvfrom(65535)
                except socket.timeout:
                    continue
                except OSError:
                    break
                fb = P.decode_feedback(data)
                if fb is None or fb["run_id"] != run.wire_run_id:
                    continue  # 忽略上一轮残留/无关回告
                run.counters.add_feedback_recv(fb["ce"])
        finally:
            sock.close()

    def _egress_ingress_loop(self, run: Run, sock: socket.socket) -> None:
        """出口队列入口：收真实 UDP 包，读 TOS/ECN，做准入与标记决策。"""
        q = run.queue
        assert q is not None
        receiver_addr = (DEFAULT_BIND_HOST, RECEIVER_LISTEN_PORT)
        try:
            while not run.shutdown.is_set():
                try:
                    data, _addr, tos = recv_udp_with_tos(sock)
                except socket.timeout:
                    continue
                except OSError:
                    break
                pkt = P.decode_data(data)
                if pkt is None or pkt["run_id"] != run.wire_run_id:
                    continue
                q.admit(
                    data=data,
                    tos=tos,
                    addr=receiver_addr,
                    seq=pkt["seq"],
                    now_ns=time.monotonic_ns(),
                    wire_bytes=len(data) + WIRE_OVERHEAD,
                )
        finally:
            sock.close()
            q.notify_all()

    def _egress_worker_loop(self, run: Run, sock: socket.socket) -> None:
        """出口队列转发：按配置带宽节拍出队，逐包带 TOS（含 CE 改写）发出。"""
        q = run.queue
        assert q is not None
        bps = float(run.params["egress_mbps"]) * 1_000_000.0
        try:
            while not run.shutdown.is_set():
                item = q.pop(timeout=0.2)
                if item is None:
                    continue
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
                    # 用该包入队时决策的 TOS（ECT 原样 或 CE）发送真实 UDP
                    send_udp_with_tos(sock, item.data, item.addr, item.forward_tos)
                    q.note_forwarded(item)
                except OSError:
                    log.exception("egress forward failed")
        finally:
            sock.close()

    def _receiver_loop(self, run: Run, rx: socket.socket,
                        fb_sock: socket.socket) -> None:
        """接收端：读实收报文的 TOS/ECN，统计后每包回告；受屏蔽闸门控制。"""
        fb_addr = (DEFAULT_BIND_HOST, FEEDBACK_LISTEN_PORT)
        try:
            while not run.shutdown.is_set():
                try:
                    data, _addr, tos = recv_udp_with_tos(rx)
                except socket.timeout:
                    continue
                except OSError:
                    break
                pkt = P.decode_data(data)
                if pkt is None or pkt["run_id"] != run.wire_run_id:
                    continue

                # 关键观测点：从“实收报文”的 IP 首部读到的 ECN
                run.counters.add_recv(tos)

                feedback = P.encode_feedback(run.wire_run_id, pkt["seq"], tos)
                if run.feedback_blocked.is_set():
                    # 网页屏蔽回告：回告在接收端出口被丢弃，不进入 UDP
                    run.counters.add_feedback_blocked()
                    continue
                try:
                    fb_sock.sendto(feedback, fb_addr)
                    run.counters.add_feedback_sent()
                except OSError:
                    log.exception("feedback send failed")
        finally:
            rx.close()
            fb_sock.close()

    def _sampler_loop(self, run: Run) -> None:
        """每 0.25s 采一条时间线（瞬时速率由计数差分得到）。"""
        interval = 0.25
        last_c = run.counters.snapshot()
        last_t = time.monotonic()
        while not run.shutdown.is_set():
            if run.shutdown.wait(timeout=interval):
                break
            now = time.monotonic()
            dt = max(1e-6, now - last_t)
            c = run.counters.snapshot()
            qs = run.queue.snapshot() if run.queue is not None else {}
            sample = {
                "t": round(now - run.t0_monotonic, 3),
                "send_pps": round((c["sent"] - last_c["sent"]) / dt, 1),
                "send_mbps": round(
                    (c["sent_wire_bytes"] - last_c["sent_wire_bytes"]) * 8 / dt / 1e6, 3
                ),
                "recv_pps": round((c["recv"] - last_c["recv"]) / dt, 1),
                "fb_pps": round((c["fb_received"] - last_c["fb_received"]) / dt, 1),
                "target_pps": round(run.target_pps, 1),
                "qlen": qs.get("qlen", 0),
                "marks": qs.get("marked", 0),
                "drops": qs.get("dropped", 0),
                "arrivals": qs.get("arrivals", 0),
                "forwarded": qs.get("forwarded", 0),
                "sent": c["sent"],
                "recv": c["recv"],
                "recv_ce": c["recv_ce"],
                "fb": c["fb_received"],
                "fb_ce": c["fb_ce"],
                "fb_sent": c["fb_sent"],
                "fb_blocked": c["fb_blocked"],
                "reductions": c["reductions"],
            }
            run.timeline.append(sample)
            if len(run.timeline) > 1200:
                run.timeline = run.timeline[-1200:]
            run.latest = sample
            run.elapsed_s = now - run.t0_monotonic
            last_c = c
            last_t = now
