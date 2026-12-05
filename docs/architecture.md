---
AIGC:
    Label: "1"
    ContentProducer: 001191440300708461136T1XGW3
    ProduceID: 77b2dd10dd021e327768caf4a97396f1_6845d9eaf0bc11f1ba5f525400ffa3eb
    ReservedCode1: wZeCcBKFKJULD7Sjr7hihm3f41VU43cRwF/HY+c4aWYwIsrBihqemhCcrMopIh6KgwmM5QVB9Ntm2BbVgvXgtVgTtpnf2J75jPI339Jn7frrLD4vj3ScIWZP+w6WuELCRg19p8CIkONULlHpQ2j5dLpzYh5yY/MbYv4o1Jr7aQC3tfSi9eqSeej6xZE=
    ContentPropagator: 001191440300708461136T1XGW3
    PropagateID: 77b2dd10dd021e327768caf4a97396f1_6845d9eaf0bc11f1ba5f525400ffa3eb
    ReservedCode2: wZeCcBKFKJULD7Sjr7hihm3f41VU43cRwF/HY+c4aWYwIsrBihqemhCcrMopIh6KgwmM5QVB9Ntm2BbVgvXgtVgTtpnf2J75jPI339Jn7frrLD4vj3ScIWZP+w6WuELCRg19p8CIkONULlHpQ2j5dLpzYh5yY/MbYv4o1Jr7aQC3tfSi9eqSeej6xZE=
---



# 多 Agent 编排系统 —— 设计与状态交接

> 生成时间：2026-12-05 22:40 CST
> 用途：新项目、新会话的上下文起点。读完本文即可接续，无需回溯历史对话。
> 状态：架构已评审，未写代码。

---

## 1. 项目目标

搭建一套**低成本的多 Agent 编排系统**：以一个"总控 Agent"负责规划与派发，统合多个免费/低价 Agent（App、Web、API 三类），
让它们协同完成长链任务，而总控本身只做规划、验收与汇总。

核心约束（这是整个设计的出发点，不能丢）：

1. **成本优先**：以免费额度为主，付费额度只给总控和关键判断。
2. **安全优先**：不让总控拥有全系统权限，用沙箱替代。
3. **可观测优先**：不靠"问 Agent 你干完了吗"来汇总状态，靠结构化事件日志。

---

## 2. 三条核心结论（不重复踩坑）

| # | 结论 | 原因 |
|---|---|---|
| 1 | 免费额度的真实身份是"试用配额"，不是容量 | 限流与日配额随时调整，供应商保留解释权；总控拆十个子任务并行就会撞 429 |
| 2 | 全系统权限 + 外部内容 = 最高风险 | 总控要读网页/邮件/他人文档，外部内容里可藏提示注入，配合 shell 权限后果不可控 |
| 3 | 状态查询是最大工程难点，不是编排 | Agent 无法可靠自述进度；靠自述汇总必然失真，必须靠 trace |

**权限原则**：总控只拿"调度 + 自己工作目录读写"，不拿 shell；子 Agent 按域隔离；破坏性动作走人工闸门。

---

## 3. 架构分层（已评审通过）

```
┌─────────────────────────────────────────────┐
│  L5  观测与人机闸门                            │
│      全链路 trace · 结构化事件日志 · 挂起/恢复   │
├─────────────────────────────────────────────┤
│  L4  会话运行时（每 session 一个实例）           │
│      总控 agent · 会话上下文 · 任务队列（异步）   │
├─────────────────────────────────────────────┤
│  L3  调度与状态机                              │
│      能力匹配 · 优先级/等价组 · 抢占与释放       │
├─────────────────────────────────────────────┤
│  L2  能力注册表 + 全局配额账本                  │
│      Registry（静态能力）· Ledger（全局额度）    │
├─────────────────────────────────────────────┤
│  L1  agent 适配层（Drivers）                   │
│      API driver │ Web driver │ App driver     │
│      统一接口：capability / invoke / quota     │
└─────────────────────────────────────────────┘
```

**关键约束：L2 是全局单例，L4 可以有多个实例。**

原始设想中把 Agent 状态放在 session 内，会导致两个 session 同时消耗同一个 Agent 的免费额度时互相撞车。
配额必须是全局账本，session 只读，派发前统一扣减。

---

## 4. 各层职责与接口

### L1 适配层（Drivers）

三类 Agent 交互范式完全不同，对外统一接口，对内三种 driver 分开实现。

| 类型 | 代表 | 交互 | 额度语义 | 主要风险 |
|---|---|---|---|---|
| API 型 | Gemini AI Studio、智谱、百炼 | HTTP 同步 | token / 请求次 | 429 限流，可精确预测 |
| Web 型 | Manus、Genspark、Fellou | 浏览器自动化，分钟级 | 积分 / Sparks | 页面改版即失效、风控 |
| App 型 | 豆包客户端、夸克 | UI 自动化 | 额度（靠签到发放） | 最脆弱，签到/实名须人工 |

