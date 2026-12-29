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

    rows = conn.execute("SELECT * FROM eval_cases WHERE enabled=1 AND capability IN ('*',?) ORDER BY id",
                        (capability,)).fetchall()
    if not rows:
        return {"ok": False, "error": "没有启用的用例", "capability": capability}
    results, items = {}, []
    for row in rows:
        tid = await asyncio.to_thread(orch.create_task, conn, row["goal"])
        await orch.execute(tid)
        task = conn.execute("SELECT status,result_summary,error FROM tasks WHERE id=?", (tid,)).fetchone()
        text = task["result_summary"] or task["error"] or ""
        # 用例名允许重复，评分、持久化均按主键关联，缺少评分保留未知。
        key = str(row["id"])
        results[key] = {"name": row["name"], "task_id": tid, "status": task["status"],
                        "summary": text[:120], "graded": None, "passed": task["status"] == "completed"}
        if task["status"] == "completed":
            items.append({"name": key, "output": text, "criteria": row["expect"] or DEFAULT_EXPECT})
    gcap = registry.get_active(conn, "replay_grade")
    quality = "未运行"
    if gcap and items:
        grade = await asyncio.to_thread(runner.run_capability, gcap, None, None, {"items": items}, timeout_s=600)
        if grade.ok:
            for item in grade.output.get("detail", []):
                target = results.get(str(item.get("name")))
                if target and type(item.get("pass")) is bool:
                    target.update(graded=item["pass"], reason=item.get("reason", ""))
                    target["passed"] = target["passed"] and item["pass"]
            known = [t["graded"] for t in results.values() if t["graded"] is not None]
            if known:
                quality = f"{sum(known)}/{len(known)}"
    with tx(conn):
        for key, result in results.items():
            conn.execute("UPDATE eval_cases SET last_result_json=?,finished_at=? WHERE id=?",
                         (json.dumps(result, ensure_ascii=False), int(time.time()), int(key)))
    ok_n = sum(t["passed"] for t in results.values())
    return {"ok": True, "capability": capability, "ran": len(results),
            "pass_rate": f"{ok_n}/{len(results)}", "quality_pass_rate": quality, "detail": results}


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
