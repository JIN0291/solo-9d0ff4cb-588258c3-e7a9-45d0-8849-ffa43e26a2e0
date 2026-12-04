# 交付报告：试跑页新增「双流公平争用」样例组（告警短报 × 备份长报）

- 日期：2026-12-04
- 交付目录：`/workspace`（git 仓库 `main`；本次全部改动在工作区，**未代为 git commit**）
- 任务原话要点：备份流量打满 UDP 出口时，网管要看告警还能分到多少带宽；给试跑页加一组双流样例；告警短报文、备份长报文，两路都在本机实发 UDP；备份持续发包，告警中途停发，待告警队列排空、备份独占一段后再恢复；两路各按到达顺序排队，队满只丢本路新包，共用设定出口线速；每次选包前查看队列，两路都有待发包的连续时段算一段争用；争用期每实际转发一包，两路从段首累计的线上字节差不得超过样例最大报文线上长度（含 IPv4+UDP 头）；单路有包可用满出口，再次争用重新计数；网页显示各路实测转发速率、队满丢包数、最长排队时间、争用最大字节差；用 Docker Compose 启动；交付前从网页核对两路争用、一路独占、恢复争用，并写明做了什么、实测结果、未完成项。
- 结论：**功能、页面、自测与真实 HTTP/DOM 核对全部完成并通过**：29 个单测 OK；一键套件退出码 0（ECN 33/33 断言无回归、双流 47/47 断言）；对运行中的真实 Flask 服务完成双流三阶段 HTTP 核对与 jsdom 真实页面点击核对（最终版 `app.js` 复测 28/28）。**唯一未在本环境执行的是 `docker compose build/up`**——本沙箱无 docker CLI/daemon/sock 且无 user namespace（详见第 6 节）；已做 Compose/Dockerfile 静态核对，并用同版本 Python + 真实 Flask 3.1.3 直接运行了全部代码与验证。

---

## 1. 需求与实现逐条对照

