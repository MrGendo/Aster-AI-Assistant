"""Codex 测试只启动临时 CLI 替身，不能访问真实账户、密钥或付费模型。"""
import asyncio
import json
import os
import sys
import time
from concurrent.futures import ThreadPoolExecutor
from threading import get_ident
from types import SimpleNamespace

import pytest

from aster.gateway import core as gateway
from aster.integration import scaffold
from aster.orchestrator import core, planner
from aster.providers import codex_cli as cli, router
from aster.runtime import registry, runner


@pytest.fixture
def codex(tmp_path, monkeypatch):
    monkeypatch.setenv("ASTER_MODEL_PROVIDER", "codex")
    monkeypatch.setenv("ASTER_MODEL_DISABLED", "0")
    monkeypatch.setenv("PATH", str(tmp_path))
    monkeypatch.setenv("ASTER_ENABLE_AUTO_INSTALL", "1")
    for key in ("ANTHROPIC_API_KEY", "ANTHROPIC_AUTH_TOKEN", "CODEX_API_KEY", "OPENAI_API_KEY",
                "OPENAI_BASE_URL", "GH_TOKEN", "UNRELATED_ENV"):
        monkeypatch.setenv(key, "synthetic")
    monkeypatch.setattr(cli, "_probe", (0, ""))
    monkeypatch.setattr(cli, "getproxies", lambda: {})
    monkeypatch.setattr(router, "get_secret", lambda key: pytest.fail("不应访问密钥链"))
    monkeypatch.setitem(sys.modules, "anthropic", None)
    cli.offline.clear()
    # 以独立进程检查标准输入、命令参数、工作目录和进程终止。脚本不读任何用户配置。
    binary = tmp_path / "codex"
    binary.write_text(f"#!{sys.executable}\n" + r'''
import json, os, pathlib, sys, time
base = pathlib.Path(__file__).parent
args = sys.argv[1:]
mode = (base / "mode").read_text() if (base / "mode").is_file() else "normal"
assert not any(key.startswith(("ANTHROPIC_", "OPENAI_", "ASTER_")) or key in
               ("GH_TOKEN", "CODEX_API_KEY", "UNRELATED_ENV") for key in os.environ)
assert not list(pathlib.Path.cwd().iterdir())
assert os.getpid() == os.getpgrp()
(base / "cwd").write_text(str(pathlib.Path.cwd()))
if args == ["login", "status"]:
    if mode == "login_sleep":
        (base / "pid").write_text(str(os.getpid()))
        time.sleep(30)
    if mode == "login_large":
        print("PRIVATE_DIAGNOSTIC"*5000)
    print("Logged in using ChatGPT" if mode != "wrong_account" else "Logged in using API key", file=sys.stderr)
    sys.exit(0)
assert args[:3] == ["-a", "never", "exec"]
assert args[args.index("--sandbox")+1] == "read-only" and args[-1] == "-"
assert "--ephemeral" in args and "--ignore-user-config" in args
assert 'forced_login_method="chatgpt"' in args and 'web_search="disabled"' in args
assert {"shell_tool","multi_agent","hooks","plugins","apps","memories"} <= set(args)
prompt = sys.stdin.read()
assert "测试" not in " ".join(args)
(base / "pid").write_text(str(os.getpid()))
with (base / "calls").open("a") as f:
    f.write(json.dumps(prompt, ensure_ascii=False) + "\n")
if mode == "sleep":
    time.sleep(30)
if mode == "error" or (mode == "bad_review" and "计划质量评审" in prompt):
    print("PRIVATE_DIAGNOSTIC", file=sys.stderr)
    sys.exit(1)
if mode == "broken":
    print("PRIVATE_DIAGNOSTIC")
    sys.exit(0)
if mode == "large":
    print("x"*50000)
    sys.exit(0)
if "你是任务规划器" in prompt:
    reply = json.dumps({"steps":[{"capability":"text_stats", "input":{"text":"测试"}, "output_key":"chars"},
             {"capability":"llm_task","input":{"text":"总数 $1.chars"},"output_key":"text"},
             {"capability":"llm_verify","input":{"text":"$2.text"},"verify":"符合统计结果"}]})
elif "计划质量评审" in prompt:
    reply = '{"issues":[]}'
elif "独立评审" in prompt:
    reply = '{"pass":true}'
elif "任务意图分类器" in prompt:
    reply = "chat"
else:
    reply = "字数为 2"
print(json.dumps({"type":"item.completed","item":{"type":"agent_message","text":reply}}))
print(json.dumps({"type":"turn.completed","usage":{"input_tokens":23,"output_tokens":7,"cached_input_tokens":9}}))
''')
    binary.chmod(0o700)
    yield tmp_path
    cli.offline.clear()


