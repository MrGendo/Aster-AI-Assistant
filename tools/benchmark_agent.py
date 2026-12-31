"""用合成输入和临时实例评测 Aster。默认禁模型，--live 最多消耗五次 Codex 推理。"""
import argparse
import json
import logging
import os
import sys
import tempfile
import time
from pathlib import Path
from threading import Lock
from unittest.mock import patch

from fastapi.testclient import TestClient

ROOT = Path(__file__).resolve().parents[1]
LIMIT = 5


class CheckFailed(Exception):
    """只传递固定提示，评测输出不包含模型原文、凭证、目标或本地文件地址。"""


def require(ok, message):
    if not ok:
        raise CheckFailed(message)


def submit(client, message):
    card = client.post("/api/chat", json={"message": message}).raise_for_status().json()
    require(card["type"] == "task", "未路由为任务")
    task = client.get(f"/api/tasks/{card['id']}").raise_for_status().json()
    if task["status"] == "failed" and any(key in (task["error"] or "") for key in ("沙箱", "ASTER_TOOL_SANDBOX")):
        raise CheckFailed("严格工具沙箱不可用，请检查隔离后端和依赖")
    return card, task


def local_stats(client):
    text = "银河\n青山🌙"
    card, task = submit(client, "统计字数：" + text)
    require(task["status"] == "completed" and task["intent"] == "text_stats", "统计任务未完成")
    url = f"/api/tasks/{card['id']}"
    result = client.get(url + "/file").json()
    require(result["chars"] == len(text) and result["lines"] == 2, "字符数或行数错误")
    trace = client.get(f"/api/steps/{task['steps'][0]['id']}/io").json()
    require(json.loads(trace["input"]) == {"text": text} and json.loads(trace["output"]) == result,
            "实际工具输入输出与下载件不符")
    calls = [r for r in client.get("/api/audit").json() if r["task_id"] == task["id"]]
    require(len(calls) == 1 and calls[0]["run_id"] and calls[0]["status"] == "success", "缺少工具执行审计")
    return card


def offline_digest(client):
    _, task = submit(client, "日报：星图发布；新馆开放；星图发布")
    data = task["result_detail"]
    require(data["removed_duplicates"] == 1 and len(data["top_items"]) == 2, "日报去重错误")
    require(task["status"] == "partial" and json.loads(task["quality_json"])["交付终检"] == "未执行",
            "离线日报应保留结果并标明未评审")


def visible_failure(client):
    card, task = submit(client, "规划执行：核对两项统计结果")
    require(task["status"] == "failed" and task["error"] and not task["result_ref"], "离线规划未明确报告失败")
    failed = client.get("/api/tasks", params={"status": "failed"}).json()
    require(any(t["id"] == card["id"] and t["error"] == task["error"] for t in failed), "失败原因不可查")
    require(client.get(f"/api/tasks/{task['id']}/file").status_code == 404, "失败任务产生了伪交付")


def retry(client):
    url = "/api/capabilities/text_stats"
    client.post(url + "/disable").raise_for_status()
    try:
        _, task = submit(client, "统计字数：晨钟暮鼓")
        require(task["status"] == "failed" and task["error"], "停用工具后应返回明确失败")
    finally:
        client.post(url + "/enable").raise_for_status()
    url = f"/api/tasks/{task['id']}"
    require(client.post(url + "/retry").json()["ok"], "恢复工具后未能重试")
    result = client.get(url).json()
    require(result["status"] == "completed" and result["result_detail"]["chars"] == 4, "重试未恢复交付")
    require(client.post(url + "/retry").status_code == 409, "成功后仍可重复执行")