| # | 需求 | 实现 | 证据 | 状态 |
| --- | --- | --- | --- | --- |
| 1 | 给试跑页加**一组**双流样例 | 新增 `samples/dual_profiles.json`（3 个样例）与左栏独立卡片「② 双流公平争用样例组」、独立下拉/参数表单；`/api/profiles` 与页面 bootstrap 同时下发 `dual_profiles` | 页面含 `dualProfileSelect`；HTTP smoke 断言 3 个双流样例；DOM 冒烟下拉 4 项（3 样例+自定义） | ✅ |
| 2 | 告警短报文、备份长报文 | 主样例告警 payload 100B（线上 128B）、备份 1400B（线上 1428B）；`validate_dual_params` 强制 `alarm_packet_size ≤ backup_packet_size` | 单测 `test_alarm_longer_than_backup_rejected`；报告 Lmax=1428B | ✅ |
| 3 | 两路都在**本机实发 UDP** | 两个独立发送线程 + 独立 `AF_INET/SOCK_DGRAM` 套接字，经 127.0.0.1 内核协议栈：发送端→`:9201` 入口→`DualQueue`→出口 socket→`:9202` 接收线程按流计数；新报文 magic `DUAL`（`app/dual.py::encode_dual/decode_dual`） | 每场景 `sent==arrivals`、`forwarded==recv`（account_gap/recv_gap=0）；接收端实收数随报告给出 | ✅ 实测 |
| 4 | 备份持续发包 | `_backup_sender_loop` 按 `backup_rate_pps` 节拍全程发送直到 `tx_stop`；主样例 16s 内备份发送 1920–2414 包（视运行） | 阶段日志无备份停发事件；曲线备份全程有流量 | ✅ |
| 5 | 告警中途停发 → 队列排空 → 备份独占一段 → 恢复 | `_alarm_sender_loop` 三态状态机：发到 `alarm_stop_s` 停发并记 `alarm-stopped`；轮询 `DualQueue.alarm_drained()` 后记 `alarm-drained`；再等 `exclusive_held_s`（队列在争用段收口时记录 `exclusive_since_ns`）后记 `alarm-resumed` 并恢复发送 | 主样例阶段时刻：停 3.50s / 排空 3.94s / 恢复 6.44s；段间空白 2.51s（设定独占 2.5s）；HTTP 断言 gap≥hold×0.8−0.3 通过 | ✅ 实测 |
| 6 | 两路各按到达顺序排队 | `DualQueue` 两条独立 `deque[DualPacket]`，`admit` 尾部入队、`select_next` 队首出队 | 单测 `test_per_flow_fifo_order`（50+30 包 seq 严格有序） | ✅ |
| 7 | 队满只丢**本路**新包 | 每路独立 `capacity` 与 `FlowStat.dropped`；容量检查只针对本路 deque，丢弃在该路计数返回 None，不触碰另一路 | 单测 `test_full_queue_drops_only_own_flow`（A 容量3/B 容量2，各溢 3/4 包，互不影响）；`dual_drop_isolation` 实测告警丢 9606、备份丢 2910，账目闭合 | ✅ |
| 8 | 共用设定出口线速 | 单一出口 worker 串行转发，每包节拍 `wire_bytes*8/egress_mbps`；线上字节=UDP payload+28（20B IPv4+8B UDP）；两路共享同一节拍流 | 争用期两路合计 ≈1 Mbps；独占期备份瞬时采样 0.96–1.00 Mbps | ✅ 实测 |
| 9 | 每次选包前查看队列；两路都有包的连续时段算一段争用 | `DualQueue.select_next` 每次在锁内先取两队列长度；仅当两路均非空才开启/延续 `ContentionSegment`（段首字节归零），任一路为空即在下次选包收口段并进入独占 | 单测 `test_segment_starts_closes_and_resets`；主样例稳定 2 段（初争用 0.00–3.93s、恢复争用 6.44–16.42s） | ✅ |
| 10 | 争用期每转发一包，两路段内累计线上字节差 ≤ 最大报文线上长度 | 字节赤字选包：段内 `B_alarm≤B_backup` 选告警否则选备份；归纳不变量 `|d|≤Lmax`（证明见 `app/dual.py` 模块与 `select_next` 注释、README）；`account_forwarded` 每包后更新 `max_diff` 并在越界时计 `bound_violations` | 40 组随机尺寸/负载纯逻辑模拟 + 主尺寸用例 + 全部真实场景：`bound_violations=0`，各段 `max_diff` 最大 1424（Lmax=1428；128B 告警样例为 1416）；单测 18 项 | ✅ 实测 |
| 11 | 只有一路有包可用满出口；再次争用重新计数 | 选包分支：单路非空直接选该路；新争用段 `ContentionSegment` 重新创建、字节计数从 0；`exclusive_since_ns` 驱动独占计时 | 独占窗口备份实测 ≈1.0 Mbps；第二段字节从 0 累计（段2 A 585472/B 585480 与段1 无关）；单测覆盖段重置与独占助手 | ✅ |
| 12 | 网页显示各路实测转发速率 | 0.25s 采样由队列**转发计数差分**得每路 `alarm/backup_fwd_pps、fwd_mbps`；两张流卡大号 Mbps + 瞬时 pps/累计包，结束后显示全程均值与**争用段均速**；双流 Canvas 双曲线 | DOM 冒烟读到告警/备份速率卡数值；live 轮询秒级打印；终态 E 争用均速 0.47/0.47 Mbps | ✅ |
| 13 | 队满丢包数 | 每路 `dropped` 实时显示在流卡红色指标与历史表（双流行两列分别为告警丢/备份丢） | DOM 最终复测轮读到 30/512；headless G 场景 9606/2910 | ✅ |
| 14 | 最长排队时间 | 每包在选中出队时 `now-enqueue_ns` 更新本路 `max_wait_ns`，快照输出 `max_wait_ms`（另有 avg） | 主样例 E：告警 446ms、备份 4884ms（长包+高 pps 下备份队列等待更长，符合预期） | ✅ |
| 15 | 争用中的最大字节差 | 公平卡显示当前 Δ、`max_diff/Lmax`、进度条、段数、合规判定；段表逐段列最大字节差与判定；曲线右轴画 Δ 与 Lmax 红线 | 页面显示「✅ 满足（1,424 ≤ 1,428）」；段表 2 行；DOM 断言通过 | ✅ |
| 16 | Docker Compose 启动 | 沿用 `Dockerfile`（python:3.12-slim + Flask 3.1.3）与 `docker-compose.yml`（web 8000 + 可选 selftest profile）；新文件均在已 COPY 的 `app/samples/scripts/tests` 目录内；compose 注释补充 9201/9202 仅 loopback | YAML 解析通过、5 个 COPY 源存在、compose 两服务结构正确；⚠️ 本环境无 docker 未实际构建 | ⚠️ 静态核对通过，未实跑 |
| 17 | 交付前核对：网页试过两路争用、一路独占、恢复争用 | 三条证据链：`scripts/dual_http_check.py` 对运行中服务器走与页面相同的 HTTP API 跑主样例并断言三阶段；jsdom 加载真实页面+`app.js` 点击真实按钮跑一轮并断言 DOM 渲染；`scripts/dual_selftest.py` 三场景 47 断言 | 见第 3 节；两份控制台原件在 `reports/` | ✅ |
| 18 | 写明做了什么、实测结果、未完成项 | 本文件 + 更新后的 `README.md` | — | ✅ |
| 19 | 不破坏原有 ECN 试跑 | `TrialManager` 路由两类试跑、统一单活跃约束；原 `TestRunner`/页面 ECN 逻辑保留；`run_selftest.sh` 在原流程后追加双流步骤 | ECN 单测 11/11、`selftest.py` 33/33、`http_live_check.py` 三段全过、http_smoke ECN 部分全过 | ✅ 无回归 |

