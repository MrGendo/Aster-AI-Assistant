"""后台任务的领取、预算、检查点与故障恢复，全部使用临时库和本地替身。"""
import asyncio
import json
import time
from uuid import uuid4

import pytest
from fastapi import HTTPException

from aster.api import app, continuations as api, tasks
from aster.gateway import core as gateway
from aster.orchestrator import continuations as queue, core
from aster.providers import router
from aster.runtime import artifacts, runner, sandbox


@pytest.fixture
def db(database, monkeypatch):
    monkeypatch.setenv("ASTER_MODEL_PROVIDER", "codex")
    monkeypatch.setenv("ASTER_TOOL_SANDBOX", "strict")
    monkeypatch.setattr(sandbox, "status", lambda: {"enabled": True, "available": True, "reason": ""})
    monkeypatch.setattr(router, "available", lambda: False)
    api.switch(api.Switch(enabled=True))
    return database


def create(goal="测试", **opts):
    body = api.Submission(goal=goal, kind="local", request_id=uuid4(), **opts)
    return api.submit(body)["id"]


def poll():
    return asyncio.run(queue.run_one(asyncio.Event()))


def fake_stats(monkeypatch):
    calls = []

    def run(cap, tid, sid, payload, timeout_s):
        calls.append(payload["text"])
        return runner.RunResult(True, 0, {"chars": len(payload["text"]), "lines": 1, "tokens": 1})

    monkeypatch.setattr(runner, "run_capability", run)
    return calls


def test_default_off_and_requires_strict_instance(client, monkeypatch):
    assert not client.get("/api/continuations").json()["enabled"]
    assert client.put("/api/continuations", json={"enabled": True}).status_code == 409
    monkeypatch.setenv("ASTER_MODEL_PROVIDER", "codex")
    monkeypatch.setenv("ASTER_TOOL_SANDBOX", "off")
    assert client.put("/api/continuations", json={"enabled": True}).status_code == 409
    assert client.put("/api/continuations", json={"enabled": 1}).status_code == 422
    assert client.post("/api/continuations", json={"goal": "错误", "request_id": str(uuid4()),
                                                  "kind": "local", "max_tokens": True}).status_code == 422


def test_idempotent_and_only_supervisor_runs(db, monkeypatch):
    calls = fake_stats(monkeypatch)
    body = api.Submission(goal="规划执行：单价 $1.00", kind="local", request_id=uuid4())
    tid = api.submit(body)["id"]
    assert api.submit(body)["id"] == tid
    with pytest.raises(HTTPException) as err:
        api.submit(body.model_copy(update={"max_tokens": 240000}))
    assert err.value.status_code == 409
    asyncio.run(core.execute(tid))
    assert not calls and tasks.get_task(tid)["status"] == "pending"
    assert poll() and not poll()
    assert calls == [body.goal] and tasks.get_task(tid)["status"] == "completed"
    assert queue.lookup(db, tid)["attempts"] == 1
    notifications = db.execute("SELECT text FROM notifications WHERE ref_task_id=?", (tid,)).fetchall()
    assert len(notifications) == 1 and notifications[0][0] == f"后台任务 #{tid} 已完成"


def test_cancel_on_probe_does_not_claim(db, monkeypatch):
    tid = create()

    def cancel():
        core.request_cancel(db, tid)
        return {"available": True}

    monkeypatch.setattr(sandbox, "status", cancel)
    poll()
    assert queue.lookup(db, tid)["attempts"] == 0
    assert tasks.get_task(tid)["status"] == "cancelled"
    with pytest.raises(HTTPException):
        tasks.retry_task(tid, None)
    with pytest.raises(HTTPException):
        tasks.patch_task(tid, {"goal": "统计字数：改写"})


def test_pause_unavailable_and_expiry(db, monkeypatch):
    tid = create()
    gateway.set_setting(db, "system.paused", "1")
    assert not poll()
    gateway.set_setting(db, "system.paused", "0")
    monkeypatch.setattr(sandbox, "status", lambda: {"available": False})
    assert not poll() and queue.lookup(db, tid)["attempts"] == 0
    with db:
        db.execute("UPDATE continuations SET expires_at=1")
    assert not poll()
    assert tasks.get_task(tid)["status"] == "failed"


