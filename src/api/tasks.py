"""异步任务队列。

dispatch 不再阻塞 HTTP 连接：提交后立刻拿到 task_id，前端轮询进度。

为什么串行（workers 默认 1）：
免费额度在多路并行下会互相触发限流，而且「预扣 → 执行 → 结算」本来就是串行语义，
并行只会让状态机与账本产生无意义的争抢。要提吞吐应该加等价 provider，而不是加线程。

进度不额外造一套上报机制，直接从已有的结构化 trace 按 task_id 反查事件派生。
"""

from __future__ import annotations

import queue
import threading
import time
from dataclasses import dataclass, field
from typing import Any

from models import Task, TaskStatus
from runtime.session import SessionRuntime


class Jobs:
    """任务在队列里的生命周期状态。"""

    QUEUED = "queued"
    RUNNING = "running"
    OK = "ok"
    FAILED = "failed"
    NEEDS_HUMAN = "needs_human"
    TIMEOUT = "timeout"
    CANCELLED = "cancelled"

    TERMINAL = {OK, FAILED, NEEDS_HUMAN, TIMEOUT, CANCELLED}


# trace 事件 -> (阶段文案, 进度百分比)
STAGE_TABLE: dict[str, tuple[str, int]] = {
    "task.received": ("已受理", 10),
    "task.dedup": ("命中幂等缓存", 100),
    "dispatch.fallback": ("切换备用 provider", 45),
    "dispatch.no_candidate": ("无可用 provider", 100),
    "quota.insufficient": ("额度不足", 100),
    "quota.reserved": ("已预扣额度", 30),
    "driver.api.call": ("执行中", 60),
    "driver.web.call": ("执行中", 60),
    "quota.settled": ("已结算", 85),
    "provider.rate_limited": ("被限流，进入冷却", 100),
    "provider.quota_exhausted": ("额度耗尽", 100),
    "provider.needs_human": ("需要人工介入", 100),
    "provider.timeout": ("执行超时", 100),
    "provider.error": ("provider 异常", 100),
    "task.finished": ("完成", 100),
}

_STATUS_MAP = {
    TaskStatus.OK: Jobs.OK,
    TaskStatus.PARTIAL: Jobs.OK,
    TaskStatus.FAILED: Jobs.FAILED,
    TaskStatus.NEEDS_HUMAN: Jobs.NEEDS_HUMAN,
    TaskStatus.TIMEOUT: Jobs.TIMEOUT,
}


@dataclass
class TaskRecord:
    task: Task
    capability: str
    prompt: str
    state: str = Jobs.QUEUED
    provider_id: str = ""
    output: dict[str, Any] | None = None
    consumed: float = 0.0
    latency_ms: int = 0
    error: str = ""
    error_code: str | None = None
    cancel_requested: bool = False
    created_at: float = field(default_factory=time.time)
    started_at: float | None = None
    finished_at: float | None = None

    @property
    def task_id(self) -> str:
        return self.task.id

    @property
    def terminal(self) -> bool:
        return self.state in Jobs.TERMINAL