---

## 2. 实现内容要点

### 2.1 新增/修改文件

**新增（交付代码）**

- `app/dual.py`（约 1115 行，含注释与断言友好的状态序列化）：
  - `encode_dual/decode_dual`：`DUAL` magic + `!4sBBIIQH` 24B 头（version/flow/run_id/seq/send_ns/body_len）+ 确定性填充；
  - `DualPacket / FlowStat / ContentionSegment` 数据结构；
  - `DualQueue`：两条独立 FIFO、每路容量与丢包计数、`admit`（满则只丢本路）、`select_next`（**先查队列再决定等待/选路/段生命周期**、字节赤字选包、最长排队统计）、`account_forwarded`（段字节累计、`max_diff`、越界计数）、`snapshot`（供采样/API/前端）、`exclusive_held_s/alarm_drained`（告警恢复条件）；
  - `DualCounters`：发送端/接收端真实 UDP 计数；
  - `DualRun / DualRunner`：生命周期（start/stop/current/history/wait_until_finished）、6 个工作线程（告警发送、备份发送、双流入口、出口转发、接收、0.25s 采样）、套接字在线程启动前统一创建绑定（沿用单流版消除首包竞态的教训）、监督线程（时长→停发→排空 6s→等在途→关停 join→结论→落盘 `data/runs/<run_id>.json`）、`_build_verdict` 结论横幅。
- `app/manager.py`：`TrialManager` 组合 `TestRunner`（ECN）与 `DualRunner`，按 `params.mode=="dual"` 路由；跨两类的「同一时刻至多一轮」409 约束；`/api/runs/history` 合并两类历史并按时间倒序取 30 条；`/api/runs/<id>` 双类查找；闸门接口对双流返回 no-op。
- `samples/dual_profiles.json`：3 个样例（`dual_three_phase` / `dual_steady_contention` / `dual_drop_isolation`），含规则数学说明。
- `tests/test_dual_scheduler.py`：18 个测试（编解码与坏包、主尺寸不变量、40 组随机混合尺寸模拟、等长包平衡、每路 FIFO、丢包隔离、最长排队、段开启/收口/重置、单流独占、独占计时、参数校验、样例文件加载）。
- `scripts/dual_selftest.py`：三场景真实 UDP 无头自测，47 条断言，写 `reports/dual-selftest-result.json`。
- `scripts/dual_http_check.py`：对运行中 Flask 服务核对页面/静态资源与双流主样例的真实 HTTP 三阶段流程。

**修改**

- `app/config.py`：新增 `DUAL_PARAM_LIMITS / DEFAULT_DUAL_PARAMS / validate_dual_params / load_dual_profiles`；`load_profiles/load_dual_profiles` 改为**逐样例校验、单个坏样例不拖垮整组**；`alarm_stop_s == duration_s` 表示告警全程不停（持续争用样例）。
- `app/server.py`：改用 `TrialManager`；`/` 与 404 渲染注入 `dual_defaults/dual_profiles`；`/api/profiles` 返回两组样例；health 版本 1.1.0；日志标注 ECN+dual。
- `app/templates/index.html`：新增左栏双流控制卡（样例下拉 + 10 个参数 + 启动/停止 + 阶段与进度）；右栏新增 `#dualPanel`（阶段时间轴、三张流/公平指标卡、双流 Canvas、争用段明细表、双流结论横幅、双流 SVG 拓扑）；ECN 结果块加 `ecn-only` 类以便双流模式隐藏；历史表头改为两类通用；bootstrap 增加双流数据；帮助说明增加双流条目。
- `app/static/app.js`：在原 IIFE 内新增双流全套逻辑（样例填充/表单收集回填/启停、`renderDual`、阶段轨道 `renderDualPhaseTrack`、段表 `renderDualSegments`、`drawDualChart` 双 Mbps+字节差双轴与 Lmax 线、历史双流行与「载入双流参数」）；`renderRun` 按 `run.mode` 分流；`renderVerdict` 支持指定横幅；轮询仍是每 0.6s 同一 `/api/runs/current`。
- `app/static/styles.css`：新增约 150 行双流样式（三卡网格、指标定义表、字节差进度条、阶段轨道色带/标记/游标、段表流色、双流水印、响应式）。
- `scripts/http_smoke.py`：增加双流页面标记、`dual_profiles≥3`、test_client 短三阶段双流轮（断言 2/3 段契约、阶段含恢复、指标齐备、历史合并）。
- `scripts/run_selftest.sh`：从 3 步扩为 4 步，加入 `scripts/dual_selftest.py`（单测 discover 已自动包含新测试文件）。
- `docker-compose.yml`：补充 9201/9202 loopback 说明（端口映射与卷挂载不变，新文件经既有 COPY/卷进入镜像与容器）。
- `README.md`：重写为两组实验文档（规则证明、样例时间线实测表、页面操作、API 字段、代码结构、边界）。

