"""DualQueue 双流调度器单元测试：字节差上界不变量、每路 FIFO、
队满只丢本路、争用段生命周期与计数重置、协议编解码与参数校验。

这些测试不依赖网络/线程节拍；真实 UDP 端到端由 scripts/dual_selftest.py 覆盖。
"""

from __future__ import annotations

import random
import unittest

from app.config import DEFAULT_DUAL_PARAMS, load_dual_profiles, validate_dual_params
from app.dual import (
    DUAL_HEADER_SIZE,
    FLOW_ALARM,
    FLOW_BACKUP,
    WIRE_OVERHEAD,
    DualQueue,
    decode_dual,
    encode_dual,
)


def wire(payload: int) -> int:
    return payload + WIRE_OVERHEAD


def drive(q: DualQueue, max_steps: int = 100000):
    """反复 select+account 直到两路排空；返回每步后的 (flow, diff_after)。"""
    seen = []
    steps = 0
    while steps < max_steps:
        sel = q.select_next(timeout=0)
        if sel is None:
            break
        flow, item = sel
        q.account_forwarded(flow, item)
        snap = q.snapshot()
        seen.append((flow, snap["diff_now"], snap["max_diff"]))
        steps += 1
    return seen


class DualCodecTests(unittest.TestCase):
    def test_roundtrip(self):
        pkt = encode_dual(run_id=42, flow=FLOW_ALARM, seq=7, total_size=128)
        self.assertEqual(len(pkt), 128)
        d = decode_dual(pkt)
        self.assertIsNotNone(d)
        self.assertEqual(d["flow"], FLOW_ALARM)
        self.assertEqual(d["run_id"], 42)
        self.assertEqual(d["seq"], 7)
        self.assertEqual(d["total_len"], 128)
        self.assertEqual(d["body_len"], 128 - DUAL_HEADER_SIZE)

    def test_backup_flow_and_min_size(self):
        pkt = encode_dual(1, FLOW_BACKUP, 0, total_size=10)
        self.assertEqual(len(pkt), DUAL_HEADER_SIZE)  # 钳到最小头部
        self.assertEqual(decode_dual(pkt)["flow"], FLOW_BACKUP)

    def test_bad_packets_rejected(self):
        self.assertIsNone(decode_dual(b"XXXX" + b"\x01" * 40))
        self.assertIsNone(decode_dual(b"short"))
        bad_flow = bytearray(encode_dual(1, FLOW_ALARM, 0, 100))
        bad_flow[5] = 9  # flow 字段偏移：magic(4)+version(1) -> 第 6 字节
        self.assertIsNone(decode_dual(bytes(bad_flow)))


