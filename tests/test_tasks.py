"""异步任务队列测试：不经过 HTTP，直接验证队列语义。

这里用慢速假 session 模拟「分钟级真实 driver」，验证提交不阻塞、进度可派生、
取消只对排队任务生效、worker 不会被单任务异常打死。
"""

from __future__ import annotations

import threading
import time

from api.tasks import Jobs, TaskRunner
from models import Result, Task, TaskStatus


class FakeTrace:
    def __init__(self) -> None:
        self.rows: list[dict] = []
        self._lock = threading.Lock()

    def __call__(self, event: str, **kw) -> None:
        with self._lock:
            self.rows.append({"event": event, "elapsed_ms": len(self.rows), **kw})

    def events(self) -> list[dict]:
        with self._lock:
            return list(self.rows)


class SlowSession:
    """dispatch 阻塞一段时间，模拟真实 provider 的延迟。"""

    session_id = "test-session"

    def __init__(self, delay: float = 0.05, boom: bool = False) -> None:
        self.delay = delay
        self.boom = boom
        self.seen: list[str] = []
        self.trace = FakeTrace()

    def dispatch(self, task: Task) -> Result:
        self.seen.append(task.id)
        self.trace("task.received", task_id=task.id)
        time.sleep(self.delay)
        if self.boom:
            raise RuntimeError("driver exploded")
        self.trace("quota.settled", task_id=task.id)
        self.trace("task.finished", task_id=task.id)
        return Result(
            task_id=task.id,
            status=TaskStatus.OK,
            provider_id="fake-api",
            output={"text": "done"},
            consumed=10.0,
            latency_ms=int(self.delay * 1000),
        )


def test_submit_returns_before_task_finishes():
    session = SlowSession(delay=0.2)
    runner = TaskRunner(session)

    t0 = time.monotonic()
    rec = runner.submit("text.generate", "slow")
    submit_cost = time.monotonic() - t0

    assert submit_cost < 0.1  # 提交不等执行
    assert rec.state in {Jobs.QUEUED, Jobs.RUNNING}
    assert rec.terminal is False

    done = runner.wait(rec.task_id, timeout=5)
    assert done is not None and done.state == Jobs.OK
    assert done.output == {"text": "done"}
    assert done.consumed == 10.0


def test_progress_reaches_done():
    session = SlowSession(delay=0.01)
    runner = TaskRunner(session)
    rec = runner.submit("text.generate", "p")
    done = runner.wait(rec.task_id, timeout=5)

    body = runner.to_dict(done)
    assert body["terminal"] is True
    assert body["percent"] == 100
    assert body["stage"] == "完成"
    assert [e["event"] for e in body["events"]] == [
        "task.received",
        "quota.settled",
        "task.finished",
    ]
    assert body["elapsed_s"] >= 0


def test_cancel_only_works_on_queued():
    session = SlowSession(delay=0.3)
    runner = TaskRunner(session, workers=1)  # 单 worker，第二个必然排队

    running = runner.submit("text.generate", "one")
    queued = runner.submit("text.generate", "two")

    # 等第一个真正跑起来
    for _ in range(100):
        if runner.get(running.task_id).state == Jobs.RUNNING:
            break
        time.sleep(0.01)

    ok, _ = runner.cancel(queued.task_id)
    assert ok is True
    assert runner.get(queued.task_id).state == Jobs.CANCELLED

    denied, message = runner.cancel(running.task_id)
    assert denied is False and "执行" in message  # 不假装能中断线程

    done, msg = runner.cancel("nope")
    assert done is False and msg == "任务不存在"


def test_worker_survives_task_exception():
    session = SlowSession(delay=0.01, boom=True)
    runner = TaskRunner(session)

    rec = runner.submit("text.generate", "boom")
    done = runner.wait(rec.task_id, timeout=5)

    # 异常被收尾成 failed，而不是让前端一直转圈
    assert done is not None
    assert done.state == Jobs.FAILED
    assert "driver exploded" in done.error

    # worker 没死，后面的任务照跑
    second = runner.submit("text.generate", "after boom")
    assert runner.wait(second.task_id, timeout=5).state == Jobs.FAILED
    assert len(session.seen) == 2


def test_records_are_evicted_but_not_running():
    session = SlowSession(delay=0.01)
    runner = TaskRunner(session, keep=3)

    ids = [runner.submit("text.generate", f"t{i}").task_id for i in range(6)]
    for tid in ids:
        runner.wait(tid, timeout=5)

    recent = runner.recent(limit=10)
    assert len(recent) <= 3
    assert recent[0].task_id == ids[-1]  # 最新的在前


def test_summary_counts_states():
    session = SlowSession(delay=0.05)
    runner = TaskRunner(session)

    runner.submit("text.generate", "a")
    summary = runner.summary()
    assert summary["workers"] >= 1
    assert summary["queued"] + summary["running"] + summary["finished"] == 1