统一接口（建议）：

```python
class Driver(Protocol):
    def describe(self) -> ProviderSpec: ...              # 静态能力与额度规格
    def health(self) -> HealthStatus: ...                # 健康度
    def quota(self) -> QuotaSnapshot: ...                # 剩余额度（不精确时标注 confidence）
    def invoke(self, task: Task, ctx: RunContext) -> Result: ...  # 执行（长耗时）
    def cancel(self, task_id: str) -> None: ...
```

要点：
- `quota()` 允许返回估算值 + `confidence` 字段。很多平台不提供额度查询 API，只能靠网页解析，必须容忍不精确并做保守策略。
- 必须支持 `NEEDS_HUMAN` 挂起态：实名认证、验证码、签到等环节没有 API，只能中途通知人介入再恢复。

### L2 能力注册表 + 全局配额账本

拆成两个独立存储，不要混在一个"状态管理模块"里：

**Registry（静态）** —— 谁会做什么

```yaml
provider_id: zhipu_glm_flash
kind: api
capabilities:
  - name: text.generate
    quality: 0.6          # 主观评分 0-1
    cost_model: {unit: token, price: 0}
  - name: text.summarize
    quality: 0.6
quota_spec:
  unit: token
  window: lifetime
  limit: null             # 永久免费不限量
requires_human: false
```

**Ledger（动态，全局单例）** —— 现在还剩多少

```yaml
provider_id: jimeng
quota_state:
  unit: credit
  window: daily
  limit: 60
  used: 34
  reset_at: 2026-12-06T00:00:00+08:00
status: IDLE
```

### L3 调度与状态机

**状态定义（六态，不用两态）：**

| 状态 | 含义 |
|---|---|
| `IDLE` | 空闲可用 |
| `RESERVED` | 已分配，待执行 |
| `RUNNING` | 执行中 |
| `COOLDOWN` | 限流冷却，带指数退避 |
| `EXHAUSTED` | 额度耗尽，等 reset |
| `NEEDS_HUMAN` | 需人工介入（实名/验证码/签到） |
| `DEGRADED` | 健康度下降，降权但仍可用 |

**状态转移表：**

| From | Event | To | 附加动作 |
|---|---|---|---|
| IDLE | dispatch | RESERVED | 预扣额度 |
| RESERVED | start | RUNNING | 写 trace start |
| RUNNING | success | IDLE | 结算实际消耗（多退少补） |
| RUNNING | 429 | COOLDOWN | 回滚预扣，设退避（30s→2m→10m） |
| RUNNING | quota=0 | EXHAUSTED | 回滚预扣 |
| RUNNING | need_human | NEEDS_HUMAN | 发通知，session 挂起 |
| RUNNING | timeout/error | IDLE 或 DEGRADED | 失败计数 +1，超阈值降权 |
| COOLDOWN | backoff_elapsed | IDLE | — |
| EXHAUSTED | reset_at 到 | IDLE | 重置 used |
| NEEDS_HUMAN | human_done | IDLE | — |
| 任意 | consecutive_fail>=3 | DEGRADED | 降低优先级 |

**等价组（命门）**：同一能力配置多个 provider 和优先级顺序，额度耗尽自动降级到下一个。

```yaml
capability: image.generate
equivalence_group:
  - {provider: jimeng,   priority: 1}
  - {provider: keling,   priority: 2}
  - {provider: wanxiang, priority: 3}
```

### L4 会话运行时

- **异步事件驱动**，不要阻塞等待。Web 型 Agent 一次跑十分钟，同步会把 session 卡死。
- 每 session 一个实例，持总控 Agent、会话上下文、任务队列。
- 总控第一版用 Marvis（现成编排角色），不做动态规划器。

### L5 观测与人机闸门

- 每次调用产出结构化 trace 事件：`task_id / provider / start / end / 消耗 / 状态转移 / 错误`
- 所有事件落一份 append-only 日志，注册表与账本的每次变更也记
- 挂起任务要能在恢复后从断点续跑，不重头再来

---

## 5. 数据模型

### Task（总控 → 适配层的契约，不能靠自然语言喊话）

```python
Task = {
  "id": "ulid",
  "idempotency_key": "hash(session_id + task_type + input_digest)",  # 防重复派发烧额度
  "session_id": "str",
  "capability": "image.generate",        # 用于能力匹配
  "input": {...},
  "output_schema": {...} | None,         # 期望结构化输出
  "budget": {"max_credits": 30, "max_tokens": None, "max_cost_usd": 0},
  "timeout_s": 600,
  "priority": 5,
  "deadline": "iso8601" | None,
  "created_at": "iso8601"
}
```

### Result

```python
Result = {
  "task_id": "str",
  "status": "ok | failed | needs_human | partial",
  "output": {...} | None,
  "consumed": {"unit": "credit", "amount": 6},
  "provider": "jimeng",
  "latency_ms": 42000,
  "trace_ref": "trace_id",
  "error": {"code": "...", "message": "..."} | None
}
```

