# 工具网关：所有能力执行前的统一关卡（PRD §12.2/12.6）
# 风险三级：L0 只读自动放行 / L1 白名单内写默认需确认（可按能力开自动）/ L2 外部副作用必须人工批准
# L2 永不自动是硬编码约束——防注入后自我提权，不提供任何配置出口
import hashlib
import json
import sqlite3
import time

from ..db import tx

APPROVAL_TIMEOUT_S = 600  # 审批超时视为拒绝（fail-safe），默认 10 分钟


def _get_setting(conn: sqlite3.Connection, key: str, default=None):
    row = conn.execute("SELECT value FROM settings WHERE key=?", (key,)).fetchone()
    return row["value"] if row else default


def set_setting(conn: sqlite3.Connection, key: str, value: str) -> None:
    with tx(conn):
        conn.execute(
            "INSERT INTO settings(key, value) VALUES(?, ?) "
            "ON CONFLICT(key) DO UPDATE SET value=excluded.value",
            (key, value),
        )


def is_paused(conn: sqlite3.Connection) -> bool:
    return _get_setting(conn, "system.paused") == "1"


def l1_auto_allowed(conn: sqlite3.Connection, capability: str) -> bool:
    """L1 逐能力开"自动放行"（spec D6：默认确认，可按能力放开）。
    只对经人工审阅确认无副作用的能力开启，如纯计算类适配器。"""
    raw = _get_setting(conn, "gateway.l1_auto", "[]")
    try:
        names = json.loads(raw)
        return isinstance(names, list) and capability in names
    except (TypeError, ValueError):
        return False


def digest(value) -> str:
    """完整参数和步骤共同确定一次授权，审计表不保存正文。"""
    data = json.dumps(value, sort_keys=True, ensure_ascii=False, separators=(",", ":"))
    return hashlib.sha256(data.encode()).hexdigest()


def check(conn, capability, risk, task_id=None, args_digest="") -> str:
    return authorize(conn, capability, risk, task_id, args_digest)[0]


def authorize(conn, capability, risk, task_id=None, args_digest="", reason="") -> tuple[str, int | None]:
    """检查、发单、消费批准在同一个写事务里完成。返回准确的审计行，避免并行串单。"""
    now = int(time.time())
    with tx(conn):
        conn.execute("BEGIN IMMEDIATE")
        if risk not in ("L0", "L1", "L2"):
            return "denied", None
        if risk != "L0" and is_paused(conn):
            return "paused", None
        auto = risk == "L0" or (risk == "L1" and l1_auto_allowed(conn, capability))
        if not auto:
            previous = conn.execute(
                "SELECT tc.id, tc.status, a.id AS aid, a.decision, a.requested_at FROM tool_calls tc "
                "JOIN approvals a ON a.tool_call_id=tc.id WHERE tc.task_id IS ? AND tc.capability=? "
                "AND tc.risk=? AND tc.args_digest=? ORDER BY tc.id DESC LIMIT 1",
                (task_id, capability, risk, args_digest)).fetchone()
            if previous:
                if previous["decision"] is None:
                    if previous["requested_at"] <= now - APPROVAL_TIMEOUT_S:
                        _reject(conn, previous["aid"], "timeout", now)
                        return "denied", None
                    return "pending", None
                if previous["status"] in ("rejected", "timeout"):
                    return "denied", None
                if previous["status"] == "approved" and previous["decision"] == "approved":
                    conn.execute("UPDATE tool_calls SET status='running' WHERE id=?", (previous["id"],))
                    return "allowed", previous["id"]
        call_id = conn.execute(
            "INSERT INTO tool_calls(task_id, capability, risk, status, args_digest, started_at) "
            "VALUES(?,?,?,?,?,?)", (task_id, capability, risk,
                                     "approved_auto" if auto else "pending", args_digest, now)).lastrowid
        if auto:
            return "allowed", call_id
        conn.execute(
            "INSERT INTO approvals(tool_call_id, risk, reason, requested_at) VALUES(?,?,?,?)",
            (call_id, risk, reason or f"能力 {capability}（风险 {risk}）请求执行，请确认", now))
        return "pending", None


