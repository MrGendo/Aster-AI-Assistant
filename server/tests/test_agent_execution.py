"""用实际 SQLite、HTTP 入口和本地子进程验证执行合同。只有模型输出和远程采集使用替身。"""
import asyncio
import json
import os
import time
from concurrent.futures import ThreadPoolExecutor

import pytest

from aster import scheduler
from aster.api.app import _recover
from aster.chat.service import history
from aster.gateway import core as gateway
from aster.orchestrator import core, planner
from aster.runtime import artifacts, registry, runner


def task(client, message):
    result = client.post("/api/chat", json={"message": message}).json()
    assert result["type"] == "task", result
    return client.get(f"/api/tasks/{result['id']}").json()


def local_worker(database, monkeypatch, tmp_path, script, name="local_test", risk="L0"):
    monkeypatch.setattr(runner, "CAPABILITIES_DIR", tmp_path)
    (tmp_path / f"{name}.py").write_text(script)
    with database:
        database.execute("INSERT INTO capabilities(name, kind, descriptor_json, status, risk_level, entry,"
                         "created_at, updated_at) VALUES(?,'tool','{}','active',?,?,0,0)",
                         (name, risk, f"{name}.py"))
    return registry.get_active(database, name)


def test_chat_to_artifact_history_and_audit(client, database):
    t = task(client, "统计这段文本的字数：你好世界")
    assert t["status"] == "completed" and t["result_detail"]["chars"] == 4
    assert client.get(f"/api/tasks/{t['id']}/file").json()["chars"] == 4
    io = client.get(f"/api/steps/{t['steps'][0]['id']}/io").json()
    assert json.loads(io["input"]) == {"text": "你好世界"}
    assert json.loads(io["output"])["chars"] == 4
    last = client.get("/api/chat/latest").json()
    assert last["messages"][-1] == {"role": "task", "id": t["id"]}
    assert "字符 4" in history(database, last["conversation_id"])[-1]["content"]
    audit = client.get("/api/audit").json()[0]
    assert audit["status"] == "success" and audit["run_id"]
    assert "你好" not in audit["args_digest"]
    assert "[DONE]" in client.get(f"/api/tasks/{t['id']}/events").text


def test_no_fake_delivery_or_stuck_planning(client):
    t = task(client, "规划执行：归纳文档")
    assert t["status"] == "failed" and "计划" in t["error"]
    r = client.post("/api/tasks", json={"goal": "给我一句问候"}).json()
    assert client.get(f"/api/tasks/{r['id']}").json()["status"] == "failed"
    digest = task(client, "日报：开源周刊；开源周刊；工具月报")
    assert digest["status"] == "partial" and "未配置" in digest["error"]
    assert digest["result_detail"]["removed_duplicates"] == 1
    assert json.loads(digest["quality_json"])["交付终检"] == "未执行"


@pytest.mark.parametrize("invalid", [
    {"seq": 0}, {"seq": True}, {"seq": 2}, {"input": ["bad"]}, {"fallback": ["unknown"]},
    {"input": {"text": "结果是 $2.out"}}, {"input": {"nested": [{"key": "$3.bad"}]}},
    {"run_if": "$1.test == 是"}, {"output_key": "bad name"},
])
def test_malformed_plan_rejected(database, invalid):
    assert not planner.validate_plan({"steps": [{"capability": "text_stats", **invalid}]}, database)


def test_references_are_typed_and_conditions_have_dependencies():
    refs = {1: {"items": [{"title": "示例"}]}, 2: {"count": 0}}
    assert planner.resolve({"items": "$1.items", "n": "$2.count", "nested": ["数量 $2.count"]}, refs) == {
        "items": [{"title": "示例"}], "n": 0, "nested": ["数量 0"]}
    assert planner.dependencies({"input": {"items": ["$1.items"]}, "run_if": "$2.count"}) == [1, 2]
    assert not core._eval_run_if("$1.missing != ok", refs)