### 幂等与重试

- 每个 Task 带 `idempotency_key`，账本按 key 去重，避免总控重复派发
- 重试要有最大次数上限（建议 2），超过转人工或降级
- 长任务续跑靠 `checkpoint`，不要重头再来

---

## 6. 平台选型基线（2026-12-05 调研结果）

数据来自官方文档/价格页为主，少量为第三方口径。**免费额度全网变动最快，落地前需复核。**

### 编排层

| 平台 | 免费额度 | 模型 |
|---|---|---|
| 扣子 Coze | 个人免费版 0 元，签到送积分（对话 0.4–2 积分/次，云手机任务约 8，做视频约 240） | 豆包、通义、Kimi、DeepSeek，可自定义 |
| 阿里百炼 | 每模型 100 万 token，90 天有效；首开合计约 7000 万 | 千问全系 + DeepSeek/GLM/Kimi/MiniMax |
| 百度千帆 | ERNIE-Speed/Lite 永久免费不限量 | 文心系 |
| 腾讯元器/ADP | 基础版免费额度 | 混元 + DeepSeek |
| Dify / n8n | 开源自托管免费 | 任意 |

### 免费模型 API（燃料层）

| 来源 | 额度 |
|---|---|
| Gemini AI Studio | 免费层按算力限流，**每 5 小时刷新**，Gemini 3 全系可用 |
| 腾讯混元 | 实名送 100 万 token，**有效期一年**（最长） |
| 讯飞星火 | 注册送 500 万 token |
| 商汤 SenseNova | 公测全免，1500 次/5 小时/模型，60 RPM，OpenAI 兼容 |
| 智谱 | 新用户自动发 key，小模型永久免费 |
| Grok API | 新用户 $25 + 数据共享每月 $150 |

### Agent 沙箱（解决权限问题的正解）

| 服务 | 额度 |
|---|---|
| E2B | Hobby 档 $100 赠金，微虚拟机，单沙箱最长 1h，20 并发 |
| Daytona | $200 算力，毫秒级启动 |
| InstaBox | 5 台免费云电脑（4vCPU/8GB） |

### 免费多模态（按日刷新的额度）

| 工具 | 额度 |
|---|---|
| 即梦 | 60 积分/天（视频约 6 积分/个） |
| 可灵 | 66 灵感值/天（约 6 个 5 秒标准视频） |
| 通义万相 | 无日限（第三方口径） |
| 文心一格 | 约 40 格/天（约 20 张图） |
| Runway | 一次性 125 积分，**用完永不续** |

---

## 7. 待拍板决策（新会话先定这三条）

| # | 决策点 | 建议 |
|---|---|---|
| 1 | session 阻塞还是异步 | 异步事件驱动，派发后进入等待态，回调唤醒 |
| 2 | 任务描述格式 | 固定 Task 结构体，禁止自然语言喊话 |
| 3 | 等价组策略 | 必须做，同能力多 provider + 优先级自动降级 |

---

## 8. MVP 范围（第一版只做这些）

**做：**
- 适配层只接 **1 个 API 型 + 1 个 Web 型**（验证两种范式，App 型先不碰）
- 总控固定用 Marvis，不做动态规划
- 状态只实现 IDLE / RESERVED / RUNNING / COOLDOWN 四态 + 单机 SQLite
- 配额账本全局单例，预扣 + 结算
- trace 必做

**不做：**
- 多用户、分布式、Redis、K8s
- 动态规划器、能力自动发现
- App 型 driver、UI 自动化

**验收标准**：跑通一条完整的
`派发 → 预扣额度 → 执行 → 结算 → 释放 → 归档 trace`
链路，且手动触发 429 时能正确进入 COOLDOWN 并退避。

---

## 9. 风险清单

| 风险 | 缓解 |
|---|---|
| 免费额度随时被收回 | 等价组 + 多 provider 冗余，任何单一 provider 都不是必需 |
| Web 型 Agent 页面改版导致 driver 失效 | driver 与业务逻辑解耦，改版只需改一个 driver；加页面指纹检测告警 |
| 提示注入经外部内容进入总控 | 外部内容一律标记 untrusted，不作为指令解析；总控无 shell 权限 |
| 额度估算不准导致撞墙 | 预扣制 + 保守估计（按高消耗估）+ 撞墙后回滚 |
| 长任务中途失败重头烧额度 | 幂等键 + checkpoint 续跑 |
| 成本失控 | 全局日预算上限 + 每任务 budget 上限，双闸门 |

---

## 10. 下一步

1. 新建 GitHub 仓库，把本文放进 `docs/architecture.md`
2. 先落 `Task` / `ProviderSpec` / `Result` 三个数据结构的定义
3. 按 MVP 范围实现两态 driver + 账本 + trace，跑通验收链路
4. 再往上加能力与等价组

---

*本文档为会话状态快照，可作为新会话的唯一上下文入口。*
*（内容由AI生成，仅供参考）*
*（内容由AI生成，仅供参考）*