def _reject(conn, aid, actor, now):
    row = conn.execute(
        "SELECT tc.id, tc.task_id FROM approvals a JOIN tool_calls tc ON a.tool_call_id=tc.id "
        "WHERE a.id=? AND a.decision IS NULL", (aid,)).fetchone()
    if not row:
        return False
    conn.execute("UPDATE approvals SET decision='rejected', decided_at=?, decided_by=? WHERE id=?",
                 (now, actor, aid))
    conn.execute("UPDATE tool_calls SET status=?, finished_at=? WHERE id=?",
                 ("timeout" if actor == "timeout" else "rejected", now, row["id"]))
    reason = "审批超时，请重新提交任务" if actor == "timeout" else "已拒绝执行"
    changed = conn.execute(
        "UPDATE tasks SET status='failed', error=?, updated_at=? WHERE id=? AND status='awaiting_user'",
        (reason, now, row["task_id"])).rowcount
    if changed:
        conn.execute("UPDATE task_steps SET status='skipped', error=?, finished_at=? "
                     "WHERE task_id=? AND status IN ('pending','running')", (reason, now, row["task_id"]))
        invalidate(conn, row["task_id"])
    return True


def invalidate(conn, task_id):
    """任务取消、改目标或结束后，未使用的审批失效。由调用者提交事务。"""
    now = int(time.time())
    conn.execute("UPDATE approvals SET decision='rejected', decided_at=?, decided_by='cancelled' "
                 "WHERE decision IS NULL AND tool_call_id IN "
                 "(SELECT id FROM tool_calls WHERE task_id=?)", (now, task_id))
    conn.execute("UPDATE tool_calls SET status='cancelled', finished_at=? "
                 "WHERE task_id=? AND status IN ('pending','approved')", (now, task_id))


def decide(conn: sqlite3.Connection, approval_id: int, decision: str) -> bool:
    if decision not in ("approved", "rejected"):
        return False
    now = int(time.time())
    with tx(conn):
        conn.execute("BEGIN IMMEDIATE")
        row = conn.execute(
            "SELECT a.* FROM approvals a JOIN tool_calls tc ON tc.id=a.tool_call_id "
            "LEFT JOIN tasks t ON t.id=tc.task_id "
            "WHERE a.id=? AND a.decision IS NULL AND tc.status='pending' "
            "AND (t.id IS NULL OR t.status='awaiting_user')", (approval_id,)).fetchone()
        if not row:
            return False
        if row["requested_at"] <= now - APPROVAL_TIMEOUT_S:
            _reject(conn, approval_id, "timeout", now)
            return False
        if decision == "rejected":
            return _reject(conn, approval_id, "user", now)
        conn.execute("UPDATE approvals SET decision='approved', decided_at=?, decided_by='user' "
                     "WHERE id=?", (now, approval_id))
        conn.execute("UPDATE tool_calls SET status='approved' WHERE id=?", (row["tool_call_id"],))
        return True


def has_pending(conn: sqlite3.Connection, task_id: int) -> bool:
    """与挂起任务共用写事务，先检查本批最早的未决单。历史拒绝不能影响新一轮。"""
    first = conn.execute(
        "SELECT a.id, a.requested_at FROM approvals a JOIN tool_calls tc ON tc.id=a.tool_call_id "
        "WHERE tc.task_id=? AND tc.status='pending' AND a.decision IS NULL "
        "ORDER BY a.requested_at LIMIT 1", (task_id,)).fetchone()
    if not first:
        return False
    now = int(time.time())
    if first["requested_at"] <= now - APPROVAL_TIMEOUT_S:
        _reject(conn, first["id"], "timeout", now)
        return False
    return True


def expire_stale(conn: sqlite3.Connection) -> int:
    now = int(time.time())
    with tx(conn):
        conn.execute("BEGIN IMMEDIATE")
        # 并行批次尚未收齐时由挂起流程检查超时，避免提前移走本批的审批依据。
        rows = conn.execute(
            "SELECT a.id FROM approvals a JOIN tool_calls tc ON tc.id=a.tool_call_id "
            "LEFT JOIN tasks t ON t.id=tc.task_id "
            "WHERE a.decision IS NULL AND a.requested_at<=? "
            "AND (t.id IS NULL OR t.status='awaiting_user')", (now - APPROVAL_TIMEOUT_S,)).fetchall()
        return sum(_reject(conn, r["id"], "timeout", now) for r in rows)
