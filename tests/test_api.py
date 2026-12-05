"""HTTP 层测试：验证控制台接口把运行时能力如实暴露出来。"""

from __future__ import annotations

from fastapi.testclient import TestClient

from api.app import build_state, create_app


def make_client(tmp_path) -> TestClient:
    state = build_state(tmp_path)
    return TestClient(create_app(state=state))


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


def test_dispatch_consumes_quota(tmp_path):
    client = make_client(tmp_path)

    res = client.post("/api/dispatch", json={"capability": "text.generate", "prompt": "hello"})
    assert res.status_code == 200
    body = res.json()
    assert body["status"] == "ok"
    assert body["provider_id"] == "fake-api"  # 质量更高的候选优先
    assert body["output"]["text"] == "[api] hello"
    assert body["consumed"] == 10.0

    api = next(
        p for p in client.get("/api/overview").json()["providers"]
        if p["provider_id"] == "fake-api"
    )
    assert api["remaining"] == 990
    assert client.get("/api/overview").json()["stats"]["dispatched"] == 1


def test_repeated_dispatch_hits_idempotency_cache(tmp_path):
    client = make_client(tmp_path)
    payload = {"capability": "text.generate", "prompt": "same"}

    first = client.post("/api/dispatch", json=payload).json()
    second = client.post("/api/dispatch", json=payload).json()

    assert first["task_id"] == second["task_id"]
    api = next(
        p for p in client.get("/api/overview").json()["providers"]
        if p["provider_id"] == "fake-api"
    )
    assert api["remaining"] == 990  # 只扣一次


def test_unknown_capability_rejected(tmp_path):
    client = make_client(tmp_path)
    res = client.post("/api/dispatch", json={"capability": "no.such", "prompt": "x"})
    assert res.status_code == 400
    assert "no.such" in res.json()["detail"]


def test_trace_exposes_events(tmp_path):
    client = make_client(tmp_path)
    client.post("/api/dispatch", json={"capability": "web.research", "prompt": "查资料"})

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
