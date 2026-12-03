# PoE 交换机换电源 · 功率核验与网线测试演练台

接入交换机要更换一只电源（PSU1 故障），网管需要先确认剩余电源（PSU2）带得动剩下的 PoE 设备。
本项目用 **FastAPI + 原生前端 + Docker Compose** 实现一个可交互演练页：

- 填写剩余电源的功率预算，勾选要断电的端口；
- 按每个端口的 **PoE 协商功率** 核算（不是 PoE 等级上限）；
- 选中门禁等关键端口，或断完仍超预算 → 方案退回，**保持原供电**；
- 样例交换机可模拟端口断电延迟与断电失败（超时 / 指令被拒，可指定故障端口）；
- 页面每 0.5s 轮询并显示每个端口的**实际供电状态**与事件日志；
- 所选端口全部确认断电后才提示「可以拆卸 PSU1」；
- 断电失败时，已断和延迟较晚才断的端口**全部回滚恢复**，回滚完成前重试被服务端锁定（HTTP 409），恢复后才可重试；
- **断电后网线测试（TDR 仿真）**：确认断电的端口可在网页发起测线，四对线在同一次连续断电中逐对回报
  正常 / 开路 / 短路与故障回波 RTT，按样例给定传播速度 `v=1.95×10⁸ m/s` 计算故障距离 `d=v×RTT/2`；
  全机同一时间只测一个端口，支持提前停测（中止）与「测线中重置」的受测口延迟复电语义。

---

## 一、需求与实现对照