def test_codex_from_chat_to_files_and_followup(codex, client, monkeypatch):
    from aster.memory import service
    monkeypatch.setattr(service, "context_injection", lambda *a: pytest.fail("不应读取日常记忆"))
    info = client.get("/api/system/status").json()
    assert info["provider_ready"] and not info["provider"]["has_key"] and not info["auto_install_enabled"]
    assert "synthetic" not in str(info)
    request = client.post("/api/chat", json={"message": "规划执行：测试统计并评审"}).json()
    url = f"/api/tasks/{request['id']}"
    task = client.get(url).json()
    assert task["status"] == "completed" and task["tokens_used"] == 120
    assert client.get(url + "/file").json()["text"] == "字数为 2"
    assert json.loads(task["quality_json"])["reviews"] == [{"step": 3, "pass": True}]
    follow = client.post("/api/chat", json={"message": "上一次统计的结果是什么？", "followup_id": request["id"],
                                          "conversation_id": request["conversation_id"]}).json()
    assert follow["type"] == "chat"
    prompts = [json.loads(s) for s in (codex / "calls").read_text().splitlines()]
    assert len(prompts) == 5 and "总数 2" in prompts[2] and "字数为 2" in prompts[4]
    assert "browser_browse" not in prompts[0] and "mem0_memory" not in prompts[4]


def test_task_chat_excludes_private_memory(codex, client, database, monkeypatch):
    from aster.memory import service
    monkeypatch.setattr(service, "context_injection", lambda *a: pytest.fail("不应读取日常记忆"))
    tid = core.create_task_with_intent(database, "测试", "chat")
    asyncio.run(core.execute(tid))
    assert client.get(f"/api/tasks/{tid}").json()["status"] == "completed"


def test_failed_classification_does_not_retry_as_chat(codex, client):
    (codex / "mode").write_text("error")
    response = client.post("/api/chat", json={"message": "你好"})
    assert response.status_code == 503 and "Codex" in response.json()["detail"]
    assert len((codex / "calls").read_text().splitlines()) == 1


def test_failed_plan_review_stops_before_execution(codex, client):
    (codex / "mode").write_text("bad_review")
    tid = client.post("/api/chat", json={"message": "规划执行：测试评审故障"}).json()["id"]
    task = client.get(f"/api/tasks/{tid}").json()
    assert task["status"] == "failed" and "Codex" in task["error"]
    assert not task["steps"] and len((codex / "calls").read_text().splitlines()) == 2


def test_optional_separate_web_build(codex, monkeypatch):
    from fastapi.testclient import TestClient
    from aster import config
    from aster.api.app import create_app
    monkeypatch.setattr(config, "ROOT", codex)
    for name, label in (("dist", "普通页面"), ("codex-test/dist", "测试页面")):
        folder = codex / "web" / name
        folder.mkdir(parents=True)
        (folder / "index.html").write_text(label)
    for mode, expected in (("codex", "测试页面"), ("disabled", "普通页面")):
        monkeypatch.setenv("ASTER_MODEL_PROVIDER", mode)
        with TestClient(create_app(), base_url="http://127.0.0.1") as client:
            assert client.get("/").text == expected


def test_mode_switch_validates_input_and_origin(codex, client):
    url = "/api/system/codex"
    for body in ({}, {"enabled": "yes"}, {"enabled": 1}, {"enabled": True, "provider": "anthropic"}):
        assert client.post(url, json=body).status_code == 422
    assert client.post(url, json={"enabled": False}, headers={"Origin": "https://example.org"}).status_code == 403
    assert client.post(url, json={"enabled": False}).json()["provider"]["mode"] == "disabled"
    assert not router.available()
    assert client.post("/api/chat", json={"message": "对话：离线测试"}).json()["type"] == "error"
    with pytest.raises(cli.CodexError):
        router.chat([{"role": "user", "content": "测试"}])
    assert not (codex / "calls").exists()
    assert client.post(url, json={"enabled": True}).json()["provider_ready"]


