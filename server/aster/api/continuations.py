"""仅接受明确加入的本地或 Codex 任务，原有对话、定时和普通任务不自动续跑。"""
import json
import time
from contextlib import closing
from typing import Literal
from uuid import UUID

from fastapi import APIRouter, HTTPException
from pydantic import BaseModel, ConfigDict, Field, StrictBool

from ..db import connect
from ..gateway import core as gateway
from ..orchestrator import continuations as queue
from ..providers import router as provider
from ..runtime import sandbox

router = APIRouter(prefix="/continuations", tags=["continuations"])


class Switch(BaseModel):
    model_config = ConfigDict(extra="forbid")
    enabled: StrictBool


class Submission(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)
    goal: str = Field(min_length=1, max_length=4000)
    kind: Literal["local", "planned"]
    request_id: UUID
    max_attempts: int = Field(3, strict=True, ge=1, le=5)
    ttl_minutes: int = Field(1440, strict=True, ge=5, le=10080)
    max_tokens: int = Field(120000, strict=True, ge=1000, le=300000)


def _readiness():
    state = sandbox.status()
    reason = ""
    if not provider.codex_test():
        reason = "后台队列只在 Codex 测试实例开放"
    elif not state["enabled"]:
        reason = "请用 ASTER_TOOL_SANDBOX=strict 启动独立实例"
    elif not state["available"]:
        reason = state["reason"] or "严格沙箱不可用"
    return {"available": not reason, "reason": reason, "sandbox": state}


@router.get("")
def status():
    with closing(connect()) as conn:
        items = conn.execute(
            "SELECT t.id,t.goal,t.status,t.error,t.tokens_used,q.kind,q.attempts,q.max_attempts,"
            "q.expires_at,q.next_run_at,q.max_tokens,q.model_calls,"
            "(SELECT COUNT(*) FROM task_steps WHERE task_id=t.id AND status='done') done_steps,"
            "(SELECT COUNT(*) FROM task_steps WHERE task_id=t.id) total_steps "
            "FROM continuations q JOIN tasks t ON t.id=q.task_id "
            "ORDER BY t.status IN ('pending','planning','executing','verifying') DESC,t.id DESC LIMIT 100")
        return {**_readiness(), "enabled": queue.enabled(conn), "paused": gateway.is_paused(conn),
                "items": [dict(row) for row in items]}


@router.put("")
def switch(body: Switch):
    if body.enabled and (reason := _readiness()["reason"]):
        raise HTTPException(409, reason)
    with closing(connect()) as conn:
        gateway.set_setting(conn, queue.KEY, "1" if body.enabled else "0")
    return {"enabled": body.enabled}


@router.post("")
def submit(body: Submission):
    ready = _readiness()
    with closing(connect()) as conn, conn:
        conn.execute("BEGIN IMMEDIATE")
        # 网络重发只能返回首次提交的任务。同一标识不能更换目标或扩大预算。
        previous = conn.execute(
            "SELECT t.id,t.goal,q.* FROM continuations q JOIN tasks t ON t.id=q.task_id WHERE request_id=?",
            (str(body.request_id),)).fetchone()
        if previous:
            if any(previous[k] != getattr(body, k) for k in ("goal", "kind", "max_attempts", "ttl_minutes", "max_tokens")):
                raise HTTPException(409, "该提交编号已绑定其他任务")
            return {"id": previous["id"]}
        if ready["reason"] or not queue.enabled(conn) or gateway.is_paused(conn):
            raise HTTPException(409, ready["reason"] or "后台队列未启用或系统已暂停")
        if body.kind == "planned" and provider.configured_mode() != "codex":
            raise HTTPException(409, "当前实例全局禁用模型，不能提交规划任务")
        now = int(time.time())
        # 两张表和预置步骤必须一起提交，避免崩溃后留下未绑定策略的普通任务。
        tid = conn.execute("INSERT INTO tasks(goal,intent,status,created_at,updated_at) "
                           "VALUES(?,'planned','pending',?,?)", (body.goal, now, now)).lastrowid
        conn.execute("INSERT INTO continuations(task_id,request_id,kind,max_attempts,ttl_minutes,"
                     "expires_at,next_run_at,max_tokens) VALUES(?,?,?,?,?,?,?,?)",
                     (tid, str(body.request_id), body.kind, body.max_attempts, body.ttl_minutes,
                      now + body.ttl_minutes * 60, now, body.max_tokens))
        if body.kind == "local":
            # 统计正文从原目标读取，不能把价格等形如 $1.00 的字面内容当作步骤引用。
            step = {"seq": 1, "capability": "text_stats", "input": {},
                    "output_key": "chars", "on_fail": "abort", "fallback": [], "run_if": ""}
            conn.execute("UPDATE tasks SET plan_json=? WHERE id=?", (json.dumps([step], ensure_ascii=False), tid))
            conn.execute("INSERT INTO task_steps(task_id,seq,step_desc,status,output_key,depends_on,input_json) "
                         "VALUES(?,1,'本地文本统计','pending','chars','[]',?)",
                         (tid, json.dumps(step["input"], ensure_ascii=False)))
        return {"id": tid}
