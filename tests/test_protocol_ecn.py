"""协议编解码与真实 ECN 套接字往返测试（不依赖 Docker）。"""

import socket
import unittest

from app import protocol as P
from app.ecn import (
    ECN_CE,
    ECN_ECT0,
    enable_recv_tos,
    recv_udp_with_tos,
    send_udp_with_tos,
)


class ProtocolTests(unittest.TestCase):
    def test_data_roundtrip(self):
        pkt = P.encode_data(run_id=12345, seq=7, ecn_enabled=True, total_size=500)
        self.assertEqual(len(pkt), 500)
        decoded = P.decode_data(pkt)
        self.assertIsNotNone(decoded)
        self.assertEqual(decoded["run_id"], 12345)
        self.assertEqual(decoded["seq"], 7)
        self.assertTrue(decoded["ect_requested"])
        self.assertEqual(decoded["body_len"], 500 - P.DATA_HEADER_SIZE)

    def test_data_min_size_clamped(self):
        pkt = P.encode_data(1, 0, False, total_size=10)
        self.assertEqual(len(pkt), P.DATA_HEADER_SIZE)
        d = P.decode_data(pkt)
        self.assertFalse(d["ect_requested"])

    def test_feedback_roundtrip(self):
        fb = P.encode_feedback(run_id=9, seq=42, tos=ECN_CE)
        d = P.decode_feedback(fb)
        self.assertEqual(d["run_id"], 9)
        self.assertEqual(d["seq"], 42)
        self.assertTrue(d["ce"])
        self.assertEqual(d["tos"], ECN_CE)

    def test_bad_magic_rejected(self):
        self.assertIsNone(P.decode_data(b"XXXX" + b"\x01" * 40))
        self.assertIsNone(P.decode_feedback(b"YYYY" + b"\x01" * 20))
        self.assertIsNone(P.decode_data(b"short"))


class EcnSocketWireTests(unittest.TestCase):
    """验证本机 UDP 协议栈真实保留/传递 ECN 位（方案成立的物理基础）。"""

    def test_ecn_bits_survive_loopback_and_ce_rewrite(self):
        rx = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        enable_recv_tos(rx)
        rx.bind(("127.0.0.1", 0))
        port = rx.getsockname()[1]
        tx = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        try:
            # 发 ECT(0)
            tx.setsockopt(socket.IPPROTO_IP, socket.IP_TOS, ECN_ECT0)
            tx.sendto(b"ect", ("127.0.0.1", port))
            data, _addr, tos = recv_udp_with_tos(rx)
            self.assertEqual(data, b"ect")
            self.assertEqual(tos & 0x03, ECN_ECT0)

            # 出口用 sendmsg cmsg 改写成 CE 转发
            send_udp_with_tos(tx, b"ce", ("127.0.0.1", port), ECN_CE)
            data, _addr, tos = recv_udp_with_tos(rx)
            self.assertEqual(data, b"ce")
            self.assertEqual(tos & 0x03, ECN_CE)
        finally:
            rx.close()
            tx.close()


if __name__ == "__main__":
    unittest.main(verbosity=2)
