"""L4 会话运行时。

一个 session 一个实例。总控固定（第一版不接动态规划器），负责把任务派给
registry 选出的 provider，并保证「预扣 → 执行 → 结算 → 释放 → 归档 trace」闭环。

L4 只能持有 session 级状态；配额账本必须向 L2 的全局单例取。
"""

from __future__ import annotations

import time
from dataclasses import dataclass, field

from drivers.base import Driver, NeedsHuman, QuotaExhausted, RateLimited, RunContext
from models import (
    ErrorCode,
    ProviderState,
    Result,
    Task,
    TaskStatus,
)
from registry.ledger import InsufficientQuota, QuotaLedger
from registry.registry import Candidate, ProviderRegistry
from runtime.state_machine import StateMachine
from runtime.trace import Trace


@dataclass
class SessionStats:
    dispatched: int = 0
    succeeded: int = 0
    failed: int = 0
    consumed: float = 0.0
    fallbacks: int = 0
    per_provider: dict[str, int] = field(default_factory=dict)


class SessionRuntime:
    def __init__(
        self,
        session_id: str,
        registry: ProviderRegistry,
        states: StateMachine,
        ledger: QuotaLedger | None = None,
        trace_dir: str = "traces",
        max_fallbacks: int = 2,
    ) -> None:
        self.session_id = session_id
        self.registry = registry
        self.states = states
        self.ledger = ledger or QuotaLedger.instance()
        self.trace = Trace(session_id, trace_dir=trace_dir)
        self.stats = SessionStats()
        self.max_fallbacks = max_fallbacks
        self._done: dict[str, Result] = {}  # idempotency_key -> 已完成结果

    # ------------------------------------------------------------ 主流程

    def dispatch(self, task: Task) -> Result:
        task.session_id = task.session_id or self.session_id
        self.trace("task.received", task_id=task.id, capability=task.capability,
                   idem=task.idempotency_key)

        # 幂等：重复派发不重复烧额度
        if task.idempotency_key in self._done:
            self.trace("task.dedup", task_id=task.id, idem=task.idempotency_key)
            return self._done[task.idempotency_key]

        self.stats.dispatched += 1
        tried: set[str] = set()
        last: Result | None = None

        for attempt in range(self.max_fallbacks + 1):
            cand = self.registry.pick(task.capability, exclude=tried)
            if cand is None:
                self.trace("dispatch.no_candidate", task_id=task.id,
                           capability=task.capability, excluded=sorted(tried))
                last = Result(
                    task_id=task.id,
                    status=TaskStatus.FAILED,
                    error_code=ErrorCode.PROVIDER_ERROR,
                    error_message="无可用候选 provider",
                    trace_ref=self.trace.ref(),
                )
                break

            tried.add(cand.provider_id)
            if attempt:
                self.stats.fallbacks += 1
                self.trace("dispatch.fallback", task_id=task.id,
                           to=cand.provider_id, attempt=attempt)

            result, retry = self._attempt(cand, task)
            last = result
            if not retry:
                break

        assert last is not None
        self.stats.failed += 0 if last.ok() else 1
        self.stats.succeeded += 1 if last.ok() else 0
        self.stats.consumed += last.consumed
        self._done[task.idempotency_key] = last
        self.trace("task.finished", task_id=task.id, status=last.status.value,
                   provider=last.provider_id, consumed=last.consumed)
        return last

    # ------------------------------------------------------------ 单次尝试

    def _attempt(self, cand: Candidate, task: Task) -> tuple[Result, bool]:
        """执行一次。返回 (结果, 是否值得换下一个候选重试)。"""
        pid = cand.provider_id
        drv: Driver = cand.driver
        est = cand.unit_cost

        # 1. 预扣
        try:
            rid = self.ledger.reserve(pid, est)
        except InsufficientQuota as e:
            self.trace("quota.insufficient", provider=pid, need=e.need, available=e.available)
            self._safe_state(pid, ProviderState.EXHAUSTED, reason="insufficient quota")
            return (
                Result(task_id=task.id, status=TaskStatus.FAILED, provider_id=pid,
                       error_code=ErrorCode.QUOTA_EXHAUSTED, error_message=str(e),
                       trace_ref=self.trace.ref()),
                True,
            )

        self._safe_state(pid, ProviderState.RESERVED, reason=f"task {task.id}")
        self.trace("quota.reserved", provider=pid, amount=est, reservation=rid, task_id=task.id)

        # 2. 执行
        self._safe_state(pid, ProviderState.RUNNING, reason=f"task {task.id}")
        t0 = time.monotonic()
        ctx = RunContext(trace=self.trace, deadline_s=task.timeout_s)
        try:
            result = drv.invoke(task, ctx)
        except RateLimited as e:
            latency = int((time.monotonic() - t0) * 1000)
            self.ledger.rollback(rid)
            self._safe_state(pid, ProviderState.COOLDOWN,
                             reason="429", retry_after_s=e.retry_after_s)
            self.trace("provider.rate_limited", provider=pid, task_id=task.id,
                       retry_after_s=e.retry_after_s, latency_ms=latency)
            return (
                Result(task_id=task.id, status=TaskStatus.FAILED, provider_id=pid,
                       error_code=ErrorCode.RATE_LIMITED, error_message="rate limited",
                       latency_ms=latency, trace_ref=self.trace.ref()),
                True,
            )
        except QuotaExhausted as e:
            self.ledger.rollback(rid)
            self._safe_state(pid, ProviderState.EXHAUSTED, reason=str(e) or "quota exhausted")
            self.trace("provider.quota_exhausted", provider=pid, task_id=task.id)
            return (
                Result(task_id=task.id, status=TaskStatus.FAILED, provider_id=pid,
                       error_code=ErrorCode.QUOTA_EXHAUSTED, error_message=str(e),
                       trace_ref=self.trace.ref()),
                True,
            )
        except NeedsHuman as e:
            self.ledger.rollback(rid)
            self._safe_state(pid, ProviderState.NEEDS_HUMAN, reason=e.reason)
            self.trace("provider.needs_human", provider=pid, task_id=task.id,
                       reason=e.reason, action_url=e.action_url)
            return (
                Result(task_id=task.id, status=TaskStatus.NEEDS_HUMAN, provider_id=pid,
                       error_code=ErrorCode.NEEDS_HUMAN,
                       error_message=e.reason or "needs human",
                       trace_ref=self.trace.ref()),
                False,  # 换 provider 也没用，要人来处理
            )
        except TimeoutError as e:
            self.ledger.rollback(rid)
            self._safe_state(pid, ProviderState.DEGRADED, reason="timeout")
            self.trace("provider.timeout", provider=pid, task_id=task.id)
            return (
                Result(task_id=task.id, status=TaskStatus.TIMEOUT, provider_id=pid,
                       error_code=ErrorCode.TIMEOUT, error_message=str(e),
                       trace_ref=self.trace.ref()),
                True,
            )
        except Exception as e:  # driver 内部任意异常都不能击穿调度层
            self.ledger.rollback(rid)
            self._safe_state(pid, ProviderState.DEGRADED, reason=type(e).__name__)
            self.trace("provider.error", provider=pid, task_id=task.id,
                       error=type(e).__name__, message=str(e))
            return (
                Result(task_id=task.id, status=TaskStatus.FAILED, provider_id=pid,
                       error_code=ErrorCode.PROVIDER_ERROR,
                       error_message=f"{type(e).__name__}: {e}",
                       trace_ref=self.trace.ref()),
                True,
            )

        # 3. 结算
        actual = result.consumed if result.consumed else est
        self.ledger.settle(rid, actual)
        result.provider_id = pid
        result.trace_ref = self.trace.ref()
        result.latency_ms = result.latency_ms or int((time.monotonic() - t0) * 1000)
        self.trace("quota.settled", provider=pid, reserved=est, actual=actual, task_id=task.id)

        # 4. 释放状态
        self._safe_state(pid, ProviderState.IDLE, reason="done")
        return result, False

    # ------------------------------------------------------------ 工具

    def _safe_state(self, provider_id: str, to: ProviderState, **kw) -> None:
        """状态转移失败不应中断主流程，但要留痕。"""
        try:
            self.states.transition(provider_id, to, **kw)
        except Exception as e:
            self.trace("state.illegal", provider=provider_id, to=to.value, error=str(e))

    def stats_summary(self) -> dict:
        return {
            "session_id": self.session_id,
            "dispatched": self.stats.dispatched,
            "succeeded": self.stats.succeeded,
            "failed": self.stats.failed,
            "fallbacks": self.stats.fallbacks,
            "consumed": self.stats.consumed,
            "trace": self.trace.ref(),
        }
