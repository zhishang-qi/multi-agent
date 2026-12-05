"""L1 适配层协议。

对外统一接口，对内 API / Web / App 三种 driver 分开实现。
"""

from __future__ import annotations

from typing import Protocol, runtime_checkable

from models import (
    HealthStatus,
    ProviderSpec,
    QuotaSnapshot,
    Result,
    Task,
)


class RunContext:
    """一次执行所需的运行时上下文。

    trace 用于落结构化事件（L5 观测），不要把日志写进 driver 内部。
    """

    def __init__(self, trace, deadline_s: int | None = None) -> None:
        self.trace = trace
        self.deadline_s = deadline_s

    def log(self, event: str, **fields) -> None:
        if self.trace is not None:
            self.trace(event, **fields)


@runtime_checkable
class Driver(Protocol):
    """三类 agent 的统一门面。"""

    provider_id: str

    def describe(self) -> ProviderSpec:
        """静态能力与额度规格。"""
        ...

    def health(self) -> HealthStatus: ...

    def quota(self) -> QuotaSnapshot:
        """剩余额度。

        允许返回 confidence < 1.0 的估算值——多数平台没有额度查询 API。
        """
        ...

    def invoke(self, task: Task, ctx: RunContext) -> Result:
        """执行任务。长耗时，实现方不得阻塞调用线程以外的全局状态。"""
        ...

    def cancel(self, task_id: str) -> None: ...


class RateLimited(Exception):
    """driver 遇到 429 时抛出，由调度层转 COOLDOWN 并退避。"""

    def __init__(self, retry_after_s: float | None = None) -> None:
        super().__init__("rate limited")
        self.retry_after_s = retry_after_s


class QuotaExhausted(Exception):
    """额度耗尽，转 EXHAUSTED。"""


class NeedsHuman(Exception):
    """须人工介入（实名认证 / 验证码 / 签到），转 NEEDS_HUMAN 并挂起 session。"""

    def __init__(self, reason: str = "", action_url: str = "") -> None:
        super().__init__(reason or "needs human")
        self.reason = reason
        self.action_url = action_url
