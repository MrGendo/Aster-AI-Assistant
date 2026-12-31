"""跨模块验证。模型服务仅在回环地址响应固定样例，不访问任何真实供应商。"""
import asyncio
import json
import threading
import uuid
from contextlib import closing
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest

from aster.db import connect
from aster.evaluation import pipeline, regression
from aster.gateway import core as gateway
from aster.integration import scaffold
from aster.orchestrator import core, planner
from aster.providers import router as provider
from aster.runtime import registry, runner
from aster.runtime.environment import worker_env


def test_anthropic_protocol_planning_to_review(client, monkeypatch):
    responses = [
        {"steps": [{"capability": "text_stats", "input": {"text": "天空"}, "output_key": "chars"},
                   {"capability": "llm_task", "input": {"text": "字数 $1.chars"}, "output_key": "text"},
                   {"capability": "llm_verify", "input": {"text": "$2.text"}, "verify": "返回实际字数"}]},
        {"issues": []}, "天空共两个字", {"pass": True, "reason": "符合"},
    ]
    calls = []

    class LocalModel(BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def do_POST(self):
            req = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
            reply = responses[len(calls)]
            calls.append((self.path, req))
            content = reply if isinstance(reply, str) else json.dumps(reply, ensure_ascii=False)
            body = json.dumps({"id": "local", "type": "message", "model": req["model"],
                               "role": "assistant", "content": [{"type": "text", "text": content}],
                               "stop_reason": "end_turn", "stop_sequence": None,
                               "usage": {"input_tokens": 5, "output_tokens": 3}}).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

    with ThreadingHTTPServer(("127.0.0.1", 0), LocalModel) as server:
        monkeypatch.setenv("ASTER_MODEL_DISABLED", "0")
        monkeypatch.setenv("ASTER_MODEL", "local-protocol-test")
        monkeypatch.setenv("NO_PROXY", "127.0.0.1")
        monkeypatch.setenv("no_proxy", "127.0.0.1")
        monkeypatch.setenv("ANTHROPIC_BASE_URL", f"http://127.0.0.1:{server.server_port}")
        monkeypatch.setenv("ANTHROPIC_API_KEY", uuid.uuid4().hex)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            tid = client.post("/api/chat", json={"message": "规划执行：统计天空字数，给出结论并复核"}).json()["id"]
            task = client.get(f"/api/tasks/{tid}").json()
        finally:
            server.shutdown()
            thread.join()
    assert task["status"] == "completed", task["error"]
    assert task["tokens_used"] == 32 and task["result_summary"] == "天空共两个字"
    assert len(calls) == 4 and all(path == "/v1/messages" for path, _ in calls)
    assert calls[2][1]["messages"][0]["content"] == "字数 2"


def test_credentials_scoped_to_model_workers(client, monkeypatch, tmp_path):
    marker = uuid.uuid4().hex
    monkeypatch.setenv("ANTHROPIC_API_KEY", marker)
    monkeypatch.setenv("ASTER_MODEL_DISABLED", "0")
    monkeypatch.setenv("ANTHROPIC_BASE_URL", "https://example.org/private?ref=" + marker)
    monkeypatch.setenv("UNRELATED_ENV", marker)
    assert marker not in client.get("/api/system/status").text
    assert marker not in str(worker_env("text_stats", tmp_path))
    model = worker_env("browser_browse", tmp_path)
    assert "UNRELATED_ENV" not in model and model["ANTHROPIC_API_KEY"] == marker


def _candidate(conn, name="sample", packages=None):
    cid = pipeline.register_candidate(conn, "https://github.com/example/library")
    with conn:
        conn.execute("UPDATE candidates SET lifecycle='compared' WHERE id=?", (cid,))
    draft = scaffold.DRAFT_DIR / str(cid)
    draft.mkdir(parents=True)
    (draft / "meta.json").write_text(json.dumps({"name": name, "input_example": {"input": "演示"},
                                                 "requirements": packages or []}))
    (draft / "adapter.py").write_text(
        'import json, sys\nprint(json.dumps({"result": json.load(sys.stdin)["input"]}))\n')
    return cid, draft


def approve_one(client):
    aid, = [a["id"] for a in client.get("/api/approvals").json()]
    assert client.post(f"/api/approvals/{aid}/decide", json={"decision": "approved"}).is_success


def test_adapter_l2_before_test_and_only_frozen_version_can_activate(client):
    with closing(connect()) as conn:
        cid, draft = _candidate(conn)
        base = f"/api/candidates/{cid}"
        assert client.post(base + "/test_adapter").json()["pending"]
        assert client.post(base + "/integrate").status_code == 409
        approve_one(client)
        assert client.post(base + "/test_adapter").json()["ok"]
        script = draft / "adapter.py"
        old = script.read_text()
        script.write_text(old + "\n")
        assert client.post(base + "/integrate").status_code == 409
        script.write_text(old)
        assert client.post(base + "/integrate").json()["ok"]
        script.write_text("raise RuntimeError")
        cap = registry.get_active(conn, "sample")
        payload = {"input": "测试"}
        assert runner.run_capability(cap, None, None, payload).pending_approval
        approve_one(client)
        result = runner.run_capability(cap, None, None, payload)
        assert result.ok and result.output["result"] == "测试"
        assert runner.run_capability(cap, None, None, payload).pending_approval
        assert len(client.get("/api/capabilities/sample/versions").json()) == 1


@pytest.mark.parametrize("packages", [["wheel"], ["--help"], ["file:///private"], ["a", "b", "c", "d"]])
def test_no_automatic_install(client, packages):
    with closing(connect()) as conn:
        cid, _ = _candidate(conn, packages=packages)
        assert not scaffold.run_isolated_test(conn, cid)["ok"]
        assert not client.get("/api/approvals").json()


def test_candidate_cannot_bypass_review(client):
    with closing(connect()) as conn, conn:
        conn.execute("UPDATE capabilities SET status='candidate' WHERE name='text_stats'")
    for action in ("enable?force=1", "disable", "enable"):
        assert client.post("/api/capabilities/text_stats/" + action).status_code == 409


def test_self_improve_disabled_even_for_restored_tasks(client, monkeypatch):
    monkeypatch.setattr(core, "classify_with_usage", lambda goal: ("platform", 10))
    monkeypatch.setenv("ASTER_ENABLE_SELF_IMPROVE", "1")
    task = client.post("/api/chat", json={"message": "调整界面"}).json()
    assert task["type"] == "task" and "未修改代码" in client.get(f"/api/tasks/{task['id']}").json()["result_summary"]
    with closing(connect()) as conn:
        tid = core.create_task_with_intent(conn, "调整界面", "self_improve")
        asyncio.run(core.execute(tid))
        assert "未修改代码" in client.get(f"/api/tasks/{tid}").json()["result_summary"]
        assert conn.execute("SELECT count(*) FROM improvement_proposals WHERE status='manual_review'").fetchone()[0] == 2
        assert not client.get("/api/audit").json()


def test_replan_preserves_completed_output(client, monkeypatch):
    monkeypatch.setattr(provider, "available", lambda: True)
    initial = [{"capability": "text_stats", "input": {"text": "天空"}, "output_key": "chars"},
               {"capability": "llm_task", "input": {"text": "$1.chars"}},
               {"capability": "llm_task", "input": {"text": "$2.output"}}]
    monkeypatch.setattr(planner, "make_plan", lambda conn, *a: planner.validate_plan({"steps": initial}, conn))
    monkeypatch.setattr(planner, "review_plan", lambda *a: a[-1])
    monkeypatch.setattr(provider, "chat_with_usage", lambda *a, **kw: ("", 1))

    def replan(conn, goal, done, failed, remaining, next_seq, tid):
        assert done[0]["keys"] == ["chars"] and next_seq == 4
        assert [s["seq"] for s in remaining] == [3]
        return planner.validate_plan({"steps": [{"seq": 4, "capability": "text_stats",
                                                  "input": {"text": "数量 $1.chars"}}]},
                                     conn, {1: {"chars"}}, start_seq=next_seq)

    monkeypatch.setattr(planner, "replan", replan)
    tid = client.post("/api/tasks", json={"goal": "规划执行：检查重规划"}).json()["id"]
    result = client.get(f"/api/tasks/{tid}").json()
    assert result["status"] == "completed" and json.loads(result["quality_json"])["replanned"]
    assert [s["status"] for s in result["steps"]] == ["done", "failed", "skipped", "done"]
    assert json.loads(result["steps"][-1]["input_json"]) == {"text": "数量 2"}


def test_grades_map_to_case_id_and_block_failed_quality(client, monkeypatch):
    with closing(connect()) as conn:
        with conn:
            conn.execute("UPDATE eval_cases SET enabled=0")
            conn.executemany("INSERT INTO eval_cases(capability,name,goal,expect,created_at) "
                             "VALUES('text_stats','同名',?,'字数',0)", [("字数：天",), ("字数：地",)])
        original = runner.run_capability

        def grade(cap, tid, sid, payload, **opts):
            if cap["name"] != "replay_grade":
                return original(cap, tid, sid, payload, **opts)
            detail = [{"name": it["name"], "pass": i == 0} for i, it in enumerate(payload["items"])]
            return runner.RunResult(True, 0, {"detail": list(reversed(detail))})

        monkeypatch.setattr(provider, "available", lambda: True)
        monkeypatch.setattr(runner, "run_capability", grade)
        report = asyncio.run(regression.run_eval(conn, "text_stats"))
        assert report["pass_rate"] == "1/2"
        assert not regression.regression_ok(conn, "text_stats")[0]


def test_budget_and_conditional_approval(client, monkeypatch):
    with closing(connect()) as conn:
        gateway.set_setting(conn, "budget.max_tokens", "1")
    monkeypatch.setattr(provider, "available", lambda: True)
    monkeypatch.setattr(provider, "chat_with_usage", lambda *a, **k: ('{"steps":[{"capability":"text_stats"}]}', 1))
    tid = client.post("/api/tasks", json={"goal": "规划执行：检查预算"}).json()["id"]
    task = client.get(f"/api/tasks/{tid}").json()
    assert task["status"] == "failed" and "预算" in task["error"]
    assert not client.get("/api/audit").json()


def test_compare_runs_both_inputs_and_real_aggregator(client, monkeypatch):
    real = runner.run_capability

    def facts(cap, tid, sid, payload, **opts):
        if cap["name"] != "repo_analysis":
            return real(cap, tid, sid, payload, **opts)
        return runner.RunResult(True, 0, {
            "repo_url": payload["repo_url"],
            "verified": {"license_files": ["LICENSE"], "languages": "Python", "total_files": 10, "tests": "2 个文件",
                         "license": "存在 LICENSE", "test_files": 2, "last_commit": "测试提交",
                         "manifests": ["pyproject.toml"]},
            "inferred": {"positioning": payload["repo_url"]}, "risks": [],
        })

    monkeypatch.setattr(runner, "run_capability", facts)
    goal = "比较 https://github.com/example/a 和 https://github.com/example/b"
    tid = client.post("/api/chat", json={"message": goal}).json()["id"]
    result = client.get(f"/api/tasks/{tid}").json()
    assert result["status"] == "completed", result["error"]
    assert json.loads(result["steps"][-1]["depends_on"]) == [1, 2]
    assert "接入前建议" in result["result_summary"]
    assert len(result["result_detail"]["repositories"]) == 2


def test_autoevolve_waits_for_l2_and_separate_l1(client, monkeypatch):
    from aster.evolution import autoevolve

    monkeypatch.setattr(provider, "available", lambda: True)
    with closing(connect()) as conn:
        cid, _ = _candidate(conn)
        tid = core.create_task_with_intent(conn, "处理演示文本", "evolve")
        autoevolve.ensure_steps(conn, tid)
        ctx = {"cand_id": cid, "chosen_repo": "https://github.com/example/library", "cap_name": "sample"}
        with conn:
            conn.execute("UPDATE tasks SET plan_json=? WHERE id=?", (json.dumps(ctx), tid))
            conn.execute("UPDATE task_steps SET status='done' WHERE seq<=5 AND task_id=?", (tid,))
        asyncio.run(core.execute(tid))
        assert registry.get_active(conn, "sample") is None
        for risk in ("L2", "L1"):
            assert client.get("/api/approvals").json()[0]["risk"] == risk
            approve_one(client)
            assert client.post(f"/api/tasks/{tid}/retry").is_success
        task = client.get(f"/api/tasks/{tid}").json()
        assert task["status"] == "completed", task["error"]
        assert task["result_detail"]["result"] == "处理演示文本"
        assert conn.execute("SELECT COUNT(*) FROM candidate_tests").fetchone()[0] == 1


def test_pause_and_multiple_instance_protection(client):
    from fastapi.testclient import TestClient
    from aster.api.app import create_app
    with pytest.raises(RuntimeError, match="已有 Aster 实例"):
        with TestClient(create_app(), base_url="http://127.0.0.1"):
            pytest.fail("相同目录不应启动第二个调度器")
    assert client.get("/api/system/status").is_success


def test_cancel_invalidates_pending_approval_and_edit_creates_new_scope(client):
    tid = client.post("/api/chat", json={"message": "深度调研：月面探索"}).json()["id"]
    old = client.get("/api/approvals").json()[0]["id"]
    assert client.post(f"/api/tasks/{tid}/cancel").json()["ok"]
    assert client.post(f"/api/approvals/{old}/decide", json={"decision": "approved"}).status_code == 409
    assert client.patch(f"/api/tasks/{tid}", json={"goal": "深度调研：火星探索"}).is_success
    assert client.post(f"/api/tasks/{tid}/retry").is_success
    assert client.get("/api/approvals").json()[0]["id"] != old
    assert client.get(f"/api/tasks/{tid}").json()["status"] == "awaiting_user"


def test_schedule_fire_dispatches_goal_without_time_prefix(client):
    from aster import scheduler
    created = client.post("/api/schedules", json={"goal": "每隔 3 小时执行统计字数：云朵"}).json()
    scheduler._fire(created["id"])
    task = client.get("/api/tasks").json()[0]
    assert task["intent"] == "text_stats" and "字符 2" in task["result_summary"]
    assert client.get("/api/notifications").json()[0]["ref_task_id"] == task["id"]
    assert client.delete(f"/api/tasks/{task['id']}").is_success
    assert client.get("/api/schedules").json()[0]["last_task_id"] is None


def test_latest_rejection_does_not_poison_retry(client):
    tid = client.post("/api/tasks", json={"goal": "深度调研：天文台观测"}).json()["id"]
    first = client.get("/api/approvals").json()[0]["id"]
    assert client.post(f"/api/approvals/{first}/decide", json={"decision": "rejected"}).is_success
    assert client.post(f"/api/tasks/{tid}/retry").is_success
    assert client.get(f"/api/tasks/{tid}").json()["status"] == "awaiting_user"
    assert client.get("/api/approvals").json()[0]["id"] != first


def test_search_and_watch_environments(monkeypatch):
    import subprocess
    from aster.discovery import gh
    from aster.watch import loop

    marker = uuid.uuid4().hex
    for var in ("ANTHROPIC_API_KEY", "UNRELATED_ENV", "GH_TOKEN"):
        monkeypatch.setenv(var, marker)

    def command(args, *, env, **kwargs):
        assert "UNRELATED_ENV" not in env and "ANTHROPIC_API_KEY" not in env
        if args[0] == "gh":
            assert env["GH_TOKEN"] == marker and "is%3Apublic" in args[-1]
            items = [{"private": True}, {"private": False, "full_name": "sample/demo", "stargazers_count": 1}]
            return subprocess.CompletedProcess(args, 0, stdout=json.dumps({"items": items}))
        if args[:2] == ["git", "config"]:
            return subprocess.CompletedProcess(args, 0, stdout="http://localhost:8080")
        assert args[:3] == ["git", "ls-remote", "--"] and "GH_TOKEN" not in env
        assert env["GIT_CONFIG_VALUE_0"] == "http://localhost:8080"
        return subprocess.CompletedProcess(args, 0, stdout="abcd HEAD")

    monkeypatch.setattr(subprocess, "run", command)
    assert [r["name"] for r in gh.search_repos("demo")] == ["sample/demo"]
    assert loop._head_of("https://github.com/sample/demo") == "abcd"
    assert loop._head_of("file:///example") is None


def test_worker_business_error_overrides_exit_zero(client, tmp_path, monkeypatch):
    monkeypatch.setattr(runner, "CAPABILITIES_DIR", tmp_path)
    (tmp_path / "example.py").write_text('print(\'{"error":"材料不完整"}\')')
    with closing(connect()) as conn:
        with conn:
            conn.execute("UPDATE capabilities SET entry='example.py' WHERE name='text_stats'")
        result = runner.run_capability(registry.get_active(conn, "text_stats"), None, None, {})
    assert not result.ok and result.error == "材料不完整"
    assert client.get("/api/audit").json()[0]["status"] == "failed"


@pytest.mark.parametrize("transient", [True, False])
def test_clone_retries_only_interrupted_transfers(monkeypatch, tmp_path, transient):
    import runpy
    import subprocess

    clone = runpy.run_path(str(runner.CAPABILITIES_DIR / "repo_analysis/run.py"))["clone"]
    calls = []

    def command(args, **kwargs):
        calls.append(args)
        assert kwargs["timeout"] <= 120
        if len(calls) == 1:
            error = "fatal: expected 'packfile'" if transient else "fatal: repository not found"
            return subprocess.CompletedProcess(args, 128, stderr=error)
        return subprocess.CompletedProcess(args, 0)

    monkeypatch.setattr(subprocess, "run", command)
    path, error = clone("https://github.com/sample/demo", tmp_path)
    if transient:
        assert not error and len(calls) == 2 and str(path) == calls[1][-1] != calls[0][-1]
    else:
        assert error and path is None and len(calls) == 1


def test_public_git_excludes_untrusted_proxy(monkeypatch, tmp_path):
    import subprocess
    from aster.runtime.environment import public_git_env

    for value in ["https://example.org:8080", "http://user@localhost:8080", "http://localhost:8080/path"]:
        monkeypatch.setattr(subprocess, "run", lambda args, **kw: subprocess.CompletedProcess(args, 0, stdout=value))
        assert "GIT_CONFIG_VALUE_0" not in public_git_env(tmp_path)
