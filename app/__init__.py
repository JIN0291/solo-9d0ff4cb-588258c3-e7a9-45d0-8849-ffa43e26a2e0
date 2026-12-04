"""ECN UDP 出口试跑工具包。

模块划分：
- ecn:      IPv4 TOS/ECN 位的真实 socket 读写（IP_TOS / IP_RECVTOS）
- protocol: 数据报文与回告报文的二进制编解码
- queue:    出口队列模型（标记线打标 + 满队列尾丢，纯逻辑可单测）
- runner:   试跑编排（发端 / 出口队列 / 接收端 / 回告监听 / 采样）
- server:   Flask 页面与 JSON API
"""

__version__ = "1.0.0"