class TaskRunner:
    def __init__(
        self, session: SessionRuntime, workers: int = 1, keep: int = 200
    ) -> None:
        self.session = session
        self.workers = workers
        self.keep = keep
        self._lock = threading.RLock()
        self._records: dict[str, TaskRecord] = {}
        self._order: list[str] = []
        self._queue: "queue.Queue[str]" = queue.Queue()
        self._threads: list[threading.Thread] = []
        self._start()

    # ---------------------------------------------------------- 生命周期

    def _start(self) -> None:
        for i in range(max(1, self.workers)):
            t = threading.Thread(
                target=self._loop, daemon=True, name=f"task-worker-{i}"
            )
            t.start()
            self._threads.append(t)

    def _loop(self) -> None:
        while True:
            task_id = self._queue.get()
            try:
                self._run(task_id)
            except Exception as e:  # worker 绝不能因单任务异常而死掉
                self._fail(task_id, e)
            finally:
                self._queue.task_done()

    def _fail(self, task_id: str, exc: Exception) -> None:
        """调度层之外的意外异常：把记录收尾成 failed，别让前端一直转圈。"""
        with self._lock:
            rec = self._records.get(task_id)
            if rec is None or rec.terminal:
                return
            rec.state = Jobs.FAILED
            rec.error = f"{type(exc).__name__}: {exc}"
            rec.error_code = "provider_error"
            rec.finished_at = time.time()
            self._evict()

    def _run(self, task_id: str) -> None:
        with self._lock:
            rec = self._records.get(task_id)
            if rec is None:
                return
            if rec.cancel_requested:
                rec.state = Jobs.CANCELLED
                rec.finished_at = time.time()
                self._evict()
                return
            rec.state = Jobs.RUNNING
            rec.started_at = time.time()

        result = self.session.dispatch(rec.task)

        with self._lock:
            rec.state = _STATUS_MAP.get(result.status, Jobs.FAILED)
            rec.provider_id = result.provider_id
            rec.output = result.output
            rec.consumed = result.consumed
            rec.latency_ms = result.latency_ms
            rec.error = result.error_message
            rec.error_code = result.error_code.value if result.error_code else None
            rec.finished_at = time.time()
            self._evict()

    # ---------------------------------------------------------- 提交与查询

    def submit(self, capability: str, prompt: str, **task_kwargs) -> TaskRecord:
        task = Task(
            capability=capability,
            input={"prompt": prompt},
            session_id=self.session.session_id,
            **task_kwargs,
        )
        rec = TaskRecord(task=task, capability=capability, prompt=prompt)
        with self._lock:
            self._records[task.id] = rec
            self._order.append(task.id)
            self._evict()
        self._queue.put(task.id)
        return rec

    def _evict(self) -> None:
        """超出保留量时丢掉最早的已完成记录，不丢在跑的。"""
        while len(self._order) > self.keep:
            for i, tid in enumerate(self._order):
                if self._records[tid].terminal:
                    self._order.pop(i)
                    self._records.pop(tid, None)
                    break
            else:
                return  # 全在跑，不淘汰

    def get(self, task_id: str) -> TaskRecord | None:
        with self._lock:
            return self._records.get(task_id)

    def recent(self, limit: int = 20) -> list[TaskRecord]:
        with self._lock:
            ids = self._order[-limit:]
            return [self._records[t] for t in reversed(ids) if t in self._records]

    def summary(self) -> dict[str, Any]:
        with self._lock:
            recs = list(self._records.values())
        return {
            "queued": sum(1 for r in recs if r.state == Jobs.QUEUED),
            "running": sum(1 for r in recs if r.state == Jobs.RUNNING),
            "finished": sum(1 for r in recs if r.terminal),
            "workers": self.workers,
        }

    def cancel(self, task_id: str) -> tuple[bool, str]:
        """只允许取消还在排队的任务。已在跑的中断不了线程，别装能停。"""
        with self._lock:
            rec = self._records.get(task_id)
            if rec is None:
                return False, "任务不存在"
            if rec.state == Jobs.QUEUED:
                rec.cancel_requested = True
                rec.state = Jobs.CANCELLED
                rec.finished_at = time.time()
                return True, "已取消"
            if rec.state == Jobs.RUNNING:
                return False, "任务正在执行，无法中断"
            return False, "任务已结束"

    # ---------------------------------------------------------- 进度派生

    def progress(self, rec: TaskRecord) -> dict[str, Any]:
        """从 trace 里筛出本任务的事件，推出阶段与百分比。"""
        events: list[dict[str, Any]] = []
        stage, percent = ("排队中", 5) if rec.state == Jobs.QUEUED else ("已开始", 15)

        for ev in self.session.trace.events():
            if ev.get("task_id") != rec.task_id:
                continue
            events.append(
                {
                    "event": ev.get("event"),
                    "elapsed_ms": ev.get("elapsed_ms"),
                    "stage": STAGE_TABLE.get(ev.get("event", ""), ("", None))[0],
                }
            )
            mapped = STAGE_TABLE.get(ev.get("event", ""))
            if mapped:
                stage, percent = mapped

        if rec.state == Jobs.OK:
            stage, percent = ("完成", 100)
        elif rec.state == Jobs.CANCELLED:
            stage, percent = ("已取消", 100)
        elif rec.state == Jobs.RUNNING and percent < 20:
            stage, percent = ("执行中", 20)

        return {"stage": stage, "percent": percent, "events": events}

    def to_dict(self, rec: TaskRecord) -> dict[str, Any]:
        prog = self.progress(rec)
        now = time.time()
        return {
            "task_id": rec.task_id,
            "capability": rec.capability,
            "prompt": rec.prompt,
            "state": rec.state,
            "terminal": rec.terminal,
            "provider_id": rec.provider_id,
            "output": rec.output,
            "consumed": rec.consumed,
            "latency_ms": rec.latency_ms,
            "error": rec.error,
            "error_code": rec.error_code,
            "stage": prog["stage"],
            "percent": prog["percent"],
            "events": prog["events"],
            "created_at": rec.created_at,
            "started_at": rec.started_at,
            "finished_at": rec.finished_at,
            "elapsed_s": round((rec.finished_at or now) - rec.created_at, 2),
        }

    # ---------------------------------------------------------- 测试辅助

    def wait(self, task_id: str, timeout: float = 5.0) -> TaskRecord | None:
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            rec = self.get(task_id)
            if rec is None:
                return None
            if rec.terminal:
                return rec
            time.sleep(0.01)
        return self.get(task_id)


__all__ = ["Jobs", "TaskRecord", "TaskRunner", "STAGE_TABLE"]
