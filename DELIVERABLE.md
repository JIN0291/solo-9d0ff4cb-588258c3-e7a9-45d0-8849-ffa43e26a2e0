# 交付报告：Flask UDP ECN 出口试跑页

- 日期：2026-12-04
- 交付目录：`/workspace`（git 仓库 `main` 分支，初始提交 `5954fd3` 之后的全部新增/修改均在工作区，未代为提交）
- 自测报告原件：`reports/selftest-result.json`（33/33 断言）、`reports/full-selftest-run.txt`（一键全流程日志）、`reports/http-live-check-console.txt`（真实 HTTP 对照 + 闸门切换日志）

---

## 1. 需求与实现对照

| 需求 | 实现 | 状态 |
| --- | --- | --- |
| 用 Flask 做 UDP 出口试跑页 | `app/server.py` 提供页面与 9 个 JSON API；`app/templates/index.html` + 原生 JS/CSS 单页（无 CDN 依赖，离线可用） | ✅ |
| 确认出口 ECN 标记能否传到接收端 | 出口用真实 `sendmsg(IP_TOS=CE)` 改写 IP 首部 ECN 位；接收端用 `IP_RECVTOS`+`recvmsg` 读实收 TOS；页面与报告同时给出“出口标记数”和“接收端实收 CE 数”，每次实验二者相等 | ✅ 实测 |
| 并让发端降速 | 发端控制环每 0.5s 按本轮新增 **CE 回告** 乘性降速（默认 ×0.6，下限初值 5%）；畅通组 300→20 pps、降速 6 次 | ✅ 实测 |
| 测试在本地实发 UDP | 发端/出口入口/出口转发/接收端/回告监听均为真实 `AF_INET SOCK_DGRAM` 套接字，报文经 127.0.0.1 内核协议栈；ECN 是真实 IP TOS 位而非载荷模拟 | ✅ 实测 |
| 队列到标记线只给支持 ECN 的包打标 | `app/queue.py::EgressQueue.admit`：`qlen >= mark_threshold` 且 ECN 为 ECT(0)/ECT(1) 才改写 CE；`ECN=00` 永不打标（单测覆盖 ECT0/ECT1/DSCP 保留/非 ECT） | ✅ 单测+实测 |
| 队列满了丢掉新到的包 | `qlen >= capacity` 时新包直接丢弃并计数（tail drop），丢弃发生在 ECN 分类之前 | ✅ 单测+实测 |
| 接收端从实收报文读到标记后回告，拥塞持续时继续回告 | 接收端**每收到一个数据报**就按其实收 TOS 编码一条回告（含 seq/tos/CE 标志）；拥塞期 CE 报文持续到达 → CE 回告持续 | ✅ 实测 |
| 发端只按本轮收到的回告降速 | 每轮 Run 参数/计数/速率全部归零，速率仅在控制环读到“本轮累计回告增量”时改变；`fb_delta==0`（回告中断）时速率严格不变；无回告不借助任何队列侧信息 | ✅ 对照实测 |
| 网页可屏蔽回告后用同一负载重跑 | 表单“本轮屏蔽回告”复选框 + 运行中“屏蔽/恢复回告”闸门按钮 + 历史“载入参数” + “同负载重跑”；样例 `blocked` 即同一拥塞参数的屏蔽版 | ✅ 实测（含运行中切换） |
| 显示标记数、丢包数、回告次数、实际发包速率 | 四张核心指标卡（另有实收/CE、队列/目标速率、曲线、拓扑节点、结论横幅、历史表）；速率为 0.25s 计数差分的瞬时 pps/Mbps，结束后给末段中位数与全程均值 | ✅ |
| Docker Compose 启动 | `Dockerfile`（python:3.12-slim + Flask 3.1.3 + healthcheck）、`docker-compose.yml`（web 服务 8000 端口 + 可选 `selftest` profile）、`.dockerignore` | ✅ 文件齐备并通过 YAML/路径静态核对；⚠️ 本环境无 docker CLI/daemon，未实际 `compose build` |
| 附带能使队列拥塞的样例负载 | `samples/profiles.json` 4 个样例；主样例 300pps×1000B≈2.47Mbps 对 1Mbps 出口（服务≈121pps），实测必然过标记线并丢包 | ✅ 实测 |
| 交付前核对改动 | 11 个单元测试、33 条无头断言、Flask test_client 冒烟、对运行中服务器的真实 HTTP 两轮+闸门验证、JS/Python 语法检查、HTML/JS 元素 ID 一致性检查 | ✅ 见第 4 节 |
| 写明实现内容、实测结果、未完成项 | 本文件 + `README.md` | ✅ |

