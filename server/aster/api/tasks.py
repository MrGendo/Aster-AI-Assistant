# 任务 API：创建/查询/取消/重试 + SSE 进度
import asyncio
import json
import time

from fastapi import APIRouter, BackgroundTasks, HTTPException, Query
from fastapi.responses import FileResponse, StreamingResponse

from ..db import connect
from ..gateway import core as gateway
from ..runtime.artifacts import artifact_path
from ..orchestrator import core as orchestrator

router = APIRouter(tags=["tasks"])


@router.post("/tasks")
def create_task(body: dict, bg: BackgroundTasks) -> dict:
    goal = body["goal"].strip() if isinstance(body.get("goal"), str) else ""
    if not goal:
        raise HTTPException(422, "goal 不能为空")
    if len(goal) > 4000:
        raise HTTPException(422, "goal 过长")
    if body.get("project_id") is not None and type(body["project_id"]) is not int:
        raise HTTPException(422, "project_id 需为整数")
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
               "created_at, updated_at FROM tasks WHERE 1=1")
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
        path = artifact_path(d["result_ref"])
        d["result_ref"] = path.name if path else None
        if path and path.suffix == ".json":
            try:
                d["result_detail"] = json.loads(path.read_text(encoding="utf-8"))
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


@router.post("/tasks/{task_id}/retry")
def retry_task(task_id: int, bg: BackgroundTasks) -> dict:
    """审批续跑保留原步骤 ID 和完整产物，失败重试清除旧结果，历史运行记录仍可追溯。"""
    conn = connect()
    try:
        with conn:
            conn.execute("BEGIN IMMEDIATE")
            row = conn.execute("SELECT * FROM tasks WHERE id=?", (task_id,)).fetchone()
            if not row:
                raise HTTPException(404, "任务不存在")
            if orchestrator.is_running(task_id) or row["status"] not in (
                    "failed", "cancelled", "partial", "awaiting_user"):
                raise HTTPException(409, "任务未停止或不可重试")
            resume = row["status"] == "awaiting_user"
            if resume and conn.execute(
                "SELECT 1 FROM tool_calls WHERE task_id=? AND status='pending'", (task_id,)
            ).fetchone():
                raise HTTPException(409, "请先处理本任务的所有待审批项")
            flow = row["intent"] in ("evolve", "self_improve")
            if not resume:
                gateway.invalidate(conn, task_id)
                if row["intent"] == "self_improve":
                    if conn.execute("SELECT 1 FROM task_steps WHERE task_id=? AND seq=6 AND status='done'",
                                    (task_id,)).fetchone():
                        raise HTTPException(409, "已进入应用流程，请核对服务状态后另建任务")
                    conn.execute("UPDATE task_steps SET status='pending' WHERE task_id=? AND seq=5",
                                 (task_id,))
            if resume or flow:
                conn.execute("UPDATE task_steps SET status='pending', error=NULL, finished_at=NULL "
                             "WHERE task_id=? AND status IN ('running','pending','cancelled','failed') "
                             "AND (status!='failed' OR ?)", (task_id, flow))
            else:
                conn.execute("UPDATE runs SET step_id=NULL WHERE task_id=?", (task_id,))
                conn.execute("DELETE FROM task_steps WHERE task_id=?", (task_id,))
                if row["intent"] in orchestrator.TEMPLATES:
                    cap = orchestrator.TEMPLATES[row["intent"]]
                    conn.execute("INSERT INTO task_steps(task_id, seq, step_desc) VALUES(?,?,?)",
                                 (task_id, 1, f"调用能力 {cap}"))
            conn.execute(
                "UPDATE tasks SET status='pending',error=NULL,cancel_requested=0,updated_at=?, "
                "plan_json=?,result_ref=NULL,result_summary=NULL,quality_json=NULL WHERE id=?",
                (int(time.time()), row["plan_json"] if resume or flow else None, task_id))
        bg.add_task(_run_task, task_id)
        return {"ok": True, "id": task_id}
    finally:
        conn.close()


def _delete_one(conn, task_id: int) -> None:
    """单任务删除内核（单删/批删共用）：审计行保留，任务/步骤引用置空解除外键"""
    conn.execute("BEGIN IMMEDIATE")
    row = conn.execute("SELECT status FROM tasks WHERE id=?", (task_id,)).fetchone()
    if not row:
        conn.rollback()
        raise HTTPException(404, f"任务 {task_id} 不存在")
    if row["status"] in ("pending", "executing", "planning", "verifying") or orchestrator.is_running(task_id):
        conn.rollback()
        raise HTTPException(409, f"任务 {task_id} 运行中，请先取消再删除")
    with conn:
        gateway.invalidate(conn, task_id)
        conn.execute("UPDATE todos SET task_id=NULL WHERE task_id=?", (task_id,))
        conn.execute("UPDATE schedules SET last_task_id=NULL WHERE last_task_id=?", (task_id,))
        conn.execute("UPDATE notifications SET ref_task_id=NULL WHERE ref_task_id=?", (task_id,))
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
    if (not isinstance(ids, list) or not ids or len(ids) > 200
            or any(type(i) is not int or not 0 < i < 2**63 for i in ids)):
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
    """修改待重试任务时废止旧审批。进化流程有独立的分支或候选，必须另建任务。"""
    goal = body["goal"].strip() if isinstance(body.get("goal"), str) else ""
    if not goal or len(goal) > 4000:
        raise HTTPException(422, "目标需为 1 至 4000 个字符")
    conn = connect()
    try:
        row = conn.execute("SELECT status,intent FROM tasks WHERE id=?", (task_id,)).fetchone()
        if not row:
            raise HTTPException(404, "任务不存在")
        if (row["status"] not in ("failed", "cancelled", "partial", "awaiting_user")
                or row["intent"] in ("self_improve", "evolve")):
            raise HTTPException(409, "该任务不可编辑，请另建任务")
        intent = orchestrator.classify(goal)
        with conn:
            updated = conn.execute("UPDATE tasks SET goal=?, intent=?, status='failed', error=?, "
                                   "plan_json=NULL, result_summary=NULL, result_ref=NULL,quality_json=NULL, "
                                   "updated_at=? WHERE id=? AND status=?",
                                   (goal, intent, "目标已修改，请重试", int(time.time()), task_id, row["status"]))
            if not updated.rowcount:
                raise HTTPException(409, "任务状态已变化，请刷新")
            gateway.invalidate(conn, task_id)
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
            path = artifact_path(s["output_ref"])
            if path:
                with path.open(encoding="utf-8", errors="replace") as stream:
                    output = stream.read(2000)
            else:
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
        p = artifact_path(row["result_ref"])
        if not p:
            raise HTTPException(404, "任务产物不存在或路径无效")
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
                    "SELECT status, cancel_requested, result_summary, error, updated_at, "
                    "(SELECT group_concat(id || status) FROM task_steps WHERE task_id=tasks.id) "
                    "AS progress FROM tasks WHERE id=?",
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
