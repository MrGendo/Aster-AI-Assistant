"""用合成输入验收真实 Codex CLI。必须显式 --live，最多五次模型调用，CI 不运行。"""
import argparse
import json
import os
import re
import sys
import tempfile
import time
from pathlib import Path
from unittest.mock import patch

from fastapi.testclient import TestClient

ROOT = Path(__file__).resolve().parents[1]


def check():
    from aster.api.app import create_app
    from aster.providers import codex_cli, router

    infer = codex_cli.chat_with_usage
    usage = []

    def measured(*args, **kwargs):
        if len(usage) >= 5:
            raise codex_cli.CodexError("已达测试上限")
        usage.append(0)
        index = len(usage) - 1
        start = time.monotonic()
        answer, usage[index] = infer(*args, **kwargs)
        print(f"Codex 第 {index+1} 次推理用时 {time.monotonic()-start:.1f} 秒，用量 {usage[index]} token", flush=True)
        return answer, usage[index]

    with (patch.object(codex_cli, "chat_with_usage", measured),
          TestClient(create_app(), base_url="http://127.0.0.1") as client):
        info = client.get("/api/system/status").json()
        assert info["provider"]["mode"] == "codex" and not router.provider_config()["api_key"]
        assert info["provider_ready"], info["provider"]["reason"]
        goal = ("规划执行：分别调用两次文本统计工具，独立统计「春风」和「山河入梦」的字符数，不计引号。"
                "用文本加工步骤根据两次统计写一句中文，按顺序列出两项字符数和总和，使用阿拉伯数字。"
                "最后独立核对该结论和两个原始统计值。")
        result = client.post("/api/chat", json={"message": goal}).json()
        assert result["type"] == "task"
        url = f"/api/tasks/{result['id']}"
        task = client.get(url).json()
        assert task["status"] == "completed", task["error"]
        plan = json.loads(task["plan_json"])
        names = [s["capability"] for s in plan]
        assert names == ["text_stats", "text_stats", "llm_task", "llm_verify"], names
        steps = task["steps"]
        assert all(s["status"] == "done" for s in steps)
        assert all(not json.loads(s["depends_on"]) for s in steps[:2])
        assert json.loads(steps[2]["depends_on"]) == [1, 2]
        stats = {}
        for step in steps[:2]:
            data = client.get(f"/api/steps/{step['id']}/io").json()
            stats[json.loads(data["input"])["text"]] = json.loads(data["output"])["chars"]
        assert stats == {"春风": 2, "山河入梦": 4}, stats
        report = json.loads(task["quality_json"])
        assert report["delivery_step"] == 3 and report["reviews"] == [{"step": 4, "pass": True}]
        assert task["tokens_used"] == sum(usage) > 0
        summary = task["result_summary"]
        assert re.findall(r"\d+", summary) == ["2", "4", "6"], summary
        assert client.get(url + "/file").json()["text"] == summary
        calls = client.get("/api/audit").json()
        assert sorted(row["capability"] for row in calls) == sorted(names)
        assert all(row["status"] == "success" for row in calls)
        assert all(row["run_id"] for row in calls if row["capability"] == "text_stats")
        print(f"计划、并行工具、汇总、独立评审、审计与产物通过。{summary}", flush=True)
        if len(usage) < 5:
            followup = client.post("/api/chat", json={"conversation_id": result["conversation_id"],
                                   "followup_id": result["id"],
                                   "message": "这两段的字符数之差是多少？只回答一个阿拉伯数字。"}).json()
            assert followup["type"] == "chat" and followup["reply"].strip() == "2", followup.get("error")
            print("会话追问通过。", flush=True)
        else:
            print("已用完五次调用，跳过会话追问。", flush=True)
        before = len(usage)
        assert not client.post("/api/system/codex", json={"enabled": False}).json()["provider_ready"]
        assert client.post("/api/chat", json={"message": "对话：测试离线"}).json()["type"] == "error"
        local = client.post("/api/chat", json={"message": "统计字数：圆月"}).json()
        assert client.get(f"/api/tasks/{local['id']}").json()["result_detail"]["chars"] == 2
        assert len(usage) == before and len(usage) <= 5
        print(f"离线切换通过，共 {len(usage)} 次推理，CLI 报告 {sum(usage)} token。")


def main():
    parser = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    parser.add_argument("--live", action="store_true", help="使用已登录的 ChatGPT 账户执行真实推理")
    if not parser.parse_args().live:
        parser.error("请显式传入 --live，测试会消耗 Codex 额度")
    if not __debug__:
        parser.error("请勿用 -O 禁用验收断言")
    if os.getenv("ASTER_MODEL_DISABLED") == "1":
        parser.error("全局禁用模型时不能启动真实测试")
    # 在首次导入 Aster 之前固定测试目录和来源，禁止 SDK、密钥回退和其他测试环境覆盖。
    sys.path.insert(0, str(ROOT / "server"))
    sys.modules["anthropic"] = None
    with tempfile.TemporaryDirectory(prefix="aster-test-codex-") as directory:
        for key in list(os.environ):
            if key.startswith(("ANTHROPIC_", "OPENAI_", "ASTER_", "CODEX_API_KEY")):
                del os.environ[key]
        os.environ.update(ASTER_DATA_DIR=directory, ASTER_MODEL_PROVIDER="codex")
        check()


if __name__ == "__main__":
    main()
