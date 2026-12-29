# 能力回归评测：用例库执行 + 准出凭据（对齐质量平台化设计 §A）
# 复用 run_replay 的执行模式：完整任务通道 + replay_grade 质量评分，不另造轮子
import asyncio
import json
import time

from ..db import tx
from ..log import get_logger

log = get_logger("regression")

DEFAULT_EXPECT = "输出切题且包含具体事实或结果，不是拒绝、报错或空洞回复"


async def run_eval(conn, capability: str = "*") -> dict:
    """执行一组回归用例（capability='*' 为全局）。真实走任务通道，费用敏感。
    结果逐条回写 last_result_json，返回汇总。"""
    from ..orchestrator import core as orch
    from ..runtime import registry, runner

    rows = conn.execute(
        "SELECT * FROM eval_cases WHERE enabled=1 AND capability IN (?,'*') ORDER BY id",
        (capability,)).fetchall()
    if not rows:
        return {"ok": False, "error": "没有启用的用例", "capability": capability}
    results, items = {}, []
    for row in rows:
        key = str(row["id"])
        tid = await asyncio.to_thread(orch.create_task, conn, row["goal"])
        await orch.execute(tid)
        task = conn.execute("SELECT status,result_summary,error FROM tasks WHERE id=?", (tid,)).fetchone()
        summary = task["result_summary"] or task["error"] or ""
        results[key] = {"name": row["name"], "task_id": tid, "status": task["status"],
                        "passed": task["status"] == "completed", "summary": summary[:120], "graded": None}
        if results[key]["passed"]:
            items.append({"name": key, "output": summary[:800], "criteria": row["expect"] or DEFAULT_EXPECT})
    # 评分工人按用例编号回传。名称可以相同，执行完成也可能没通过质量评审。
    from ..providers import router as provider
    grade_cap = registry.get_active(conn, "replay_grade")
    if grade_cap and items and not provider.codex_test() and provider.available():
        report = await asyncio.to_thread(runner.run_capability, grade_cap, None, None, {"items": items}, timeout_s=600)
        grades = {d["name"]: d for d in report.output.get("detail", [])} if report.ok else {}
        for item in items:
            result = results[item["name"]]
            grade = grades.get(item["name"], {})
            result["graded"] = grade.get("pass") is True
            result["passed"] = result["graded"]
            result["reason"] = grade.get("reason") or report.error or "缺少有效评分"
    with tx(conn):
        for key, result in results.items():
            conn.execute("UPDATE eval_cases SET last_result_json=?,finished_at=? WHERE id=?",
                         (json.dumps(result, ensure_ascii=False), int(time.time()), int(key)))
    passed = sum(v["passed"] for v in results.values())
    graded = [v["graded"] for v in results.values() if v["graded"] is not None]
    return {"ok": True, "capability": capability, "ran": len(results),
            "pass_rate": f"{passed}/{len(results)}",
            "quality_pass_rate": f"{sum(graded)}/{len(graded)}" if graded else "未运行", "detail": results}


def regression_ok(conn, capability: str) -> tuple[bool, str]:
    """准出凭据：该能力（含全局'*'）的启用用例**最近一次执行**全部通过才放行。
    - 从未执行 → 免检放行（规则只拦"已证明的回归"；从未跑≠失败——
      停用/启用循环里能力停着用例永远跑不了，"未跑即拦"会死锁，实测踩到）
    - 时间新鲜度规则不采用：能力行的 updated_at 连启停都会触碰，过严没有信息量；
      真正的守护是 apply 后自动回归 + 失败即拦 + 人工 force 留痕
    """
    rows = conn.execute(
        "SELECT name, last_result_json, finished_at FROM eval_cases "
        "WHERE enabled=1 AND capability IN ('*', ?)", (capability,)).fetchall()
    if not rows:
        return True, "无用例，免检"
    ran, failed = 0, []
    for r in rows:
        if not r["last_result_json"]:
            continue  # 从未执行：免检
        ran += 1
        try:
            if not json.loads(r["last_result_json"]).get("passed"):
                failed.append(r["name"])
        except (json.JSONDecodeError, TypeError):
            failed.append(r["name"])
    if failed:
        return False, f"回归未过：{'、'.join(failed)}"
    return True, f"已执行 {ran}/{len(rows)} 条用例，无失败"
