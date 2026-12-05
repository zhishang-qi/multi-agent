# multi agent

低成本多 Agent 编排系统。以一个总控 Agent 负责规划与派发，统合多个免费/低价 Agent（API / Web / App 三类）协同完成长链任务。

架构设计见 [docs/architecture.md](docs/architecture.md)。

## 核心约束

1. **成本优先**：以免费额度为主，付费额度只给总控和关键判断。
2. **安全优先**：总控不持有全系统权限，执行放进沙箱。
3. **可观测优先**：不靠「问 Agent 干完了吗」汇总状态，靠结构化 trace。

## 分层

```
L5  观测与人机闸门
L4  会话运行时（每 session 一个实例）
L3  调度与状态机
L2  能力注册表 + 全局配额账本（全局单例）
L1  agent 适配层（API / Web / App 三种 driver）
```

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

## 状态

骨架阶段。当前只实现数据模型、状态机、配额账本与 driver 协议，尚未接入真实 provider。

## MVP 范围

- 适配层接入 1 个 API 型 + 1 个 Web 型
- 总控固定，不做动态规划
- 状态实现 IDLE / RESERVED / RUNNING / COOLDOWN 四态 + 单机 SQLite
- 配额账本全局单例，预扣 + 结算
- trace 必做

验收标准：跑通 `派发 → 预扣 → 执行 → 结算 → 释放 → 归档 trace`，且模拟 429 时能正确进入 COOLDOWN 并退避。
