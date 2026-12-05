# 控制 agent（总控）接入

## 为什么这么接

原来的 `SessionRuntime` 只会「按 capability 派发一个已经切好的 Task」——切任务的活没人干。
这一层补的就是那个缺口：谁把「调研三家竞品定价并给出结论」变成 `web.research` + `text.generate`
两步，并且两步之间怎么串。

第一版不把总控塞进进程内，而是做成**外置 agent + 文件桥**：

- 总控可以是任何东西——会话里的强 agent、一个脚本、公司内部的模型服务；
- 编排进程只负责问和等，不猜总控的意图；
- 换总控实现，调度层一行不改；
- 每个决策都留下文件痕迹，可审计、可复盘、可人工接管。

代价是延迟按「一次工具调用」计。目标级编排本来就是分钟级的事，这点延迟无所谓。

## 契约

四个文件，都在 `data/control/<orchestration_id>/`：

| 文件 | 方向 | 说明 |
| --- | --- | --- |
| `plan_request.json` | 系统 → 总控 | 目标、可用能力清单、约束、历史编排摘要 |
| `plan.json` | 总控 → 系统 | 步骤数组，一次性提交 |
| `review_request.json` | 系统 → 总控 | 每步的状态 / provider / 消耗 / 输出 |
| `review.json` | 总控 → 系统 | `done` / `retry` / `abort` |

`state.json` 是系统自己的编排状态，总控不要改它。

### plan.json

```json
{
  "steps": [
    {
      "step_id": "research",
      "capability": "web.research",
      "prompt": "收集三家竞品的公开定价页",
      "input": {},
      "depends_on": [],
      "timeout_s": 600,
      "priority": 5
    },
    {
      "step_id": "answer",
      "capability": "text.generate",
      "prompt": "基于调研结果写定价结论",
      "depends_on": ["research"]
    }
  ],
  "notes": "先收资料再写结论"
}
```

校验规则（任一条不过，整份计划拒绝，编排进入 `failed`）：

| 规则 | 原因 |
| --- | --- |
| `capability` 必须在注册表里 | 防止总控凭空发明能力，或偷偷要求 `shell.exec` |
| 步数 ≤ `max_steps`（默认 8） | 防止一次目标被拆成几十步把额度烧光 |
| `depends_on` 只能指向同份计划里的步骤 | 避免隐式外部依赖 |
| 依赖不得成环 | 环 = 死锁 |
| `timeout_s` 在 1~3600 | 避免单步挂死 |
| 每步至少给 `prompt` 或 `input` | 空步骤没有意义 |

### review.json

```json
{"action": "done", "answer": "结论：建议跟随订阅制。", "reason": "两步结果一致"}
```

- `done`：接受结果，编排进入 `done`。
- `retry`：重跑失败步骤（`steps` 留空表示全部失败步骤），轮次 +1，超过 `max_rounds`（默认 3）判失败。
- `abort`：中止，编排进入 `aborted`。

`review.json` 是一次性输入：读完即删，避免重跑后又被同一份旧结论命中。

## 命令行

```bash
export PYTHONPATH=src

python -m control.cli submit --goal "调研三家竞品定价并给出结论"
python -m control.cli show <id> plan-request          # 看系统给了什么能力、多少额度
python -m control.cli plan <id> --file plan.json      # 交计划（先本地校验）
python -m control.cli advance <id>                    # 尽量往前推：接计划 → 跑完 → 等验收
python -m control.cli review <id> --file review.json  # 交验收
python -m control.cli advance <id>                    # 收尾
python -m control.cli status <id> [--json]
python -m control.cli list
```

每条命令都立刻返回，总控可以在两次命令之间做任意长的事（想事情、查资料、问人）。

`advance` 是幂等的：已到终态的编排再推不会重复执行；中途进程退出也不丢进度，
进度全在 `state.json` 上。

## 阶段流转

```
planning ──[plan.json 合法]──> running ──[全部步骤终态]──> reviewing ──[done]──> done
   │                              ▲                            │
   │                              └──────[retry]───────────────┘
   └──[计划被拒 / 重试超限]──> failed                [abort] ──> aborted
```

步骤层面：`pending → ok | failed`，上游失败则下游直接 `skipped`，不会拿半成品继续往下写。

## 安全边界

接总控最容易出事的地方是「把整个系统权限交给它」。这一版的硬约束：

- 总控拿不到 shell、拿不到驱动对象、拿不到账本，只能填 capability 名；
- capability 名先过注册表校验，凭空发明的能力进不来；
- 步数与重试次数都有上限，防止总控自己绕圈；
- 一次目标只能提交一份计划，不能一边跑一边改计划（避免绕过校验）；
- 破坏性动作不在计划里表达——计划只能调已注册能力，删库这类事需要人；
- 所有输入输出都在 `data/control/` 下，方便审计和回放。

## 换成别的总控实现

`src/control/planner.py` 里的 `ControlAgent` 协议只要实现两个方法：

```python
class ApiControlAgent:
    def plan(self, request: dict) -> dict: ...
    def review(self, request: dict) -> dict: ...
```

接 LLM 版时把 `FileBridge` 换成直接调用，`Orchestrator` 的逻辑完全复用。
文件桥只是第一版的传输层，不是架构约束。

## 已知限制

- 不支持运行中改计划：计划是静态 DAG。动态重规划目前只能用 `retry` 近似。
- 只支持串行推进：一次 `advance` 跑完所有就绪步骤，但没有并行执行——免费额度多路并行会直接触发 429。
- 步骤间传值目前靠 `prompt` 拼人话；结构化传参（把上游 `output` 注入下游 `input`）还没做。
- 没有真实 provider，跑的是 `FakeApiDriver` / `FakeWebDriver`。