class FairnessInvariantTests(unittest.TestCase):
    def test_primary_sizes_never_exceed_lmax(self):
        """主样例尺寸：告警 100B payload(线上128)，备份 1400B(线上1428)。"""
        la, lb = wire(100), wire(1400)
        q = DualQueue(5000, 5000, max(la, lb))
        now = 1_000_000_000
        for i in range(2000):
            q.admit(FLOW_ALARM, b"a" * 100, i, now + i, la)
        for i in range(300):
            q.admit(FLOW_BACKUP, b"b" * 1400, i, now + i, lb)
        seen = drive(q)
        self.assertEqual(q.bound_violations, 0)
        self.assertLessEqual(q.global_max_diff, max(la, lb))
        for _flow, diff_now, max_diff in seen:
            self.assertLessEqual(diff_now, max(la, lb))
        # 段末两路字节应非常接近（赤字调度的结果）
        seg = q.segments[0]
        self.assertLessEqual(abs(seg.alarm_bytes - seg.backup_bytes), max(la, lb))

    def test_random_mixed_sizes_and_loads(self):
        rng = random.Random(20261204)
        for case in range(40):
            a_size = rng.choice([24, 64, 100, 128, 512, 1000])
            b_size = rng.choice([64, 512, 1000, 1400, 4000])
            la, lb = wire(a_size), wire(b_size)
            L = max(la, lb)
            a_n = rng.randint(1, 800)
            b_n = rng.randint(1, 200)
            cap_a = rng.randint(max(1, a_n // 3), a_n + 5)
            cap_b = rng.randint(max(1, b_n // 3), b_n + 5)
            q = DualQueue(cap_a, cap_b, L)
            now = 10**12 + case
            for i in range(a_n):
                q.admit(FLOW_ALARM, b"a" * a_size, i, now + i, la)
            for i in range(b_n):
                q.admit(FLOW_BACKUP, b"b" * b_size, i, now + i, lb)
            drive(q)
            self.assertEqual(q.bound_violations, 0, f"case {case} violated")
            self.assertLessEqual(q.global_max_diff, L, f"case {case} maxdiff")
            for seg in q.segments:
                self.assertFalse(seg.violated)
                self.assertLessEqual(seg.max_diff, L)

    def test_equal_packet_sizes_balances(self):
        q = DualQueue(1000, 1000, wire(512))
        for i in range(500):
            q.admit(FLOW_ALARM, b"a" * 512, i, 1, wire(512))
            q.admit(FLOW_BACKUP, b"b" * 512, i, 1, wire(512))
        drive(q)
        seg = q.segments[0]
        # 等长包且交替到达：两路转发包数差应极小（<=1 个包）
        self.assertLessEqual(abs(seg.alarm_packets - seg.backup_packets), 1)
        self.assertLessEqual(seg.max_diff, wire(512))


class FifoAndDropTests(unittest.TestCase):
    def test_per_flow_fifo_order(self):
        q = DualQueue(100, 100, 1428)
        for i in range(50):
            q.admit(FLOW_ALARM, b"a" * 100, i, 1000 + i, 128)
        for i in range(30):
            q.admit(FLOW_BACKUP, b"b" * 1400, i, 2000 + i, 1428)
        order = {FLOW_ALARM: [], FLOW_BACKUP: []}
        while True:
            sel = q.select_next(timeout=0)
            if sel is None:
                break
            flow, item = sel
            order[flow].append(item.seq)
            q.account_forwarded(flow, item)
        self.assertEqual(order[FLOW_ALARM], list(range(50)))
        self.assertEqual(order[FLOW_BACKUP], list(range(30)))

    def test_full_queue_drops_only_own_flow(self):
        q = DualQueue(3, 2, 200)
        for i in range(6):
            r = q.admit(FLOW_ALARM, b"a" * 100, i, i, 128)
            if i < 3:
                self.assertIsNotNone(r)
            else:
                self.assertIsNone(r)
        for i in range(6):
            r = q.admit(FLOW_BACKUP, b"b" * 100, i, i, 128)
            if i < 2:
                self.assertIsNotNone(r)
            else:
                self.assertIsNone(r)
        s = q.snapshot()
        self.assertEqual(s["flows"]["alarm"]["dropped"], 3)
        self.assertEqual(s["flows"]["backup"]["dropped"], 4)
        self.assertEqual(s["flows"]["alarm"]["qlen"], 3)
        self.assertEqual(s["flows"]["backup"]["qlen"], 2)
        # 告警队列未受备份满队影响，仍可全部转发
        drive(q)
        self.assertEqual(q.stats[FLOW_ALARM].forwarded, 3)
        self.assertEqual(q.stats[FLOW_BACKUP].forwarded, 2)

    def test_max_wait_tracked(self):
        q = DualQueue(10, 10, 200)
        q.admit(FLOW_ALARM, b"a" * 100, 0, now_ns=0, wire_bytes=128)
        sel = q.select_next(timeout=0, now_ns=5_000_000)  # 5ms 后选中
        self.assertIsNotNone(sel)
        _flow, item = sel
        q.account_forwarded(FLOW_ALARM, item)
        self.assertEqual(q.stats[FLOW_ALARM].max_wait_ns, 5_000_000)
        self.assertGreater(q.snapshot()["flows"]["alarm"]["max_wait_ms"], 4.9)


class SegmentLifecycleTests(unittest.TestCase):
    def test_segment_starts_closes_and_resets(self):
        q = DualQueue(100, 100, 1428)
        # 第一段：两路各 5 包（小队列深度下，短包可能先排空，段在一路清空时收口）
        for i in range(5):
            q.admit(FLOW_ALARM, b"a" * 100, i, 1, 128)
            q.admit(FLOW_BACKUP, b"b" * 1400, i, 1, 1428)
        drive(q)
        self.assertEqual(len(q.segments), 1)
        self.assertIsNone(q._seg)
        seg1 = q.segments[0]
        self.assertIsNotNone(seg1.end_ns)
        self.assertGreater(seg1.alarm_bytes, 0)
        self.assertGreater(seg1.backup_bytes, 0)

        # 单路告警包：只走独占，不产生争用段
        q.admit(FLOW_ALARM, b"a" * 100, 10, 2, 128)
        sel = q.select_next(timeout=0, now_ns=10)
        self.assertEqual(sel[0], FLOW_ALARM)
        q.account_forwarded(FLOW_ALARM, sel[1])
        self.assertEqual(len(q.segments), 1)

        # 第二段：两路各 20 个积压包，形成持续争用；新段计数从 0 重新累计
        for i in range(20):
            q.admit(FLOW_ALARM, b"a" * 100, 100 + i, 3, 128)
            q.admit(FLOW_BACKUP, b"b" * 1400, 100 + i, 3, 1428)
        drive(q)
        self.assertEqual(len(q.segments), 2)
        seg2 = q.segments[1]
        self.assertGreater(seg2.start_ns, seg1.end_ns)
        self.assertGreaterEqual(seg2.alarm_packets, 1)
        self.assertGreaterEqual(seg2.backup_packets, 1)
        # 新段字节计数只含本段转发（与第一段不累计）
        self.assertLessEqual(seg2.max_diff, 1428)
        self.assertFalse(seg2.violated)
        # 全部报文最终都被转发（账目闭合）
        self.assertEqual(q.stats[FLOW_ALARM].forwarded, 5 + 1 + 20)
        self.assertEqual(q.stats[FLOW_BACKUP].forwarded, 5 + 20)

    def test_single_flow_uses_line_alone(self):
        q = DualQueue(10, 10, 1428)
        for i in range(3):
            q.admit(FLOW_BACKUP, b"b" * 1400, i, i, 1428)
        # 只有备份：不应产生争用段
        drive(q)
        self.assertEqual(len(q.segments), 0)
        self.assertEqual(q.stats[FLOW_BACKUP].forwarded, 3)
        self.assertIsNotNone(q.exclusive_since_ns)

    def test_exclusive_hold_helper(self):
        q = DualQueue(10, 10, 1428)
        q.admit(FLOW_BACKUP, b"b" * 1400, 0, 0, 1428)
        q.select_next(timeout=0, now_ns=1_000_000_000)  # 进入独占时刻
        self.assertFalse(q.exclusive_held_s(2.0, now_ns=1_000_000_000 + 1_500_000_000))
        self.assertTrue(q.exclusive_held_s(2.0, now_ns=1_000_000_000 + 2_500_000_000))


class DualConfigTests(unittest.TestCase):
    def test_defaults_valid_and_mode_forced(self):
        p = validate_dual_params({})
        self.assertEqual(p["mode"], "dual")
        self.assertEqual(p["alarm_packet_size"], DEFAULT_DUAL_PARAMS["alarm_packet_size"])
        self.assertEqual(p["backup_packet_size"], DEFAULT_DUAL_PARAMS["backup_packet_size"])

    def test_stop_equals_duration_means_continuous(self):
        p = validate_dual_params({"duration_s": 10, "alarm_stop_s": 10})
        self.assertEqual(p["alarm_stop_s"], 10)

    def test_stop_greater_than_duration_rejected(self):
        with self.assertRaises(ValueError):
            validate_dual_params({"duration_s": 5, "alarm_stop_s": 6})

    def test_alarm_longer_than_backup_rejected(self):
        with self.assertRaises(ValueError):
            validate_dual_params({"alarm_packet_size": 1500, "backup_packet_size": 100})

    def test_bad_numeric_rejected(self):
        with self.assertRaises(ValueError):
            validate_dual_params({"egress_mbps": "abc"})
        with self.assertRaises(ValueError):
            validate_dual_params({"egress_mbps": 0.001})

    def test_profiles_file_loads_three(self):
        profiles = load_dual_profiles()
        ids = {p["id"] for p in profiles}
        self.assertIn("dual_three_phase", ids)
        self.assertIn("dual_steady_contention", ids)
        self.assertIn("dual_drop_isolation", ids)
        for p in profiles:
            self.assertEqual(p["params"]["mode"], "dual")
            self.assertGreaterEqual(
                p["params"]["backup_packet_size"] + WIRE_OVERHEAD,
                p["params"]["alarm_packet_size"] + WIRE_OVERHEAD,
            )


if __name__ == "__main__":
    unittest.main(verbosity=2)