### 2.2 关键调度语义（与任务措辞严格对齐）

- **段的定义在选包边界判定**：worker 每轮调用 `select_next`，先取 `len(alarm_q)/len(backup_q)`；两路都 >0 且当前无活动段 → 新建段并把该段两路字节清零；选完包后若下一次选包发现某路为空 → 收口段（记录 `end_ns/max_diff`）并进入独占。这正是「每次选包前查看队列」「连续时段算一段」「再次争用重新计数」。
- **选包规则**：`seg.alarm_bytes <= seg.backup_bytes` 选告警，否则选备份（平局优先短包告警）。该规则保证记账后 `|d|≤Lmax`（Lmax=样例两路报文线上长度的最大值），证明已在代码注释与 README 给出；实现不依赖时钟或概率，纯整数确定性。
- **节拍与记账顺序**：选中出队（此时统计排队等待）→ 按本包线上长度在出口线速上等待序列化时长（可被 shutdown 打断）→ 真实 `sendto` 到 9202 → `account_forwarded` 计入段字节并校验上界。因此段累计的是「已实际转发」的线上字节，与任务口径一致。
- **告警恢复是事件驱动而非写死时刻**：恢复条件 = 告警本路队列已空 **且** 调度器观测到的备份独占时长 ≥ `exclusive_hold_s`；带 10s/10s 安全超时并记录 `run.errors`，正常参数下绝不触发。

### 2.3 页面如何呈现三个阶段

- 顶部徽章随 `run.phase` 变化：`① 双流争用` → `告警停发 · 等待排空` → `② 告警已排空 · 备份独占` → `③ 告警恢复 · 再次争用`。
- 阶段时间轴按 `phase_log` 时刻与 `segments` 起止绘制：紫色色带=争用段，红刻度=告警停发，绿刻度=告警恢复，色带间空白=备份独占；运行中有白色当前时间游标。
- 曲线/卡片/段表/结论横幅在 0.6s 轮询下实时刷新；结束后卡片切换为全程均值与争用段均速，结论横幅给出合规判定与三阶段覆盖说明。

---

## 3. 实测结果（本机真实执行，2026-12-04 11:00–11:20）

**环境**：Linux 6.8.0-147-generic；Python 3.11.2（系统 `/usr/bin/python3`）；Node v22.23.4；沙箱本身是容器（服务监听时观测到 `172.17.0.7`）。环境无 pip/ensurepip，已用 PyPI 下载 pip wheel 引导，把 `Flask==3.1.3` 及依赖装到 `/tmp/pylibs` 供本地运行（**未改动 `requirements.txt`，容器内仍按原文件安装**）；jsdom@24 临时装在 `/tmp` 仅用于 DOM 冒烟。所有 Python 验证均在 `/workspace` 下执行，真实 UDP 走 127.0.0.1。

### 3.1 单元测试：29/29 通过

```
$ python3 -m unittest discover -s tests -p 'test_*.py'
Ran 29 tests in 0.562s — OK
```

其中原 ECN/队列/协议测试 11 个全部仍通过；新增双流调度器 18 个全过，含 40 组随机包长/负载的不变量模拟（每组 `bound_violations=0`、`global_max_diff≤L`）。

### 3.2 一键交付套件：退出码 0（`reports/run-selftest-all-console.txt`）

`PYTHONPATH=/tmp/pylibs bash scripts/run_selftest.sh` 完整跑通四步，末尾写入 `SUITE_EXIT=0`：