| 需求 | 实现位置 | 说明 |
| --- | --- | --- |
| FastAPI 演练页 | `app/main.py`、`app/static/` | 单页应用，`GET /` 返回页面，`/docs` 自动 API 文档 |
| 填写剩余电源功率预算 | `app/static/index.html`（`#budgetInput`）、`app/models.py` | 正数校验；快捷预算 45/60/75/100W；预算随请求提交、服务端复算 |
| 勾选要断电的端口 | `index.html` 端口勾选表 + `app/static/app.js` | 10 个样例端口，含协商功率、位置、设备类型、关键标记 |
| 按端口协商功率核算 | `app/engine.py::DrillEngine.evaluate` | `剩余负载 = Σ全部端口协商功率 − Σ所选端口协商功率`；报告含当前/所选/剩余/余量 |
| 选中门禁等关键端口 → 退回并保持原供电 | `evaluate` 关键端口规则；`POST /api/plan/validate`、`POST /api/execute` | 关键端口为 `Gi1/0/1`、`Gi1/0/2`（东门/西门门禁控制器）；校验为纯函数，不触碰端口状态；执行时再权威复算，拒绝返回 400 `PLAN_REJECTED` |
| 断完仍超预算 → 退回 | `evaluate` 预算规则（`after > budget`） | 拒绝原因含超出瓦数；任何失败都不改变供电状态 |
| 模拟端口断电延迟 | `engine.py::_shutdown_worker` | 每端口延迟在 `delay_min~delay_max` 内随机（默认 0.3~1.2s），状态经历 `shutting → off`，页面可见陆续断电 |
| 模拟断电失败 | `ExecuteIn.fault_port_id / fault_mode` | 可指定一个选中端口必然失败：`timeout`（确认超时）或 `rejected`（指令被拒）；失败端口状态 `error` 且实际仍供电 |
| 页面显示实际供电状态 | `GET /api/state` + `app.js` 轮询渲染 | 每端口 5 态：供电中 / 断电延迟中 / 已确认断电 / 断电失败·仍供电 / 恢复供电中；右侧状态卡片 + 左侧行内状态 + 汇总条 + 日志 |
| 所选端口都确认断电才提示可拆 | `engine.py::_supervisor` → `phase=ready_remove` | 仅当全部 worker 成功落定才进入 `ready_remove`，横幅出现「可以拆卸故障电源 PSU1」 |
| 失败后已断和晚些才断的端口都要恢复 | `engine.py::_rollback` | supervisor 先 `gather` 全部断电作业（含延迟最长、最晚生效的端口），再对所有 `off` 端口并发执行恢复；兜底 sweep 保证所选端口全部回到 `powered` |
| 恢复后才可重试 | 运行阶段机 + `start_execution` 守卫 | `executing/rolling_back/ready_remove` 期间执行返回 409 `RUN_BUSY`；回滚结束 `phase=restored` 后才接受新执行；前端按钮与横幅重试同样按阶段门控 |
| 断电后网页挑一个已确认断电的端口测网线 | `engine.py::DrillEngine.start_cable_test`、`POST /api/cable/test` | 仅 `status=off` 的端口可测；带电端口返回 409 `CABLE_PORT_NOT_OFF`，未知端口 400 `CABLE_PORT_UNKNOWN`；端口新增 `cable_length_m` 台账（12.5~88.6m） |
| 四对线逐对回报状态与故障回波 RTT | `engine.py::_cable_worker`、`CABLE_PAIRS` | 4 对线（引脚 1-2/3-6/4-5/7-8）在同一次连续断电中按序测量，每对经历 pending→measuring→normal/open/short，回报 RTT（μs）；可调回读延迟 `readback_delay`（秒/对） |
| 逐对标明正常/开路/短路并按传播速度算故障距离 | `engine.py::_plan_faults` + `_cable_worker` | 样例给定 `v=1.95×10⁸ m/s`（约 0.65c，六类 UTP 典型值）；故障距离 `d=v×RTT/2`，正常线对距离留空、回波来自末端 `RTT=2L/v`；支持 auto/normal/open/short 场景与指定故障线对/距离（超线长自动截断） |
| 全机同一时间只测一个端口 | `start_cable_test` 互斥闸门 | 已有 `running` 测线时新请求返回 409 `CABLE_BUSY`；单测线协程串行测四对 |
| 四对在同一次连续断电中测完才出报告 | `engine.py::_finalize_cable_completed` | 四对全部落结果才生成 `report`（含 normal/open/short 计数、故障清单、逐对 RTT/距离表） |
| 提前停测标为中止 | `engine.py::stop_cable_test` + `_finalize_cable_aborted`、`POST /api/cable/stop` | 置 `abort_requested`，测线协程在对线边界停定，`status=aborted`、`report=null`，已测线对结果保留；受测口保持断电、可重新发起 |
| 测线时可重置，其他端口照常复电、受测口等作业结束 | `engine.py::reset`（测线分支）+ `_cable_worker` finally | 重置不取消测线任务：其他端口立即 `powered`，受测口保持 `testing`；阶段 `resetting`，测线协程结束后受测口自动复电并回 `idle` |
| 重置期间收到测线请求退回 | `start_cable_test` / `start_execution` 守卫 | `reset_pending` 期间测线返回 409 `CABLE_RESET_PENDING`、断电演练返回 409 `RUN_BUSY` |
| 复电后仍可查最近一笔报告或中止状态 | `engine.py::latest_cable`、`GET /api/cable/latest` | `last_cable` 独立保留最近一笔（完成/中止），支持 `?port_id=` 过滤；受测口复电、演练回 idle 后仍可查询 |
| Docker Compose 启动网页 | `Dockerfile`、`docker-compose.yml` | `docker compose up --build`，宿主 8000 端口（可用 `HOST_PORT` 覆盖），带健康检查 |
| 交付前核对并自测 | `tests/`、`scripts/selftest.py`、`docs/selftest-run.txt` | 24 项 pytest + 54 项 live HTTP 端到端 + 27 项 jsdom 前端冒烟，全部通过（见第六节） |

---

## 二、目录结构

```
/workspace
├── Dockerfile                  # python:3.12-slim + 固定依赖，CMD 启动 uvicorn:8000
├── docker-compose.yml          # 一键启动（端口 ${HOST_PORT:-8000}:8000 + healthcheck）
├── requirements.txt            # 运行时依赖（已按实测版本固定）
├── .dockerignore / .gitignore
├── app/
│   ├── main.py                 # FastAPI 路由：/、/api/health、/api/state、/api/ports、
│   │                           #   /api/plan/validate、/api/execute、/api/reset、
│   │                           #   /api/cable/test、/api/cable/stop、/api/cable/latest
│   ├── models.py               # Pydantic 入参校验（预算>0、延迟区间、测线场景/故障线对/距离）
│   ├── engine.py               # 样例交换机台账 + 核算规则 + 异步断电/回滚状态机 + TDR 测线状态机
│   └── static/
│       ├── index.html          # 演练页结构（中文运维话术，含网线测试卡片）
│       ├── styles.css          # 响应式深色日志/状态主题，无外部 CDN
│       └── app.js              # 轮询、勾选、校验/执行、测线/停测、场景按钮、日志渲染（原生 JS）
├── tests/test_drill.py         # 12 项 pytest（TestClient，覆盖断电规则与状态机）
├── tests/test_cable.py         # 12 项 pytest（测线闸门、四对报告、距离公式、中止、重置语义）
├── scripts/selftest.py         # 54 项标准库端到端自测（打运行中的服务）
├── scripts/run-dev.sh          # 无 Docker 时一键建 venv、装依赖并启动
└── docs/selftest-run.txt       # 最近一次 live 自测完整输出（54/54）
```

