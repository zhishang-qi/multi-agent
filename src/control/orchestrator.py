"""编排器：把「目标」推进成「一串执行完的步骤」，每一步都等控制 agent 拍板。

推进是显式的、幂等的：调用一次 advance() 只往前走一格（接计划 / 跑就绪步骤 /
接验收），进度全部落在 state.json 上。这样控制 agent 可以隔着任意间隔来推进，
中途进程退出也不会丢进度。
"""

from __future__ import annotations

import time
import uuid
from pathlib import Path
from typing import Any

from control.models import (
    FAILED,
    OK,
    PENDING,
    PHASE_ABORTED,
    PHASE_DONE,
    PHASE_FAILED,
    PHASE_PLANNING,
    PHASE_REVIEWING,
    PHASE_RUNNING,
    SKIPPED,
    Orchestration,
    PlanStep,
)
from control.planner import (
    FileBridge,
    PlanError,
    topo_order,
    validate_plan,
    validate_review,
)
from models import Task

DEFAULT_CONTROL_ROOT = Path(__file__).resolve().parents[2] / "data" / "control"


class Orchestrator:
    """总控的落地执行者。它自己不做决策，只负责问、等、跑、记录。"""

    def __init__(
        self,
        session: Any,
        root: str | Path | None = None,
        capabilities: set[str] | None = None,
        max_steps: int = 8,
        max_rounds: int = 3,
    ):
        self.session = session
        self.bridge = FileBridge(root or DEFAULT_CONTROL_ROOT)
        self.capabilities = capabilities or set()
        self.max_steps = max_steps
        self.max_rounds = max_rounds

    # ------------------------------------------------------------ 提交

    def submit(self, goal: str, max_steps: int | None = None) -> Orchestration:
        goal = (goal or "").strip()
        if not goal:
            raise ValueError("goal 不能为空")
        orch = Orchestration(
            id=uuid.uuid4().hex[:12],
            goal=goal,
            max_steps=max_steps or self.max_steps,
            max_rounds=self.max_rounds,
        )
        orch.note("goal.submitted", goal=goal)
        self.bridge.write_plan_request(orch.id, self._plan_request(orch))
        orch.note("plan.requested", path=str(self.bridge.plan_request_path(orch.id)))
        self.save(orch)
        return orch

    def _plan_request(self, orch: Orchestration) -> dict[str, Any]:
        """控制 agent 出计划所需的全部信息，一次给全，避免来回追问。"""
        return {
            "orchestration_id": orch.id,
            "goal": orch.goal,
            "you_are": "control_agent",
            "task": "把目标拆成可执行的步骤，写回 plan.json",
            "constraints": {
                "max_steps": orch.max_steps,
                "capability_must_exist": sorted(self.capabilities),
                "no_shell": True,
                "note": "破坏性动作不要自己拆步骤执行，标在 notes 里等人确认",
            },
            "plan_schema": {
                "steps": [
                    {
                        "step_id": "step1",
                        "capability": "<从 capability_must_exist 里选>",
                        "prompt": "这一步要做什么",
                        "input": {},
                        "depends_on": [],
                        "timeout_s": 600,
                        "priority": 5,
                    }
                ],
                "notes": "可选：计划说明、风险提示",
            },
            "history": self._history(),
        }

    def _history(self, limit: int = 5) -> list[dict[str, Any]]:
        """历史编排摘要，让控制 agent 少犯重复的错。"""
        rows = []
        for other in self.list(limit=limit):
            if other.id == "":
                continue
            rows.append(
                {
                    "id": other.id,
                    "goal": other.goal,
                    "phase": other.phase,
                    "counts": other.counts(),
                }
            )
        return rows

    # ------------------------------------------------------------ 推进

    def advance(self, orch_id: str) -> Orchestration:
        """尽量往前走，直到需要等外部输入（计划 / 验收）或进入终态。

        一次调用内允许连跳：接计划 → 跑完 → 等验收；或接到 retry → 重跑 → 等验收。
        每次只前进一步会让调用方白白多调几轮。
        """
        orch = self.load(orch_id)
        if orch.phase in (PHASE_DONE, PHASE_ABORTED, PHASE_FAILED):
            return orch

        for _ in range(4):
            before = (orch.phase, len(orch.log))
            if orch.phase == PHASE_PLANNING:
                self._try_accept_plan(orch)
            if orch.phase == PHASE_RUNNING:
                self._run_ready_steps(orch)
                if orch.steps and all(s.terminal for s in orch.steps):
                    self._enter_review(orch)
            if orch.phase == PHASE_REVIEWING:
                self._try_apply_review(orch)
            if (orch.phase, len(orch.log)) == before:
                break
            if orch.phase in (PHASE_DONE, PHASE_ABORTED, PHASE_FAILED):
                break

        self.save(orch)
        return orch

    def _try_accept_plan(self, orch: Orchestration) -> None:
        raw = self.bridge.read_plan(orch.id)
        if raw is None:
            orch.note("plan.waiting")
            return
        try:
            steps, notes = validate_plan(raw, self.capabilities, orch.max_steps)
        except PlanError as exc:
            orch.phase = PHASE_FAILED
            orch.note("plan.rejected", reason=str(exc))
            orch.review = {"action": "rejected", "reason": str(exc)}
            return
        orch.steps = steps
        orch.notes = notes or orch.notes
        orch.phase = PHASE_RUNNING
        orch.note("plan.accepted", steps=len(steps))

    def _run_ready_steps(self, orch: Orchestration) -> None:
        by_id = {s.step_id: s for s in orch.steps}
        progressed = True
        while progressed:
            progressed = False
            for step in topo_order(orch.steps):
                if step.status != PENDING:
                    continue
                dep_status = [by_id[d].status for d in step.depends_on]
                if any(st in (FAILED, SKIPPED) for st in dep_status):
                    step.status = SKIPPED
                    step.error = "上游步骤未成功，跳过"
                    orch.note("step.skipped", step_id=step.step_id)
                    progressed = True
                    continue
                if any(st != OK for st in dep_status):
                    continue
                self._execute(orch, step)
                progressed = True

    def _execute(self, orch: Orchestration, step: PlanStep) -> None:
        step.attempts += 1
        task = Task(
            capability=step.capability,
            input=step.task_input(),
            session_id=orch.id,
            # 显式幂等键：同一步骤重试要真的重跑，不能被会话缓存挡住
            idempotency_key=f"{orch.id}:{step.step_id}:r{step.attempts}",
            timeout_s=step.timeout_s,
            priority=step.priority,
        )
        orch.note("step.start", step_id=step.step_id, capability=step.capability,
                  attempt=step.attempts)
        try:
            result = self.session.dispatch(task)
        except Exception as exc:  # 编排不能被单个步骤的异常带崩
            step.status = FAILED
            step.error = f"{type(exc).__name__}: {exc}"
            orch.note("step.error", step_id=step.step_id, error=step.error)
            return

        step.provider_id = getattr(result, "provider_id", "") or ""
        step.consumed = float(getattr(result, "consumed", 0.0) or 0.0)
        step.output = getattr(result, "output", None)
        if result.ok():
            step.status = OK
            orch.note("step.ok", step_id=step.step_id, provider=step.provider_id,
                      consumed=step.consumed)
        else:
            step.status = FAILED
            code = getattr(result, "error_code", None)
            step.error = f"{getattr(code, 'value', code) or 'error'}: " \
                         f"{getattr(result, 'error_message', '') or result.status}"
            orch.note("step.failed", step_id=step.step_id, error=step.error)

    def _enter_review(self, orch: Orchestration) -> None:
        orch.phase = PHASE_REVIEWING
        payload = {
            "orchestration_id": orch.id,
            "goal": orch.goal,
            "task": "验收执行结果，写回 review.json",
            "counts": orch.counts(),
            "steps": [
                {
                    "step_id": s.step_id,
                    "capability": s.capability,
                    "status": s.status,
                    "provider_id": s.provider_id,
                    "consumed": s.consumed,
                    "error": s.error,
                    "output": s.output,
                }
                for s in orch.steps
            ],
            "review_schema": {
                "action": "done | retry | abort",
                "steps": ["要重跑的 step_id，留空表示所有失败步骤"],
                "reason": "可选",
                "answer": "可选：给用户的最终答复",
            },
            "rounds_left": max(0, orch.max_rounds - orch.rounds),
        }
        self.bridge.write_review_request(orch.id, payload)
        orch.note("review.requested", counts=orch.counts())

    def _try_apply_review(self, orch: Orchestration) -> None:
        raw = self.bridge.read_review(orch.id)
        if raw is None:
            orch.note("review.waiting")
            return
        try:
            review = validate_review(raw)
        except PlanError as exc:
            orch.phase = PHASE_FAILED
            orch.note("review.rejected", reason=str(exc))
            orch.review = {"action": "rejected", "reason": str(exc)}
            return

        # review.json 是一次性输入：读完就删，防止重跑后又被同一份旧结论命中
        self.bridge.review_path(orch.id).unlink(missing_ok=True)

        action = review["action"]
        orch.review = review
        if action == "done":
            orch.phase = PHASE_DONE
            orch.note("review.done", reason=review.get("reason", ""))
            return
        if action == "abort":
            orch.phase = PHASE_ABORTED
            orch.note("review.abort", reason=review.get("reason", ""))
            return

        # retry
        if orch.rounds >= orch.max_rounds:
            orch.phase = PHASE_FAILED
            orch.note("review.retry_exhausted", rounds=orch.rounds)
            return
        targets = set(review.get("steps") or []) or {
            s.step_id for s in orch.steps if s.status == FAILED
        }
        reset = 0
        for step in orch.steps:
            if step.step_id in targets and step.status in (FAILED, SKIPPED):
                step.status = PENDING
                step.error = ""
                reset += 1
        if reset == 0:
            orch.phase = PHASE_FAILED
            orch.note("review.retry_noop", targets=sorted(targets))
            return
        orch.rounds += 1
        orch.phase = PHASE_RUNNING
        orch.note("review.retry", rounds=orch.rounds, steps=sorted(targets), reset=reset)

    # ------------------------------------------------------------ 存储

    def save(self, orch: Orchestration) -> Path:
        orch.updated_at = time.time()
        return self.bridge.write_json(self.bridge.state_path(orch.id), orch.to_dict())

    def load(self, orch_id: str) -> Orchestration:
        path = self.bridge.state_path(orch_id)
        raw = self.bridge.read_json(path)
        if raw is None:
            raise FileNotFoundError(f"编排 {orch_id} 不存在：{path}")
        return Orchestration.from_dict(raw)

    def list(self, limit: int = 10) -> list[Orchestration]:
        if not self.bridge.root.exists():
            return []
        rows: list[Orchestration] = []
        for state in sorted(
            self.bridge.root.glob("*/state.json"),
            key=lambda p: p.stat().st_mtime,
            reverse=True,
        )[:limit]:
            raw = self.bridge.read_json(state)
            if raw:
                rows.append(Orchestration.from_dict(raw))
        return rows


__all__ = ["Orchestrator", "DEFAULT_CONTROL_ROOT"]
