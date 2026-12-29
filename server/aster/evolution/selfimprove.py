"""平台功能需求只登记人工提案。旧任务可以查阅，重试也不会运行原有改码脚本。"""
import json
import time

from .. import tsm
from ..db import tx


def ensure_steps(conn, task_id: int) -> None:
    with tx(conn):
        conn.execute(
            "INSERT INTO task_steps(task_id,seq,step_desc,status) "
            "SELECT ?,1,'登记平台改进提案，等待人工处理','pending' "
            "WHERE NOT EXISTS (SELECT 1 FROM task_steps WHERE task_id=?)", (task_id, task_id))


async def run(conn, task_id: int, message: str) -> None:
    from ..orchestrator import core as orch

    orch._set_status(conn, task_id, tsm.EXECUTING)
    evidence = json.dumps({"task_id": task_id, "kind": "platform_request"})
    goal = message.strip()
    acceptance = ("按原始需求复现场景，记录改动前后结果；新增行为回归用例，"
                  "通过后端测试和前端构建。人工审查影响和回退方案后再决定是否发布。")
    now = int(time.time())
    with tx(conn):
        conn.execute("BEGIN IMMEDIATE")
        if conn.execute("SELECT cancel_requested FROM tasks WHERE id=?", (task_id,)).fetchone()[0]:
            conn.execute("UPDATE tasks SET status='cancelled', updated_at=? WHERE id=?", (now, task_id))
            return
        existing = conn.execute("SELECT id FROM improvement_proposals WHERE evidence_json=?",
                                (evidence,)).fetchone()
        pid = existing["id"] if existing else conn.execute(
            "INSERT INTO improvement_proposals(evidence_json,hypothesis,change_json,scope,risk,"
            "acceptance_frozen,status,created_at) VALUES(?,?,?,'平台功能','high',?,'manual_review',?)",
            (evidence, goal, json.dumps({"人工处理": goal}, ensure_ascii=False), acceptance, now)).lastrowid
        summary = f"平台改进提案 #{pid} 已登记，请在「成长与进化」查看并人工处理。未修改代码或运行配置。"
        # 保留旧版自改的已完成记录，不再继续旧审批与应用流程。
        conn.execute("UPDATE task_steps SET status='skipped', finished_at=?, error='已改为人工处理' "
                     "WHERE task_id=? AND seq>1 AND status IN ('running','pending')", (now, task_id))
        conn.execute("UPDATE task_steps SET status='done', output_ref=?, started_at=?, finished_at=? "
                     "WHERE task_id=? AND seq=1 AND status='pending'", (summary, now, now, task_id))
        conn.execute("UPDATE tasks SET status='verifying', updated_at=? WHERE id=?", (now, task_id))
        conn.execute("UPDATE tasks SET status='completed', result_summary=?, updated_at=? WHERE id=?",
                     (summary, now, task_id))
