"""控制 agent 的接入协议与文件桥实现。

第一版把「总控」做成**外置 agent**：编排进程只负责问和等，控制 agent 负责想。
这样总控可以是任何形态——会话里的强 agent、脚本、公司内部的模型服务，
换实现完全不用改调度层。

文件约定（控制 agent 只需要读写这 4 个文件）：

    <root>/<orch_id>/plan_request.json     系统 → 控制 agent：目标 + 可用能力 + 额度
    <root>/<orch_id>/plan.json             控制 agent → 系统：结构化步骤
    <root>/<orch_id>/review_request.json   系统 → 控制 agent：执行结果，请验收
    <root>/<orch_id>/review.json           控制 agent → 系统：done / retry / abort

    <root>/<orch_id>/state.json            系统自己的状态，控制 agent 不要改

文件桥的好处是零耦合、可人工介入、可审计；代价是延迟以「一次工具调用」计，
对目标级编排（分钟级）完全可接受。
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any, Protocol, runtime_checkable

from control.models import PLAN_ACTIONS, PlanStep

MAX_STEP_TIMEOUT_S = 3600


class PlanError(ValueError):
    """计划不合规。宁可拒绝，也不执行看不懂的计划。"""


@runtime_checkable
class ControlAgent(Protocol):
    """总控要实现的两件事：出计划、做验收。

    未来接 LLM 版总控时，只要实现这个协议即可复用全部编排逻辑。
    """

    def plan(self, request: dict[str, Any]) -> dict[str, Any]: ...

    def review(self, request: dict[str, Any]) -> dict[str, Any]: ...


# ---------------------------------------------------------------- 校验


def validate_plan(
    raw: Any,
    capabilities: set[str],
    max_steps: int = 8,
) -> tuple[list[PlanStep], str]:
    """把控制 agent 交来的 JSON 校验成步骤列表，返回 (steps, notes)。

    校验项：结构、步数上限、step_id 唯一、能力已注册、依赖存在、无环、超时范围。
    任何一项不过就整份拒绝——半份计划跑起来比不跑更糟。
    """
    if not isinstance(raw, dict):
        raise PlanError("plan 必须是 JSON 对象，含 steps 数组")
    raw_steps = raw.get("steps")
    if not isinstance(raw_steps, list) or not raw_steps:
        raise PlanError("steps 必须是非空数组")
    if len(raw_steps) > max_steps:
        raise PlanError(f"步数 {len(raw_steps)} 超过上限 {max_steps}")

    steps: list[PlanStep] = []
    seen: set[str] = set()
    for i, item in enumerate(raw_steps, start=1):
        if not isinstance(item, dict):
            raise PlanError(f"第 {i} 个步骤不是对象")
        step_id = str(item.get("step_id") or f"step{i}")
        if step_id in seen:
            raise PlanError(f"step_id 重复：{step_id}")
        seen.add(step_id)

        capability = item.get("capability")
        if not capability:
            raise PlanError(f"{step_id} 缺少 capability")
        if capability not in capabilities:
            raise PlanError(
                f"{step_id} 的能力 {capability} 未注册，可用：{', '.join(sorted(capabilities))}"
            )

        depends = item.get("depends_on") or []
        if not isinstance(depends, list):
            raise PlanError(f"{step_id} 的 depends_on 必须是数组")

        timeout_s = int(item.get("timeout_s", 600))
        if not 1 <= timeout_s <= MAX_STEP_TIMEOUT_S:
            raise PlanError(f"{step_id} 的 timeout_s 需在 1~{MAX_STEP_TIMEOUT_S} 之间")

        prompt = item.get("prompt") or ""
        extra = item.get("input") or {}
        if not isinstance(extra, dict):
            raise PlanError(f"{step_id} 的 input 必须是对象")
        if not prompt and not extra:
            raise PlanError(f"{step_id} 至少要给 prompt 或 input")

        steps.append(
            PlanStep(
                step_id=step_id,
                capability=capability,
                prompt=prompt,
                input=extra,
                depends_on=[str(d) for d in depends],
                timeout_s=timeout_s,
                priority=int(item.get("priority", 5)),
            )
        )

    known = {s.step_id for s in steps}
    for s in steps:
        missing = [d for d in s.depends_on if d not in known]
        if missing:
            raise PlanError(f"{s.step_id} 依赖了不存在的步骤：{', '.join(missing)}")
        if s.step_id in s.depends_on:
            raise PlanError(f"{s.step_id} 依赖了自己")

    _assert_acyclic(steps)
    return steps, str(raw.get("notes") or "")


def validate_review(raw: Any) -> dict[str, Any]:
    if not isinstance(raw, dict):
        raise PlanError("review 必须是 JSON 对象")
    action = raw.get("action")
    if action not in PLAN_ACTIONS:
        raise PlanError(f"action 必须是 {', '.join(sorted(PLAN_ACTIONS))} 之一")
    retry_steps = raw.get("steps") or []
    if action == "retry" and not isinstance(retry_steps, list):
        raise PlanError("retry 时的 steps 必须是数组（留空表示重跑所有失败步骤）")
    return raw


def _assert_acyclic(steps: list[PlanStep]) -> None:
    graph = {s.step_id: s.depends_on for s in steps}
    temp: set[str] = set()
    done: set[str] = set()

    def visit(node: str, path: list[str]) -> None:
        if node in done:
            return
        if node in temp:
            raise PlanError("depends_on 成环：" + " → ".join(path + [node]))
        temp.add(node)
        for dep in graph.get(node, []):
            visit(dep, path + [node])
        temp.discard(node)
        done.add(node)

    for node in graph:
        visit(node, [])


def topo_order(steps: list[PlanStep]) -> list[PlanStep]:
    """按依赖排出执行顺序，同层保持计划里的原始顺序。"""
    index = {s.step_id: i for i, s in enumerate(steps)}
    remaining = list(steps)
    placed: set[str] = set()
    ordered: list[PlanStep] = []
    while remaining:
        ready = [s for s in remaining if all(d in placed for d in s.depends_on)]
        if not ready:  # 理论上有环会先在 validate_plan 被拒
            ordered.extend(remaining)
            break
        ready.sort(key=lambda s: index[s.step_id])
        for s in ready:
            ordered.append(s)
            placed.add(s.step_id)
        remaining = [s for s in remaining if s.step_id not in placed]
    return ordered


# ---------------------------------------------------------------- 文件桥


class FileBridge:
    """控制 agent 与编排进程之间的文件通道。"""

    def __init__(self, root: str | Path):
        self.root = Path(root)

    def dir(self, orch_id: str) -> Path:
        return self.root / orch_id

    def plan_request_path(self, orch_id: str) -> Path:
        return self.dir(orch_id) / "plan_request.json"

    def plan_path(self, orch_id: str) -> Path:
        return self.dir(orch_id) / "plan.json"

    def review_request_path(self, orch_id: str) -> Path:
        return self.dir(orch_id) / "review_request.json"

    def review_path(self, orch_id: str) -> Path:
        return self.dir(orch_id) / "review.json"

    def state_path(self, orch_id: str) -> Path:
        return self.dir(orch_id) / "state.json"

    # -------------------------------------------------------- 写：系统侧

    def write_json(self, path: Path, data: dict[str, Any]) -> Path:
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_suffix(path.suffix + ".tmp")
        tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
        tmp.replace(path)  # 原子替换，避免控制 agent 读到写了一半的文件
        return path

    def write_plan_request(self, orch_id: str, payload: dict[str, Any]) -> Path:
        return self.write_json(self.plan_request_path(orch_id), payload)

    def write_review_request(self, orch_id: str, payload: dict[str, Any]) -> Path:
        return self.write_json(self.review_request_path(orch_id), payload)

    # -------------------------------------------------------- 读：控制侧

    def read_json(self, path: Path) -> dict[str, Any] | None:
        if not path.exists():
            return None
        try:
            return json.loads(path.read_text(encoding="utf-8"))
        except json.JSONDecodeError as exc:
            raise PlanError(f"{path.name} 不是合法 JSON：{exc}") from exc

    def read_plan(self, orch_id: str) -> dict[str, Any] | None:
        return self.read_json(self.plan_path(orch_id))

    def read_review(self, orch_id: str) -> dict[str, Any] | None:
        return self.read_json(self.review_path(orch_id))

    def has_plan(self, orch_id: str) -> bool:
        return self.plan_path(orch_id).exists()

    def has_review(self, orch_id: str) -> bool:
        return self.review_path(orch_id).exists()


__all__ = [
    "ControlAgent",
    "FileBridge",
    "PlanError",
    "validate_plan",
    "validate_review",
    "topo_order",
]
