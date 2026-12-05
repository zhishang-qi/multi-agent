"""目标级编排的 HTTP 接入：把控制层的 4 个契约文件变成接口。

控制层的协议本来是一组文件（plan_request / plan / review_request / review），
命令行通过搬文件来当控制 agent。这里把它们原样暴露成 HTTP，于是浏览器、
脚本、外部的强 agent 都能当控制 agent，走同一套编排逻辑：

    POST   /api/orchestration                      提交目标
    GET    /api/orchestration?limit=20             最近的编排列表
    GET    /api/orchestration/{id}                 进度概览（含步骤）
    GET    /api/orchestration/{id}/state           完整状态（含完整日志）
    GET    /api/orchestration/{id}/plan-request    出计划要的材料
    PUT    /api/orchestration/{id}/plan            回填计划
    GET    /api/orchestration/{id}/review-request  验收要的材料
    PUT    /api/orchestration/{id}/review          回填验收结论
    POST   /api/orchestration/{id}/advance         推进一步

接口只做三件事：校验入参（不合规当场 422，不落盘半份计划）、写入契约文件、
调用 Orchestrator 推进。执行能力仍然只有 SessionRuntime 一条路。

注意 advance 是同步的：fake driver 毫秒级返回，接真实 provider 后会占住请求
线程，那时应把它丢给后台队列。当前先保持同步，语义更直白。
"""

from __future__ import annotations

from typing import Any, Callable

from fastapi import APIRouter, HTTPException
from pydantic import BaseModel, Field

from control.models import (
    PHASE_ABORTED,
    PHASE_DONE,
    PHASE_FAILED,
    PHASE_PLANNING,
    PHASE_REVIEWING,
    Orchestration,
)
from control.orchestrator import Orchestrator
from control.planner import PlanError, validate_plan, validate_review

TERMINAL_PHASES = {PHASE_DONE, PHASE_ABORTED, PHASE_FAILED}


class GoalRequest(BaseModel):
    goal: str = Field(..., description="一句话目标，控制 agent 会把它拆成步骤")
    max_steps: int | None = Field(None, description="本次编排的步数上限，缺省用编排器默认值")


class PlanBody(BaseModel):
    steps: list[dict[str, Any]] = Field(..., description="步骤数组，字段见 plan-request")
    notes: str = Field("", description="计划说明、风险提示")


class ReviewBody(BaseModel):
    action: str = Field(..., description="done / retry / abort")
    steps: list[str] = Field(default_factory=list, description="retry 时要重跑的 step_id，留空表示全部失败步骤")
    reason: str = Field("", description="判定理由")