@pytest.mark.parametrize("verdict,expected", [(True, "completed"), (False, "partial"), ("false", "partial")])
def test_model_plans_real_tool_and_delivers_content(client, database, monkeypatch, verdict, expected):
    steps = [
        {"capability": "text_stats", "input": {"text": "样例"}, "output_key": "chars"},
        {"capability": "llm_task", "input": {"text": "字符数 $1.chars"}, "output_key": "text"},
        {"capability": "llm_verify", "input": {"text": "$2.text"}, "verify": "字符数为 2"},
        {"capability": "text_stats", "input": {"text": "不应执行"}, "run_if": "$1.chars == 0"},
    ]
    answers = iter([json.dumps({"steps": steps}), '{"issues":[]}', "结果为 2 个字符",
                    json.dumps({"pass": verdict, "reason": "评审结论"})])
    requests = []

    def model(messages, **kwargs):
        requests.append(messages[0]["content"])
        return next(answers), 10

    monkeypatch.setattr(core.provider, "available", lambda: True)
    monkeypatch.setattr(core.provider, "chat_with_usage", model)
    t = task(client, "规划执行：统计样例的字符数并核验")
    assert requests[2] == "字符数 2" and "结果为 2 个字符" in requests[3]
    assert t["status"] == expected and t["result_summary"] == "结果为 2 个字符"
    assert t["tokens_used"] == 40
    assert client.get(f"/api/tasks/{t['id']}/file").json() == {"text": "结果为 2 个字符"}
    assert json.loads(t["quality_json"])["reviews"] == [{"step": 3, "pass": verdict is True}]
    assert t["steps"][-1]["status"] == "skipped"


def test_approval_resume_does_not_repeat_parallel_siblings(client, database, monkeypatch, tmp_path):
    local_worker(database, monkeypatch, tmp_path, 'print(\'{"value": 2}\')', risk="L1")
    local_worker(database, monkeypatch, tmp_path, 'print(\'{"value": 1}\')', name="first")
    plan = planner.validate_plan({"steps": [
        {"capability": "local_test", "input": {"text": "一次调用"}, "output_key": "value"},
        {"capability": "first", "input": {}, "output_key": "value"},
        {"capability": "first", "input": {"args": ["$1.value", "$2.value"]}},
    ]}, database)
    monkeypatch.setattr(planner, "make_plan", lambda *a: plan)
    t = task(client, "规划执行：测试审批")
    url = f"/api/tasks/{t['id']}"
    assert t["status"] == "awaiting_user" and t["steps"][1]["status"] == "done"
    assert client.post(url + "/retry").status_code == 409
    aid = client.get("/api/approvals").json()[0]["id"]
    assert client.post(f"/api/approvals/{aid}/decide", json={"decision": "approved"}).is_success
    assert client.post(f"/api/approvals/{aid}/decide", json={"decision": "rejected"}).status_code == 409
    monkeypatch.setattr(planner, "make_plan", lambda *a: pytest.fail("审批后重复规划"))
    assert client.post(url + "/retry").json()["resumed"]
    result = client.get(url).json()
    assert result["status"] == "completed"
    assert json.loads(result["steps"][2]["input_json"])["args"] == [2, 1]
    assert database.execute("SELECT count(*) FROM runs").fetchone()[0] == 3
    assert database.execute("SELECT count(DISTINCT output_path) FROM runs").fetchone()[0] == 3


def test_cancel_stops_worker_and_cannot_revive(database, monkeypatch, tmp_path):
    marker = tmp_path / "pid"
    local_worker(database, monkeypatch, tmp_path,
                 f"import os, time, pathlib\npathlib.Path({str(marker)!r}).write_text(str(os.getpid()))\ntime.sleep(20)")
    monkeypatch.setitem(core.TEMPLATES, "slow", "local_test")
    tid = core.create_task_with_intent(database, "取消", "slow")
    with ThreadPoolExecutor(1) as pool:
        run = pool.submit(asyncio.run, core.execute(tid))
        deadline = time.monotonic() + 5
        while not marker.exists() and time.monotonic() < deadline:
            time.sleep(0.02)
        assert marker.exists()
        assert core.request_cancel(database, tid)
        run.result(timeout=4)
    with pytest.raises(ProcessLookupError):
        os.kill(int(marker.read_text()), 0)
    asyncio.run(core.execute(tid))
    assert database.execute("SELECT status FROM tasks").fetchone()[0] == "cancelled"
    assert database.execute("SELECT status FROM tool_calls").fetchone()[0] == "cancelled"
    assert database.execute("SELECT count(*) FROM runs").fetchone()[0] == 1


