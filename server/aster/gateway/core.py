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
    except (ValueError, TypeError):
        return False


def fingerprint(data) -> str:
    """绑定完整参数，审计不保存原文。相同对象的键顺序不影响审批。"""
    raw = json.dumps(data, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(raw.encode()).hexdigest()


def _reject(conn, call_id: int, actor: str, now: int) -> None:
    conn.execute("UPDATE approvals SET decision='rejected', decided_at=?, decided_by=? "
                 "WHERE tool_call_id=? AND decision IS NULL", (now, actor, call_id))
    conn.execute("UPDATE tool_calls SET status=?, finished_at=? WHERE id=?",
                 ("timeout" if actor == "timeout" else "rejected", now, call_id))
    reason = "审批已超时，请核对操作后重新发起" if actor == "timeout" else "已拒绝该操作"
    task = conn.execute("UPDATE tasks SET status='failed', error=?, updated_at=? "
                        "WHERE id=(SELECT task_id FROM tool_calls WHERE id=?) "
                        "AND status='awaiting_user' RETURNING id", (reason, now, call_id)).fetchone()
    if task:
        invalidate(conn, task["id"])


def invalidate(conn, task_id: int) -> None:
    """取消、编辑或拒绝后，未消费的批准和同批未决审批都不应继续有效。调用方持有写事务。"""
    now = int(time.time())
    conn.execute("UPDATE approvals SET decision='rejected', decided_by='invalidated', decided_at=? "
                 "WHERE decision IS NULL AND tool_call_id IN "
                 "(SELECT id FROM tool_calls WHERE task_id=?)", (now, task_id))
    conn.execute("UPDATE tool_calls SET status='invalidated', finished_at=? "
                 "WHERE task_id=? AND status IN ('approved','pending')", (now, task_id))


def authorize(conn: sqlite3.Connection, capability: str, risk: str, task_id: int | None = None,
              args_digest: str = "", reason: str = "") -> tuple[str, int | None]:
    """审批检查与领取在同一写事务内完成，避免并行步骤同时消费一次批准。"""
    now = int(time.time())
    with tx(conn):
        conn.execute("BEGIN IMMEDIATE")
        if risk not in ("L0", "L1", "L2"):
            return "denied", None
        if risk != "L0" and is_paused(conn):
            return "paused", None
        auto = risk == "L0" or (risk == "L1" and l1_auto_allowed(conn, capability))
        if not auto:
            row = conn.execute(
                "SELECT tc.id, tc.status, a.requested_at FROM tool_calls tc "
                "JOIN approvals a ON a.tool_call_id=tc.id "
                "WHERE tc.task_id IS ? AND tc.capability=? AND tc.risk=? AND tc.args_digest=? "
                "ORDER BY tc.id DESC LIMIT 1", (task_id, capability, risk, args_digest),
            ).fetchone()
            if row:
                if row["status"] == "approved":
                    conn.execute("UPDATE tool_calls SET status='running' WHERE id=?", (row["id"],))
                    return "allowed", row["id"]
                if row["status"] == "pending":
                    if row["requested_at"] > now - APPROVAL_TIMEOUT_S:
                        return "pending", row["id"]
                    _reject(conn, row["id"], "timeout", now)
                    return "denied", row["id"]
                if row["status"] in ("rejected", "timeout") and task_id is not None:
                    return "denied", row["id"]

        call_id = conn.execute(
            "INSERT INTO tool_calls(task_id, capability, risk, status, args_digest, started_at) "
            "VALUES(?,?,?,?,?,?)",
            (task_id, capability, risk, "approved_auto" if auto else "pending", args_digest, now),
        ).lastrowid
        if auto:
            return "allowed", call_id
        conn.execute("INSERT INTO approvals(tool_call_id, risk, reason, requested_at) "
                     "VALUES(?,?,?,?)", (call_id, risk, reason or f"请确认执行 {capability}（{risk}）", now))
        return "pending", call_id


def check(conn, capability: str, risk: str, task_id: int | None = None,
          args_digest: str = "") -> str:
    return authorize(conn, capability, risk, task_id, args_digest)[0]


def decide(conn: sqlite3.Connection, approval_id: int, decision: str) -> bool:
    """只允许未过期、未决定的审批单落定一次。"""
    if decision not in ("approved", "rejected"):
        return False
    now = int(time.time())
    with tx(conn):
        conn.execute("BEGIN IMMEDIATE")
        row = conn.execute("SELECT tool_call_id, requested_at FROM approvals "
                           "WHERE id=? AND decision IS NULL", (approval_id,)).fetchone()
        if not row:
            return False
        call_id = row["tool_call_id"]
        if row["requested_at"] <= now - APPROVAL_TIMEOUT_S:
            _reject(conn, call_id, "timeout", now)
            return False
        if decision == "rejected":
            _reject(conn, call_id, "user", now)
        else:
            conn.execute("UPDATE approvals SET decision='approved', decided_at=?, decided_by='user' "
                         "WHERE id=?", (now, approval_id))
            conn.execute("UPDATE tool_calls SET status='approved' WHERE id=?", (call_id,))
        return True


def expire_stale(conn: sqlite3.Connection) -> int:
    now = int(time.time())
    with tx(conn):
        conn.execute("BEGIN IMMEDIATE")
        rows = conn.execute("SELECT tool_call_id FROM approvals WHERE decision IS NULL "
                            "AND requested_at<=?", (now - APPROVAL_TIMEOUT_S,)).fetchall()
        for row in rows:
            _reject(conn, row["tool_call_id"], "timeout", now)
    return len(rows)