## 2. 实现内容要点

**进程内四角色、六线程、三个 UDP 端口（均在容器/主机 loopback）**

- `app/ecn.py`：ECN 常量与 `recv_udp_with_tos`（recvmsg + `IP_TOS` cmsg）、`send_udp_with_tos`（sendmsg + `IP_TOS` cmsg 逐包指定 TOS）。
- `app/protocol.py`：数据报文 `!4sBBIIQH` 24B 头（magic `ECN1`、run_id、seq、monotonic 时间戳、body_len）+ 确定性填充；回告 `!4sBBIIBQ` 23B（magic `FBK1`、CE 标志、run_id、seq、实收 TOS）。
- `app/queue.py`：有界队列 + `threading.Condition`；准入三规则（满则丢 → 分类 ECT → 越线且 ECT 则标 CE）；完整计数器（arrivals/dropped/marked/ect/non_ect/forwarded/ce_forwarded/max_depth）与快照。
- `app/runner.py`：`TestRunner` 生命周期（start/stop/gate/current/history/wait_until_finished）、`Run` 状态与 `Counters`；发端节拍器（perf_counter 调度、滞后保护）+ 控制环（CE 乘降、连续干净窗口缓慢恢复且上限初值、**无回告不动**）；出口 worker 按 `wire_bytes*8/egress_mbps` 节拍转发；接收端读 TOS→计数→每包回告→闸门；0.25s 采样时间线；时长结束后停发→排空队列（最多 5s）→等在途回告→关停线程→生成结论并落盘 `data/runs/<run_id>.json`。
- 所有 UDP 套接字在工作线程启动前于监督线程统一创建并 `bind` 完成，消除首包早于绑定的竞态（重构后账目严格闭合，见下）。
- `app/server.py`：Flask 工厂 + 路由；`app/config.py` 参数校验/约束与样例加载；页面注入 bootstrap JSON，前端轮询 0.6s、Canvas 自绘双轴曲线（速率左轴、队列/计数右轴，5 条序列可开关）。

**对照实验设计**：`congested`（畅通）与 `blocked`（屏蔽）使用完全相同的负载与队列参数，唯一差异是回告闸门；另有 `no_ecn`（同拥塞但不置 ECT）与 `light`（轻载）。自测脚本 `scripts/selftest.py` 以断言形式固化预期并输出 JSON。

## 3. 实测结果（本机真实执行）

**环境**：Linux 6.8.0-147-generic（容器主机名 `160743955fe7`），Python 3.11.2；Flask 3.1.3 仅安装在隔离用户站点供本地验证（容器内按 `requirements.txt` 安装）。执行时间 2026-12-04 06:51–06:59。

### 3.1 ECN 位真实链路探针（开发期）

独立探针在 loopback 上发送 TOS `0x02/0x01/0x00/0x03`，接收端 `IP_RECVTOS` 均原样读回（ECN=2/1/0/3）；`sendmsg(IP_TOS=0x03)` 改写也被读为 CE。该断言已固化为 `tests/test_protocol_ecn.py::test_ecn_bits_survive_loopback_and_ce_rewrite`，随单测通过。

### 3.2 单元测试：11/11 通过

```
Ran 11 tests in 0.052s — OK
```

覆盖：标记线边界（qlen<阈值不标、qlen==阈值标 ECT0/ECT1→CE、DSCP 高 6 位保留）、非 ECT 越线不标、容量满丢新包、出队/转发计数、非法配置拒绝、协议编解码/坏 magic、真实 ECN 套接字往返。

### 3.3 四场景无头自测：33/33 断言通过（最终代码，`reports/selftest-result.json`）

公共拥塞参数：300 pps × 1000B 载荷、出口 1.0 Mbps、队列容量 100、标记线 20、降速乘子 0.6、控制周期 0.5s。

| 场景 | 时长 | 发送 | 实收 | 出口标记 CE | 接收端 CE | 队列丢包 | 回告实收(CE) | 闸门屏蔽 | 降速次数 | 初→末段速率(中位数) | 降幅 | 账目 gap |
| --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- |
| **A 畅通** | 8s | 439 | 418 | **286** | **286** | 21 | **418（CE 286）** | 0 | **6** | 300 → **20 pps** | **93.3%** | 0 |
| **B 屏蔽回告** | 8s | 2389 | 1053 | 1019 | **1019** | **1336** | **0** | 1053 | **0** | 300 → **299.8 pps** | 0.1% | 0 |
| **C 关 ECN** | 6s | 1578 | 731 | **0** | **0** | 847 | 731（全 Not-ECT） | 0 | 0 | 300 → 299.8 | 0.1% | 0 |
| **D 轻载** | 5s | 200 | 200 | 0 | 0 | 0 | 200 | 0 | 0 | 40 → 40 | 0 | 0 |

