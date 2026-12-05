"""HTTP 服务层：把编排引擎暴露成 API，供浏览器控制台使用。

派发是异步的：POST /api/dispatch 只入队并立刻返回 task_id，
真正的执行在后台 worker 里跑，前端轮询 /api/tasks/{task_id} 取进度。

只监听 127.0.0.1——这是本地开发工具，不应对外暴露。
"""

from __future__ import annotations

from pathlib import Path

from fastapi import FastAPI, HTTPException
from fastapi.responses import FileResponse
from pydantic import BaseModel, Field

from api.tasks import Jobs, TaskRunner
from drivers.fake import FakeApiDriver, FakeWebDriver
from registry.ledger import QuotaLedger
from registry.registry import ProviderRegistry
from runtime.session import SessionRuntime
from runtime.state_machine import StateMachine

STATIC_DIR = Path(__file__).parent / "static"
PROJECT_ROOT = Path(__file__).resolve().parents[2]
DEFAULT_DATA_DIR = PROJECT_ROOT / "data"

# 状态 -> 前端语义标签
STATE_LABELS = {
    "IDLE": ("空闲", "ok"),
    "RESERVED": ("已预定", "warn"),
    "RUNNING": ("执行中", "run"),
    "COOLDOWN": ("限流冷却", "warn"),
    "EXHAUSTED": ("额度耗尽", "bad"),
    "NEEDS_HUMAN": ("待人工", "human"),
    "DEGRADED": ("降级", "muted"),
}


class AppState:
    """进程内单例。多进程部署时需换成集中式账本与任务存储。"""

    def __init__(
        self,
        registry: ProviderRegistry,
        states: StateMachine,
        ledger: QuotaLedger,
        session: SessionRuntime,
        runner: TaskRunner,
    ) -> None:
        self.registry = registry
        self.states = states
        self.ledger = ledger
        self.session = session
        self.runner = runner


def build_state(data_dir: Path) -> AppState:
    """构造默认运行时：装两个 fake driver，便于本地验证链路。"""
    states = StateMachine()
    ledger = QuotaLedger(data_dir / "ledger.db")
    registry = ProviderRegistry(states)

    for driver in (FakeApiDriver(), FakeWebDriver()):
        registry.register(driver)
        spec = driver.describe()
        if spec.quota_spec:
            ledger.register(driver.provider_id, spec.quota_spec)

    session = SessionRuntime(
        "web-session", registry, states, ledger, trace_dir=data_dir / "traces"
    )
    runner = TaskRunner(session)
    return AppState(registry, states, ledger, session, runner)


class DispatchRequest(BaseModel):
    capability: str = Field(..., description="能力名，如 text.generate")
    prompt: str = Field("", description="任务输入")


class DispatchAccepted(BaseModel):
    task_id: str
    state: str
    capability: str
    poll: str = Field(..., description="轮询进度的地址")


def create_app(
    state: AppState | None = None, data_dir: str | Path | None = None
) -> FastAPI:
    app = FastAPI(title="Multi-Agent Console", version="0.2.0")
    app.state.engine = state or build_state(Path(data_dir or DEFAULT_DATA_DIR))

    def engine() -> AppState:
        return app.state.engine

    # ------------------------------------------------------------ 只读

    @app.get("/api/overview")
    def overview() -> dict:
        """一次拿全：provider 状态、额度、能力清单、统计、队列水位。"""
        eng = engine()
        providers = []
        capabilities: dict[str, list[str]] = {}

        for driver in eng.registry.all():
            spec = driver.describe()
            rec = eng.states.record(spec.provider_id)
            snap = eng.ledger.snapshot(spec.provider_id)
            label, tone = STATE_LABELS.get(rec.state.value, (rec.state.value, "muted"))

            limit = snap.limit if snap else (spec.quota_spec.limit if spec.quota_spec else None)
            remaining = snap.remaining if snap else None
            percent = None
            if limit and remaining is not None:
                percent = round(min(100.0, remaining / limit * 100), 1)

            providers.append(
                {
                    "provider_id": spec.provider_id,
                    "display_name": spec.display_name,
                    "kind": spec.kind.value,
                    "state": rec.state.value,
                    "state_label": label,
                    "state_tone": tone,
                    "unit": snap.unit.value if snap else None,
                    "remaining": remaining,
                    "limit": limit,
                    "percent": percent,
                    "requires_human": spec.requires_human,
                    "retry_at": rec.retry_at.isoformat() if rec.retry_at else None,
                    "capabilities": [
                        {"name": c.name, "quality": c.quality, "unit_cost": c.unit_cost}
                        for c in spec.capabilities
                    ],
                }
            )
            for c in spec.capabilities:
                capabilities.setdefault(c.name, []).append(spec.provider_id)

        return {
            "providers": providers,
            "capabilities": [
                {"name": name, "providers": pids} for name, pids in sorted(capabilities.items())
            ],
            "stats": eng.session.stats_summary(),
            "queue": eng.runner.summary(),
        }

    @app.get("/api/trace")
    def trace(limit: int = 40) -> dict:
        events = engine().session.trace.events()
        return {"events": events[-max(1, min(200, limit)) :]}

    # ------------------------------------------------------------ 任务

    @app.post("/api/dispatch", status_code=202, response_model=DispatchAccepted)
    def dispatch(req: DispatchRequest) -> DispatchAccepted:
        eng = engine()
        if not req.capability.strip():
            raise HTTPException(status_code=400, detail="capability 不能为空")

        known = {c.name for d in eng.registry.all() for c in d.describe().capabilities}
        if req.capability not in known:
            raise HTTPException(
                status_code=400,
                detail=f"未知能力 {req.capability}，可用：{', '.join(sorted(known))}",
            )

        rec = eng.runner.submit(req.capability, req.prompt)
        return DispatchAccepted(
            task_id=rec.task_id,
            state=rec.state,
            capability=rec.capability,
            poll=f"/api/tasks/{rec.task_id}",
        )

    @app.get("/api/tasks")
    def list_tasks(limit: int = 20) -> dict:
        eng = engine()
        rows = eng.runner.recent(max(1, min(100, limit)))
        return {"tasks": [eng.runner.to_dict(r) for r in rows]}

    @app.get("/api/tasks/{task_id}")
    def get_task(task_id: str) -> dict:
        eng = engine()
        rec = eng.runner.get(task_id)
        if rec is None:
            raise HTTPException(status_code=404, detail="任务不存在或已过期")
        return eng.runner.to_dict(rec)

    @app.post("/api/tasks/{task_id}/cancel")
    def cancel_task(task_id: str) -> dict:
        eng = engine()
        ok, message = eng.runner.cancel(task_id)
        if not ok:
            rec = eng.runner.get(task_id)
            if rec is None:
                raise HTTPException(status_code=404, detail=message)
            raise HTTPException(status_code=409, detail=message)
        return {"ok": True, "message": message, "task_id": task_id, "state": Jobs.CANCELLED}

    # ------------------------------------------------------------ 页面

    @app.get("/")
    def index() -> FileResponse:
        return FileResponse(STATIC_DIR / "index.html")

    return app


app = create_app()
