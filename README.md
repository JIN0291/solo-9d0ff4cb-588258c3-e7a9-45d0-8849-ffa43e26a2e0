# UDP 出口试跑台（Flask）：ECN 标记闭环 + 双流公平争用

给网管使用的本地 UDP 出口验证页，全部在本机**真实发送 UDP 报文**，包含两组实验：

**① 单流 ECN 闭环（原有）**：一个带“标记线 + 满队尾丢”策略的出口队列对支持 ECN 的包打 `CE` 标记，验证标记能否随真实报文到达接收端（`IP_RECVTOS` 读 IP 首部 ECN 位）、接收端逐包回告、发端只按本轮回告降速，以及网页一键屏蔽回告的同负载对照。

**② 双流公平争用（本次新增）**：回答网管的问题——**备份流量打满 UDP 出口时，告警还能分到多少带宽**。
告警用**短报文**、备份用**长报文**，两路都是本机真实 UDP；备份全程持续发包，告警中途停发，
待告警队列排空、备份独占一段后再恢复。两路各有独立 FIFO 队列（队满只丢本路新包），
共用设定出口线速；每次选包前查看队列，把“两路都有待发包的连续时段”记为一个争用段，
段内按累计线上字节赤字选包，保证每实际转发一包后两路段内累计线上字节差
**不超过样例最大报文的线上长度 Lmax**（线上字节含 IPv4 20B + UDP 8B 头）。
页面显示各路**实测转发速率、队满丢包数、最长排队时间、争用最大字节差**与三阶段时间线。

页面实时显示指标卡、时间曲线、拓扑图、阶段轨道、争用段明细表、结论横幅与历史记录。

## 双流场景与调度规则（②）

```
告警发送端(短报文 100B payload / 线上128B, 700pps≈0.72Mbps) ──UDP:9201──┐
                                                                          ├─ DualQueue（app/dual.py）
备份发送端(长报文 1400B payload / 线上1428B, 160pps≈1.83Mbps, 全程) ─UDP:9201─┘   │
        两路各自 FIFO + 独立容量(默认200)，队满只丢本路新包                         │
        每次选包前查两路队列：                                                     ▼
        · 两路都有包 → 争用段（段字节计数归零）→ 选“段内累计线上字节少”的一路
        · 仅一路有包 → 该路可用满出口（独占）                                      │
        按 wire_bytes*8/egress_mbps 节拍，真实 sendto ──UDP:9202──▶ 双流接收端计数
```

**字节差上界的归纳证明**：设段内差值 `d = B_告警 - B_备份`，上界 `L = Lmax`，不变量 `|d| ≤ L`。
段首 `d=0` 平局选告警；若选包前 `d≤0` 选告警（短包 `la≤L`），记账后 `d'=d+la` 仍落在 `[-L,L]`；
若 `d>0` 选备份（长包 `lb≤L`），记账后 `d'=d-lb` 同样落在 `[-L,L]`。
因此“每实际转发一包后字节差 ≤ 最大报文线上长度”由选包规则本身保证；实现里另有
`bound_violations` 计数与逐段 `max_diff` 记录，自测断言其为 0。

**主样例 `dual_three_phase` 的脚本时间线**（默认 16s，出口 1 Mbps）：

| 时刻 | 阶段 | 实测（本次交付环境） |
| --- | --- | --- |
| 0.0–3.5s | ① 双流争用，两路队列积压、出现本路尾丢 | 两路瞬时各 ≈0.46 Mbps（≈ 字节均分 1 Mbps） |
| 3.5s | 告警中途停发 | 告警已发约 2.2–2.4k 包 |
| ≈4.0s | 告警队列排空（约 0.4–0.8s） | 告警 qlen=0 |
| 4.0–6.5s | ② 备份独占 ≥2.5s | 备份瞬时 **≈0.96–1.00 Mbps**（用满出口） |
| ≈6.5s | ③ 告警恢复，开启**新争用段**、字节计数归零 | 回到各 ≈0.46 Mbps |
| 16s | 时长结束，停发并排空两路队列 | 账目 gap=0 |

两个争用段的段内累计字节几乎相等（实测如 215552 vs 215628 B；545664 vs 546924 B），
各段最大字节差均为 **1424 B ≤ Lmax=1428 B**，违例 0。

样例组共 3 个（`samples/dual_profiles.json`）：

- `dual_three_phase`：主样例，完整三阶段脚本（网页核对用）；
- `dual_steady_contention`：两路全程持续争用（`alarm_stop_s = duration_s`），看稳态字节公平；
- `dual_drop_isolation`：1200/260 pps + 每路 60 包小队列，两路大量队满丢包，核对丢包隔离与账目。

