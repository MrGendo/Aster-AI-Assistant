# 任务 API：创建/查询/取消/重试 + SSE 进度
import asyncio
import json
import time

from fastapi import APIRouter, BackgroundTasks, HTTPException, Query
from fastapi.responses import FileResponse, StreamingResponse

from ..db import connect
from ..gateway import core as gateway
from ..runtime import artifacts
from ..orchestrator import continuations as queue, core as orchestrator

router = APIRouter(tags=["tasks"])


@router.post("/tasks")
def create_task(body: dict, bg: BackgroundTasks) -> dict:
    goal = body.get("goal")
    goal = goal.strip() if isinstance(goal, str) else ""
    if not goal or len(goal) > 4000:
        raise HTTPException(422, "goal 必须是 1 至 4000 字的文本")
    if body.get("project_id") is not None and (type(body["project_id"]) is not int or not 0 < body["project_id"] < 2**63):
        raise HTTPException(422, "project_id 必须是整数")
    conn = connect()
    try:
        task_id = orchestrator.create_task(conn, goal, body.get("project_id"))
    finally:
        conn.close()
    bg.add_task(_run_task, task_id)
    return {"id": task_id}


async def _run_task(task_id: int) -> None:
    await orchestrator.execute(task_id)


@router.get("/tasks")
def list_tasks(status: str | None = None, query: str | None = None, limit: int = Query(50, ge=1, le=200)) -> list[dict]:
    """列表：可按状态过滤、按关键词搜目标/结果/错误文本"""
    conn = connect()
    try:
        sql = ("SELECT id, goal, intent, status, cancel_requested, result_summary, error, "
               "created_at, updated_at, EXISTS(SELECT 1 FROM continuations WHERE task_id=tasks.id) "
               "AS background FROM tasks WHERE 1=1")
        args: list = []
        if status:
            sql += " AND status=?"; args.append(status)
        if query:
            sql += " AND (goal LIKE ? OR result_summary LIKE ? OR error LIKE ?)"
            args += [f"%{query}%"] * 3
        sql += " ORDER BY id DESC LIMIT ?"
        args.append(limit)
        return [dict(r) for r in conn.execute(sql, args).fetchall()]
    finally:
        conn.close()


@router.get("/tasks/{task_id}")
def get_task(task_id: int) -> dict:
    conn = connect()
    try:
        task = conn.execute("SELECT * FROM tasks WHERE id=?", (task_id,)).fetchone()
        if not task:
            raise HTTPException(404, "任务不存在")
        steps = conn.execute(
            "SELECT * FROM task_steps WHERE task_id=? ORDER BY seq", (task_id,)
        ).fetchall()
        d = dict(task)
        d["steps"] = [dict(s) for s in steps]
        if d.get("result_ref"):
            try:
                d["result_detail"] = artifacts.read_result(d["result_ref"])
            except (OSError, ValueError):
                pass
        return d
    finally:
        conn.close()


@router.post("/tasks/{task_id}/cancel")
def cancel_task(task_id: int) -> dict:
    conn = connect()
    try:
        ok = orchestrator.request_cancel(conn, task_id)
        if not ok:
            return {"ok": False, "note": "任务已结束或不可取消"}
        # awaiting_user 无执行循环，取消即时生效——文案按实际结果说
        st = conn.execute("SELECT status FROM tasks WHERE id=?", (task_id,)).fetchone()
        return {"ok": True,
                "note": "已取消" if st and st["status"] == "cancelled"
                else "已记录取消请求；状态将在执行实际停止后更新"}
    finally:
        conn.close()


def _clear_steps(conn, task_id):
    """解绑旧步骤，保留各次执行的运行记录和任务关联。"""
    conn.execute("UPDATE runs SET step_id=NULL WHERE task_id=?", (task_id,))
    conn.execute("DELETE FROM task_steps WHERE task_id=?", (task_id,))


