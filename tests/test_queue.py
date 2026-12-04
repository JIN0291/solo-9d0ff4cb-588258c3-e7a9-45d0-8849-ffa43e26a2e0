"""EgressQueue 策略单元测试：标记线只标 ECT、满队尾丢、非 ECT 不标。"""

import unittest

from app.ecn import ECN_CE, ECN_ECT0, ECN_ECT1, ECN_NOT_ECT
from app.queue import EgressQueue


def _admit(q, tos, seq=0):
    return q.admit(b"x" * 32, tos, ("127.0.0.1", 9999), seq, 1_000_000_000 + seq, 60)


class EgressQueuePolicyTests(unittest.TestCase):
    def test_below_mark_line_no_mark(self):
        q = EgressQueue(capacity=10, mark_threshold=4)
        for i in range(3):  # 队列长度 0,1,2 入队时均 < 4
            item = _admit(q, ECN_ECT0, i)
            self.assertIsNotNone(item)
            self.assertEqual(item.forward_tos, ECN_ECT0)
        self.assertEqual(q.marked, 0)
        self.assertEqual(q.dropped, 0)
        self.assertEqual(q.qlen(), 3)

    def test_at_mark_line_ecs_ect0_and_ect1_marked_ce(self):
        q = EgressQueue(capacity=10, mark_threshold=3)
        _admit(q, ECN_ECT0, 0)  # 入队前 qlen=0
        _admit(q, ECN_ECT0, 1)  # 入队前 qlen=1
        item = _admit(q, ECN_ECT0, 2)  # 入队前 qlen=2 < 3，仍不标
        self.assertEqual(item.forward_tos, ECN_ECT0)
        item = _admit(q, ECN_ECT1, 3)  # 入队前 qlen=3 == 标记线 -> 标 CE
        self.assertEqual(item.forward_tos, ECN_CE)
        self.assertEqual(item.original_tos, ECN_ECT1)
        self.assertEqual(q.marked, 1)

        # 下一个 ECT(0) 同样被标，且高 6 位 DSCP 保留（这里 DSCP=0）
        item = _admit(q, ECN_ECT0 | (0x2A << 2), 4)  # TOS=0xAA? 0x2A<<2=0xA8 | 2 = 0xAA
        self.assertEqual(item.forward_tos & 0x03, ECN_CE)
        self.assertEqual(item.forward_tos & ~0x03, 0xA8)
        self.assertEqual(q.marked, 2)

    def test_non_ect_never_marked_even_above_line(self):
        q = EgressQueue(capacity=5, mark_threshold=1)
        item = _admit(q, ECN_NOT_ECT, 0)  # qlen=0 < 1
        self.assertEqual(item.forward_tos, 0)
        item = _admit(q, ECN_NOT_ECT, 1)  # qlen=1 >= 1，但 ECN=00
        self.assertEqual(item.forward_tos, ECN_NOT_ECT)
        self.assertEqual(q.marked, 0)
        self.assertEqual(q.non_ect_arrivals, 2)
        self.assertEqual(q.ect_arrivals, 0)

    def test_full_queue_drops_new_arrival(self):
        q = EgressQueue(capacity=3, mark_threshold=3)
        for i in range(3):
            self.assertIsNotNone(_admit(q, ECN_ECT0, i))
        self.assertEqual(q.qlen(), 3)
        # 第 4 个到达：队列满 -> 丢弃
        dropped = _admit(q, ECN_ECT0, 3)
        self.assertIsNone(dropped)
        self.assertEqual(q.dropped, 1)
        self.assertEqual(q.arrivals, 4)
        self.assertEqual(q.qlen(), 3)
        # 被丢的包在容量检查处即返回，不进入 ECN 分类/入队统计
        self.assertEqual(q.dropped, 1)
        self.assertEqual(q.arrivals, 4)
        self.assertEqual(q.qlen(), 3)
        self.assertEqual(q.ect_arrivals, 3)
        self.assertEqual(q.marked, 0)

    def test_pop_and_forward_counters(self):
        q = EgressQueue(capacity=2, mark_threshold=2)
        _admit(q, ECN_ECT0, 0)
        item = q.pop(timeout=0.05)
        self.assertIsNotNone(item)
        q.note_forwarded(item)
        snap = q.snapshot()
        self.assertEqual(snap["forwarded"], 1)
        self.assertEqual(snap["ce_forwarded"], 0)
        # 队列空后 pop 超时返回 None
        self.assertIsNone(q.pop(timeout=0.05))

    def test_invalid_config_rejected(self):
        with self.assertRaises(ValueError):
            EgressQueue(capacity=0, mark_threshold=1)
        with self.assertRaises(ValueError):
            EgressQueue(capacity=5, mark_threshold=6)
        with self.assertRaises(ValueError):
            EgressQueue(capacity=5, mark_threshold=0)


if __name__ == "__main__":
    unittest.main(verbosity=2)