## 快速开始（Docker Compose，推荐）

```bash
docker compose up --build
# 浏览器打开 http://localhost:8000/
```

- 只发布 TCP 8000（网页/API）。UDP 9101/9102/9103（ECN）与 9201/9202（双流）
  仅在容器内 loopback 使用，无需发布 UDP 端口。
- `./data` 与 `./reports` 挂载进容器：每轮结果 JSON 落 `data/runs/`，自测报告落 `reports/`。
- 运行容器内全套自测（29 单测 + ECN 33 断言 + 双流 47 断言 + HTTP 冒烟）：

```bash
docker compose run --rm selftest
# 报告：reports/selftest-result.json、reports/dual-selftest-result.json
```

> 本交付环境本身是一个无 docker CLI / 无 docker.sock / 无 user namespace 的容器，
> 无法实际执行 `docker compose build/up`；Compose 与 Dockerfile 已做 YAML/路径/COPY 静态核对，
> 并在同版本 Python 3.11（容器镜像为 3.12，代码全部 `from __future__ import annotations`）
> 用真实 Flask 3.1.3 直接运行了全部代码与验证。详见 `DELIVERABLE.md` 的未完成项。

## 本地直接运行（无 Docker）

```bash
python3 -m venv .venv && source .venv/bin/activate
pip install -r requirements.txt
python -m app.server            # 默认 0.0.0.0:8000，可用 WEB_HOST/WEB_PORT 覆盖
```

无头自测：

```bash
python3 -m unittest discover -s tests -v          # 29 个单元/套接字/调度器测试
python3 scripts/selftest.py                      # ECN 四场景 33 断言 → reports/selftest-result.json
python3 scripts/dual_selftest.py                # 双流三场景 47 断言 → reports/dual-selftest-result.json
bash scripts/run_selftest.sh                     # 以上全部 + Flask HTTP 冒烟
python3 scripts/http_live_check.py                # 对运行中服务器：ECN 两轮对照+闸门切换
python3 scripts/dual_http_check.py                # 对运行中服务器：双流主样例三阶段 HTTP 核对
```

## 页面操作

**双流核对（本次任务要求的网页流程）**：

1. 打开页面，在左栏卡片 **② 双流公平争用样例** 的下拉中选
   **“双流主样例 · 争用→告警停发排空→备份独占→恢复争用”**（参数自动填充）。
2. 点 **▶ 启动双流试跑**；右栏出现双流面板：
   - 顶部阶段徽章与时间轴色带：紫色色带=争用段，红色刻度=告警停发，绿色刻度=告警恢复，
     两段色带之间的空白=备份独占窗口；
   - 三张指标卡：告警（青）/备份（琥珀）的**实测转发 Mbps/pps、队满丢包、最长排队、
     当前队列/容量、接收端实收**，以及公平卡的**当前字节差 / Lmax、历史最大字节差、争用段数、
     约束判定、当前独占时长**；
   - 曲线：两路实测转发 Mbps（左轴）与段内字节差（红虚线，右轴，含 Lmax 红线）；
   - 争用段明细表逐段给出起止时间、时长、两路包/字节、段内最大字节差与判定；
   - 结束后绿色结论横幅给出全程数字。
3. 可重复选择 `dual_steady_contention`（全程争用）或 `dual_drop_isolation`（丢包隔离）对照；
   历史表中双流记录带“双流”徽章与“载入双流参数”按钮。

**ECN 对照流程（卡片 ①，原有功能）**：默认选中“拥塞样例 · 回告畅通”，点开始；
再选“同负载 · 屏蔽回告”或勾选“本轮屏蔽回告”重跑做对照；运行中可用屏蔽/恢复回告按钮实时切闸门。

参数均可调：ECN 组为速率/包大小/时长/带宽/队列/标记线/降速乘子等；
双流组为总时长、共用线速、两路 payload 大小与 pps、两路独立队列容量、告警停发时刻、独占最短时长
（`alarm_stop_s = duration_s` 表示告警全程不停）。两类试跑同一时刻只允许一轮，重复启动返回 409。

## HTTP API