@router.post("/tasks/{task_id}/retry")
def retry_task(task_id: int, bg: BackgroundTasks) -> dict:
    conn = connect()
    try:
        with conn:
            conn.execute("BEGIN IMMEDIATE")
            row = conn.execute("SELECT * FROM tasks WHERE id=?", (task_id,)).fetchone()
            if not row:
                raise HTTPException(404, "任务不存在")
            if row["status"] not in ("failed", "cancelled", "partial", "awaiting_user") or orchestrator.is_running(task_id):
                raise HTTPException(409, "请等待当前执行结束后重试")
            if queue.lookup(conn, task_id):
                raise HTTPException(409, "后台任务不能手动重放，请核对结果后重新提交")
            resume = row["status"] == "awaiting_user"
            if resume and conn.execute("SELECT 1 FROM tool_calls WHERE task_id=? AND status='pending'",
                                       (task_id,)).fetchone():
                raise HTTPException(409, "请先处理此任务的所有待审批项")
            # 审批通过后必须沿用原始计划、步骤编号和上游产物，不能再让模型重新决定目标。
            if row["intent"] in ("evolve", "self_improve", "platform"):
                conn.execute("UPDATE task_steps SET status='pending',error=NULL,finished_at=NULL "
                             "WHERE task_id=? AND status IN ('running','failed','skipped')", (task_id,))
            elif not resume:
                _clear_steps(conn, task_id)
                conn.execute("UPDATE tasks SET plan_json=NULL WHERE id=?", (task_id,))
                if row["intent"] in orchestrator.TEMPLATES:
                    name = orchestrator.TEMPLATES[row["intent"]]
                    conn.execute("INSERT INTO task_steps(task_id,seq,step_desc,status) "
                                 "VALUES(?,1,?,'pending')", (task_id, f"调用能力 {name}"))
            conn.execute("UPDATE tasks SET status='pending',error=NULL,cancel_requested=0,"
                         "result_ref=NULL,result_summary=NULL,quality_json=NULL,updated_at=? WHERE id=?",
                         (int(time.time()), task_id))
        bg.add_task(_run_task, task_id)
        return {"ok": True, "id": task_id, "resumed": resume}
    finally:
        conn.close()


def _delete_one(conn, task_id: int) -> None:
    """单任务删除内核（单删/批删共用）：审计行保留，任务/步骤引用置空解除外键"""
    with conn:
        conn.execute("BEGIN IMMEDIATE")
        row = conn.execute("SELECT status FROM tasks WHERE id=?", (task_id,)).fetchone()
        if not row:
            raise HTTPException(404, f"任务 {task_id} 不存在")
        if row["status"] in ("pending", "executing", "planning", "verifying") or orchestrator.is_running(task_id):
            raise HTTPException(409, f"任务 {task_id} 运行中，请先取消再删除")
        gateway.invalidate(conn, task_id)
        conn.execute("UPDATE notifications SET ref_task_id=NULL WHERE ref_task_id=?", (task_id,))
        conn.execute("UPDATE todos SET task_id=NULL WHERE task_id=?", (task_id,))
        conn.execute("UPDATE schedules SET last_task_id=NULL WHERE last_task_id=?", (task_id,))
        # 注意 runs.step_id 也引用 task_steps——漏掉它会 FK 失败（实测教训）
        conn.execute("UPDATE runs SET task_id=NULL, step_id=NULL WHERE task_id=?", (task_id,))
        conn.execute("UPDATE tool_calls SET task_id=NULL WHERE task_id=?", (task_id,))
        conn.execute("DELETE FROM task_steps WHERE task_id=?", (task_id,))
        conn.execute("DELETE FROM tasks WHERE id=?", (task_id,))


@router.delete("/tasks/{task_id}")
def delete_task(task_id: int) -> dict:
    conn = connect()
    try:
        _delete_one(conn, task_id)
        return {"ok": True}
    finally:
        conn.close()


@router.post("/tasks/batch_delete")
def batch_delete(body: dict) -> dict:
    """批量删除：逐个走同一校验（运行中拒绝），单条失败不影响其余，返回逐项结果"""
    ids = body.get("ids") or []
    if not isinstance(ids, list) or not ids or len(ids) > 200 or any(type(i) is not int or i < 1 or i >= 2**63 for i in ids):
        raise HTTPException(422, "ids 需为非空数组（≤200）")
    conn = connect()
    results = []
    try:
        for tid in ids:
            try:
                _delete_one(conn, int(tid))
                results.append({"id": tid, "ok": True})
            except HTTPException as e:
                results.append({"id": tid, "ok": False, "error": e.detail})
        ok_n = sum(1 for r in results if r["ok"])
        return {"ok": True, "deleted": ok_n, "failed": len(results) - ok_n, "detail": results}
    finally:
        conn.close()