def isolation(client, first):
    receipt = client.post("/api/chat", json={"message": "待办：合成回执"}).json()
    require(receipt["type"] == "todo" and first, "缺少独立的会话或任务")
    cid = receipt["conversation_id"]
    history = client.get(f"/api/chat/{cid}").json()["messages"]
    require(len(history) == 2 and history[-1]["content"] == receipt["reply"], "本地回执未保存")
    result = client.post("/api/chat", json={"conversation_id": cid, "followup_id": first["id"],
                                           "message": "请重复统计结果"}).json()
    require(result["type"] == "error" and "当前会话" in result["error"], "跨会话追问未被拦截")


def offline_metrics(client):
    metrics = client.get("/api/evals/metrics").json()
    require(metrics["total"] == metrics["terminal"] == 4 and metrics["completion_rate"] == 0.5,
            "重试或部分完成导致任务分母错误")
    require(metrics["quality"]["unreviewed"] == 4 and metrics["quality"]["pass_rate"] is None,
            "未评审任务被误作已评审")


def live_plan(client, local_ok):
    require(local_ok, "本地验收未通过，不消耗 Codex 额度")
    info = client.post("/api/system/codex", json={"enabled": True}).raise_for_status().json()
    require(info["provider_ready"] and info["provider"]["mode"] == "codex" and not info["provider"]["has_key"],
            "Codex 不可用，请检查本机 CLI 和 ChatGPT 登录")
    card, task = submit(client, "规划执行：先分别用两次文本统计工具，独立统计甲稿「星河入梦」和乙稿「白云间」"
                        "的字符数，不含引号。每稿上限三字，用一个文本加工步骤根据两个统计值计算各稿超出上限的"
                        "字数，未超出记 0。正文只返回 JSON 对象，键为甲、乙，值为整数，不加代码围栏。"
                        "最后独立评审该正文是否与两次原始统计和上限相符。")
    require(task["status"] == "completed", "多步规划或交付未完成，请检查 Codex 额度与执行限制")
    names = [s["capability"] for s in json.loads(task["plan_json"])]
    steps = task["steps"]
    require(names == ["text_stats", "text_stats", "llm_task", "llm_verify"]
            and len(steps) == 4 and all(s["status"] == "done" for s in steps), "未真实执行四步计划")
    require(all(not json.loads(s["depends_on"]) for s in steps[:2])
            and json.loads(steps[2]["depends_on"]) == [1, 2], "统计与汇总的依赖关系错误")
    stats = {}
    for step in steps[:2]:
        trace = client.get(f"/api/steps/{step['id']}/io").json()
        stats[json.loads(trace["input"])["text"]] = json.loads(trace["output"])["chars"]
    require(stats == {"星河入梦": 4, "白云间": 3}, "真实工具统计值不符")
    delivery = client.get(f"/api/tasks/{task['id']}/file").json()["text"]
    result = json.loads(delivery)
    require(delivery == task["result_summary"] and result == {"甲": 1, "乙": 0}
            and all(type(value) is int for value in result.values()), "超限字数或下载内容不正确")
    quality = json.loads(task["quality_json"])
    require(quality["delivery_step"] == 3 and quality["reviews"] == [{"step": 4, "pass": True}],
            "缺少独立评审记录")
    calls = [r for r in client.get("/api/audit").json() if r["task_id"] == task["id"]]
    require(sorted(r["capability"] for r in calls) == sorted(names)
            and all(r["status"] == "success" for r in calls), "多步执行审计不完整")
    return card


def followup(client, card):
    require(card, "前置多步任务未通过，无法验证追问")
    result = client.post("/api/chat", json={"conversation_id": card["conversation_id"], "followup_id": card["id"],
                                           "message": "两份稿件中哪份超限？仅回复甲或乙。"}).json()
    require(result["type"] == "chat" and result["reply"].strip() == "甲", "指定任务追问未得到正确答案")


def limited(infer, limit, usage):
    """共享一次评测的调用计数。每次调用先预留位置，失败不返还次数。"""
    from aster.providers.codex_cli import CodexError
    lock = Lock()

    def measured(*args, **kwargs):
        with lock:
            index = len(usage)
            if index >= limit:
                raise CodexError("达到评测推理上限")
            usage.append(0)
        answer, usage[index] = infer(*args, **kwargs)
        return answer, usage[index]

    return measured


