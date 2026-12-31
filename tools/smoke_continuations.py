"""在一次性项目中实测 Codex 跨会话记忆与进程中断恢复。显式 --live 才运行。"""
import argparse
import json
import multiprocessing
import os
from pathlib import Path
import re
import sys
import tempfile
import time
from unittest.mock import patch
from uuid import uuid4

from fastapi.testclient import TestClient

ROOT = Path(__file__).resolve().parents[1]
STOP_CODE = 73
GOAL = ("分别调用两次文本统计工具，独立统计「白云」和「松间明月光」的字符数，不计引号。"
        "用文本加工步骤根据两次统计写一句中文，按顺序列出两项字符数和总和，使用阿拉伯数字。"
        "最后独立核对该结论和两个原始统计值。")


def configure(root):
    for key in list(os.environ):
        if key.startswith(("ANTHROPIC_", "OPENAI_", "ASTER_", "CODEX_API_KEY")):
            del os.environ[key]
    os.environ.update(ASTER_MODEL_PROVIDER="codex", ASTER_TOOL_SANDBOX="strict",
                      ASTER_DATA_DIR=str(root / "data"), TMPDIR=str(root))
    sys.modules["anthropic"] = None
    sys.path.insert(0, str(ROOT / "server"))
    from aster.memory import projects
    projects.STORE = root / "memory" / "runtime"


def client():
    from aster.api.app import create_app
    return TestClient(create_app(), base_url="http://127.0.0.1")


def wait_for_job(api):
    deadline = time.monotonic() + 700
    while time.monotonic() < deadline:
        item = api.get("/api/continuations").raise_for_status().json()["items"][0]
        if item["status"] in ("completed", "partial", "failed", "cancelled"):
            return item
        time.sleep(0.3)
    raise RuntimeError("后台任务等待超时")


def interrupt(root, request):
    configure(root)
    from aster.orchestrator import execution
    record = execution._record

    def stop_after_stats(conn, tid, step, row, result):
        state = record(conn, tid, step, row, result)
        if state == "done" and step["capability"] == "text_stats":
            count = conn.execute("SELECT count(*) FROM task_steps WHERE task_id=? AND status='done'",
                                 (tid,)).fetchone()[0]
            if count == 2:
                # 真实执行及提交都已完成。只终止这个测试子进程，不执行服务关闭回调。
                os._exit(STOP_CODE)
        return state

    with patch.object(execution, "_record", stop_after_stats), client() as api:
        state = api.get("/api/continuations").json()
        assert state["available"], state["reason"]
        assert api.get("/api/system/status").json()["provider_ready"]
        api.put("/api/continuations", json={"enabled": True}).raise_for_status()
        api.post("/api/continuations", json=request).raise_for_status()
        item = wait_for_job(api)
        raise RuntimeError(f"未抵达指定中断点，任务状态 {item['status']}")


def check(root):
    from aster.providers import codex_cli
    request = {"kind": "planned", "goal": GOAL, "request_id": str(uuid4()), "max_attempts": 2}
    child = multiprocessing.get_context("spawn").Process(target=interrupt, args=(root, request))
    child.start()
    child.join(750)
    if child.is_alive():
        child.terminate()
        child.join()
    assert child.exitcode == STOP_CODE, "中断点验证失败"
    print("已在第二份统计落盘后中断临时进程", flush=True)
    with client() as api:
        tid = api.post("/api/continuations", json=request).raise_for_status().json()["id"]
        item = wait_for_job(api)
        assert item["id"] == tid and item["status"] == "completed", item["error"]
        assert item["attempts"] == 2 and item["done_steps"] == item["total_steps"] == 4
        task = api.get(f"/api/tasks/{tid}").json()
        calls = [r["capability"] for r in api.get("/api/audit").json() if r["task_id"] == tid]
        assert sorted(calls) == ["llm_task", "llm_verify", "text_stats", "text_stats"]
        assert re.findall(r"\d+", task["result_summary"]) == ["2", "5", "7"]
        assert api.get(f"/api/tasks/{tid}/file").json()["text"] == task["result_summary"]
        assert json.loads(task["quality_json"])["reviews"] == [{"step": 4, "pass": True}]
        print(f"恢复成功，统计共两次，交付 2、5、7。规划任务 {item['model_calls']} 次推理，"
              f"{item['tokens_used']} token", flush=True)

        pid = api.post("/api/projects", json={"name": "合成项目"}).raise_for_status().json()["id"]
        api.post(f"/api/projects/{pid}/notes", json={"content": "演示稿件的交付代号是松桥735。"}).raise_for_status()
        first = api.post("/api/chat", json={"project_id": pid, "message": "统计字数：合成材料"}).json()
    # 再启动一次，不带原会话编号。项目笔记应能跨会话提供上下文。
    with client() as api:
        usage = []
        infer = codex_cli.chat_with_usage

        def measured(*args, **kw):
            assert not usage
            usage.append(0)
            answer, usage[0] = infer(*args, **kw)
            return answer, usage[0]

        with patch.object(codex_cli, "chat_with_usage", measured):
            result = api.post("/api/chat", json={"project_id": pid,
                              "message": "对话：根据项目笔记，只回复演示稿件的交付代号。"}).json()
        assert result["type"] == "chat" and result["reply"].strip() == "松桥735"
        assert first["conversation_id"] != result["conversation_id"] and len(usage) == 1
        print(f"新会话项目记忆通过，另用 {usage[0]} token。合计 {item['tokens_used'] + usage[0]} token")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    parser.add_argument("--live", action="store_true", help="使用 ChatGPT 登录的 Codex 额度")
    if not parser.parse_args().live or not __debug__ or os.getenv("ASTER_MODEL_DISABLED") == "1":
        parser.error("必须启用断言、允许模型且显式指定 --live")
    with tempfile.TemporaryDirectory(prefix="aster-continuations-") as directory:
        configure(Path(directory))
        check(Path(directory))
