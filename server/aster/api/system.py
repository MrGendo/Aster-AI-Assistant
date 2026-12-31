# 系统 API：状态/暂停恢复/审批/审计
import os

from fastapi import APIRouter, HTTPException

from ..db import connect
from ..gateway import core as gateway
from ..providers import codex_cli, router as provider
from ..runtime import registry, sandbox

router = APIRouter(tags=["system"])


@router.get("/system/status")
def status() -> dict:
    conn = connect()
    try:
        enabled = sum(not registry.unavailable_in_test(r["name"]) for r in conn.execute(
            "SELECT name FROM capabilities WHERE status='active'"))
        model = provider.public_config()
        return {
            "paused": gateway.is_paused(conn),
            "provider_ready": model["ready"],
            "provider": model,
            "self_improve_enabled": False,
            "strict_sandbox": sandbox.enabled(),
            "auto_install_enabled": not sandbox.enabled() and not provider.codex_test() and os.getenv("ASTER_ENABLE_AUTO_INSTALL") == "1",
            "enabledCapabilities": enabled,
        }
    finally:
        conn.close()


@router.post("/system/codex")
def set_codex(body: dict) -> dict:
    """只允许显式启动的测试实例切换，网页没有切换到付费 API 的入口。"""
    if provider.configured_mode() != "codex":
        raise HTTPException(403, "请用 --provider codex 启动独立测试实例")
    if set(body) != {"enabled"} or type(body["enabled"]) is not bool:
        raise HTTPException(422, "只接受布尔值 enabled")
    codex_cli.set_enabled(body["enabled"])
    return status()


@router.post("/system/pause")
def pause() -> dict:
    """紧急停止：L1/L2 全部挂起（L0 只读仍放行），重启后保持暂停待确认"""
    conn = connect()
    try:
        gateway.set_setting(conn, "system.paused", "1")
        return {"ok": True, "paused": True}
    finally:
        conn.close()


@router.post("/system/resume")
def resume() -> dict:
    conn = connect()
    try:
        gateway.set_setting(conn, "system.paused", "0")
        return {"ok": True, "paused": False}
    finally:
        conn.close()


@router.get("/approvals")
def approvals(status: str = "pending") -> list[dict]:
    conn = connect()
    try:
        gateway.expire_stale(conn)
        if status == "pending":
            rows = conn.execute(
                "SELECT a.id, a.risk, a.reason, a.requested_at, tc.capability, tc.task_id "
                "FROM approvals a JOIN tool_calls tc ON tc.id=a.tool_call_id "
                "LEFT JOIN tasks t ON t.id=tc.task_id "
                "WHERE a.decision IS NULL AND (tc.task_id IS NULL OR t.status='awaiting_user') "
                "ORDER BY a.id DESC"
            ).fetchall()
        else:
            rows = conn.execute(
                "SELECT a.*, tc.capability, tc.task_id FROM approvals a "
                "JOIN tool_calls tc ON tc.id=a.tool_call_id LEFT JOIN tasks t ON t.id=tc.task_id "
                "WHERE a.decision IS NOT NULL OR tc.task_id IS NULL OR t.status='awaiting_user' "
                "ORDER BY a.id DESC LIMIT 100"
            ).fetchall()
        return [dict(r) for r in rows]
    finally:
        conn.close()


@router.post("/approvals/{aid}/decide")
def decide_approval(aid: int, body: dict) -> dict:
    decision = body.get("decision")
    if decision not in ("approved", "rejected"):
        raise HTTPException(422, "decision 必须是 approved/rejected")
    conn = connect()
    try:
        if not gateway.decide(conn, aid, decision):
            if conn.execute("SELECT 1 FROM approvals WHERE id=?", (aid,)).fetchone():
                raise HTTPException(409, "审批单已过期或已处理，请刷新任务")
            raise HTTPException(404, "审批单不存在")
        return {"ok": True}
    finally:
        conn.close()


@router.get("/audit")
def audit(limit: int = 100, capability: str | None = None) -> list[dict]:
    conn = connect()
    try:
        if capability:
            rows = conn.execute(
                "SELECT * FROM tool_calls WHERE capability=? ORDER BY id DESC LIMIT ?",
                (capability, limit),
            ).fetchall()
        else:
            rows = conn.execute(
                "SELECT * FROM tool_calls ORDER BY id DESC LIMIT ?", (limit,)
            ).fetchall()
        return [dict(r) for r in rows]
    finally:
        conn.close()