## 三、快速启动

### 方式 A：Docker Compose（交付约定方式）

```bash
cd /workspace
docker compose up --build
# 浏览器打开 http://localhost:8000
# 若 8000 被占用：HOST_PORT=8010 docker compose up --build
```

容器内服务：`uvicorn app.main:app --host 0.0.0.0 --port 8000`；
Compose 健康检查每 5s 访问 `/api/health`。API 交互文档：<http://localhost:8000/docs>。

### 方式 B：本地 Python 直接运行（无 Docker 时）

```bash
cd /workspace
./scripts/run-dev.sh                 # 自动创建 .venv、安装依赖并启动（默认 :8000）
# 或手动：
python3 -m venv .venv
.venv/bin/pip install -r requirements.txt
.venv/bin/python -m uvicorn app.main:app --host 0.0.0.0 --port 8000
```

> 本交付沙箱的系统 Python 为 3.11.2 且无 pip，自测时在 `/tmp` 建 venv 安装了
> `fastapi==0.165.0 / uvicorn[standard]==0.55.0 / pydantic==2.14.4`（与 `requirements.txt` 一致），
> 并以与 Dockerfile 完全相同的 uvicorn 命令实测通过。

## 四、页面操作与内置快速场景

1. **① 填预算**：默认 75W（样例交换机 10 个在线 PoE 端口协商总负载 82.25W）。
2. **② 勾端口**：默认勾选 `Gi1/0/3` 大厅高清球机（18.00W）。勾选行实时显示本地预估与实际状态。
3. **③ 模拟参数**：可调断电/恢复延迟区间，选择故障注入端口与故障类型。
4. 点 **校验方案**：服务端返回核算报告；通过后 **执行断电** 才会点亮。
5. 右侧实时状态卡 + 事件日志展示全过程；阶段横幅给出下一步动作。

四个一键场景：

- **✅ 成功路径**：预算 75W，仅断 `Gi1/0/3` → 剩余 64.25W ≤ 75W → 全断后提示可拆。
- **📉 超预算退回**：预算 40W，勾选 5 个小功率端口（合计 31.10W）→ 剩余 51.15W > 40W，拒绝。
- **🚫 选中门禁退回**：预算 90W，勾选 `Gi1/0/1` 东门门禁 → 关键端口规则拒绝（预算本身足够，专门验证关键端口闸门）。
- **⚠️ 失败回滚重试**：预算 75W，勾选 `Gi1/0/3/Gi1/0/4/Gi1/0/5`，注入 `Gi1/0/5` 超时失败
  → 其余端口陆续断电、失败端口报错 → 整体回滚恢复全部端口 → 徽标变「已恢复 · 可重试」
  → 横幅「以当前参数重新校验并执行」或把故障注入改为「无故障」后再走成功路径。

### 网线测试（TDR 仿真）操作

断电演练到达「可以拆卸电源」后，右列「网线测试」卡片的受测口下拉只会列出**已确认断电**的端口：

1. 选受测端口、设回读延迟（秒/对线，可调）、选场景：`auto` 随机故障 / `normal` 全正常 / `open` 开路 / `short` 短路；
   open/short 可再指定故障线对（1~4）与故障距离（米，留空随机、超线长截断）。
2. 点 **开始测线（四对）**：四对线在同一次连续断电中按序测量，页面实时显示每对
   待测量/测量中/正常/开路/短路、回波 RTT 与故障距离；全机此时只测这一个端口，对其他口发起会被 409 退回。
3. 点 **提前停测（标记中止）**：四对未测完即标 `aborted`、不出报告，受测口保持断电，可重新发起。
4. 测线中点 **重置演练**：其他端口立即复电、徽标转「测线中·重置待复电」，受测口等当前测线作业结束才复电，
   随后自动回空闲；重置期间任何新测线/断电请求都被退回。