关键结论（与需求逐条对应）：

- **标记端到端可达**：A/B 中出口标记数与接收端读到的 CE 数完全相等（286=286；1019=1019），证明 CE 位经“出口转发 UDP → 接收端 recvmsg”真实传递。
- **回告畅通驱动降速**：A 中控制环秒级轨迹为 300→180（t≈0.5s）→108→64.8→38.9→23.3→15（下限），t≈3s 队列排空（qlen=0）、标记停止，之后缓慢恢复到 23.6 pps；全程 6 次降速、4 次恢复。
- **屏蔽回告即切断因果**：B 中发端回告口实收恒为 0（接收端 1053 条回告被闸门计数丢弃），`reductions=0`、目标速率全程 300、全程实际均值 289.6 pps；队列持续满载（max_depth=100），丢包 1336。注意 B 的接收端仍读到 1019 个 CE——说明“标记到达”本身不依赖回告，**没有回告闭环发端就不会降速**，正是要求的对照。
- **只标 ECN**：C 关闭 ECN 后同样拥塞、丢包 847，但标记/CE 均为 0，TOS 分布 `{0:731}`；D 轻载队列峰值仅 3 包，无标记无丢包。
- **账目闭合**：套接字预绑定重构后四个场景均 `sent = recv + dropped`（gap=0）。

断言清单（33 条）含阈值化预期（如 A 要求 marks/recv_ce≥20、fb≥100、reductions≥1、降幅≥15%；B 要求 fb_received==0、fb_blocked≥100、target 维持初值 98%、avg≥初值 85%、drops≥100 等），全部 PASS；`thread_errors=0`、四场景 `status=done`。

### 3.4 Flask HTTP 层

- `scripts/http_smoke.py`（test_client，最终代码，见 `reports/full-selftest-run.txt` 第 3 段）：`GET /` 200 且含标题；`/api/health`、`/api/profiles`（4 样例）、非法参数 400；`POST /api/runs` 启动 5s 轮询至 done（容器前最后一轮实测 run `20261204-065801-01`：标记 250 / 丢包 7 / 回告 342（CE 250）/ 260→24 pps / 降速 5 次）；`/api/runs/<id>`、history、gate 切换均通过。
- `scripts/http_live_check.py` 对**真实运行的 Flask 服务器**（TCP 回环 + JSON 轮询，日志 `reports/http-live-check-console.txt`）：
  - A 轮秒级输出完整复现降速阶梯（t=0.5 目标已 180、t=3 队列归零、最终 283 标记/22 丢包/376 回告/283 CE/18 pps/6 降速，结论横幅“验证通过”）。
  - B 同负载屏蔽：回告列全程 `0`，最终 784 标记/980 丢包/0 回告/末段 300 pps/0 降速，结论“回告中断：标记无法驱动发端降速”。
  - **运行中闸门切换（C 段）**：一轮 8s 畅通试跑中，`POST /api/runs/gate {blocked:true}` 后 1s 基线为发端实收 72、闸门丢弃 120；屏蔽 2s 后发端实收**冻结在 72**、丢弃增至 360；恢复闸门 2s 后实收增至 **253**。证明网页按钮对应的实时中断/恢复路径有效。
- 页面资源：`GET /` 200（约 18KB，含注入的 defaults/profiles JSON）、`/static/app.js` 200（19.6KB）、`/static/styles.css` 200（14KB）；`node --check app.js` 通过；Python 全部模块 `py_compile` 通过；app.js 引用的 20 个元素 ID 在模板中全部存在。
- 服务器运行日志无 ERROR/Traceback。

### 3.5 Docker Compose 核对

本环境 `docker` CLI 与 `/var/run/docker.sock` 均不存在，**未能实际 `docker compose build/up`**。已做的静态核对：`docker-compose.yml` 通过 YAML 解析，含 `ecn-udp-trial`（build context `.`、`8000:8000`、卷挂载 `./data`、`./reports`、healthcheck）与 `selftest`（profile `selftest`、`bash scripts/run_selftest.sh`）；Dockerfile 的 5 个 `COPY` 源（requirements.txt/app/samples/scripts/tests）均存在；镜像内 Python 3.12 与本地 3.11 均兼容（代码全部带 `from __future__ import annotations`，无版本专有语法）。