| 方法 | 路径 | 说明 |
| --- | --- | --- |
| GET | `/` | 试跑页（注入 ECN + 双流两组样例） |
| GET | `/api/health` | 健康检查（version 1.1.0） |
| GET | `/api/profiles` | `profiles`（ECN 4 个）+ `dual_profiles`（双流 3 个）+ 两组默认参数 |
| GET | `/api/params/defaults` | ECN/双流默认参数 |
| POST | `/api/runs` | 启动一轮；body `{"params": {...}}`；双流参数带 `"mode":"dual"`；非法 400，已有运行 409 |
| POST | `/api/runs/stop` | 提前停止（排空队列后收尾），ECN/双流自动路由 |
| POST | `/api/runs/gate` | ECN 运行中切换回告闸门 `{"blocked": true/false}`（双流为 no-op） |
| GET | `/api/runs/current` | 当前轮状态：ECN 返回 `counters/queue/timeline/...`；双流返回 `mode:"dual"` + `dual{flows,segments,...}` + `phase_log` |
| GET | `/api/runs/history` | 合并两类历史（按时间倒序，最多 30 条，带 `mode` 标签） |
| GET | `/api/runs/<run_id>` | 单轮详情（两类历史均可查） |

轮询建议 0.5–1s；页面本身每 0.6s 轮询当前轮、每 2.5s 刷新历史。

双流状态关键字段：`run.dual.flows.alarm|backup`（`forwarded/forwarded_wire_bytes/dropped/
max_wait_ms/qlen/capacity/...`）、`run.dual.bound_bytes`(Lmax)、`max_diff`、`bound_violations`、
`segments[]`（每段 `start_t/end_t/alarm_bytes/backup_bytes/max_diff/bound/violated`）、
`run.phase` 与 `run.phase_log[]`；`run.latest` 为 0.25s 采样的瞬时速率/字节差；
`run.final.flows.*.contention_avg_mbps` 为争用段内平均带宽。

## 代码结构

```
app/
  ecn.py        # IP_TOS/IP_RECVTOS、ECN 常量、recvmsg/sendmsg TOS 助手
  protocol.py   # ECN1 数据报 / FBK1 回告二进制编解码
  queue.py      # EgressQueue：标记线打标 + 满队尾丢（单流 ECN，纯逻辑可单测）
  dual.py       # 【新】DualQueue 两路独立 FIFO + 争用段字节赤字调度（Lmax 不变量）、
                #       DUAL1 报文编解码、DualRunner 六线程真实 UDP 编排与结论/落盘
  manager.py    # 【新】TrialManager：ECN/双流两类试跑统一入口、单活跃约束、合并历史
  config.py     # ECN 与双流参数约束/默认值、samples/profiles.json 与 samples/dual_profiles.json 加载
  runner.py     # TestRunner + ECN 六线程（发端/回告监听/入口/转发/接收/采样）
  server.py    # Flask 路由（改用 TrialManager）与启动入口
  templates/index.html, static/app.js, static/styles.css   # 单页（无 CDN 依赖，离线可用）
samples/
  profiles.json        # ECN 4 样例
  dual_profiles.json   # 【新】双流 3 样例（三阶段/全程争用/丢包隔离）
tests/
  test_queue.py                 # ECN 队列策略 6 测
  test_protocol_ecn.py          # 协议 + 真实 ECN 套接字往返 5 测
  test_dual_scheduler.py         # 【新】双流调度器 18 测（不变量随机模拟/FIFO/丢包隔离/段生命周期/配置/编解码）
scripts/
  selftest.py          # ECN 四场景无头自测（33 断言，JSON 报告）
  dual_selftest.py     # 【新】双流三场景无头自测（47 断言，JSON 报告）
  http_smoke.py        # Flask test_client 冒烟（ECN + 双流短轮，17 项检查）
  http_live_check.py    # 对运行中服务器的 ECN 真实 HTTP 两轮 + 闸门验证
  dual_http_check.py   # 【新】对运行中服务器的双流主样例真实 HTTP 三阶段验证
  run_selftest.sh      # 一键：29 单测 + ECN 自测 + 双流自测 + HTTP 冒烟
reports/                # 本次交付的实测报告与控制台记录
```

## 说明与边界

- 出口队列/调度是**用户态可控队列模型**（计数与策略在本进程内，便于网页核对与断言）；
  报文本身与 ECN 位、双流 UDP 数据报都是内核 loopback 上的真实 `AF_INET/SOCK_DGRAM` 行为。
- 所有组件在同一容器/主机的 loopback 上；不经过物理网卡与真实中间设备；
  双流调度是**字节级赤字公平**（偏差上界一个最大报文），不是任何标准 qdisc/公平队列的完整实现。
- 无用户认证，面向可信内网/实验环境；Flask 内置服务器用于演示与自测。
- 详细实测数字、核对过程与未完成项见 `DELIVERABLE.md`。