@router.patch("/tasks/{task_id}")
def patch_task(task_id: int, body: dict) -> dict:
    """编辑任务目标（仅非运行中状态；改完可重试生效）"""
    goal = body.get("goal")
    goal = goal.strip() if isinstance(goal, str) else ""
    if not goal or len(goal) > 4000:
        raise HTTPException(422, "goal 必须是 1 至 4000 字的文本")
    conn = connect()
    try:
        row = conn.execute("SELECT status,intent,goal FROM tasks WHERE id=?", (task_id,)).fetchone()
        if not row:
            raise HTTPException(404, "任务不存在")
        if queue.lookup(conn, task_id):
            raise HTTPException(409, "后台任务保留原始目标，请另行创建")
        if row["intent"] in ("self_improve", "platform", "evolve"):
            raise HTTPException(409, "已有进化记录须保留原目标，请新建任务")
        if row["status"] not in ("failed", "partial", "cancelled", "awaiting_user"):
            raise HTTPException(409, "只可编辑可重试的任务")
        intent, tokens = orchestrator.classify_with_usage(goal)
        with conn:
            changed = conn.execute("UPDATE tasks SET goal=?,intent=?,tokens_used=tokens_used+?,"
                                   "status='cancelled',plan_json=NULL,"
                                   "result_ref=NULL,result_summary=NULL,error=NULL,quality_json=NULL,updated_at=? "
                                   "WHERE id=? AND status=? AND goal=?",
                                   (goal, intent, tokens, int(time.time()), task_id, row["status"], row["goal"]))
            if not changed.rowcount:
                raise HTTPException(409, "任务已变化，请刷新")
            gateway.invalidate(conn, task_id)
            _clear_steps(conn, task_id)
        return {"ok": True}
    finally:
        conn.close()


@router.get("/steps/{step_id}/io")
def step_io(step_id: int) -> dict:
    """步骤级输入输出明细（trace 视图数据源）：输入取 input_json，输出读落盘文件前 2000 字"""
    conn = connect()
    try:
        s = conn.execute("SELECT * FROM task_steps WHERE id=?", (step_id,)).fetchone()
        if not s:
            raise HTTPException(404, "步骤不存在")
        output = ""
        if s["output_ref"]:
            try:
                path = artifacts.artifact(s["output_ref"])
                with path.open(encoding="utf-8", errors="replace") as reader:
                    output = reader.read(2000)
            except (OSError, ValueError):
                # 旧版步骤包含内联文本。任何外部路径都不能作为文件打开。
                output = str(s["output_ref"])[:2000]
        return {
            "id": s["id"], "seq": s["seq"], "desc": s["step_desc"], "status": s["status"],
            "input": s["input_json"] or "", "output": output, "error": s["error"],
            "started_at": s["started_at"], "finished_at": s["finished_at"],
        }
    finally:
        conn.close()


@router.get("/tasks/{task_id}/file")
def task_file(task_id: int) -> FileResponse:
    """下载任务的落盘产物（报告/结果 JSON）。路径服务端从库里取并校验在数据目录内——
    不接受客户端传路径，杜绝目录穿越。"""
    conn = connect()
    try:
        row = conn.execute("SELECT result_ref FROM tasks WHERE id=?", (task_id,)).fetchone()
        if not row or not row["result_ref"]:
            raise HTTPException(404, "该任务无可下载产物")
        try:
            p = artifacts.artifact(row["result_ref"])
        except PermissionError:
            raise HTTPException(403, "路径越界")
        if not p.is_file():
            raise HTTPException(404, "文件不存在")
        return FileResponse(p, filename=p.name)
    finally:
        conn.close()


@router.get("/tasks/{task_id}/events")
async def task_events(task_id: int) -> StreamingResponse:
    """SSE：轮询任务行变化推送（Phase 1 轮询够用，后续换事件总线）"""
    async def gen():
        last = None
        deadline = time.time() + 3600
        while time.time() < deadline:
            conn = connect()
            try:
                row = conn.execute(
                    "SELECT status, result_summary, error, updated_at,cancel_requested,"
                    "(SELECT group_concat(seq || status) FROM task_steps WHERE task_id=tasks.id) AS progress "
                    "FROM tasks WHERE id=?",
                    (task_id,),
                ).fetchone()
            finally:
                conn.close()
            if not row:
                yield "data: [DONE]\n\n"
                return
            snap = dict(row)
            if snap != last:
                last = snap
                yield f"data: {json.dumps(snap, ensure_ascii=False)}\n\n"
            from ..tsm import TERMINAL
            if snap["status"] in TERMINAL or snap["status"] == "awaiting_user":
                yield "data: [DONE]\n\n"
                return
            await asyncio.sleep(1)

    return StreamingResponse(gen(), media_type="text/event-stream")
