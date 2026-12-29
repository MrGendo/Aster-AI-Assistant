"""从 HTTP 到实际工人和数据库的验收。所有输入都是合成样例。"""
import asyncio
import json
import time
from contextlib import closing

import pytest

from aster import scheduler
from aster.chat import service as chat
from aster.db import connect, migrate
from aster.gateway import core as gateway
from aster.orchestrator import core, planner
from aster.runtime import registry, runner


def submit(client, message):
    r = client.post("/api/chat", json={"message": message})
    assert r.is_success and r.json()["type"] == "task"
    return client.get(f"/api/tasks/{r.json()['id']}").json()


def test_local_worker_and_delivery(client):
    task = submit(client, "统计这段文本的字数：云朵")
    assert task["status"] == "completed" and task["result_detail"]["chars"] == 2
    tid = task["id"]
    assert client.get(f"/api/tasks/{tid}/file").json()["chars"] == 2
    io = client.get(f"/api/steps/{task['steps'][0]['id']}/io").json()
    assert json.loads(io["output"])["chars"] == 2
    assert json.loads(io["input"]) == {"text": "云朵"}
    audit = client.get("/api/audit").json()[0]
    assert audit["status"] == "success" and audit["run_id"] and "云朵" not in audit["args_digest"]
    events = client.get(f"/api/tasks/{tid}/events").text
    assert "字符 2" in events and events.endswith("data: [DONE]\n\n")
    history = client.get("/api/chat/latest").json()
    assert history["messages"][-1] == {"role": "task", "content": str(tid)}
    with closing(connect()) as conn:
        assert "字符 2" in chat.history(conn, history["conversation_id"])[-1]["content"]
    asyncio.run(core.execute(tid))
    assert len(client.get("/api/audit").json()) == 1


def test_fresh_install_no_false_success(client):
    task = submit(client, "热点日报：星图发布；新馆开放；星图发布")
    assert task["status"] == "partial"
    assert task["result_detail"]["removed_duplicates"] == 1
    assert len(task["result_detail"]["top_items"]) == 2
    assert "模型未配置" in task["result_summary"]
    assert len(client.get("/api/eval/cases").json()) == 3
    for goal in ("规划执行：整理要点", "你好", "生成报告：本周会议"):
        tid = client.post("/api/tasks", json={"goal": goal}).json()["id"]
        task = client.get(f"/api/tasks/{tid}").json()
        assert task["status"] == "failed" and "模型" in task["error"]
    assert client.post("/api/chat", json={"message": []}).json()["type"] == "error"
    assert client.post("/api/tasks", json={"goal": 123}).status_code == 422
    assert client.get("/api/tasks?limit=-1").status_code == 422


def test_origin_and_artifact_boundaries(client, tmp_path):
    assert client.post("/api/system/pause", headers={"Origin": "https://example.org"}).status_code == 403
    assert client.get("/api/system/status", headers={"Host": "example.org"}).status_code == 400
    assert client.post("/api/system/pause", headers={"Origin": "http://127.0.0.1"}).status_code == 200
    task = submit(client, "统计字数：甲乙")
    outside = tmp_path / "other.json"
    outside.write_text('{"unrelated":1}')
    link = runner.RUNS_DIR / "outside.json"
    link.symlink_to(outside)
    with closing(connect()) as conn, conn:
        conn.execute("UPDATE tasks SET result_ref=?", (str(link),))
        conn.execute("UPDATE task_steps SET output_ref=?", (str(outside),))
    assert client.get(f"/api/tasks/{task['id']}/file").status_code == 404
    assert "result_detail" not in client.get(f"/api/tasks/{task['id']}").json()
    assert "unrelated" not in client.get(f"/api/steps/{task['steps'][0]['id']}/io").json()["output"]


def plan(client, monkeypatch, steps, model=None):
    monkeypatch.setattr(core.provider, "available", lambda: True)
    monkeypatch.setattr(core.provider, "chat_with_usage", model or (lambda *a, **k: ("", 0)))
    monkeypatch.setattr(planner, "review_plan", lambda conn, tid, goal, steps: steps)
    monkeypatch.setattr(planner, "make_plan",
                        lambda conn, *a: planner.validate_plan({"steps": steps}, conn))
    return submit(client, "规划执行：验证多步数据交接")