1. 单测 29/29 OK；
2. ECN 无头自测 **33/33**、4/4 场景（`reports/selftest-result.json`，11:13 重新生成）：

| 场景 | 时长 | 标记 | 丢包 | 实收/CE | 回告实收(屏蔽) | 降速 | 末段 pps | 结论 |
| --- | --- | --- | --- | --- | --- | --- | --- | --- |
| A 畅通 | 8.69s | 280 | 14 | 417 / 280 | 417 (0) | 6 | 22（降幅 92.7%） | 通过 |
| B 屏蔽回告 | 9.63s | 929 | 1201 | 963 / 929 | **0**（闸门丢 963） | 0 | 299.8 | 对照成立 |
| C 关 ECN | 7.56s | **0** | 971 | 812 / 0 | 812 | 0 | 299.7 | 只丢不标 |
| D 轻载 | 5.75s | 0 | 0 | 195 / 0 | 195 | 0 | 40 | 无拥塞 |

3. 双流无头自测 **47/47**、3/3 场景（`reports/dual-selftest-result.json` + `dual-selftest-console.txt`）。最终套件轮（11:13）关键数字：

**E `dual_three_phase`（16s 主样例，1 Mbps，告警 100B/700pps/队列200，备份 1400B/160pps/队列200，停发 3.5s，独占 2.5s）**

- 阶段时刻：`0.00 contention-1 → 3.501 alarm-stopped → 3.943 alarm-drained → 6.435 alarm-resumed → 16.0 tx-stopped`；
- 争用段 #1：0.002–3.933s，告警 1807 包/231296 线上字节，备份 162 包/231336 字节，**段内最大字节差 1424 ≤ Lmax 1428**；
- 备份独占窗口（段1 结束→段2 开始）= **2.506s**（≥设定 2.5s）；
- 争用段 #2：6.439–16.423s，告警 4574 包/585472B，备份 410 包/585480B（段末仅差 8B），最大差 1424；
- 争用段内平均转发速率：**告警 0.470 Mbps、备份 0.470 Mbps**（在 1 Mbps 线上近乎字节均分；独占期备份瞬时采样 0.96–1.00 Mbps）；
- 全程：告警转发 6382 包、队满丢 2764、最长排队 446.15ms、接收实收 6382；备份转发 972 包、丢 1588、最长排队 4883.54ms、实收 972；
- `bound_violations=0`，两路 `account_gap=0`（发送=到达）、`recv_gap=0`（转发=接收），`thread_errors=0`，status=done。

**F `dual_steady_contention`（12s 全程争用）**：单一长争用段 0.002–12.651s；告警 5798 包/742144B vs 备份 520 包/742560B；最大差 1424；争用均速 0.469/0.470 Mbps；违例 0；账目闭合。

**G `dual_drop_isolation`（14s，告警 128B/1200pps/容量60，备份 1400B/260pps/容量60，停 3s/独占 2s）**：两段最大差 **1416 ≤ 1428**；独占 gap=2.009s；两路争用均速均 0.472 Mbps；**告警丢 9606、备份丢 2910（分别计数、容量各自生效）**；发送/到达/转发/实收全部 gap=0。

4. Flask HTTP 冒烟（test_client，`http_smoke.py`）全过，其中双流短三阶段轮 `20261204-111358-D01`：2 类样例组加载正确、启动 201、完成且「3 争用段（短时长/轻载下选包边界可能让段闪烁，每段仍满足上界）、阶段含恢复、最大差 1424/1428、违例 0、历史合并 2 条」。

### 3.3 对运行中服务器的真实 HTTP 三阶段核对（`reports/dual-http-check-console.txt`）

用 `PYTHONPATH=/tmp/pylibs python3 -m app.server` 在 127.0.0.1:8000 启动真实服务（与容器内 `python -m app.server` 同一入口），运行 `python3 scripts/dual_http_check.py`（脚本先校验 `/`、`/static/app.js`、`/static/styles.css` 含双流内容，再从 `/api/profiles` 取主样例参数、`POST /api/runs` 启动——**与网页按钮完全相同的 API 契约**，0.5s 轮询打印秒级数据），退出码 0。该轮 `20261204-110544-D01` 实测：

