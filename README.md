# multi agent

低成本多 Agent 编排系统。以一个总控 Agent 负责规划与派发，统合多个免费/低价 Agent（API / Web / App 三类）协同完成长链任务。

架构设计见 [docs/architecture.md](docs/architecture.md)。

## 核心约束

1. **成本优先**：以免费额度为主，付费额度只给总控和关键判断。
2. **安全优先**：总控不持有全系统权限，执行放进沙箱。
3. **可观测优先**：不靠「问 Agent 干完了吗」汇总状态，靠结构化 trace。

## 分层

```
L6  控制层（外置总控：出计划、做验收）
L5  观测与人机闸门
L4  会话运行时（每 session 一个实例）
L3  调度与状态机
L2  能力注册表 + 全局配额账本（全局单例）
L1  agent 适配层（API / Web / App 三种 driver）
```

控制层只往下传「结构化计划」，不直接碰 L1；执行与配额仍由 L2/L3 收口。

## 本地开发

```bash
python3 -m venv .venv && source .venv/bin/activate
pip install -e ".[dev]"
pytest
```

### Git 钩子（新克隆仓库需执行一次）

部分 AI 工具链会在写盘时给 Markdown 追加 AIGC 水印（文件头的 front matter 与文末的生成声明）。
仓库内置了 pre-commit 钩子自动剥离，避免污染提交历史：

```bash
git config core.hooksPath .githooks
```

手动清理已有文件：

```bash
python3 scripts/strip_aigc.py docs/ README.md
```

确实需要提交带水印原文时用 `git commit --no-verify` 绕过。

## Web 控制台

`src/api/` 提供 HTTP 层，把注册表、配额账本、会话运行时暴露成 API，并附一个单页可视化面板。

```bash
source .venv/bin/activate
uvicorn api.app:app --app-dir src --reload
# 默认监听 http://127.0.0.1:8000，浏览器直接打开即是控制台
```

默认只监听 127.0.0.1，不对外暴露。

### 接口

| 方法 | 路径 | 说明 |
| --- | --- | --- |
| POST | `/api/dispatch` | 提交任务，立即返回 `202` 与 `task_id`，不阻塞 |
| GET | `/api/tasks/{task_id}` | 查任务状态、阶段、进度百分比、输出、错误 |
| GET | `/api/tasks?limit=20` | 最近任务列表 |
| POST | `/api/tasks/{task_id}/cancel` | 取消排队中的任务（执行中无法中断） |
| GET | `/api/overview` | provider 状态、剩余额度、能力清单、session 统计、队列水位 |
| GET | `/api/trace?limit=40` | 最近事件流 |
| GET | `/` | 控制台页面（自动轮询任务进度） |

### 目标级编排接口

单任务是「一个能力、一次调用」，目标级编排是「一句话目标 → 多步有依赖的执行」。这一层把
`src/control/` 的四个契约文件原样暴露成 HTTP，于是浏览器、脚本、外部强 agent 都能当控制 agent：
系统出材料、控制方回计划、系统执行、控制方验收。

| 方法 | 路径 | 说明 |
| --- | --- | --- |
| POST | `/api/orchestration` | 提交目标，返回 `orchestration_id` 与 `plan_request`（出计划要的材料） |
| GET | `/api/orchestration?limit=20` | 最近编排列表 |
| GET | `/api/orchestration/{id}` | 进度概览：阶段、步骤状态、消耗、日志尾部 |
| GET | `/api/orchestration/{id}/state` | 完整状态（含步骤输出与完整日志） |
| GET | `/api/orchestration/{id}/plan-request` | 出计划材料（目标、可用能力、步数上限、计划模板） |
| PUT | `/api/orchestration/{id}/plan` | 回填计划，先校验后落盘；不合规返回 `422` |
| GET | `/api/orchestration/{id}/review-request` | 验收材料（各步骤结果、剩余轮次） |
| PUT | `/api/orchestration/{id}/review` | 回填验收结论：`done` / `retry` / `abort` |
| POST | `/api/orchestration/{id}/advance` | 推进一步：接计划 / 跑就绪步骤 / 接验收 |

页面底部的「目标级编排」面板就是这套接口的可视化版本：填目标 → 改模板里的计划 → 提交并推进 →
跑完给验收结论。

编排示例：

```bash
# 1. 提交目标，拿到出计划要的材料
curl -X POST http://127.0.0.1:8000/api/orchestration \
  -H 'Content-Type: application/json' \
  -d '{"goal":"把这周的会议纪要汇总成三点"}'

# 2. 回填计划（capability 必须来自 plan_request 里的 capability_must_exist）
curl -X PUT http://127.0.0.1:8000/api/orchestration/<id>/plan \
  -H 'Content-Type: application/json' \
  -d '{"steps":[{"step_id":"sum","capability":"text.summarize","prompt":"压缩纪要"},
                {"step_id":"gen","capability":"text.generate","prompt":"写成三点","depends_on":["sum"]}]}'

# 3. 推进到待验收，再给结论
curl -X POST http://127.0.0.1:8000/api/orchestration/<id>/advance
curl -X PUT  http://127.0.0.1:8000/api/orchestration/<id>/review \
  -H 'Content-Type: application/json' -d '{"action":"done"}'
curl -X POST http://127.0.0.1:8000/api/orchestration/<id>/advance
```

