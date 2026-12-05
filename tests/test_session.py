"""调度闭环测试：派发 → 预扣 → 执行 → 结算 → 释放 → trace。

验收标准来自 docs/architecture.md 的 MVP 定义。
"""

from __future__ import annotations

import pytest

from drivers.base import NeedsHuman, RateLimited
from drivers.fake import FakeApiDriver, FakeWebDriver
from models import ProviderState, QuotaSpec, QuotaUnit, QuotaWindow, Task, TaskStatus
from registry.ledger import QuotaLedger
from registry.registry import ProviderRegistry
from runtime.session import SessionRuntime
from runtime.state_machine import StateMachine


@pytest.fixture()
def env(tmp_path):
    QuotaLedger.reset_instance()
    ledger = QuotaLedger(tmp_path / "ledger.db")
    ledger.register("fake-api", QuotaSpec(QuotaUnit.TOKEN, QuotaWindow.DAILY, 1000))
    ledger.register("fake-web", QuotaSpec(QuotaUnit.CREDIT, QuotaWindow.DAILY, 6))

    api, web = FakeApiDriver(), FakeWebDriver()
    states = StateMachine()
    reg = ProviderRegistry(states)
    reg.register(api)
    reg.register(web)
    rt = SessionRuntime("test-session", reg, states, ledger, trace_dir=tmp_path / "traces")
    return rt, api, web, ledger, states


def test_happy_path(env):
    rt, api, web, ledger, states = env
    r = rt.dispatch(Task(capability="text.generate", input={"prompt": "hi"}))
    assert r.status == TaskStatus.OK
    assert r.provider_id == "fake-api"  # quality 更高的 web 不存在该能力首选
    assert ledger.available("fake-api") == 990  # 结算后扣 10
    assert states.record("fake-api").state == ProviderState.IDLE


def test_429_enters_cooldown_and_falls_back(env):
    rt, api, web, ledger, states = env
    web.fail_next(RateLimited(retry_after_s=1))

    r = rt.dispatch(Task(capability="web.research", input={"prompt": "调研"}))
    # web 429 → COOLDOWN，账本已回滚
    assert states.record("fake-web").state == ProviderState.COOLDOWN
    assert ledger.available("fake-web") == 6
    # web.research 无其他候选，整体失败但不击穿
    assert r.status == TaskStatus.FAILED


def test_fallback_to_equivalent_provider(env):
    rt, api, web, ledger, states = env
    # text.generate 两个 provider 都能做；api 质量 0.8 > web 0.5，首选 api
    api.fail_next(RateLimited())
    r = rt.dispatch(Task(capability="text.generate", input={"prompt": "hi"}))
    assert r.status == TaskStatus.OK
    assert r.provider_id == "fake-web"  # api 限流后降级到等价 provider
    assert states.record("fake-api").state == ProviderState.COOLDOWN
    assert rt.stats.fallbacks == 1


def test_needs_human_does_not_retry_others(env):
    rt, api, web, ledger, states = env
    web.fail_next(NeedsHuman("需要实名认证", "https://example.com/verify"))
    r = rt.dispatch(Task(capability="web.research", input={"prompt": "x"}))
    assert r.status == TaskStatus.NEEDS_HUMAN
    assert states.record("fake-web").state == ProviderState.NEEDS_HUMAN
    assert rt.stats.fallbacks == 0  # 换 provider 无意义，不浪费尝试


def test_quota_exhausted_marks_state(env):
    rt, api, web, ledger, states = env
    # web 额度 6，调用 3 次即耗尽
    for i in range(3):
        rt.dispatch(Task(capability="web.research", input={"prompt": f"q{i}"}))
    assert ledger.available("fake-web") == 0
    r = rt.dispatch(Task(capability="web.research", input={"prompt": "q4"}))
    assert r.status == TaskStatus.FAILED
    assert states.record("fake-web").state == ProviderState.EXHAUSTED


def test_idempotency_prevents_double_spend(env):
    rt, api, web, ledger, states = env
    t = Task(capability="text.generate", input={"prompt": "same"}, session_id="s1")
    r1 = rt.dispatch(t)
    r2 = rt.dispatch(t)  # 同 idempotency_key
    assert r1.task_id == r2.task_id
    assert api.calls == 1


def test_trace_has_full_chain(env, tmp_path):
    rt, api, web, ledger, states = env
    rt.dispatch(Task(capability="text.generate", input={"prompt": "hi"}))
    events = [e["event"] for e in rt.trace.events()]
    for expected in ("task.received", "quota.reserved",
                     "quota.settled", "task.finished"):
        assert expected in events