5. 无论完成还是中止，受测口复电、演练回空闲后，都能用 `GET /api/cable/latest`（网页「最近一笔测线」折叠框）查到留档。

## 五、后端状态机与 API

### 阶段机（`GET /api/state` 的 `phase`）

```
idle ──execute(校验通过)──▶ executing ──全部成功──▶ ready_remove（提示可拆；可对 off 端口测线；需 reset 开下一轮）
                                │
                                └─任一端口失败─▶ rolling_back ──恢复完成──▶ restored
                                                                             │
                                            （restored 允许再次 execute；idle 同理）
ready_remove/测线中 POST /api/reset ──测线在途──▶ resetting ──测线作业结束、受测口复电──▶ idle
任意阶段 POST /api/reset（无测线在途）──取消在途作业并把全部端口归一化为 powered──▶ idle
```

- 端口运行态：`powered / shutting / off / error / restoring / testing`；其中 `error` 表示断电动作失败、
  端口实际仍供电，回滚收尾时归一化为 `powered`，失败事实保留在 `run.failures` 与日志；
  `testing` 表示测线作业中，端口保持断电（负载统计口径与 `off` 一致）。
- 回滚语义：失败由监督协程在**所有**断电作业落定后触发，因此 `off` 集合同时包含
  「先断的端口」和「延迟较长、晚些才断的端口」；恢复阶段对它们逐一执行带延迟的恢复。
- 并发闸门：`executing/rolling_back/ready_remove/resetting` 下 `POST /api/execute` 返回
  `409 {"detail":{"code":"RUN_BUSY", ...}}`；方案不通过返回 `400 {"detail":{"code":"PLAN_REJECTED","report":{...}}}`；
  参数非法由 Pydantic 返回 422。

### 测线（TDR 仿真）状态机

```
端口 off ──POST /api/cable/test──▶ testing（四对按序测，全机互斥）
   │                                  ├─四对全部落定──▶ completed（出报告，端口仍 off）
   │                                  └─POST /api/cable/stop──▶ aborted（不出报告，端口仍 off，可重测）
   └─测线中 POST /api/reset ──▶ resetting：其他口立即复电，受测口 testing 保持
                                  └─测线协程结束──▶ 受测口 powered，回 idle；last_cable 留档可查
```

- 距离口径：故障回波往返时间 RTT（μs），故障距离 `d = v × RTT / 2`，`v=1.95×10⁸ m/s`；
  正常线对无故障点，回波来自线缆末端 `RTT = 2L/v`（L 为该口线缆长度），距离列留空。
- 测线场景：`auto`（约 6 成概率随机一对开路/短路，用于演示）、`normal`（四对全正常）、
  `open` / `short`（可指定故障线对 `fault_pair` 与故障距离 `fault_distance_m`，距离超线长自动截断）。
- 错误码：带电端口 `CABLE_PORT_NOT_OFF`(409)、未知端口 `CABLE_PORT_UNKNOWN`(400)、
  全机忙 `CABLE_BUSY`(409)、重置中 `CABLE_RESET_PENDING`(409)、无在途测线却停测 `NO_CABLE_RUNNING`(409)。

### API 一览

| 方法 | 路径 | 作用 |
| --- | --- | --- |
| GET | `/api/health` | 健康检查 `{status:"ok"}`（Compose healthcheck 使用） |
| GET | `/api/state` | 完整快照：阶段、当前 run、10 端口实际状态、汇总负载、当前/最近一笔测线、最近 200 条日志、模拟默认值 |
| GET | `/api/ports` | 端口台账 + 实时状态 + 汇总（轻量） |
| POST | `/api/plan/validate` | 入参 `{budget_w, port_ids}`；纯核算，返回 `ok/reasons/warnings/各项功率/关键端口`，不改状态 |
| POST | `/api/execute` | 入参在 validate 基础上增加 `delay_min/delay_max/restore_delay/fault_port_id/fault_mode`；服务端复算并启动异步演练，立即返回 `{ok,run_id,phase}` |
| POST | `/api/reset` | 取消在途任务、全部端口恢复初始供电；测线在途时其他口立即复电、受测口等测线结束（阶段 resetting） |
| POST | `/api/cable/test` | 入参 `{port_id, readback_delay, scenario, fault_pair?, fault_distance_m?}`；对已断电端口发起四对线 TDR 测线，返回 `{ok,test_id,status}` |
| POST | `/api/cable/stop` | 提前停测当前测线（可带 `?port_id=` 校验），标记中止、不出报告 |
| GET | `/api/cable/latest` | 最近一笔测线（完成报告或中止状态），可 `?port_id=` 过滤；复电/重置后仍可查 |