@pytest.mark.parametrize("mode,disabled", [("codex", "1"), ("disabled", "0"), ("unknown", "0")])
def test_no_api_fallback(codex, client, monkeypatch, mode, disabled):
    monkeypatch.setenv("ASTER_MODEL_PROVIDER", mode)
    monkeypatch.setenv("ASTER_MODEL_DISABLED", disabled)
    assert not router.available() and not router.provider_config()["api_key"]
    state = client.get("/api/system/status").json()
    assert not state["provider"]["can_toggle"]
    if mode == "codex":
        assert not state["auto_install_enabled"] and registry.unavailable_in_test("deep_research")
    assert client.post("/api/system/codex", json={"enabled": True}).status_code == 403
    with pytest.raises(RuntimeError):
        router.chat([])
    assert not (codex / "calls").exists()


def test_recheck_account_before_every_call(codex, client):
    assert router.available()
    (codex / "mode").write_text("wrong_account")
    with pytest.raises(cli.CodexError, match="ChatGPT"):
        router.chat([])
    assert not (codex / "calls").exists()


def test_missing_cli_fails_closed(codex, client, monkeypatch):
    monkeypatch.setenv("PATH", str(codex / "no-cli"))
    response = client.get("/api/system/status").json()
    assert not response["provider_ready"] and "找不到" in response["provider"]["reason"]
    with pytest.raises(cli.CodexError, match="找不到"):
        router.chat([])


@pytest.mark.parametrize("mode", ["broken", "error", "large", "sleep"])
def test_cli_failure_is_bounded_and_redacted(codex, client, monkeypatch, mode):
    (codex / "mode").write_text(mode)
    monkeypatch.setattr(cli, "MAX_RESPONSE", 2048)
    monkeypatch.setattr(cli, "TIMEOUT", 1)
    request = client.post("/api/chat", json={"message": "规划执行：测试异常"}).json()
    result = client.get(f"/api/tasks/{request['id']}").json()
    assert result["status"] == "failed" and "Codex" in result["error"]
    assert "PRIVATE_DIAGNOSTIC" not in str(result) and not result.get("result_detail")
    assert len((codex / "calls").read_text().splitlines()) == 1
    if mode == "sleep":
        assert "超时" in result["error"]
        with pytest.raises(ProcessLookupError):
            os.kill(int((codex / "pid").read_text()), 0)


@pytest.mark.parametrize("event", [
    {"type": "item.completed", "item": {"type": "command_execution"}},
    {"type": "turn.failed"},
    {"type": "turn.completed", "usage": {"input_tokens": -1, "output_tokens": 1}},
    {"type": "item.completed", "item": {"type": "agent_message", "text": "缺少完成事件"}},
])
def test_reject_unexpected_or_incomplete_events(event):
    with pytest.raises(cli.CodexError):
        cli._parse(json.dumps(event).encode())


def test_quota_stops_before_review(codex, client, database):
    gateway.set_setting(database, "budget.max_tokens", "30")
    tid = client.post("/api/chat", json={"message": "规划执行：测试预算"}).json()["id"]
    result = client.get(f"/api/tasks/{tid}").json()
    assert result["status"] == "failed" and "预算" in result["error"]
    assert result["tokens_used"] == 30 and len((codex / "calls").read_text().splitlines()) == 1


def test_exact_budget_on_final_step_allows_delivery(codex, client, database):
    gateway.set_setting(database, "budget.max_tokens", "120")
    tid = client.post("/api/chat", json={"message": "规划执行：测试预算"}).json()["id"]
    result = client.get(f"/api/tasks/{tid}").json()
    assert result["status"] == "completed" and result["tokens_used"] == 120


def test_news_enrichment_charged_before_verification(codex, client, database):
    gateway.set_setting(database, "budget.max_tokens", "30")
    tid = client.post("/api/chat", json={"message": "日报：新版本发布；发布会结束"}).json()["id"]
    task = client.get(f"/api/tasks/{tid}").json()
    assert task["status"] == "failed" and task["tokens_used"] == 30
    assert "预算" in task["error"] and len((codex / "calls").read_text().splitlines()) == 1


