"""示例 driver：不联网，用于本地跑通调度闭环与测试。

FakeApiDriver  —— 模拟 API 型（token 计费，快）
FakeWebDriver  —— 模拟 Web 型（积分计费，慢，可注入 429 / 额度耗尽 / 验证码）
"""

from __future__ import annotations

import time
from typing import Any

from drivers.base import NeedsHuman, QuotaExhausted, RateLimited
from models import (
    CapabilitySpec,
    HealthStatus,
    ProviderKind,
    ProviderSpec,
    QuotaSnapshot,
    QuotaSpec,
    QuotaUnit,
    QuotaWindow,
    Result,
    Task,
    TaskStatus,
)


class _Base:
    provider_id = "base"

    def __init__(self) -> None:
        self.calls = 0
        self._fail_next: list[BaseException] = []

    # --- 测试钩子 ---
    def fail_next(self, exc: BaseException) -> None:
        self._fail_next.append(exc)

    # --- Driver 协议 ---
    def health(self) -> HealthStatus:
        return HealthStatus()

    def quota(self) -> QuotaSnapshot:
        spec = self.describe().quota_spec
        assert spec and spec.limit is not None
        return QuotaSnapshot(unit=spec.unit, remaining=spec.limit, limit=spec.limit,
                             confidence=0.5)

    def cancel(self, task_id: str) -> None:
        return None

    def _maybe_raise(self) -> None:
        if self._fail_next:
            raise self._fail_next.pop(0)


class FakeApiDriver(_Base):
    provider_id = "fake-api"

    def __init__(self, limit: float = 1000.0, tokens_per_call: float = 10.0) -> None:
        super().__init__()
        self.tokens_per_call = tokens_per_call
        self._spec = ProviderSpec(
            provider_id=self.provider_id,
            display_name="Fake API Agent",
            kind=ProviderKind.API,
            capabilities=[
                CapabilitySpec("text.generate", quality=0.8, unit_cost=tokens_per_call),
                CapabilitySpec("text.summarize", quality=0.8, unit_cost=tokens_per_call),
            ],
            quota_spec=QuotaSpec(QuotaUnit.TOKEN, QuotaWindow.DAILY, limit),
            default_timeout_s=60,
        )

    def describe(self) -> ProviderSpec:
        return self._spec

    def invoke(self, task: Task, ctx) -> Result:
        self.calls += 1
        self._maybe_raise()
        ctx.log("driver.api.call", provider=self.provider_id, task_id=task.id)
        text = str(task.input.get("prompt", ""))
        return Result(
            task_id=task.id,
            status=TaskStatus.OK,
            provider_id=self.provider_id,
            output={"text": f"[api] {text}"},
            consumed=self.tokens_per_call,
            unit=QuotaUnit.TOKEN,
        )


class FakeWebDriver(_Base):
    provider_id = "fake-web"

    def __init__(self, limit: float = 6.0, credits_per_call: float = 2.0,
                 latency_s: float = 0.0) -> None:
        super().__init__()
        self.credits_per_call = credits_per_call
        self.latency_s = latency_s
        self._spec = ProviderSpec(
            provider_id=self.provider_id,
            display_name="Fake Web Agent",
            kind=ProviderKind.WEB,
            capabilities=[
                CapabilitySpec("web.research", quality=0.9, unit_cost=credits_per_call),
                CapabilitySpec("text.generate", quality=0.5, unit_cost=credits_per_call),
            ],
            quota_spec=QuotaSpec(QuotaUnit.CREDIT, QuotaWindow.DAILY, limit),
            requires_human=True,
            default_timeout_s=300,
        )

    def describe(self) -> ProviderSpec:
        return self._spec

    def invoke(self, task: Task, ctx) -> Result:
        self.calls += 1
        self._maybe_raise()
        if self.latency_s:
            time.sleep(self.latency_s)
        ctx.log("driver.web.call", provider=self.provider_id, task_id=task.id)
        return Result(
            task_id=task.id,
            status=TaskStatus.OK,
            provider_id=self.provider_id,
            output={"text": f"[web] {task.input.get('prompt', '')}"},
            consumed=self.credits_per_call,
            unit=QuotaUnit.CREDIT,
        )


__all__ = ["FakeApiDriver", "FakeWebDriver", "NeedsHuman", "QuotaExhausted", "RateLimited"]
