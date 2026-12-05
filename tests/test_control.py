"""控制层测试：计划校验 + 目标级编排闭环。

用一个桩 session 替掉真实运行时，好精确控制哪一步失败。
"""

from __future__ import annotations

import json

import pytest

from control.models import PHASE_ABORTED, PHASE_DONE, PHASE_FAILED, PHASE_PLANNING, PHASE_REVIEWING
from control.orchestrator import Orchestrator
from control.planner import PlanError, topo_order, validate_plan
from models import ErrorCode, Result, TaskStatus

CAPS = {"text.generate", "web.research"}


class StubSession:
    """只实现 dispatch，够编排器用。"""

    def __init__(self, failing: set[str] | None = None, always_fail: bool = False):
        self.failing = set(failing or ())
        self.always_fail = always_fail
        self.calls: list = []

    def dispatch(self, task):
        self.calls.append(task)
        if self.always_fail or task.capability in self.failing:
            return Result(
                task_id=task.id,
                status=TaskStatus.FAILED,
                provider_id="stub",
                error_message="boom",
                error_code=ErrorCode.PROVIDER_ERROR,
            )
        return Result(
            task_id=task.id,
            status=TaskStatus.OK,
            provider_id="stub-api",
            output={"text": task.input.get("prompt", "")},
            consumed=1.0,
        )


def make_plan(steps, notes=""):
    return {"steps": steps, "notes": notes}


def write_json(path, data):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")


def build(tmp_path, failing=None):
    session = StubSession(failing=failing)
    orch = Orchestrator(session, root=tmp_path / "control", capabilities=CAPS)
    return orch, session


# ---------------------------------------------------------------- 校验


def test_validate_plan_ok():
    steps, notes = validate_plan(
        make_plan(
            [
                {"step_id": "a", "capability": "web.research", "prompt": "查资料"},
                {"step_id": "b", "capability": "text.generate", "prompt": "写结论", "depends_on": ["a"]},
            ],
            notes="两段式",
        ),
        CAPS,
    )
    assert [s.step_id for s in steps] == ["a", "b"]
    assert steps[1].depends_on == ["a"]
    assert notes == "两段式"


def test_validate_plan_rejects_unknown_capability():
    with pytest.raises(PlanError, match="未注册"):
        validate_plan(make_plan([{"capability": "shell.exec", "prompt": "x"}]), CAPS)


def test_validate_plan_rejects_missing_dep():
    with pytest.raises(PlanError, match="不存在"):
        validate_plan(
            make_plan([{"step_id": "b", "capability": "text.generate", "prompt": "x",
                        "depends_on": ["ghost"]}]),
            CAPS,
        )


def test_validate_plan_rejects_cycle():
    with pytest.raises(PlanError, match="成环"):
        validate_plan(
            make_plan(
                [
                    {"step_id": "a", "capability": "text.generate", "prompt": "x", "depends_on": ["b"]},
                    {"step_id": "b", "capability": "text.generate", "prompt": "y", "depends_on": ["a"]},
                ]
            ),
            CAPS,
        )


def test_validate_plan_rejects_too_many_steps():
    steps = [{"capability": "text.generate", "prompt": f"s{i}"} for i in range(3)]
    with pytest.raises(PlanError, match="超过上限"):
        validate_plan(make_plan(steps), CAPS, max_steps=2)


def test_validate_plan_requires_content():
    with pytest.raises(PlanError, match="至少要给"):
        validate_plan(make_plan([{"capability": "text.generate"}]), CAPS)


def test_topo_order_respects_dependencies():
    steps, _ = validate_plan(
        make_plan(
            [
                {"step_id": "c", "capability": "text.generate", "prompt": "c", "depends_on": ["b"]},
                {"step_id": "b", "capability": "text.generate", "prompt": "b", "depends_on": ["a"]},
                {"step_id": "a", "capability": "text.generate", "prompt": "a"},
            ]
        ),
        CAPS,
    )
    assert [s.step_id for s in topo_order(steps)] == ["a", "b", "c"]


# ---------------------------------------------------------------- 编排闭环