def test_parallel_data_and_review(client, monkeypatch):
    calls = []

    def model(messages, **kwargs):
        calls.append(messages[0]["content"])
        if "独立评审" in kwargs["system"]:
            return '{"pass":true}', 7
        return "两个结果均为两字", 9

    task = plan(client, monkeypatch, [
        {"capability": "text_stats", "input": {"text": "天空"}, "output_key": "chars"},
        {"capability": "text_stats", "input": {"text": "白云"}, "output_key": "chars"},
        {"capability": "llm_task", "input": {"text": ["$1.chars", "$2.chars"]},
         "output_key": "text", "run_if": "$1.chars == 2"},
        {"capability": "llm_verify", "verify": "如实总结", "input": {"text": "$3.text"}},
    ], model)
    assert task["status"] == "completed", task["error"]
    assert task["result_summary"] == "两个结果均为两字"
    assert json.loads(calls[0]) == [2, 2] and task["tokens_used"] == 16
    assert json.loads(task["quality_json"])["reviews"] == [{"step": 4, "pass": True}]
    assert len({s["output_ref"] for s in task["steps"]}) == 4
    assert json.loads(task["steps"][2]["depends_on"]) == [1, 2]


def test_false_review_is_partial_not_a_verdict_as_answer(client, monkeypatch):
    task = plan(client, monkeypatch, [
        {"capability": "text_stats", "input": {"text": "星光"}, "output_key": "chars"},
        {"capability": "llm_verify", "verify": "校验", "input": {"text": "$1.chars"},
         "on_fail": "skip"},
    ], lambda *a, **k: ('{"pass":"false","reason":"材料不完整"}', 1))
    assert task["status"] == "partial" and "字符 2" in task["result_summary"]
    assert "材料不完整" in task["result_summary"]
    assert not json.loads(task["quality_json"])["reviews"][0]["pass"]


def test_condition_only_dependency_and_skipped_tail(client, monkeypatch):
    task = plan(client, monkeypatch, [
        {"capability": "text_stats", "input": {"text": "天"}, "output_key": "chars"},
        {"capability": "text_stats", "input": {"text": "风雨"}, "run_if": "$1.chars == 1"},
        {"capability": "text_stats", "input": {"text": "雪"}, "run_if": "$1.chars == 3"},
    ])
    assert task["status"] == "completed"
    assert [s["status"] for s in task["steps"]] == ["done", "done", "skipped"]
    assert "字符 2" in task["result_summary"]


def test_plan_approval_resume_keeps_parallel_sibling(client, monkeypatch, tmp_path):
    # 独立样例工人返回符合浏览器协议的结果，全程不联网。
    import shutil
    shutil.copytree(runner.CAPABILITIES_DIR / "text_stats", tmp_path / "text_stats")
    (tmp_path / "sample.py").write_text('import json\nprint(json.dumps({"result": "已处理"}))')
    monkeypatch.setattr(runner, "CAPABILITIES_DIR", tmp_path)
    with closing(connect()) as conn, conn:
        conn.execute("UPDATE capabilities SET entry='sample.py' WHERE name='browser_browse'")
    task = plan(client, monkeypatch, [
        {"capability": "browser_browse", "input": {"text": "甲"}},
        {"capability": "text_stats", "input": {"text": "天气"}, "output_key": "chars"},
    ])
    tid = task["id"]
    assert task["status"] == "awaiting_user"
    assert [s["status"] for s in task["steps"]] == ["pending", "done"]
    path = task["steps"][1]["output_ref"]
    assert client.post(f"/api/tasks/{tid}/retry").status_code == 409
    aid = client.get("/api/approvals").json()[0]["id"]
    for code in (200, 409):
        assert client.post(f"/api/approvals/{aid}/decide", json={"decision": "approved"}).status_code == code
    monkeypatch.setattr(planner, "make_plan", lambda *a: pytest.fail("审批不应重规划"))
    assert client.post(f"/api/tasks/{tid}/retry").is_success
    final = client.get(f"/api/tasks/{tid}").json()
    assert final["status"] == "completed", final["error"]
    assert final["steps"][1]["output_ref"] == path
    calls = client.get("/api/audit").json()
    assert len(calls) == 2 and all(r["run_id"] and r["status"] == "success" for r in calls)


def test_user_refusal_and_timeout(client):
    for expired in (False, True):
        task = submit(client, "深度调研：天文台观测")
        assert task["status"] == "awaiting_user"
        aid = client.get("/api/approvals").json()[0]["id"]
        if expired:
            with closing(connect()) as conn, conn:
                conn.execute("UPDATE approvals SET requested_at=1 WHERE id=?", (aid,))
        decision = "approved" if expired else "rejected"
        res = client.post(f"/api/approvals/{aid}/decide", json={"decision": decision})
        assert res.status_code == (409 if expired else 200)
        final = client.get(f"/api/tasks/{task['id']}").json()
        assert final["status"] == "failed" and ("超时" if expired else "拒绝") in final["error"]
    assert not client.get("/api/approvals").json()