- 秒级轨迹清晰显示：t≈2–3.5s 两路各 ≈0.46 Mbps 争用（Δ 在 8–1380B 间波动，max=1424）；t=3.50 告警停发（已发 2433 包）；t=3.94 告警队列排空（q=0，告警速率归零）；t=4.15–6.0 备份独占、速率 **0.91–1.00 Mbps**、`独占计时` 涨到 2.1s+；t=6.46 告警恢复、`段=2`，立刻回到 0.46/0.46；
- 段明细：#1 `0.004–3.936s` A 1782p/228096B vs B 160p/228480B；#2 `6.467–16.525s` A 4514p/577792B vs B 405p/578340B；两段 maxdiff 均 1424；
- 断言全部通过：三阶段完整（独占 gap=2.53s）、`1424 ≤ 1428` 违例 0、四项指标齐备、两路账目 gap=0、历史含双流行。

### 3.4 原 ECN 网页流程在重构后对同一服务器回归（`reports/http-live-check-console-v2.txt`）

`python3 scripts/http_live_check.py http://127.0.0.1:8000` 退出码 0：

- A 畅通轮 `...-01`：标记 287 / 丢 21 / 回告 378（CE 287）/ 末段 18 pps / 降速 6 次，结论「验证通过」；
- B 屏蔽轮 `...-02`：回告实收 **0**、闸门丢弃 963 级、0 降速、末段 300 pps；
- C 运行中闸门轮 `...-03`：屏蔽前发端实收 72/闸门丢 120；屏蔽 2s 后实收**冻结 72**、丢弃增至 360；恢复 2s 后实收增至 **252**。证明 `TrialManager` 路由后原有网页闸门路径有效；服务器日志无 ERROR/Traceback。

### 3.5 真实页面 DOM 级核对（jsdom，`reports/dom-smoke-console.txt`，28/28）

环境无 Chromium/Firefox（`which` 均无），改用 jsdom@24 加载运行中服务器返回的**真实 `/` HTML 与 `/static/app.js`**（注入 canvas 2d 桩与 Node fetch；脚本先经 API 跑一轮 4s ECN 使页面首次轮询呈现 ECN 视图），在 DOM 里：等待初始化 → 断言两个样例下拉、初始 ECN 视图已渲染最近一轮（最终复测 `statMarks=91`）且双流面板隐藏 → 选「自定义」填入 7s 三阶段参数 → **真实点击 `#btnDualStart`** → 轮询断言面板出现/`body[data-mode=dual]`/Lmax 显示 `1,428` → 等轮次 `20261204-112750-D01` done → 断言最终 DOM：告警/备份均速 `0.40/0.75 Mbps`、丢包 `30/512`、最长排队 `261.6/2979.3 ms`、最大差 `1,424 B`、公平判定「✅ 满足（1,424 ≤ 1,428）」、**段表恰好 2 行**、阶段轨道 2 条色带 + 停发/恢复各 1 标记、双流结论横幅 `ok`、ECN 块带 `ecn-only` 隐藏钩子、拓扑文本填充、历史表出现「载入双流参数」按钮且点击后表单回填（时长=7）。28 项全 PASS、0 FAIL，退出码 0；该 transcript 对应按钮状态修正后的最终版 `app.js`（`node --check` 通过）。

> 说明：jsdom 不做真实排版/像素渲染，故 CSS 视觉效果与 Canvas 绘制未做截图级验证；Canvas 调用经上下文桩执行、`node --check app.js` 通过、app.js 引用的 37 个 `$()` ID 与模板 103 个 ID 交叉核对无缺失。

### 3.6 Docker Compose 核对

- 本环境 `command -v docker/docker-compose/podman/nerdctl/ctr` 均不存在，`/var/run/docker.sock` 不存在，`unshare -Ur` 被拒（无 user namespace），uid 1001 无 sudo/apt  root；**因此未能实际 `docker compose up --build`**（与上一交付报告记录的环境限制相同）。
- 已做静态核对：`docker-compose.yml` 通过 YAML 解析，含 `ecn-udp-trial`（build `.`/`Dockerfile`、`8000:8000`、卷 `./data:/app/data`、`./reports:/app/reports`、healthcheck、`restart`）与 `selftest`（profile `selftest`、`bash scripts/run_selftest.sh`、挂载 reports/data）；Dockerfile 中 5 个 `COPY` 源（requirements.txt/app/samples/scripts/tests）均存在，新文件全部位于这些目录内，镜像无需新增依赖（双流只用标准库；Flask 仍为 `requirements.txt` 的 `Flask==3.1.3`）；`.dockerignore` 未排除任何运行/样例/测试所需文件。
- 容器内 Python 3.12 与本地 3.11 兼容（全部模块带 `from __future__ import annotations`，无版本专有语法；本地 3.11 已完整跑通）。
- 在有 Docker 的机器上的预期操作：`docker compose up --build` → 浏览器开 http://localhost:8000 → 左栏②选主样例点启动；`docker compose run --rm selftest` 会在容器内复现 29 单测 + 33 + 47 断言 + HTTP 冒烟。