### 样例台账（协商功率，合计 82.25W；含每口线缆长度，供 TDR 测距）

| 端口 | 设备 | 协商 W | 线缆 m | 关键 |
| --- | --- | --- | --- | --- |
| Gi1/0/1 | 东门门禁控制器 | 6.50 | 45.0 | 是（门禁） |
| Gi1/0/2 | 西门门禁控制器 | 6.50 | 52.0 | 是（门禁） |
| Gi1/0/3 | 大厅高清球机 | 18.00 | 38.5 | — |
| Gi1/0/4 | 走廊半球摄像机 | 7.20 | 67.2 | — |
| Gi1/0/5 | 办公区 Wi-Fi 6 AP | 12.95 | 29.8 | — |
| Gi1/0/6 | 前台 IP 话机 | 6.30 | 55.0 | — |
| Gi1/0/7 | 会议室视频终端 | 8.50 | 73.4 | — |
| Gi1/0/8 | 仓库半球摄像机 | 7.00 | 88.6 | — |
| Gi1/0/9 | 弱电间接入交换机 | 3.80 | 12.5 | — |
| Gi1/0/10 | 茶水间半球摄像机 | 5.50 | 61.7 | — |

## 六、实测结果（交付前已执行）

测试环境：Linux 7.0（x86_64），Python 3.11.2 独立 venv（`--without-pip` + get-pip 引导），
FastAPI 0.165.0 / Uvicorn 0.55.0 / Pydantic 2.14.4 / pytest 9.2.0 / httpx 0.29.0；Node v22.23.4 + jsdom 24.1.3。

1. **静态检查**：`python -m compileall app tests scripts` 通过；`node --check app/static/app.js` 通过；
   `docker-compose.yml` 经 PyYAML 解析结构正确（服务 `poe-psu-drill`，含 healthcheck）。
2. **pytest 单元/状态机测试**：`python -m pytest tests/ -q` → **24 passed**
   （`test_drill.py` 12 项原有断电/回滚用例 + `test_cable.py` 12 项测线用例）。测线用例覆盖：
   带电口拒绝 409、未知口 400、参数非法 422、四对全正常报告与 `RTT=2L/v`、开路/短路 `d=v×RTT/2`
   距离公式（24m/18m）、超线长距离截断到 38.5m、全机互斥 409、提前停测中止且部分线对、
   无在途测线停测 409、测线中重置（其他口立即复电/受测口 testing 保持/作业结束自动复电回 idle/
   重置期间测线与断电请求均退回）、复电后最近一笔按端口过滤可查。
3. **Live HTTP 端到端自测**：以与 Dockerfile 相同的命令启动 uvicorn，
   运行 `python scripts/selftest.py http://127.0.0.1:<port>` → **54 通过 / 0 失败**，
   完整输出留存于 [`docs/selftest-run.txt`](docs/selftest-run.txt)。在原 32 项断电链路之外新增 22 项测线链路：
   带电/未知口闸门、两口互斥、测线中重置的复位时序与请求退回、停测中止、重测成功、
   正常 RTT、开路/短路 18m 定位、超线长截断、首页测线元素。
   自测中发现并修复了两个真实缺陷：
   ① 测线接口初版为同步 `def`，在线程池里 `asyncio.create_task` 取不到事件循环而 500，已改为 `async def`；
   ② RTT 先四舍五入到 0.01μs 再反算距离，短距离（24m→0.246μs）误差被放大，已改为用未舍入 RTT 算距离、展示保留 4 位小数。