def test_full_happy_path(tmp_path):
    orch, session = build(tmp_path)
    submitted = orch.submit("写一份竞品结论")
    assert submitted.phase == PHASE_PLANNING
    request = json.loads(orch.bridge.plan_request_path(submitted.id).read_text(encoding="utf-8"))
    assert request["goal"] == "写一份竞品结论"
    assert set(request["constraints"]["capability_must_exist"]) == CAPS

    # 没有计划时推进，只应保持等待，不报错
    waiting = orch.advance(submitted.id)
    assert waiting.phase == PHASE_PLANNING

    write_json(
        orch.bridge.plan_path(submitted.id),
        make_plan(
            [
                {"step_id": "r", "capability": "web.research", "prompt": "查定价"},
                {"step_id": "w", "capability": "text.generate", "prompt": "写结论", "depends_on": ["r"]},
            ]
        ),
    )
    running = orch.advance(submitted.id)
    assert running.phase == PHASE_REVIEWING
    assert running.counts()["ok"] == 2
    assert [c.input["prompt"] for c in session.calls] == ["查定价", "写结论"]
    assert orch.bridge.review_request_path(submitted.id).exists()

    write_json(orch.bridge.review_path(submitted.id), {"action": "done", "answer": "结论见上"})
    done = orch.advance(submitted.id)
    assert done.phase == PHASE_DONE
    assert done.review["answer"] == "结论见上"

    # 幂等：已完成的编排再推进不会重复执行
    again = orch.advance(submitted.id)
    assert again.phase == PHASE_DONE
    assert len(session.calls) == 2


def test_failed_step_skips_downstream(tmp_path):
    orch, _ = build(tmp_path, failing={"web.research"})
    submitted = orch.submit("失败传播")
    write_json(
        orch.bridge.plan_path(submitted.id),
        make_plan(
            [
                {"step_id": "r", "capability": "web.research", "prompt": "查"},
                {"step_id": "w", "capability": "text.generate", "prompt": "写", "depends_on": ["r"]},
            ]
        ),
    )
    reviewing = orch.advance(submitted.id)
    assert reviewing.phase == PHASE_REVIEWING
    assert reviewing.counts()["failed"] == 1
    assert reviewing.counts()["skipped"] == 1
    assert "boom" in reviewing.steps[0].error


def test_review_retry_reruns_failed_step(tmp_path):
    session = StubSession(failing={"web.research"})
    orch = Orchestrator(session, root=tmp_path / "control", capabilities=CAPS)
    submitted = orch.submit("重试")
    write_json(
        orch.bridge.plan_path(submitted.id),
        make_plan([{"step_id": "r", "capability": "web.research", "prompt": "查"}]),
    )
    reviewing = orch.advance(submitted.id)
    assert reviewing.steps[0].status == "failed"

    session.failing.clear()  # 修好上游
    write_json(orch.bridge.review_path(submitted.id), {"action": "retry", "steps": ["r"]})
    rerun = orch.advance(submitted.id)
    assert rerun.phase == PHASE_REVIEWING
    assert rerun.steps[0].status == "ok"
    assert rerun.steps[0].attempts == 2
    assert rerun.rounds == 1
    # 重试必须真的重跑，不能被会话幂等缓存挡住
    assert len({c.idempotency_key for c in session.calls}) == 2


def test_review_retry_exhausts_rounds(tmp_path):
    orch, _ = build(tmp_path, failing={"web.research"})
    orch.max_rounds = 0
    submitted = orch.submit("一直失败")
    orch.bridge.write_json(
        orch.bridge.plan_path(submitted.id),
        make_plan([{"step_id": "r", "capability": "web.research", "prompt": "查"}]),
    )
    orch.advance(submitted.id)
    write_json(orch.bridge.review_path(submitted.id), {"action": "retry"})
    exhausted = orch.advance(submitted.id)
    assert exhausted.phase == PHASE_FAILED
    assert exhausted.rounds == 0  # 第一轮重试被判超限，没有再放行


def test_review_abort(tmp_path):
    orch, _ = build(tmp_path)
    submitted = orch.submit("中止")
    orch.bridge.write_json(
        orch.bridge.plan_path(submitted.id),
        make_plan([{"step_id": "r", "capability": "web.research", "prompt": "查"}]),
    )
    orch.advance(submitted.id)
    write_json(orch.bridge.review_path(submitted.id), {"action": "abort", "reason": "不需要了"})
    aborted = orch.advance(submitted.id)
    assert aborted.phase == PHASE_ABORTED


def test_invalid_plan_fails_orchestration(tmp_path):
    orch, _ = build(tmp_path)
    submitted = orch.submit("坏计划")
    write_json(orch.bridge.plan_path(submitted.id), make_plan([{"capability": "rm -rf", "prompt": "x"}]))
    failed = orch.advance(submitted.id)
    assert failed.phase == PHASE_FAILED
    assert failed.review["action"] == "rejected"


def test_list_recent(tmp_path):
    orch, _ = build(tmp_path)
    first = orch.submit("第一件事")
    second = orch.submit("第二件事")
    ids = {o.id for o in orch.list(limit=5)}
    assert ids == {first.id, second.id}