---

## 4. 交付前核对与过程中发现并修复的问题

1. **调度器选包等待缺陷（实测调参时发现并修复，关键）**：初版 `DualQueue.select_next` 在 `now_ns is None` 路径无条件 `cond.wait(0.2)` 后才查队列，导致队列积压时 worker 每轮仍睡满 0.2s（实测整轮 16s 只转发 552 包、最长排队 21s、三阶段脚本无法在时长内走到恢复）。改为**先查两队列长度、仅两路皆空才等待**；修复后主样例立即达到线速节拍，三阶段精确演出。修复后纯逻辑模拟与全部真实场景验证通过。
2. **一个非法样例拖垮整组加载**：`dual_steady_contention` 初版用 `alarm_stop_s == duration_s` 表达「全程不停」，被当时「stop 必须小于 duration」的校验拒绝，而 `load_dual_profiles` 整组校验失败回退成内置单样例（页面将只看到 1 个双流样例）。改为允许 `stop ≤ duration`（相等即全程发送），并让 ECN/双流两个 loader 都**逐样例 try/校验、跳过坏样例**，保证样例组健壮。
3. **页面品牌标题改动导致 HTTP 冒烟契约失败**：更新页头时 `<h1>` 一度去掉「ECN」字样，`http_smoke.py` 原有断言 `"UDP ECN 出口试跑台"` 失败；已恢复为「UDP ECN 出口试跑台 · 双流公平争用」，冒烟复跑全过。
4. **单元测试自身的场景假设修正**：段生命周期测试最初用每路 1 个包构造「第二段」，按语义第一个短包被选中后该路即空、段正确收口（另一路转独占），断言「段2含2包」错误；改为每路 20 个积压包后正确验证段重置与计数隔离。这也反向确认了段边界语义与任务定义一致。
5. **前端静态核对**：`node --check app.js` 通过；Python 全部模块/脚本 `py_compile` 通过；app.js 中 37 个 `$("id")` 与 `getElementById` 引用在模板中全部存在；Jinja bootstrap 注入的 4 个键齐备。
6. **账目闭合作为持续回归**：所有真实双流轮次（headless 三场景、live HTTP、DOM 点击轮、http_smoke 轮）均满足 `发送=到达`、`到达=入队+本路丢弃`、`转发=接收实收`，gap 全 0；工作线程异常计数全 0。
7. **清理**：已删除运行期 `data/runs/*.json`、`reports/runs-selftest/`、`reports/runs-dual-selftest/` 与所有 `__pycache__`；保留 `reports/` 下 10 份证据（2 份 JSON 报告 + 8 份控制台记录，含本次新增 4 份）。未执行 git commit（按约定仅在用户要求时提交）。

---

## 5. 复现实验的最短命令

```bash
# 方式 A：Docker（在有 Docker 的机器上，本沙箱不具备）
docker compose up --build                 # 打开 http://localhost:8000，左栏②选“双流主样例”
docker compose run --rm selftest          # 容器内全套：29 单测 + ECN 33 + 双流 47 + HTTP 冒烟

# 方式 B：本地 Python（本次实际使用；Flask 仅页面/HTTP 冒烟需要）
pip install -r requirements.txt
python3 -m unittest discover -s tests -v          # 29 单测
python3 scripts/dual_selftest.py                  # 双流三场景 47 断言 → reports/dual-selftest-result.json
bash scripts/run_selftest.sh                      # 一键全套（含 ECN 回归与 HTTP 冒烟）

python3 -m app.server &                           # 启动网页
python3 scripts/dual_http_check.py                # 对运行中服务核对主样例三阶段（退出码 0）
python3 scripts/http_live_check.py               # 原 ECN 两轮对照+闸门回归
```

本次证据原件：`reports/dual-selftest-result.json`（47/47）、`reports/dual-selftest-console.txt`、
`reports/dual-http-check-console.txt`（真实服务器三阶段）、`reports/dom-smoke-console.txt`（jsdom 页面点击 28/28）、
`reports/run-selftest-all-console.txt`（一键套件退出码 0 全量日志）、
`reports/selftest-result.json` + `http-live-check-console-v2.txt`（ECN 无回归）。

---

## 6. 未完成项与已知局限（如实说明）