def test_gateway_digest_and_pause(client):
    with closing(connect()) as conn:
        gateway.set_setting(conn, "gateway.l1_auto", '["tool"]')
        gateway.set_setting(conn, "system.paused", "1")
        assert gateway.check(conn, "tool", "L1") == "paused"
        gateway.set_setting(conn, "system.paused", "0")
        assert gateway.check(conn, "tool", "L2", 5, "first") == "pending"
        aid = conn.execute("SELECT id FROM approvals").fetchone()[0]
        assert gateway.decide(conn, aid, "approved")
        assert gateway.check(conn, "tool", "L2", 5, "different") == "pending"
        assert gateway.check(conn, "tool", "L2", 5, "first") == "allowed"
        assert gateway.check(conn, "tool", "L2", 5, "first") == "pending"


@pytest.mark.asyncio
async def test_real_cancel_and_timeout(tmp_path, monkeypatch):
    monkeypatch.setattr(runner, "CAPABILITIES_DIR", tmp_path)
    (tmp_path / "slow.py").write_text("import time\ntime.sleep(30)\n")
    with closing(connect()) as conn:
        migrate(conn)
        registry.ensure_builtin(conn)
        with conn:
            conn.execute("UPDATE capabilities SET entry='slow.py' WHERE name='text_stats'")
        tid = core.create_task(conn, "统计字数：测试")
        work = asyncio.create_task(core.execute(tid))
        for _ in range(100):
            await asyncio.sleep(.02)
            if conn.execute("SELECT 1 FROM runs WHERE task_id=?", (tid,)).fetchone():
                break
        assert core.request_cancel(conn, tid)
        assert conn.execute("SELECT status FROM tasks").fetchone()[0] == "executing"
        await asyncio.wait_for(work, timeout=5)
        assert conn.execute("SELECT status FROM tasks").fetchone()[0] == "cancelled"
        assert conn.execute("SELECT status FROM tool_calls").fetchone()[0] == "cancelled"
        assert conn.execute("SELECT finished_at FROM runs").fetchone()[0]
        result = runner.run_capability(registry.get_active(conn, "text_stats"), None, None, {}, .1)
        assert not result.ok and "超时" in result.error


def test_startup_recovery_preserves_pending_approval():
    from fastapi.testclient import TestClient
    from aster.api.app import create_app
    with closing(connect()) as conn, conn:
        migrate(conn)
        for status in ("pending", "executing", "verifying", "awaiting_user", "completed"):
            conn.execute("INSERT INTO tasks(goal,status,created_at,updated_at) VALUES('测试',?,0,0)", (status,))
        conn.execute("UPDATE tasks SET cancel_requested=1 WHERE status='executing'")
    with TestClient(create_app(), base_url="http://127.0.0.1") as c:
        states = [t["status"] for t in reversed(c.get("/api/tasks").json())]
    assert states == ["failed", "cancelled", "failed", "awaiting_user", "completed"]


@pytest.mark.parametrize("invalid", [
    {"seq": 1}, {"seq": "2"}, {"seq": 3}, {"input": []}, {"input": {"a": ["前缀 $1.unknown"]}},
    {"run_if": "$3.invalid"}, {"fallback": ["missing"]}, {"output_key": []},
])
def test_invalid_plan_rejected(client, invalid):
    with closing(connect()) as conn:
        assert planner.validate_plan({"steps": [{"capability": "text_stats"},
                                                 {"capability": "text_stats", **invalid}]}, conn) == []


def test_schedule_minute_and_validation(client):
    when = scheduler.parse_when("明天下午 3 点半开会")
    assert time.strftime("%H:%M", time.localtime(when["run_at"])) == "15:30"
    assert scheduler.parse_when("每隔 3 小时") == {"type": "interval", "hours": 3}
    for value in ("明天 26 点", "每天 9:99", "每 0 分钟", "2050-02-31 09:00"):
        assert scheduler.parse_when(value) is None
        assert client.post("/api/schedules", json={"goal": "测试", "when": value}).status_code == 422


def test_review_condition_cannot_replace_review_material(client, monkeypatch):
    def model(messages, **kwargs):
        return ('{"pass":true}' if "独立评审" in kwargs["system"] else "生成的结论"), 1

    task = plan(client, monkeypatch, [
        {"capability": "text_stats", "input": {"text": "天空"}, "output_key": "chars"},
        {"capability": "llm_task", "input": {"text": "字数 $1.chars"}, "output_key": "text"},
        {"capability": "llm_verify", "verify": "核验字数", "run_if": "$2.text",
         "input": {"text": "$1.chars"}},
    ], model)
    assert task["status"] == "partial"
    assert "生成结果未通过独立评审" in task["result_summary"]