def build_control_router(orch_getter: Callable[[], Orchestrator]) -> APIRouter:
    """装配编排接口。orch 由调用方按需取，保证与 Web 层共用同一个实例。"""
    router = APIRouter(prefix="/api", tags=["orchestration"])

    def orch() -> Orchestrator:
        return orch_getter()

    def load(orch_id: str) -> Orchestration:
        try:
            return orch().load(orch_id)
        except FileNotFoundError as exc:
            raise HTTPException(status_code=404, detail=f"编排 {orch_id} 不存在") from exc

    # ------------------------------------------------------------ 提交

    @router.post("/orchestration", status_code=201)
    def submit(req: GoalRequest) -> dict[str, Any]:
        """提交目标，立刻拿到编排 ID 与出计划所需的材料。"""
        if not req.goal.strip():
            raise HTTPException(status_code=400, detail="goal 不能为空")
        try:
            created = orch().submit(req.goal, req.max_steps)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

        bridge = orch().bridge
        return {
            "orchestration_id": created.id,
            "goal": created.goal,
            "phase": created.phase,
            "max_steps": created.max_steps,
            "plan_request": bridge.read_json(bridge.plan_request_path(created.id)),
            "next": f"/api/orchestration/{created.id}/plan",
        }

    # ------------------------------------------------------------ 查询

    @router.get("/orchestration")
    def list_orchestrations(limit: int = 20) -> dict[str, Any]:
        rows = orch().list(limit=max(1, min(100, limit)))
        return {"orchestrations": [_brief(o) for o in rows]}

    @router.get("/orchestration/{orch_id}")
    def get_orchestration(orch_id: str) -> dict[str, Any]:
        return load(orch_id).summary()

    @router.get("/orchestration/{orch_id}/state")
    def get_state(orch_id: str) -> dict[str, Any]:
        """完整状态：含每个步骤的输入输出与全部日志，便于排查。"""
        return load(orch_id).to_dict()

    @router.get("/orchestration/{orch_id}/plan-request")
    def get_plan_request(orch_id: str) -> dict[str, Any]:
        target = load(orch_id)
        bridge = orch().bridge
        payload = bridge.read_json(bridge.plan_request_path(target.id))
        if payload is None:
            raise HTTPException(status_code=404, detail="计划请求不存在")
        payload["phase"] = target.phase
        payload["can_plan"] = target.phase == PHASE_PLANNING
        return payload

    @router.get("/orchestration/{orch_id}/review-request")
    def get_review_request(orch_id: str) -> dict[str, Any]:
        target = load(orch_id)
        bridge = orch().bridge
        payload = bridge.read_json(bridge.review_request_path(target.id))
        if payload is None:
            raise HTTPException(
                status_code=409,
                detail=f"当前阶段 {target.phase} 没有待验收内容",
            )
        payload["phase"] = target.phase
        payload["can_review"] = target.phase == PHASE_REVIEWING
        return payload

    # ------------------------------------------------------------ 回填

    @router.put("/orchestration/{orch_id}/plan")
    def put_plan(orch_id: str, body: PlanBody) -> dict[str, Any]:
        """回填计划。先校验再落盘：不合规的计划不写文件，避免半份计划被推进。"""
        target = load(orch_id)
        if target.phase != PHASE_PLANNING:
            raise HTTPException(
                status_code=409,
                detail=f"当前阶段 {target.phase} 不再接受计划",
            )

        engine = orch()
        raw = {"steps": body.steps, "notes": body.notes}
        try:
            steps, notes = validate_plan(raw, engine.capabilities, target.max_steps)
        except PlanError as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from exc

        engine.bridge.write_json(engine.bridge.plan_path(target.id), raw)
        return {
            "ok": True,
            "orchestration_id": target.id,
            "accepted_steps": [s.step_id for s in steps],
            "notes": notes,
            "next": f"/api/orchestration/{target.id}/advance",
        }

    @router.put("/orchestration/{orch_id}/review")
    def put_review(orch_id: str, body: ReviewBody) -> dict[str, Any]:
        target = load(orch_id)
        if target.phase != PHASE_REVIEWING:
            raise HTTPException(
                status_code=409,
                detail=f"当前阶段 {target.phase} 不接受验收",
            )

        engine = orch()
        raw = {"action": body.action, "steps": body.steps, "reason": body.reason}
        try:
            validate_review(raw)
        except PlanError as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from exc

        engine.bridge.write_json(engine.bridge.review_path(target.id), raw)
        return {
            "ok": True,
            "orchestration_id": target.id,
            "action": body.action,
            "next": f"/api/orchestration/{target.id}/advance",
        }

    # ------------------------------------------------------------ 推进

    @router.post("/orchestration/{orch_id}/advance")
    def advance(orch_id: str) -> dict[str, Any]:
        """推进一步：接计划 / 跑就绪步骤 / 接验收，直到需要下一次输入。"""
        load(orch_id)  # 先确认存在，404 与内部错误分开
        try:
            updated = orch().advance(orch_id)
        except FileNotFoundError as exc:
            raise HTTPException(status_code=404, detail=f"编排 {orch_id} 不存在") from exc
        body = updated.summary()
        body["terminal"] = updated.phase in TERMINAL_PHASES
        return body

    return router


def _brief(orch: Orchestration) -> dict[str, Any]:
    """列表用的轻量视图：不带步骤输出与日志。"""
    return {
        "orchestration_id": orch.id,
        "goal": orch.goal,
        "phase": orch.phase,
        "rounds": orch.rounds,
        "counts": orch.counts(),
        "consumed": round(sum(s.consumed for s in orch.steps), 2),
        "terminal": orch.phase in TERMINAL_PHASES,
    }


__all__ = ["build_control_router", "GoalRequest", "PlanBody", "ReviewBody", "TERMINAL_PHASES"]