def test_transient_backoff_exhaustion_and_next_job(db, monkeypatch):
    tid = create(max_attempts=2)
    other = create("第二项")

    def work(cap, tid, sid, payload, timeout_s):
        if tid == other:
            return runner.RunResult(True, 0, {"chars": 3, "lines": 1, "tokens": 1})
        return runner.RunResult(False, -15, {}, "模拟工具超时")

    monkeypatch.setattr(runner, "run_capability", work)
    assert poll() and tasks.get_task(tid)["status"] == "pending"
    assert queue.lookup(db, tid)["next_run_at"] > time.time()
    assert poll() and tasks.get_task(other)["status"] == "completed"
    assert not poll()
    with db:
        db.execute("UPDATE continuations SET next_run_at=0 WHERE task_id=?", (tid,))
    assert poll() and tasks.get_task(tid)["status"] == "failed"
    assert queue.lookup(db, tid)["attempts"] == 2 and not poll()


def test_offline_preserves_planning_and_allows_local(db, monkeypatch):
    monkeypatch.setenv("ASTER_MODEL_DISABLED", "0")
    fake_stats(monkeypatch)
    pending = api.submit(api.Submission(goal="规划", kind="planned", request_id=uuid4()))["id"]
    local = create()
    assert poll() and tasks.get_task(local)["status"] == "completed"
    assert not poll() and queue.lookup(db, pending)["attempts"] == 0


@pytest.mark.parametrize("unsafe", ["推理中断", "外部操作", "已审批", "未保存计划"])
def test_uncertain_operations_are_never_replayed(db, unsafe):
    tid = create()
    with db:
        db.execute("UPDATE tasks SET status='executing'")
        db.execute("UPDATE task_steps SET status='running'")
        if unsafe == "已审批":
            db.execute("INSERT INTO tool_calls(task_id,capability,risk,status,started_at) "
                       "VALUES(?,'test','L1','approved',1)", (tid,))
        elif unsafe == "未保存计划":
            db.execute("UPDATE tasks SET plan_json=NULL,status='planning'")
            db.execute("UPDATE continuations SET model_calls=1")
        else:
            name = "llm_task" if unsafe == "推理中断" else "browser_browse"
            db.execute("UPDATE tasks SET plan_json=?", (json.dumps([{"seq": 1, "capability": name}]),))
    app._recover(db)
    assert tasks.get_task(tid)["status"] == "failed" and not poll()


@pytest.mark.parametrize("tamper", [False, True])
def test_restart_exact_budget_can_finish_only_with_matching_evidence(db, monkeypatch, tamper):
    tid = create(max_tokens=1000)
    data = {"chars": 2, "lines": 1, "tokens": 1}
    ref = artifacts.write_result(tid, data)
    hashes = json.dumps({"1": "bad" if tamper else gateway.digest(data)})
    with db:
        db.execute("UPDATE tasks SET status='verifying',tokens_used=1000")
        db.execute("UPDATE continuations SET kind='planned',attempts=1,checkpoints=?", (hashes,))
        db.execute("UPDATE task_steps SET status='done',output_ref=?", (ref,))
    app._recover(db)
    monkeypatch.setattr(router, "available", lambda: pytest.fail("只需校验产物，不应探测模型"))
    calls = fake_stats(monkeypatch)
    assert poll() and not calls
    assert tasks.get_task(tid)["status"] == ("failed" if tamper else "completed")


def test_call_count_stop_switch_and_limit(db):
    tid = create()
    with db:
        db.execute("UPDATE continuations SET kind='planned',model_calls=?", (queue.MAX_CALLS - 1,))
    job = {"task_id": tid, "stop": asyncio.Event()}
    job["stop"].set()
    assert not queue.reserve_call(db, job)
    job["stop"].clear()
    api.switch(api.Switch(enabled=False))
    assert not queue.reserve_call(db, job)
    api.switch(api.Switch(enabled=True))
    assert queue.reserve_call(db, job) and not queue.reserve_call(db, job)


def test_saved_unsafe_plan_cannot_call_tool_or_fallback(db, monkeypatch):
    tid = create()
    steps = json.loads(tasks.get_task(tid)["plan_json"])
    steps[0]["fallback"] = ["repo_analysis"]
    with db:
        db.execute("UPDATE tasks SET plan_json=?", (json.dumps(steps),))
    calls = fake_stats(monkeypatch)
    assert poll() and not calls
    assert tasks.get_task(tid)["status"] == "failed"


def test_pending_restart_retains_backoff_and_does_not_replay_cancelled(db):
    waiting, cancelled = create(), create()
    core.request_cancel(db, cancelled)
    with db:
        db.execute("UPDATE continuations SET next_run_at=? WHERE task_id=?", (int(time.time()) + 200, waiting))
    app._recover(db)
    assert not poll() and queue.lookup(db, waiting)["attempts"] == 0
    assert tasks.get_task(cancelled)["status"] == "cancelled"