def test_schedule_closes_after_failed_classification(codex, client, database):
    from aster import scheduler
    (codex / "mode").write_text("error")
    row, error = scheduler.create("task", "你好", "30分钟后", use_llm=False)
    assert not error
    scheduler._fire(row["id"])
    state = database.execute("SELECT * FROM schedules WHERE id=?", (row["id"],)).fetchone()
    assert not state["enabled"] and state["last_run_at"] and not state["last_task_id"]
    assert "Codex" in database.execute("SELECT text FROM notifications").fetchone()[0]
    assert len((codex / "calls").read_text().splitlines()) == 1


def test_oversized_input_stops_before_inference(codex, client):
    with pytest.raises(cli.CodexError, match="96 KB"):
        router.chat([{"role": "user", "content": "字" * 32000}])
    assert not (codex / "calls").exists()


@pytest.mark.parametrize("stop", ["cancel", "offline", "quick_toggle"])
@pytest.mark.parametrize("phase", ["probe", "login", "exec"])
def test_stop_terminates_inflight_cli(codex, client, database, stop, phase):
    if phase == "login":
        # 预热探测缓存，确保被中断的是实际推理前的身份复查。
        assert router.available()
    (codex / "mode").write_text("sleep" if phase == "exec" else "login_sleep")
    tid = core.create_task(database, "规划执行：中断测试")
    with ThreadPoolExecutor(1) as pool:
        job = pool.submit(asyncio.run, core.execute(tid))
        deadline = time.monotonic() + 6
        while not (codex / "pid").exists() and time.monotonic() < deadline:
            time.sleep(0.02)
        pid = int((codex / "pid").read_text())
        (codex / "mode").write_text("normal")
        if stop == "cancel":
            assert client.post(f"/api/tasks/{tid}/cancel").json()["ok"]
        else:
            assert client.post("/api/system/codex", json={"enabled": False}).is_success
            if stop == "quick_toggle":
                assert client.post("/api/system/codex", json={"enabled": True}).json()["provider_ready"]
        job.result(timeout=4)
    with pytest.raises(ProcessLookupError):
        os.kill(pid, 0)
    assert not os.path.exists((codex / "cwd").read_text())
    result = client.get(f"/api/tasks/{tid}").json()
    assert result["status"] == ("cancelled" if stop == "cancel" else "failed")
    if phase != "exec":
        assert not (codex / "calls").exists()
    if stop == "cancel":
        assert router.available()  # 取消单个请求不能污染其他任务的登录状态。


def test_forbid_external_extensions_and_generated_workers(codex, database, client):
    for name in ("deep_research", "browser_browse", "replay_grade", "mem0_memory"):
        cap = registry.get_active(database, name)
        assert not planner.validate_plan({"steps": [{"capability": name}]}, database)
        assert runner.run_capability(cap, None, None, {}).blocked
    cap = dict(registry.get_active(database, "text_stats"), source="third-party", entry="_drafts/1/test.py")
    assert runner.run_capability(cap, None, None, {}).blocked
    assert not scaffold.run_isolated_test(database, 1)["ok"]
    assert not client.get("/api/approvals").json()
    assert not client.get("/api/audit").json()
    assert not (codex / "calls").exists()


def test_proxy_allows_only_existing_loopback_without_credentials(monkeypatch):
    for proxy in ["http://example.org:443", "https://localhost:3128/path", "http://user@127.0.0.1:8123"]:
        monkeypatch.setattr(cli, "getproxies", lambda: {"https": proxy})
        assert "HTTPS_PROXY" not in cli._env()
    monkeypatch.setattr(cli, "getproxies", lambda: {"https": "http://127.0.0.1:3128"})
    assert cli._env()["HTTPS_PROXY"] == "http://127.0.0.1:3128"


def test_login_timeout_cleans_up_before_inference(codex, database, monkeypatch):
    (codex / "mode").write_text("login_sleep")
    monkeypatch.setattr(cli, "TIMEOUT", 1)
    with pytest.raises(cli.CodexError, match="超时"):
        router.chat([])
    with pytest.raises(ProcessLookupError):
        os.kill(int((codex / "pid").read_text()), 0)
    assert not os.path.exists((codex / "cwd").read_text())
    assert not (codex / "calls").exists()


