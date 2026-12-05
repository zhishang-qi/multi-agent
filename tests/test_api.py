"""HTTP 层测试：验证控制台接口把运行时能力如实暴露出来。

派发已是异步：POST 只入队，结果要靠轮询 /api/tasks/{id} 拿。
"""

from __future__ import annotations

import time

from fastapi.testclient import TestClient

from api.app import build_state, create_app


def make_client(tmp_path) -> TestClient:
    state = build_state(tmp_path)
    return TestClient(create_app(state=state))


def wait_task(client: TestClient, task_id: str, timeout: float = 10.0) -> dict:
    """轮询到终态。真实 driver 接入后这里就是前端那条轮询路径。"""
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        body = client.get(f"/api/tasks/{task_id}").json()
        if body["terminal"]:
            return body
        time.sleep(0.02)
    raise AssertionError(f"任务 {task_id} 未在 {timeout}s 内完成")


def dispatch(client: TestClient, capability: str, prompt: str) -> str:
    res = client.post("/api/dispatch", json={"capability": capability, "prompt": prompt})
    assert res.status_code == 202, res.text
    return res.json()["task_id"]


def test_overview_lists_providers_and_capabilities(tmp_path):
    client = make_client(tmp_path)
    data = client.get("/api/overview").json()

    ids = {p["provider_id"] for p in data["providers"]}
    assert ids == {"fake-api", "fake-web"}

    caps = {c["name"] for c in data["capabilities"]}
    assert {"text.generate", "text.summarize", "web.research"} <= caps

    api = next(p for p in data["providers"] if p["provider_id"] == "fake-api")
    assert api["state"] == "IDLE"
    assert api["remaining"] == 1000
    assert api["percent"] == 100.0

    assert data["queue"]["workers"] >= 1


def test_dispatch_returns_task_id_immediately(tmp_path):
    client = make_client(tmp_path)
    res = client.post("/api/dispatch", json={"capability": "text.generate", "prompt": "hello"})

    assert res.status_code == 202  # 不再阻塞到任务结束
    body = res.json()
    assert body["task_id"]
    assert body["state"] in {"queued", "running", "ok"}
    assert body["poll"] == f"/api/tasks/{body['task_id']}"

    done = wait_task(client, body["task_id"])
    assert done["state"] == "ok"
    assert done["provider_id"] == "fake-api"  # 质量更高的候选优先
    assert done["output"]["text"] == "[api] hello"
    assert done["consumed"] == 10.0
    assert done["percent"] == 100
    assert done["stage"] == "完成"


def test_dispatch_consumes_quota(tmp_path):
    client = make_client(tmp_path)
    task_id = dispatch(client, "text.generate", "hello")
    wait_task(client, task_id)

    overview = client.get("/api/overview").json()
    api = next(p for p in overview["providers"] if p["provider_id"] == "fake-api")
    assert api["remaining"] == 990
    assert overview["stats"]["dispatched"] == 1
    assert overview["stats"]["succeeded"] == 1


def test_repeated_dispatch_hits_idempotency_cache(tmp_path):
    client = make_client(tmp_path)

    first = dispatch(client, "text.generate", "same")
    wait_task(client, first)
    second = dispatch(client, "text.generate", "same")
    wait_task(client, second)

    api = next(
        p for p in client.get("/api/overview").json()["providers"]
        if p["provider_id"] == "fake-api"
    )
    assert api["remaining"] == 990  # 只扣一次


def test_progress_is_derived_from_trace(tmp_path):
    client = make_client(tmp_path)
    task_id = dispatch(client, "web.research", "查资料")

    done = wait_task(client, task_id)
    names = [e["event"] for e in done["events"]]
    assert "task.received" in names
    assert "quota.reserved" in names
    assert "quota.settled" in names
    assert "task.finished" in names
    # 每个事件都被翻译成阶段文案
    assert all(e["stage"] for e in done["events"])


def test_unknown_capability_rejected(tmp_path):
    client = make_client(tmp_path)
    res = client.post("/api/dispatch", json={"capability": "no.such", "prompt": "x"})
    assert res.status_code == 400
    assert "no.such" in res.json()["detail"]


def test_task_list_and_missing_task(tmp_path):
    client = make_client(tmp_path)
    task_id = dispatch(client, "text.generate", "list me")
    wait_task(client, task_id)

    tasks = client.get("/api/tasks?limit=10").json()["tasks"]
    assert [t["task_id"] for t in tasks] == [task_id] or task_id in [t["task_id"] for t in tasks]
    assert client.get("/api/tasks/does-not-exist").status_code == 404


def test_cancel_queued_task(tmp_path):
    client = make_client(tmp_path)
    first = dispatch(client, "text.generate", "blocker")
    second = dispatch(client, "text.generate", "to cancel")
    wait_task(client, first)

    res = client.post(f"/api/tasks/{second}/cancel")
    assert res.status_code in {200, 409}  # 已跑完就返回 409，不假装能中断


def test_trace_exposes_events(tmp_path):
    client = make_client(tmp_path)
    task_id = dispatch(client, "web.research", "查资料")
    wait_task(client, task_id)

    events = client.get("/api/trace?limit=50").json()["events"]
    names = [e["event"] for e in events]
    assert "task.received" in names
    assert "quota.settled" in names
    assert "task.finished" in names


def test_console_page_served(tmp_path):
    client = make_client(tmp_path)
    res = client.get("/")
    assert res.status_code == 200
    assert "Multi-Agent 控制台" in res.text
    assert "/api/tasks" in res.text  # 页面走轮询而不是等响应
