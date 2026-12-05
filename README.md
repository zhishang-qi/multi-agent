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
| GET | `/api/overview` | provider 状态、剩余额度、能力清单、session 统计 |
| POST | `/api/dispatch` | 派发任务，同步返回 Result |
| GET | `/api/trace?limit=40` | 最近事件流 |
| GET | `/` | 控制台页面 |

派发示例：

```bash
curl -X POST http://127.0.0.1:8000/api/dispatch \
  -H 'Content-Type: application/json' \
  -d '{"capability":"text.generate","prompt":"把这段纪要压成三点"}'
```

### 设计取舍

- **同步执行**：当前 dispatch 接口阻塞到任务结束，因为 fake driver 是毫秒级。接入真实 Web/App driver
  后（分钟级）必须改成「提交返回 task_id + 轮询/SSE 取结果」，否则 HTTP 连接会超时。
- **进程内单例**：`AppState` 持有 registry 与 session，多 worker 部署会各持一份内存状态；配额账本在
  SQLite 里是共享的，但统计与状态机不共享。真要多进程需要把账号状态也下沉到账本层。
- **未做鉴权**：定位是本地工具，靠只监听回环地址防护。若要远程访问，先加 token 鉴权再改 host。

## 状态

骨架阶段。数据模型、状态机、配额账本、driver 协议与 HTTP 层已就绪，尚未接入真实 provider。

## MVP 范围

- 适配层接入 1 个 API 型 + 1 个 Web 型
- 总控固定，不做动态规划
- 状态实现 IDLE / RESERVED / RUNNING / COOLDOWN 四态 + 单机 SQLite
- 配额账本全局单例，预扣 + 结算
- trace 必做

验收标准：跑通 `派发 → 预扣 → 执行 → 结算 → 释放 → 归档 trace`，且模拟 429 时能正确进入 COOLDOWN 并退避。