def test_approval_scoped_single_use_and_pause(database):
    assert gateway.check(database, "x", "L1", 1, "A") == "pending"
    assert gateway.decide(database, 1, "approved")
    assert gateway.check(database, "x", "L1", 1, "B") == "pending"
    assert gateway.check(database, "x", "L1", 1, "A") == "allowed"
    assert gateway.check(database, "x", "L1", 1, "A") == "pending"
    gateway.set_setting(database, "gateway.l1_auto", '["x"]')
    gateway.set_setting(database, "system.paused", "1")
    assert gateway.check(database, "x", "L1", 1) == "paused"


def test_timeout_closes_task_and_blocks_late_approval(client, database):
    t = task(client, "深度调研：可持续能源")
    assert t["status"] == "awaiting_user"
    with database:
        database.execute("UPDATE approvals SET requested_at=0")
    assert not client.get("/api/approvals").json()
    assert client.post("/api/approvals/1/decide", json={"decision": "approved"}).status_code == 409
    assert client.get(f"/api/tasks/{t['id']}").json()["status"] == "failed"


def test_restart_closes_incomplete_tasks_only(database):
    tid = core.create_task(database, "统计字数：中断")
    with database:
        database.execute("UPDATE tasks SET status='executing' WHERE id=?", (tid,))
        database.execute("UPDATE task_steps SET status='running' WHERE task_id=?", (tid,))
    paused = core.create_task(database, "深度调研：正常待确认")
    asyncio.run(core.execute(paused))
    _recover(database)
    assert [r[0] for r in database.execute("SELECT status FROM tasks ORDER BY id")] == ["failed", "awaiting_user"]
    assert not database.execute("SELECT 1 FROM task_steps WHERE status='running'").fetchone()


def test_artifacts_and_origins(client, database, tmp_path):
    other = tmp_path / "result.json"
    other.write_text('{"outside":true}')
    with pytest.raises(PermissionError):
        artifacts.artifact(str(other))
    t = task(client, "统计字数：结果路径")
    with database:
        database.execute("UPDATE tasks SET result_ref=?", (str(other),))
        database.execute("UPDATE task_steps SET output_ref=?", (str(other),))
    assert "result_detail" not in client.get(f"/api/tasks/{t['id']}").json()
    assert client.get(f"/api/tasks/{t['id']}/file").status_code == 403
    assert "outside" not in client.get(f"/api/steps/{t['steps'][0]['id']}/io").json()["output"]
    assert client.post("/api/system/pause", headers={"Origin": "https://example.org"}).status_code == 403


def test_scheduled_goal_runs_instead_of_creating_a_new_schedule(database):
    assert scheduler.parse_when("明天 11 点半开会")["type"] == "date"
    assert scheduler.parse_when("每隔 15 分钟") == {"type": "interval", "minutes": 15}
    assert not scheduler.parse_when("每天 25:99")
    assert not scheduler.parse_when("每 0 分钟")
    row, _ = scheduler.create("task", "每天 9 点给我统计字数：样例", "每天 9 点", use_llm=False)
    scheduler._fire(row["id"])
    assert database.execute("SELECT count(*) FROM schedules").fetchone()[0] == 1
    assert database.execute("SELECT intent FROM tasks").fetchone()[0] == "text_stats"
    assert database.execute("SELECT status FROM tasks").fetchone()[0] == "completed"


