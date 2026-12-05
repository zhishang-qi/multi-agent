"""L3 状态机。

两态（空闲/使用中）不足以描述真实世界：限流、额度耗尽、等人工、健康度下降
都是常态，必须有独立状态承载，否则调度器会不断撞同一堵墙。
"""

from __future__ import annotations

import time
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone

from models import ProviderState

# 合法转移。任何不在表内的转移都是 bug，直接拒绝而不是静默通过。
TRANSITIONS: dict[ProviderState, set[ProviderState]] = {
    ProviderState.IDLE: {
        ProviderState.RESERVED,
        ProviderState.NEEDS_HUMAN,  # 签到/实名在空闲态被发现
        ProviderState.EXHAUSTED,  # 预扣前就发现额度已空
        ProviderState.COOLDOWN,  # 上游限流窗口未开，探测时发现
        ProviderState.DEGRADED,  # 健康检查发现质量下降
    },
    ProviderState.RESERVED: {
        ProviderState.RUNNING,
        ProviderState.IDLE,  # 预扣后取消，退还额度
        ProviderState.EXHAUSTED,  # 预扣时发现额度不足
    },
    ProviderState.RUNNING: {
        ProviderState.IDLE,  # 正常完成
        ProviderState.COOLDOWN,  # 429
        ProviderState.EXHAUSTED,  # 额度中途耗尽
        ProviderState.NEEDS_HUMAN,  # 撞验证码/实名
        ProviderState.DEGRADED,  # 失败但可重试
    },
    ProviderState.COOLDOWN: {
        ProviderState.IDLE,  # 退避结束
        ProviderState.EXHAUSTED,  # 冷却完发现额度已空
        ProviderState.DEGRADED,
    },
    ProviderState.EXHAUSTED: {
        ProviderState.IDLE,  # 窗口重置
        ProviderState.NEEDS_HUMAN,  # 需人工补额度/任务
    },
    ProviderState.NEEDS_HUMAN: {
        ProviderState.IDLE,  # 人工处理完毕
        ProviderState.EXHAUSTED,
    },
    ProviderState.DEGRADED: {
        ProviderState.IDLE,  # 健康度恢复
        ProviderState.COOLDOWN,
        ProviderState.EXHAUSTED,
        ProviderState.NEEDS_HUMAN,
    },
}

# 终态判定：调度器不应把任务派给这些状态
UNAVAILABLE = {
    ProviderState.COOLDOWN,
    ProviderState.EXHAUSTED,
    ProviderState.NEEDS_HUMAN,
    ProviderState.RESERVED,
    ProviderState.RUNNING,
}


class IllegalTransition(RuntimeError):
    pass


@dataclass
class StateRecord:
    provider_id: str
    state: ProviderState = ProviderState.IDLE
    since: datetime = field(default_factory=lambda: datetime.now(timezone.utc))
    retry_at: datetime | None = None
    cooldown_attempts: int = 0
    reason: str = ""
    history: list[tuple[str, str]] = field(default_factory=list)

    def available(self) -> bool:
        if self.state in UNAVAILABLE:
            return False
        if self.retry_at and datetime.now(timezone.utc) < self.retry_at:
            return False
        return True


class StateMachine:
    """按 provider 维护状态记录。全局唯一。"""

    def __init__(self) -> None:
        self._records: dict[str, StateRecord] = {}

    def record(self, provider_id: str) -> StateRecord:
        if provider_id not in self._records:
            self._records[provider_id] = StateRecord(provider_id=provider_id)
        return self._records[provider_id]

    def transition(
        self,
        provider_id: str,
        to: ProviderState,
        *,
        reason: str = "",
        retry_after_s: float | None = None,
    ) -> StateRecord:
        rec = self.record(provider_id)
        if to != rec.state and to not in TRANSITIONS[rec.state]:
            raise IllegalTransition(f"{provider_id}: {rec.state.value} -> {to.value} 非法")
        rec.history.append((rec.state.value, to.value))
        rec.state = to
        rec.since = datetime.now(timezone.utc)
        rec.reason = reason
        if to == ProviderState.COOLDOWN:
            rec.cooldown_attempts += 1
            delay = retry_after_s or backoff_seconds(rec.cooldown_attempts)
            rec.retry_at = datetime.now(timezone.utc) + timedelta(seconds=delay)
        else:
            rec.retry_at = None
            if to == ProviderState.IDLE:
                rec.cooldown_attempts = 0
        return rec


def backoff_seconds(attempt: int, base: float = 30.0, cap: float = 1800.0) -> float:
    """指数退避，带抖动，上限 30 分钟。

    免费额度平台的限流窗口常常是 5 小时级别，退避上限不能太小也不能无限增长。
    """
    import random

    raw = min(cap, base * (2 ** max(0, attempt - 1)))
    return raw * (0.5 + random.random() * 0.5)