1. **未在本环境实际构建/运行 Docker Compose**：沙箱无 docker CLI/daemon/sock、无 root/sudo、禁 user namespace；Compose/Dockerfile 仅完成 YAML/路径/COPY/依赖静态核对，应用已用同版本 Python 3.11 + Flask 3.1.3 直接运行验证（镜像内为 3.12，语法兼容）。首次在有 Docker 的机器上应执行 `docker compose up --build` 并按第 5 节走页面；`docker compose run --rm selftest` 可在容器内复现全部断言。
2. **未做真实浏览器截图/可视化回归**：环境无 Chromium/Firefox；UI 正确性由 `node --check`、ID 一致性、Flask test_client、对真实服务器的 HTTP 契约核对，以及 jsdom 加载真实页面/脚本并点击按钮的 28 项 DOM 断言间接保证；CSS 布局、Canvas 像素绘制、深色主题视觉未人工/截图核对。jsdom 冒烟脚本临时放在 `/tmp`、jsdom 为临时 npm 安装，**未作为仓库依赖交付**；其通过记录在 `reports/dom-smoke-console.txt`。如需要，可把该 DOM 冒烟改写为仓库内可选的 `scripts/dom_smoke.mjs` + `package.json`（依赖 jsdom）。
3. **调度器是用户态可控模型，不是内核 qdisc**：与既有 ECN 队列同一边界——队列/调度/节拍/计数在 Flask 进程内，报文与 UDP/IP 行为是真实内核 loopback；字节赤字调度保证的是「争用段内累计线上字节差 ≤ 一个最大报文」这一显式契约（确定性、可单测），不等价于 `tc` 的任何标准调度器（如 HFQ/DRR/TFQ），也未模拟真实网卡、跨主机或丢包。
4. **样例故意高负载以产生丢包与积压**：主/高负载样例的丢包数达数千、备份最长排队达数秒，这是「备份打满出口」叙事下的预期现象（用于展示本路丢包隔离与排队指标），不代表推荐配置；页面所有参数可调，`dual_steady_contention` 等样例队列更大、丢包更少。
5. **宿主调度抖动**仍会让 0.25s 瞬时速率采样出现单窗凹陷（实测偶见 0.0x Mbps 的单点）；结束指标使用全程/争用段聚合均值，断言用阈值与多采样，未受影响。更高负载机器上可增大时长或放宽 `dual_selftest.py` 余量。
6. **短时长/轻载自定义参数下争用段数可能 >2**：段在每次选包发现某路瞬时为空时收口，7s 冒烟轮曾出现 3 段（每段上界均满足、三阶段事件完整）；16s 主样例在多次运行中稳定为 2 段且独占窗口 ≈ 设定 hold。网页以阶段时间轴 + 段表如实展示所有段，不做段数硬编码。
7. **无认证/多用户/持久数据库**：与原项目一致，Flask 内置服务器 + 进程内历史（合并后最近 30 条）+ 每轮 JSON 落盘；面向可信内网演示。
8. **未提交 git**：按约定仅在用户明确要求时提交；当前工作区包含全部新增/修改，仓库基线的暂存删除/未跟踪状态为交付环境初始快照所致。如需提交，建议信息：`feat: dual-flow alarm-vs-backup fair contention sample with byte-difference bound`，并附 Co-Authored-By 行。

---

## 7. 本次交付文件清单（新增 ★ / 修改 ✎）

```
app/dual.py                 ★ 双流队列/调度器/编解码/Runner（核心）
app/manager.py              ★ ECN+双流统一管理器
app/config.py               ✎ 双流参数/样例加载与健壮性
app/server.py               ✎ TrialManager 路由、双流页面与 API
app/templates/index.html    ✎ 双流控制卡 + 双流面板 + 历史表头/bootstrap
app/static/app.js           ✎ 双流渲染/曲线/阶段轨道/段表/历史分流
app/static/styles.css       ✎ 双流样式
samples/dual_profiles.json  ★ 双流 3 样例
tests/test_dual_scheduler.py★ 18 个调度器/配置/编解码测试
scripts/dual_selftest.py    ★ 双流三场景 47 断言无头自测
scripts/dual_http_check.py  ★ 运行中服务的双流 HTTP 三阶段核对
scripts/http_smoke.py       ✎ 增加双流冒烟
scripts/run_selftest.sh     ✎ 加入双流自测步骤
docker-compose.yml          ✎ 9201/9202 loopback 说明
README.md                   ✎ 双流文档与操作/API/结构
DELIVERABLE.md              ✎ 本报告
reports/                    证据：dual-selftest-result.json、dual-selftest-console.txt、
                            dual-http-check-console.txt、dom-smoke-console.txt、
                            run-selftest-all-console.txt、selftest-result.json、
                            full-selftest-run-v2.txt、http-live-check-console-v2.txt
```