def test_login_diagnostic_is_bounded(codex, database):
    (codex / "mode").write_text("login_large")
    with pytest.raises(cli.CodexError, match="响应过大"):
        router.chat([])
    assert not (codex / "calls").exists()


def test_wait_login_and_exec_share_deadline(codex, database, monkeypatch):
    # 模拟排队后仅剩 1 秒，登录过程又用去最后 1 秒。真实 CLI 替身不能再进入推理。
    elapsed = 0
    acquire, login = cli._slot.acquire, cli._check_login

    def queued(timeout):
        nonlocal elapsed
        elapsed += cli.TIMEOUT - 1
        return acquire(timeout=timeout)

    def logged_in(*args):
        nonlocal elapsed
        credentials = login(*args)
        elapsed += 1
        return credentials

    monkeypatch.setattr(cli, "time", SimpleNamespace(monotonic=lambda: elapsed))
    monkeypatch.setattr(cli._slot, "acquire", queued)
    monkeypatch.setattr(cli, "_check_login", logged_in)
    with pytest.raises(cli.CodexError, match="超时"):
        router.chat([])
    assert not (codex / "calls").exists()


@pytest.mark.parametrize("intent", ["chat", "planned"])
def test_provider_checks_run_outside_event_loop(codex, client, database, monkeypatch, intent):
    seen = []
    public_config = router.public_config

    def config():
        seen.append(get_ident())
        return public_config()

    monkeypatch.setattr(router, "public_config", config)
    tid = core.create_task_with_intent(database, "测试", intent)
    asyncio.run(core.execute(tid))
    assert client.get(f"/api/tasks/{tid}").json()["status"] == "completed"
    assert seen and get_ident() not in seen


@pytest.mark.parametrize("case,verdict", [
    ("pass", "通过"), ("reject_tail", "未通过"), ("oversize", "未执行"),
    ("offline", "未执行"), ("budget", "未执行"),
])
def test_only_full_report_review_can_pass(codex, client, database, monkeypatch, case, verdict):
    md = "# 测试报告\n" + "正文" * (8100 if case == "oversize" else 3500) + "末尾需要核实"
    calls = []

    def model(messages, **kwargs):
        calls.append(messages[0]["content"])
        if len(calls) == 1:
            if case == "offline":
                cli.set_enabled(False)
            return md, 23
        ok = not (case == "reject_tail" and "末尾需要核实" in calls[-1])
        return json.dumps({"pass": ok, "reason": "检查报告末尾"}), 7

    if case == "budget":
        gateway.set_setting(database, "budget.max_tokens", "23")
    monkeypatch.setattr(router, "chat_with_usage", model)
    tid = client.post("/api/chat", json={"message": "生成报告：按给定测试材料整理"}).json()["id"]
    url = f"/api/tasks/{tid}"
    result = client.get(url).json()
    assert result["status"] == ("completed" if verdict == "通过" else "partial")
    assert json.loads(result["quality_json"])["交付终检"] == verdict
    assert client.get(url + "/file").text == md
    if verdict == "未执行":
        assert len(calls) == 1 and result["tokens_used"] == 23 and result["error"]
    else:
        assert len(calls) == 2 and result["tokens_used"] == 30
        assert json.loads(calls[-1].split("上游产出：", 1)[1]) == {"report": md}


def test_external_research_review_states_its_scope(codex, client, database, monkeypatch):
    from aster.runtime import artifacts
    monkeypatch.setattr(artifacts, "DATA_DIR", codex)
    report = codex / "reports" / "example.md"
    report.parent.mkdir()
    report.write_text("不应自动送审的本地正文")
    result = runner.RunResult(True, 0, {"summary": "合成摘要", "sources": ["合成来源"],
                                        "report_path": str(report)})
    monkeypatch.setattr(runner, "run_capability", lambda *a, **kw: result)
    tid = core.create_task_with_intent(database, "调研测试", "deep_research")
    asyncio.run(core.execute(tid))
    task = client.get(f"/api/tasks/{tid}").json()
    assert task["status"] == "completed"
    assert "不含报告全文" in json.loads(task["quality_json"])["评审范围"]
    prompt = (codex / "calls").read_text()
    assert "合成摘要" in prompt and "合成来源" in prompt and report.read_text() not in prompt
