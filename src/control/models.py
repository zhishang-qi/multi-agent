"""控制层数据结构：目标 → 计划 → 步骤结果 → 验收。

这一层不执行任何能力，只描述「谁在什么时候决定什么」。真正的调度仍由
L4 会话运行时负责。
"""

from __future__ import annotations

import time
from dataclasses import asdict, dataclass, field
from typing import Any

# ---- 步骤状态
PENDING = "pending"
OK = "ok"
FAILED = "failed"
SKIPPED = "skipped"
TERMINAL_STEP = {OK, FAILED, SKIPPED}

# ---- 编排阶段
PHASE_PLANNING = "planning"      # 等控制 agent 给计划
PHASE_RUNNING = "running"        # 有计划，逐步执行
PHASE_REVIEWING = "reviewing"    # 步骤跑完，等控制 agent 验收
PHASE_DONE = "done"
PHASE_ABORTED = "aborted"
PHASE_FAILED = "failed"

PLAN_ACTIONS = {"done", "retry", "abort"}


@dataclass
class PlanStep:
    """一个计划步骤。capability 必须是注册表里真实存在的。"""

    step_id: str
    capability: str
    prompt: str = ""
    input: dict[str, Any] = field(default_factory=dict)
    depends_on: list[str] = field(default_factory=list)
    timeout_s: int = 600
    priority: int = 5

    # 运行期填充
    status: str = PENDING
    provider_id: str = ""
    output: dict[str, Any] | None = None
    consumed: float = 0.0
    error: str = ""
    attempts: int = 0

    def task_input(self) -> dict[str, Any]:
        merged = {"prompt": self.prompt}
        merged.update(self.input)
        return merged

    @property
    def terminal(self) -> bool:
        return self.status in TERMINAL_STEP

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass
class Orchestration:
    """一次目标级编排的完整状态，落盘成 state.json。"""

    id: str
    goal: str
    phase: str = PHASE_PLANNING
    steps: list[PlanStep] = field(default_factory=list)
    rounds: int = 0
    max_rounds: int = 3
    max_steps: int = 8
    notes: str = ""
    created_at: float = field(default_factory=time.time)
    updated_at: float = field(default_factory=time.time)
    log: list[dict[str, Any]] = field(default_factory=list)
    review: dict[str, Any] | None = None

    # ---------------------------------------------------------- 视图

    def note(self, event: str, **detail: Any) -> None:
        self.log.append({"ts": time.time(), "event": event, **detail})
        self.updated_at = time.time()

    def counts(self) -> dict[str, int]:
        out = {PENDING: 0, OK: 0, FAILED: 0, SKIPPED: 0}
        for s in self.steps:
            out[s.status] = out.get(s.status, 0) + 1
        return out

    def summary(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "goal": self.goal,
            "phase": self.phase,
            "rounds": self.rounds,
            "counts": self.counts(),
            "consumed": round(sum(s.consumed for s in self.steps), 2),
            "steps": [
                {
                    "step_id": s.step_id,
                    "capability": s.capability,
                    "depends_on": s.depends_on,
                    "status": s.status,
                    "provider_id": s.provider_id,
                    "attempts": s.attempts,
                    "consumed": s.consumed,
                    "error": s.error,
                    "output": s.output,
                }
                for s in self.steps
            ],
            "log": self.log[-12:],
            "review": self.review,
        }

    def to_dict(self) -> dict[str, Any]:
        d = asdict(self)
        d["steps"] = [s.to_dict() for s in self.steps]
        return d

    @classmethod
    def from_dict(cls, raw: dict[str, Any]) -> "Orchestration":
        steps = [PlanStep(**{k: v for k, v in s.items()}) for s in raw.pop("steps", [])]
        return cls(steps=steps, **raw)


__all__ = [
    "PlanStep",
    "Orchestration",
    "PENDING",
    "OK",
    "FAILED",
    "SKIPPED",
    "TERMINAL_STEP",
    "PHASE_PLANNING",
    "PHASE_RUNNING",
    "PHASE_REVIEWING",
    "PHASE_DONE",
    "PHASE_ABORTED",
    "PHASE_FAILED",
    "PLAN_ACTIONS",
]
