"""按任务创建时间统计当前状态。一个任务即使重试多次也只占一个样本。"""
import json
import time
from collections import Counter, defaultdict

from .. import tsm
from ..orchestrator.core import TEMPLATES

# 不把自定义标签、损坏的历史字段或模型输出作为接口字段返回。
INTENTS = set(TEMPLATES) | {"chat", "planned", "report", "repo_compare", "self_improve", "evolve"}


def _quality(status, raw):
    """只计任务自身的终检。结构校验、回归执行完成和中间步骤通过都不能代替交付评审。"""
    try:
        data = json.loads(raw) if raw else {}
    except (ValueError, TypeError, RecursionError):
        return "unreviewed"
    if not isinstance(data, dict):
        return "unreviewed"
    verdict = data.get("交付终检")
    reviews = data.get("reviews", [])
    if not isinstance(reviews, list):
        return "unreviewed"
    checks = [item.get("pass") if isinstance(item, dict) else None for item in reviews]
    if verdict == "未通过" or any(x is False for x in checks):
        return "failed"
    if status == tsm.COMPLETED and not data.get("gate_reason"):
        if verdict == "通过" or (verdict is None and checks and all(x is True for x in checks)):
            return "passed"
    return "unreviewed"


def _counts(states):
    terminal = sum(states[s] for s in tsm.TERMINAL)
    return {"total": sum(states.values()), "terminal": terminal,
            **{s: states[s] for s in sorted(tsm.TERMINAL)},
            "completion_rate": states[tsm.COMPLETED] / terminal if terminal else None}


def task_metrics(conn, days: int) -> dict:
    """终态含部分完成、失败和取消。耗时从创建到终态，含排队、审批及重试等待。"""
    now = int(time.time())
    rows = conn.execute(
        "SELECT CASE WHEN q.kind='local' THEN 'text_stats' ELSE t.intent END AS intent,"
        "t.status,t.quality_json,t.created_at,t.updated_at,t.tokens_used,t.cost_usd FROM tasks t "
        "LEFT JOIN continuations q ON t.id=q.task_id WHERE t.created_at BETWEEN ? AND ?", (now - days * 86400, now))
    states = Counter(dict.fromkeys(tsm.TRANSITIONS, 0))
    intents = defaultdict(Counter)
    quality = Counter()
    durations = []
    tokens, cost = 0, 0.0
    for row in rows:
        status = row["status"] if row["status"] in tsm.TRANSITIONS else "other"
        intent = row["intent"] if row["intent"] in INTENTS else "other"
        states[status] += 1
        intents[intent][status] += 1
        tokens += row["tokens_used"]
        cost += row["cost_usd"]
        if status in tsm.TERMINAL:
            quality[_quality(status, row["quality_json"])] += 1
            if row["updated_at"] >= row["created_at"]:
                durations.append(row["updated_at"] - row["created_at"])
    reviewed = quality["passed"] + quality["failed"]
    durations.sort()
    n = len(durations)
    return {
        "days": days, **_counts(states), "by_status": dict(states),
        "by_intent": [{"intent": name, **_counts(items)} for name, items in sorted(intents.items())],
        "quality": {"reviewed": reviewed, "passed": quality["passed"], "failed": quality["failed"],
                    "unreviewed": quality["unreviewed"],
                    "pass_rate": quality["passed"] / reviewed if reviewed else None},
        "duration": {"samples": n, "avg_seconds": round(sum(durations) / n, 2) if n else None,
                     "p95_seconds": durations[(95 * n - 1) // 100] if n else None},
        "tokens_used": tokens, "cost_usd": round(cost, 8),
    }