两步足够走完：`planning → running → reviewing → done`。阶段不对的写操作返回 `409`，
计划不合规返回 `422` 且不落盘——半份计划被推进比不跑更糟。

派发示例：

```bash
# 1. 提交，立刻拿到 task_id
curl -X POST http://127.0.0.1:8000/api/dispatch \
  -H 'Content-Type: application/json' \
  -d '{"capability":"text.generate","prompt":"把这段纪要压成三点"}'
# => {"task_id":"729e587b...","state":"queued","poll":"/api/tasks/729e587b..."}

# 2. 轮询进度
curl http://127.0.0.1:8000/api/tasks/729e587b...
# => {"state":"running","stage":"执行中","percent":60,"terminal":false, ...}
```

### 异步派发的取舍

- **为什么异步**：真实 Web/App driver 是分钟级的，同步 dispatch 会撞 HTTP 超时。现在提交与执行解耦，
  连接只在入队时占用，执行慢只是任务状态推进慢。
- **进度从 trace 派生，不另造上报系统**：`src/api/tasks.py` 里的 `STAGE_TABLE` 把已有 trace 事件
  映射成阶段与百分比（`task.received`→10%，`quota.reserved`→30%，`driver.*`→60%，
  `quota.settled`→85%，`task.finished`→100%）。trace 是唯一事实源，前端展示与日志不会对不上。
- **worker 默认 1 个，串行执行**：免费额度多路并行会互相触发 429，且「预扣 → 执行 → 结算」本来就是
  串行语义。要提吞吐应该加等价 provider，而不是加线程。
- **取消只对排队任务生效**：执行中的任务在别的线程里，无法安全中断，接口如实返回 `409` 而不是假装停了。
- **任务记录在进程内存**（默认保留 200 条，只淘汰已完成的）。进程重启后队列清空，配额账本仍在
  SQLite 里，不会丢额度。

### 其他取舍

- **进程内单例**：`AppState` 持有 registry 与 session，多 worker 部署会各持一份内存状态；配额账本在
  SQLite 里是共享的，但统计与状态机不共享。真要多进程需要把账号状态与任务队列也下沉到账本层。
- **未做鉴权**：定位是本地工具，靠只监听回环地址防护。若要远程访问，先加 token 鉴权再改 host。

## 控制 agent（总控）接入

总控不是进程内的硬编码流程，而是**外置 agent**：系统把目标写成请求文件交给它，它写回结构化计划；
跑完再把结果交回去验收。总控只决定「做什么」，运行时决定「谁来做、花多少」。详见
[docs/control-agent.md](docs/control-agent.md)。

契约是 `data/control/<orchestration_id>/` 下的 4 个文件：

| 文件 | 方向 | 内容 |
| --- | --- | --- |
| `plan_request.json` | 系统 → 总控 | 目标、可用能力、约束、历史摘要 |
| `plan.json` | 总控 → 系统 | `steps[]`：step_id / capability / prompt / depends_on / timeout_s |
| `review_request.json` | 系统 → 总控 | 每步状态、provider、消耗、输出 |
| `review.json` | 总控 → 系统 | `action`：done / retry / abort |

```bash
export PYTHONPATH=src
python -m control.cli submit --goal "调研三家竞品定价并给出结论"
python -m control.cli show <id> plan-request
python -m control.cli plan <id> --file plan.json
python -m control.cli advance <id>          # 接计划 → 跑完 → 等验收
python -m control.cli review <id> --file review.json
python -m control.cli advance <id>          # 收尾，phase=done
```

每条命令都立刻返回，不阻塞等待。安全由校验保证：capability 必须已注册（`shell.exec` 这类直接拒）、
步数上限 8、重试上限 3 轮、依赖不得成环；总控拿不到 shell、拿不到驱动句柄。换总控实现只需满足
`ControlAgent.plan()/review()` 协议，调度层不用改。

## 状态

骨架阶段。数据模型、状态机、配额账本、driver 协议、HTTP 层与控制层（外部总控接入）已就绪，尚未接入真实 provider。目标级编排可以跑通，但总控目前由人（或会话里的 agent）扮演。

## MVP 范围

- 适配层接入 1 个 API 型 + 1 个 Web 型
- 总控固定，不做动态规划
- 状态实现 IDLE / RESERVED / RUNNING / COOLDOWN 四态 + 单机 SQLite
- 配额账本全局单例，预扣 + 结算
- trace 必做

验收标准：跑通 `派发 → 预扣 → 执行 → 结算 → 释放 → 归档 trace`，且模拟 429 时能正确进入 COOLDOWN 并退避。