4. **前端运行时冒烟（jsdom 真实加载 index.html + app.js，mock fetch 驱动）**：**27 项断言全部通过、
   无未捕获异常/console.error**。验证了测线卡片与四对线网格渲染、无断电口时按钮禁用、断电后下拉只列 off 口、
   测线中端口卡 `st-testing` 与表单/按钮互斥禁用、停测中止文案、测线中重置的 `resetting` 徽标与横幅、
   作业结束回 idle 后「最近一笔测线」留档、完成报告 4 行表格与开路/短路样式与 18m 数字。
   自测中发现并修复了一个前端缺陷：测线下拉每次轮询重建 `innerHTML` 后选中值被清空，已恢复原选择。
5. **手工抽查（真实服务）**：对 `Gi1/0/3` 走 `auto` 场景，四对中随机出现「第 3 对开路 22.18m（RTT 0.2275μs）」，
   其余正常线对末端 RTT=0.3949μs（对应线长 38.5m）；重置复电回 idle、十口全供电后，
   `GET /api/cable/latest?port_id=Gi1/0/3` 仍返回该报告，其他端口过滤返回空。
6. **服务日志**：整个测试过程 uvicorn 输出无 Traceback、无 500（400/409 为预期业务响应）；
   `/docs` 与 `/openapi.json` 均 200，9 个 API 路径全部注册（含 3 个 `/api/cable/*`）。

复跑命令：

```bash
# 后端测试（无需先起服务）
/tmp/poe-venv/bin/python -m pytest tests/ -q          # 或 .venv/bin/python -m pytest tests/ -q

# 起服务后跑 live 自测
.venv/bin/python -m uvicorn app.main:app --host 127.0.0.1 --port 8000 &
.venv/bin/python scripts/selftest.py http://127.0.0.1:8000
```

## 七、未完成项 / 已知限制

1. **未在本沙箱实跑 Docker Compose**：该环境没有 `docker`/`podman` 二进制、没有
   `/var/run/docker.sock`，且当前用户无 sudo/root，因此无法在此执行 `docker compose up --build`。
   已做到：Compose YAML 解析校验通过；Dockerfile 为标准 `python:3.12-slim` 写法；
   镜像内安装的三个依赖已在同版本号下于 Python 3.11 环境安装并完成全部实测；
   容器启动命令与实测命令逐字一致。**建议在具备 Docker 的验收环境执行一次
   `docker compose up --build` 做最终确认**（预期健康检查通过、`http://localhost:8000` 可打开、
   右列出现「网线测试（TDR 仿真）」卡片）。
2. 演练与测线状态保存在 **FastAPI 进程内存**中（单实例设计）：容器重启即回到初始样例，
   测线历史 `last_cable` 也只留最近一笔；未做持久化、多副本共享与用户鉴权/操作审计。定位为内网教学/演练工具。
3. 交换机与 TDR 均为**仿真模型**：断电/回读延迟是随机计时、断电失败由页面显式注入，
   测线故障剧本由场景参数（auto/normal/open/short）决定，未对接真实交换机的 SNMP/SSH/Netconf/TDR MIB，
   也没有真实线缆的脉冲采样；传播速度取六类 UTP 典型定值 `1.95×10⁸ m/s`，未按实际线缆材质修正。
4. 前端已通过 jsdom 级交互与控制台错误检查，但**未做真实浏览器（Chrome/Firefox）截图与
   跨浏览器/移动端真机验证**；CSS 已做响应式断点（1080px / 560px，测线四对网格在窄屏降为两列）。
5. 按仓库约定，**未自动创建 git commit**；全部交付文件目前为工作区未跟踪/未提交状态，
   如需提交可告知，我会按规范在分支上提交并附 Co-Authored-By 行。

## 八、验收建议路径（人工）

`docker compose up --build` → 打开页面 → 点「🚫 选中门禁退回」看红色退回且状态不变 →
点「📉 超预算退回」看核算差额 → 点「✅ 成功路径」看逐口断电与绿色「可以拆卸 PSU1」→
在右列「网线测试」卡片选已断电端口、回读延迟调小、场景选 `open` 指定第 2 对/18m → 开始测线，
看四对逐对回报与报告中的开路 18m（RTT 与 d=v×RTT/2 一致）→ 再发起一次测线并在中途「提前停测」，
看出「中止」且不出报告、受测口仍断电 → 重新发起测线后立即点「重置演练」，
看其他口立即复电、受测口显示「测线中·重置待复电」并在测线结束后自动复电回空闲 →
用「最近一笔测线」确认留档可查 → 重置 → 点「⚠️ 失败回滚重试」观察断电失败、全量恢复与重试解锁。
