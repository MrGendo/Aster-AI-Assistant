"""在临时库中模拟定时回调中断以及审批、重试的交错顺序。"""
import json
import time
from concurrent.futures import ThreadPoolExecutor

import pytest

from aster import scheduler
from aster.gateway import core as gateway
from aster.orchestrator import core


def test_once_keeps_claim_and_task_when_notification_fails(database, monkeypatch):
    def interrupted(*args):
        raise RuntimeError("通知中断")

    row, _ = scheduler.create("task", "平台改进：增加导出", "30 分钟后", use_llm=False)
    with database:
        database.execute("UPDATE schedules SET trigger_json=? WHERE id=?",
                         (json.dumps({"type": "date", "run_at": time.time() - 4}), row["id"]))
    monkeypatch.setattr(scheduler, "_notify", interrupted)
    with pytest.raises(RuntimeError, match="通知中断"):
        scheduler._fire(row["id"])
    schedule = database.execute("SELECT * FROM schedules").fetchone()
    task = database.execute("SELECT * FROM tasks").fetchone()
    assert task["status"] == "completed" and task["id"] == schedule["last_task_id"]
    assert not schedule["enabled"] and schedule["last_run_at"] and schedule["next_run_at"] is None
    # 服务重启只同步未完成调度。即便旧回调又到达，也不能重复执行。
    monkeypatch.setattr(scheduler, "_sched", object())
    monkeypatch.setattr(scheduler, "add", lambda *a: pytest.fail("重复注册"))
    scheduler.sync_all()
    scheduler._fire(row["id"])
    assert database.execute("SELECT count(*) FROM improvement_proposals").fetchone()[0] == 1


def test_once_concurrent_callbacks_and_toggle(client, database):
    row, _ = scheduler.create("alarm", "演示提醒", "30 分钟后", use_llm=False)
    with ThreadPoolExecutor(4) as pool:
        list(pool.map(scheduler._fire, [row["id"]] * 4))
    assert database.execute("SELECT count(*) FROM notifications").fetchone()[0] == 1
    url = f"/api/schedules/{row['id']}"
    assert client.patch(url, json={"enabled": True}).status_code == 409
    assert client.get("/api/schedules").json()[0]["enabled"] == 0


def test_scheduled_and_edited_task_accumulates_classification_tokens(client, database, monkeypatch):
    def classify(goal, *, scheduled=False):
        return ("deep_research", 17) if scheduled else ("text_stats", 9)

    monkeypatch.setattr(core, "classify_with_usage", classify)
    row, _ = scheduler.create("task", "调研：演示", "30 分钟后", use_llm=False)
    scheduler._fire(row["id"])
    task = database.execute("SELECT id,status,tokens_used FROM tasks").fetchone()
    assert task["tokens_used"] == 17 and task["status"] == "awaiting_user"
    url = f"/api/tasks/{task['id']}"
    assert client.patch(url, json={"goal": "统计字数：测试"}).is_success
    assert client.get(url).json()["tokens_used"] == 26
    assert not client.get("/api/approvals").json()


def test_toggle_requires_bool_and_future_time(client, database):
    row, _ = scheduler.create("task", "统计字数：测试", "30 分钟后", use_llm=False)
    url = f"/api/schedules/{row['id']}"
    assert client.patch(url, json={"enabled": False}).json()["enabled"] == 0
    for value in ("false", 1, 0, None, [], {}):
        assert client.patch(url, json={"enabled": value}).status_code == 422
    assert client.patch(url, json={"enabled": True}).json()["enabled"] == 1
    assert client.patch(url, json={"enabled": False}).json()["enabled"] == 0
    with database:
        database.execute("UPDATE schedules SET trigger_json=?",
                         (json.dumps({"type": "date", "run_at": time.time() - 4}),))
    assert client.patch(url, json={"enabled": True}).status_code == 409


@pytest.mark.parametrize("decision", ["approved", "rejected"])
def test_approval_waits_for_all_parallel_steps(database, client, decision):
    tid = core.create_task(database, "深度调研：测试")
    with database:
        database.execute("UPDATE tasks SET status='executing' WHERE id=?", (tid,))
    assert gateway.check(database, "browser_browse", "L1", tid) == "pending"
    aid = database.execute("SELECT id FROM approvals").fetchone()[0]
    assert gateway.check(database, "text_stats", "L0", tid) == "allowed"
    url = f"/api/approvals/{aid}/decide"
    assert client.get("/api/approvals").json() == []
    assert client.get("/api/approvals?status=all").json() == []
    assert client.post(url, json={"decision": decision}).status_code == 409
    core._await_approval(database, tid, "等待审批")
    assert client.get("/api/approvals").json()[0]["id"] == aid
    assert client.post(url, json={"decision": decision}).is_success
    if decision == "rejected":
        assert client.get(f"/api/tasks/{tid}").json()["status"] == "failed"


def test_expired_parallel_approval_fails_batch_but_allows_retry(database, client):
    tid = core.create_task(database, "深度调研：测试")
    with database:
        database.execute("UPDATE tasks SET status='executing' WHERE id=?", (tid,))
    assert gateway.check(database, "browser_browse", "L1", tid) == "pending"
    with database:
        database.execute("UPDATE approvals SET requested_at=0")
    assert gateway.check(database, "deep_research", "L1", tid) == "pending"
    assert gateway.check(database, "text_stats", "L0", tid) == "allowed"
    gateway.expire_stale(database)
    core._await_approval(database, tid, "等待审批")
    url = f"/api/tasks/{tid}"
    task = client.get(url).json()
    assert task["status"] == "failed" and "超时" in task["error"]
    assert client.get("/api/approvals").json() == []
    assert client.post(url + "/retry").is_success
    assert client.get(url).json()["status"] == "awaiting_user"
    assert len(client.get("/api/approvals").json()) == 1


def test_edit_clears_old_steps_but_keeps_audit(database, client):
    tid = core.create_task(database, "统计字数：测试")
    url = f"/api/tasks/{tid}"
    step = client.get(url).json()["steps"][0]["id"]
    with database:
        database.execute("INSERT INTO runs(task_id,step_id,started_at,finished_at) VALUES(?,?,1,2)",
                         (tid, step))
    assert client.post(url + "/cancel").json()["ok"]
    assert client.patch(url, json={"goal": "平台改进：增加导出"}).is_success
    assert not client.get(url).json()["steps"]
    assert tuple(database.execute("SELECT task_id,step_id FROM runs").fetchone()) == (tid, None)
    assert client.post(url + "/retry").is_success
    task = client.get(url).json()
    assert task["status"] == "completed" and task["intent"] == "self_improve"
    assert len(task["steps"]) == 1 and "登记平台改进提案" in task["steps"][0]["step_desc"]
