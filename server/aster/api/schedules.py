# 定时调度 API：schedules CRUD + notifications
import json

from fastapi import APIRouter, HTTPException

from .. import scheduler as job_sched
from ..db import connect, tx

router = APIRouter(tags=["schedules"])


def _row(conn, sid):
    r = conn.execute("SELECT * FROM schedules WHERE id=?", (sid,)).fetchone()
    if not r:
        raise HTTPException(404, "调度不存在")
    return r


@router.get("/schedules")
def list_schedules() -> list[dict]:
    conn = connect()
    try:
        return [dict(r) for r in conn.execute(
            "SELECT * FROM schedules ORDER BY id DESC").fetchall()]
    finally:
        conn.close()


@router.post("/schedules")
def create_schedule(body: dict) -> dict:
    """创建调度（解析逻辑在 scheduler.create，与对话入口共用）"""
    goal = body.get("goal")
    when = body.get("when") or goal
    kind = body.get("kind") or "task"
    if (not isinstance(goal, str) or not 1 <= len(goal.strip()) <= 4000
            or not isinstance(when, str) or not 1 <= len(when.strip()) <= 4000
            or kind not in ("task", "alarm")):
        raise HTTPException(422, "需要 goal 与 kind(task|alarm)")
    row, err = job_sched.create(kind, goal.strip(), when.strip())
    if err:
        raise HTTPException(422, err)
    return row


@router.patch("/schedules/{sid}")
def toggle_schedule(sid: int, body: dict) -> dict:
    if set(body) != {"enabled"} or type(body["enabled"]) is not bool:
        raise HTTPException(422, "只接受布尔值 enabled")
    enabled = body["enabled"]
    conn = connect()
    try:
        with tx(conn):
            conn.execute("BEGIN IMMEDIATE")
            row = _row(conn, sid)
            tj = json.loads(row["trigger_json"])
            if enabled and (not job_sched.valid_trigger(tj)
                            or (tj["type"] == "date" and row["last_run_at"] is not None)):
                raise HTTPException(409, "调度已执行、过期或时间无效，请重新创建")
            next_ts = job_sched.set_enabled(sid, tj, enabled)
            conn.execute("UPDATE schedules SET enabled=?, next_run_at=? WHERE id=?",
                         (enabled, next_ts, sid))
        return dict(_row(conn, sid))
    finally:
        conn.close()


@router.delete("/schedules/{sid}")
def delete_schedule(sid: int) -> dict:
    conn = connect()
    try:
        _row(conn, sid)
        with tx(conn):
            conn.execute("DELETE FROM schedules WHERE id=?", (sid,))
        job_sched.remove(sid)
        return {"ok": True}
    finally:
        conn.close()


@router.get("/notifications")
def list_notifications(unread: int = 0, limit: int = 20) -> list[dict]:
    conn = connect()
    try:
        where = "WHERE read=0" if unread else ""
        return [dict(r) for r in conn.execute(
            f"SELECT * FROM notifications {where} ORDER BY id DESC LIMIT ?", (limit,)).fetchall()]
    finally:
        conn.close()


@router.post("/notifications/read")
def read_notifications(body: dict) -> dict:
    """按 id 批量已读；ids 为空数组则全部已读"""
    conn = connect()
    try:
        with tx(conn):
            if body.get("ids"):
                marks = ",".join("?" * len(body["ids"]))
                conn.execute(f"UPDATE notifications SET read=1 WHERE id IN ({marks})",
                             tuple(body["ids"]))
            else:
                conn.execute("UPDATE notifications SET read=1")
        return {"ok": True}
    finally:
        conn.close()