def benchmark(live):
    from aster import config
    from aster.api.app import create_app
    from aster.providers import codex_cli

    start = time.monotonic()
    cases, usage = [], []
    limit = LIMIT if live else 0
    measured = limited(codex_cli.chat_with_usage, limit, usage)

    def run(fn, *args):
        before, offset = time.monotonic(), len(usage)
        reason, result = "", None
        try:
            result = fn(client, *args)
        except CheckFailed as exc:
            reason = str(exc)
        except Exception as exc:
            reason = f"接口或结果格式异常（{type(exc).__name__}）"
        cases.append({"name": fn.__name__, "passed": not reason, "reason": reason,
                      "duration_ms": round((time.monotonic() - before) * 1000),
                      "model_calls": len(usage) - offset, "tokens_used": sum(usage[offset:])})
        return result

    codex_cli.set_enabled(False)
    with (patch.object(config, "ROOT", config.DATA_DIR),
          patch.object(codex_cli, "chat_with_usage", measured),
          TestClient(create_app(), base_url="http://127.0.0.1") as client):
        first = run(local_stats)
        run(offline_digest)
        run(visible_failure)
        run(retry)
        run(isolation, first)
        run(offline_metrics)
        if live:
            card = run(live_plan, all(item["passed"] for item in cases))
            run(followup, card)
        metrics = client.get("/api/evals/metrics").raise_for_status().json()
        calls = client.get("/api/audit").raise_for_status().json()
    sandbox = os.getenv("ASTER_TOOL_SANDBOX") or "off"
    passed = sum(item["passed"] for item in cases)
    return {"mode": "codex" if live else "offline", "total": len(cases), "passed": passed,
            "tool_sandbox": sandbox if sandbox in ("strict", "off") else "invalid",
            "failed": len(cases) - passed, "success_rate": passed / len(cases),
            "coverage": {"intents": [r["intent"] for r in metrics["by_intent"]],
                         "tools": sorted({r["capability"] for r in calls}),
                         "statuses": sorted(k for k, n in metrics["by_status"].items() if n)},
            "duration_ms": round((time.monotonic() - start) * 1000),
            "model_calls": len(usage), "max_calls": limit, "tokens_used": sum(usage),
            "cases": cases, "metrics": metrics}


def main():
    parser = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    parser.add_argument("--live", action="store_true", help="仅使用本机 ChatGPT 登录的 Codex CLI")
    live = parser.parse_args().live
    if live and os.getenv("ASTER_MODEL_DISABLED") == "1":
        parser.error("全局禁用模型时不能启动真实评测")
    logging.basicConfig(stream=sys.stderr, level=logging.WARNING, force=True)
    sys.path.insert(0, str(ROOT / "server"))
    sys.modules["anthropic"] = None
    # 必须先隔离环境再首次导入 Aster，配置模块会在导入时确定数据目录。
    sandbox = "strict" if live else os.getenv("ASTER_TOOL_SANDBOX", "off")
    with tempfile.TemporaryDirectory(prefix="aster-benchmark-") as directory:
        for key in list(os.environ):
            if key.startswith(("ANTHROPIC_", "OPENAI_", "ASTER_", "CODEX_API_KEY")):
                del os.environ[key]
        os.environ.update(ASTER_DATA_DIR=directory, ASTER_MODEL_PROVIDER="codex", ASTER_TOOL_SANDBOX=sandbox,
                          ASTER_MODEL_DISABLED="0" if live else "1", TMPDIR=directory)
        report = benchmark(live)
    print(json.dumps(report, ensure_ascii=False))
    return int(bool(report["failed"]))


if __name__ == "__main__":
    sys.exit(main())
