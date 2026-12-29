"""接入、质量回归与仓库比较。使用测试构造的本地脚本，不调用模型或安装外部包。"""
import asyncio
import json

import pytest

from aster.evaluation import pipeline, regression
from aster.evolution import autoevolve
from aster.gateway import core as gateway
from aster.integration import scaffold
from aster.orchestrator import core
from aster.runtime import registry, runner


def draft(database, monkeypatch, tmp_path, script, name="example", deps=None):
    monkeypatch.setattr(scaffold, "DRAFT_DIR", tmp_path / "drafts")
    monkeypatch.setattr(runner, "DATA_DIR", tmp_path)
    cid = pipeline.register_candidate(database, "https://github.com/example/library")
    with database:
        database.execute("UPDATE candidates SET lifecycle='compared' WHERE id=?", (cid,))
    directory = scaffold.DRAFT_DIR / str(cid)
    directory.mkdir(parents=True)
    (directory / "meta.json").write_text(json.dumps(
        {"name": name, "requirements": deps or [], "input_example": {"input": "样例"}}))
    (directory / "adapter.py").write_text(script)
    return cid, directory


def test_candidate_pinned_to_tested_script(database, monkeypatch, tmp_path):
    cid, directory = draft(database, monkeypatch, tmp_path, 'print(\'{"answer": 42}\')')
    assert scaffold.run_isolated_test(database, cid)["pending"]
    assert gateway.decide(database, 1, "approved")
    assert scaffold.run_isolated_test(database, cid)["ok"]
    with database:
        database.execute("UPDATE candidates SET lifecycle='pending_approval' WHERE id=?", (cid,))
    (directory / "adapter.py").write_text('print(\'{"answer": 43}\')')
    with pytest.raises(ValueError, match="版本不一致"):
        scaffold.activate(database, cid)
    assert not registry.get_active(database, "example")
    assert scaffold.run_isolated_test(database, cid)["pending"]


@pytest.mark.parametrize("script,deps", [
    ("print('不是有效的结果')", []), ('print(\'{"error": "不能完成"}\')', []),
    ("print('{}')", ["--unsupported"]),
])
def test_bad_worker_cannot_become_active(database, tmp_path, monkeypatch, script, deps):
    cid, _ = draft(database, monkeypatch, tmp_path, script, deps=deps)
    r = scaffold.run_isolated_test(database, cid)
    if deps:
        assert not r["ok"] and not r.get("pending")
    else:
        assert gateway.decide(database, 1, "approved")
        assert not scaffold.run_isolated_test(database, cid)["ok"]
    with pytest.raises(ValueError):
        scaffold.activate(database, cid)


def test_candidate_cannot_be_enabled_before_validation(client, database):
    with database:
        database.execute("UPDATE capabilities SET status='candidate' WHERE name='repo_analysis'")
    for action in ("disable", "enable?force=1"):
        assert client.post("/api/capabilities/repo_analysis/" + action).status_code == 409
    assert not registry.get_active(database, "repo_analysis")


def test_evolution_requires_real_test_then_run_approval(database, client, monkeypatch, tmp_path):
    cid, _ = draft(database, monkeypatch, tmp_path, 'import json,sys\nprint(json.dumps(json.load(sys.stdin)))')
    goal = "自动进化：把测试文本交给示例库"
    tid = core.create_task_with_intent(database, goal, "evolve")
    autoevolve.ensure_steps(database, tid)
    ctx = {"chosen_repo": "https://github.com/example/library", "cand_id": cid}
    with database:
        database.execute("UPDATE tasks SET plan_json=? WHERE id=?", (json.dumps(ctx), tid))
        database.execute("UPDATE task_steps SET status='done' WHERE seq < 6 AND task_id=?", (tid,))
    asyncio.run(core.execute(tid))
    url = f"/api/tasks/{tid}"
    for risk in ("L2", "L1"):
        assert client.get(url).json()["status"] == "awaiting_user"
        approvals = client.get("/api/approvals").json()
        assert len(approvals) == 1 and approvals[0]["risk"] == risk
        assert gateway.decide(database, approvals[0]["id"], "approved")
        assert client.post(url + "/retry").status_code == 200
    assert client.get(url).json()["status"] == "completed"
    assert client.get(url + "/file").json()["input"] == goal
    assert database.execute("SELECT count(*) FROM candidate_tests").fetchone()[0] == 1
    assert database.execute("SELECT count(*) FROM capability_versions").fetchone()[0] == 1


def test_quality_gate_maps_duplicate_case_names(database, monkeypatch):
    with database:
        for value in ("甲", "乙"):
            database.execute("INSERT INTO eval_cases(capability,name,goal,expect,created_at) "
                             "VALUES('text_stats','同名',?,'一个字',0)", ("统计字数：" + value,))
    monkeypatch.setattr(core.provider, "available", lambda: True)
    original = runner.run_capability

    def grade(cap, tid, sid, payload, **kw):
        if cap["name"] == "replay_grade":
            return runner.RunResult(True, 0, {"detail": [{"name": "2", "pass": False, "reason": "不合格"},
                                                        {"name": "1", "pass": True, "reason": "合格"}]})
        return original(cap, tid, sid, payload, **kw)

    monkeypatch.setattr(runner, "run_capability", grade)
    result = asyncio.run(regression.run_eval(database, "text_stats"))
    assert result["ran"] == 2 and result["pass_rate"] == result["quality_pass_rate"] == "1/2"
    assert not regression.regression_ok(database, "text_stats")[0]


@pytest.mark.parametrize("broken,expected", [(None, "completed"), ("second", "partial"), ("all", "failed")])
def test_comparison_requires_actual_samples(client, database, monkeypatch, broken, expected):
    original = runner.run_capability

    def collect(cap, tid, sid, payload, **kw):
        if cap["name"] != "repo_analysis":
            return original(cap, tid, sid, payload, **kw)
        url = payload["repo_url"]
        if broken == "all" or (broken and broken in url):
            return runner.RunResult(False, 2, {}, "无法访问")
        return runner.RunResult(True, 0, {"repo_url": url, "inferred": {},
                                         "verified": {"languages": "Python", "test_files": 3,
                                                      "license_files": ["LICENSE"], "last_commit": "2026-11-02",
                                                      "manifests": ["server/requirements.txt"]}})

    monkeypatch.setattr(runner, "run_capability", collect)
    result = client.post("/api/chat", json={"message": "比较 https://github.com/example/first 和"
                                                     " https://github.com/example/second"}).json()
    t = client.get(f"/api/tasks/{result['id']}").json()
    assert t["status"] == expected
    if broken != "all":
        assert "server/requirements.txt" in t["result_summary"]
        assert len(t["result_detail"]["repositories"]) == (1 if broken else 2)
        assert json.loads(t["steps"][2]["depends_on"]) == [1, 2]