def test_replan_preserves_successful_parallel_output(client, database, monkeypatch):
    initial = planner.validate_plan({"steps": [
        {"capability": "text_stats", "input": {"text": "上游材料"}, "output_key": "chars"},
        {"capability": "repo_analysis", "input": {"repo_url": "invalid"}},
        {"capability": "text_stats", "input": {"text": "$2.output"}},
    ]}, database)
    monkeypatch.setattr(planner, "make_plan", lambda *a: initial)
    called = []

    def recover(conn, goal, done, failed, remaining, next_seq, tid):
        called.append(failed["seq"])
        assert next_seq == 4 and [s["seq"] for s in done] == [1]
        return planner.validate_plan({"steps": [
            {"seq": 4, "capability": "text_stats", "input": {"text": "共 $1.chars 字"}}
        ]}, conn, {1: {"chars"}}, start_seq=next_seq)

    monkeypatch.setattr(planner, "replan", recover)
    t = task(client, "规划执行：失败后复用上游")
    assert called == [2] and t["status"] == "completed"
    assert [r["status"] for r in t["steps"]] == ["done", "failed", "skipped", "done"]
    assert json.loads(t["steps"][3]["input_json"]) == {"text": "共 4 字"}
    assert json.loads(t["quality_json"])["replanned"]


def test_budget_charged_on_invalid_plan_before_review(client, database, monkeypatch):
    gateway.set_setting(database, "budget.max_tokens", "10")
    monkeypatch.setattr(core.provider, "available", lambda: True)
    monkeypatch.setattr(core.provider, "chat_with_usage", lambda *a, **k: ("不合法的计划", 12))
    t = task(client, "规划执行：预算测试")
    assert t["status"] == "failed" and "预算熔断" in t["error"] and t["tokens_used"] == 12


def test_reject_and_cancel_are_final_for_old_approvals(client, database):
    t = task(client, "深度调研：测试拒绝")
    assert gateway.decide(database, 1, "rejected")
    assert client.get(f"/api/tasks/{t['id']}").json()["status"] == "failed"
    other = task(client, "深度调研：测试取消")
    assert client.post(f"/api/tasks/{other['id']}/cancel").json()["ok"]
    assert not gateway.decide(database, 2, "approved")
    assert client.get("/api/approvals").json() == []
    assert not database.execute("SELECT 1 FROM runs").fetchone()


def test_save_feedback_without_running_again(client, database):
    t = task(client, "统计字数：可重放")
    data = {"capability": "text_stats", "source": f"task:{t['id']}", "name": "统计字数",
            "goal": t["goal"], "expect": "字符数等于三"}
    r = client.post("/api/eval/cases", json=data).json()
    assert r["source"] == data["source"] and not r["last_result_json"]
    assert database.execute("SELECT count(*) FROM tasks").fetchone()[0] == 1


def test_worker_start_failure_audited_and_timeout(database, monkeypatch, tmp_path):
    cap = local_worker(database, monkeypatch, tmp_path, "import time; time.sleep(120)")
    result = runner.run_capability(cap, None, None, {}, timeout_s=0.1)
    assert not result.ok and "超时" in result.error
    monkeypatch.setenv("ASTER_WORKER_PYTHON_LOCAL_TEST", str(tmp_path / "missing"))
    result = runner.run_capability(cap, None, None, {})
    assert not result.ok and "解释器" in result.error
    assert database.execute("SELECT count(*) FROM runs WHERE finished_at IS NOT NULL").fetchone()[0] == 2
    assert database.execute("SELECT count(*) FROM tool_calls WHERE status='failed'").fetchone()[0] == 2


def test_automation_does_not_launch_on_fake_credentials(client, monkeypatch, tmp_path):
    from aster.runtime.environment import worker_env
    monkeypatch.setenv("ANTHROPIC_API_KEY", "test-value")
    monkeypatch.setenv("UNRELATED_VALUE", "private")
    env = worker_env("text_stats", tmp_path)
    assert "ANTHROPIC_API_KEY" not in env and "UNRELATED_VALUE" not in env
    assert "ANTHROPIC_API_KEY" not in worker_env("browser_browse", tmp_path, draft=True)
    assert not client.get("/api/system/status").json()["provider_ready"]
