"""编排接口测试：验证网页端能走完「提交目标 → 回填计划 → 推进 → 验收」闭环。

这些测试走的是前端实际调用那条路，所以断言都写在 HTTP 语义上：
状态码、阶段、步骤状态、以及「被拒的计划不落盘」。
"""

from __future__ import annotations

from fastapi.testclient import TestClient

from api.app import build_state, create_app


def make_client(tmp_path) -> TestClient:
    return TestClient(create_app(state=build_state(tmp_path)))


def submit_goal(client: TestClient, goal: str = "把本周的三份纪要汇总成一段") -> dict:
    res = client.post("/api/orchestration", json={"goal": goal})
    assert res.status_code == 201, res.text
    return res.json()


def good_plan() -> dict:
    return {
        "steps": [
            {
                "step_id": "sum",
                "capability": "text.summarize",
                "prompt": "先压缩三份纪要",
                "timeout_s": 60,
            },
            {
                "step_id": "gen",
                "capability": "text.generate",
                "prompt": "写成一段话",
                "depends_on": ["sum"],
            },
        ],
        "notes": "两步足够",
    }


def test_submit_returns_id_and_plan_request(tmp_path):
    client = make_client(tmp_path)
    body = submit_goal(client)

    assert len(body["orchestration_id"]) == 12
    assert body["phase"] == "planning"
    assert body["plan_request"]["goal"] == "把本周的三份纪要汇总成一段"
    assert "text.generate" in body["plan_request"]["constraints"]["capability_must_exist"]
    assert body["plan_request"]["plan_schema"]["steps"]

    got = client.get(f"/api/orchestration/{body['orchestration_id']}/plan-request").json()
    assert got["can_plan"] is True
    assert got["phase"] == "planning"


def test_unknown_orchestration_is_404(tmp_path):
    client = make_client(tmp_path)
    assert client.get("/api/orchestration/nope").status_code == 404
    assert client.get("/api/orchestration/nope/plan-request").status_code == 404
    assert client.post("/api/orchestration/nope/advance").status_code == 404


def test_empty_goal_rejected(tmp_path):
    client = make_client(tmp_path)
    assert client.post("/api/orchestration", json={"goal": "   "}).status_code == 400


def test_bad_plan_is_422_and_not_written(tmp_path):
    client = make_client(tmp_path)
    body = submit_goal(client)
    orch_id = body["orchestration_id"]

    cases = [
        {"steps": []},  # 空计划
        {"steps": [{"step_id": "a", "capability": "no.such.cap", "prompt": "x"}]},
        {
            "steps": [
                {"step_id": "a", "capability": "text.generate", "prompt": "x", "depends_on": ["b"]},
                {"step_id": "b", "capability": "text.generate", "prompt": "y", "depends_on": ["a"]},
            ]
        },
        {"steps": [{"step_id": "a", "capability": "text.generate", "prompt": "x", "timeout_s": 99999}]},
    ]
    for case in cases:
        res = client.put(f"/api/orchestration/{orch_id}/plan", json=case)
        assert res.status_code == 422, (case, res.text)

    # 被拒的计划不能留在盘上，否则下一次 advance 会捡起来执行
    state = client.get(f"/api/orchestration/{orch_id}/state").json()
    assert state["phase"] == "planning"
    assert state["steps"] == []


def test_full_loop_through_http(tmp_path):
    client = make_client(tmp_path)
    orch_id = submit_goal(client)["orchestration_id"]

    plan = client.put(f"/api/orchestration/{orch_id}/plan", json=good_plan())
    assert plan.status_code == 200, plan.text
    assert plan.json()["accepted_steps"] == ["sum", "gen"]

    # 推进一格：接计划 + 跑完两步 + 进入待验收
    run = client.post(f"/api/orchestration/{orch_id}/advance")
    assert run.status_code == 200, run.text
    body = run.json()
    assert body["phase"] == "reviewing"
    assert body["counts"]["ok"] == 2
    assert body["terminal"] is False
    assert [s["status"] for s in body["steps"]] == ["ok", "ok"]

    review_req = client.get(f"/api/orchestration/{orch_id}/review-request").json()
    assert review_req["can_review"] is True
    assert review_req["counts"]["ok"] == 2

    rv = client.put(f"/api/orchestration/{orch_id}/review", json={"action": "done", "reason": "够用"})
    assert rv.status_code == 200, rv.text

    done = client.post(f"/api/orchestration/{orch_id}/advance").json()
    assert done["phase"] == "done"
    assert done["terminal"] is True

    # 终态再推也不动
    again = client.post(f"/api/orchestration/{orch_id}/advance").json()
    assert again["phase"] == "done"


def test_plan_after_accept_is_409(tmp_path):
    client = make_client(tmp_path)
    orch_id = submit_goal(client)["orchestration_id"]
    client.put(f"/api/orchestration/{orch_id}/plan", json=good_plan())
    client.post(f"/api/orchestration/{orch_id}/advance")

    res = client.put(f"/api/orchestration/{orch_id}/plan", json=good_plan())
    assert res.status_code == 409


def test_review_requires_reviewing_phase_and_valid_action(tmp_path):
    client = make_client(tmp_path)
    orch_id = submit_goal(client)["orchestration_id"]

    # 还没跑完，不能验收
    assert client.put(f"/api/orchestration/{orch_id}/review", json={"action": "done"}).status_code == 409

    client.put(f"/api/orchestration/{orch_id}/plan", json=good_plan())
    client.post(f"/api/orchestration/{orch_id}/advance")

    bad = client.put(f"/api/orchestration/{orch_id}/review", json={"action": "whatever"})
    assert bad.status_code == 422


def test_list_shows_new_orchestration(tmp_path):
    client = make_client(tmp_path)
    orch_id = submit_goal(client, "目标 A")["orchestration_id"]

    rows = client.get("/api/orchestration?limit=5").json()["orchestrations"]
    assert [r["orchestration_id"] for r in rows] == [orch_id]
    assert rows[0]["goal"] == "目标 A"
    assert rows[0]["phase"] == "planning"