## 4. 交付前改动核对

- 测试命令：`PYTHONPATH=<flask-site> bash scripts/run_selftest.sh` → 退出码 0；单元 11/11、自测 33/33、HTTP 冒烟 8 项全过。
- 自查中发现并修复的问题：
  1. `config.PARAM_LIMITS` 误把 `(int,float)` 元组当转换函数 → 改为 `int/float` callable（否则样例加载回退内置、4 个样例变 1 个）。
  2. 末段速率最初取时间线最后 4 点，把“时长结束后排空期停发的 0 采样”误算成降速 → 改为只取发端停止前采样，并对最近 6 点取中位数，抗宿主调度抖动（实测中曾观测到一次约 100ms 的整机调度卡顿导致单采样 28.7pps）。
  3. “恢复次数”在速率已达初值上限时仍计数 → 改为仅速率实际增加才计。
  4. 线程启动竞态导致每轮恰好 1 个首包在 socket bind 前到达 → 套接字改为线程启动前统一创建绑定；修复后四场景账目 gap 全为 0。
  5. Dockerfile 初版漏拷 `tests/`（compose selftest 服务需要）→ 已补。
- 工作区最终文件见仓库树（23 个交付文件 + 3 份 reports 证据）；运行期 `__pycache__`、`data/runs/*.json`、临时快速报告已清理；`.gitignore` 已忽略缓存与运行期 JSON。
- 未执行 git commit（按约定仅在用户要求时提交）；如需提交，建议信息：`feat: Flask UDP ECN egress trial page with queue marking, feedback loop and A/B self-tests`，并附 Co-Authored-By 行。

## 5. 未完成项与已知局限（如实说明）

1. **未在本环境实际构建/运行 Docker**：沙箱无 docker CLI/daemon；Compose 仅完成静态校验。首次在有 Docker 的机器上应执行 `docker compose up --build` 并按 README 走一遍页面；`docker compose run --rm selftest` 可在容器内复现全部自测。
2. **出口队列是用户态可控模型，不是内核 `tc` qdisc**：策略语义对齐 `tc red ... ecn`（标记线标记 ECT、满限尾丢），但队列/节拍/计数在 Flask 进程内实现；优点是计数与对照实验精确可核对，局限是不经过真实网卡 qdisc、不验证内核 ECN 标记行为（IP 层 ECN 位本身是真实的）。若后续要接真实 `tc`，可把 `EgressQueue` 替换为 `tc qdisc add ... red limit min max ecn` + 以接收端 CE 计数/`tc -s` 取数。
3. **仅单机 loopback**：三角色同进程、地址 127.0.0.1；未验证跨主机/跨容器网络（compose 当前也是单容器内 loopback；UDP 9101-9103 不发布）。跨主机部署需把三个端口/地址参数化并考虑防火墙。
4. **回告屏蔽是应用层闸门**（接收端在发送回告前计数丢弃），等价于“回告路径中断”的可复现实验，但不是真实链路丢包；`scripts/http_live_check.py` 的闸门切换证明了计数冻结/恢复，未模拟随机丢回告。
5. **无认证/多用户/持久化数据库**：Flask 内置服务器 + 进程内历史（最近 30 条）+ 每轮 JSON 落盘；面向可信内网演示与网管实验，不适合直接暴露公网。
6. **速率控制是教学化 AIMD 变体**：乘性降速 + 两干净周期后缓慢恢复（×1.12，上限初值），参数可调但不宣称等价于任何标准 ECN 拥塞控制（如 DCTCP）；其作用是清晰证明“回告→降速”因果链。
7. **宿主调度抖动**会让瞬时 pps 采样出现单点头（已用中位数末段指标缓解）；高负载机器上如需更严格阈值，可增大时长或在 `scripts/selftest.py` 调整断言余量。
8. 页面未做浏览器端自动化截图（环境无 Chromium）；UI 正确性由模板/JS 语法、元素 ID 一致性、API 数据契约与 HTTP 轮询日志间接保证。

## 6. 复现实验的最短命令

```bash
# 一键（本地，需 python3；HTTP 冒烟步骤需要 Flask）
pip install -r requirements.txt          # 或使用已装好 Flask 的解释器
bash scripts/run_selftest.sh             # 11 单测 + 33 断言四场景 + HTTP 冒烟

# 网页
python -m app.server                     # 打开 http://localhost:8000
# 另一终端：真实 HTTP 两轮对照 + 运行中闸门验证
python3 scripts/http_live_check.py

# Docker
docker compose up --build                # 网页验证
docker compose run --rm selftest         # 容器内自测
```
