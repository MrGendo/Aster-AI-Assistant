# 单一入口：消息先进分类——任务型建任务（走原执行链），对话型挂会话线程
import json
import re
import time
from contextlib import closing

from fastapi import APIRouter, BackgroundTasks

from .. import todos as todo_logic
from ..chat import service as chat_svc
from ..db import connect, tx
from ..memory import projects
from ..orchestrator import core as orchestrator
from ..providers import router as provider

router = APIRouter(tags=["chat"])


def _todo_add(message: str) -> str:
    """对话加待办：剥前缀后走统一语法解析，入库后回执"""
    text = re.sub(
        r"^(帮我|请|给我)?(待办|todo)[:：]"
        r"|^(帮我|请|给我)?(添加|加|记|新增)(一个|条|个)?待办[:：，,\s]*"
        r"|^(帮我|请)?提醒我[:：，,\s]*",
        "", message, flags=re.IGNORECASE).strip()
    parsed = todo_logic.parse_content(text)
    conn = connect()
    try:
        with tx(conn):
            conn.execute("INSERT INTO todos(content, priority, due, source, created_at) "
                         "VALUES(?,?,?,?,?)",
                         (parsed["content"], parsed["priority"], parsed["due"],
                          "agent", int(time.time())))
    finally:
        conn.close()
    meta = " · ".join(x for x in (
        f"优先级 {parsed['priority']}" if parsed["priority"] else "",
        f"截止 {parsed['due']}" if parsed["due"] else "",
    ) if x)
    return f"已记待办：{parsed['content']}" + (f"（{meta}）" if meta else "")


def _todo_list() -> str:
    """对话列待办：进行中前 5 条（系统排序：逾期>今日>优先级），附完成计数"""
    conn = connect()
    try:
        rows = [dict(r) for r in conn.execute(
            "SELECT * FROM todos WHERE done=0").fetchall()]
        done_n = conn.execute("SELECT count(*) FROM todos WHERE done=1").fetchone()[0]
    finally:
        conn.close()
    if not rows:
        return "没有进行中的待办。" + (f"（已完成 {done_n} 条）" if done_n else "")
    rows.sort(key=todo_logic.sort_key)
    today = time.strftime("%Y-%m-%d")
    lines = []
    for i, r in enumerate(rows[:5], 1):
        mark = ""
        if r["due"]:
            mark = " ⚠️逾期" if r["due"] < today else (" · 今天到期" if r["due"] == today else "")
        pri = f"[{r['priority']}]" if r["priority"] else ""
        lines.append(f"{i}. {pri}{r['content']}{mark}")
    more = f"（还有 {len(rows) - 5} 条）" if len(rows) > 5 else ""
    return "进行中待办：\n" + "\n".join(lines) + more + (f"\n已完成 {done_n} 条" if done_n else "")


def _receipt(cid, message, reply, project_id):
    with closing(connect()) as conn:
        cid = chat_svc.get_or_create(conn, cid, project_id)
        chat_svc.record_pair(conn, cid, message, reply, roles=("local_user", "local_reply"))
    return {"type": "todo", "reply": reply, "conversation_id": cid}


@router.post("/chat")
def chat_entry(body: dict, bg: BackgroundTasks) -> dict:
    message = body.get("message")
    message = message.strip() if isinstance(message, str) else ""
    conversation_id = body.get("conversation_id")
    if conversation_id is not None and (type(conversation_id) is not int or not 0 < conversation_id < 2**63):
        return {"type": "error", "error": "会话编号无效"}
    if not message or len(message) > 4000:
        return {"type": "error", "error": "消息为空或过长"}

    project_id = body.get("project_id")
    with closing(connect()) as conn:
        projects.validate_selection(conn, conversation_id, project_id)
    use_notes = message.startswith(("对话：", "对话:")) and "followup_id" not in body

    # 任务型输入（链接/热点/统计/记忆/规划等）照旧走任务链
    # 明确要求对话时直接带入会话历史，避免把追问误判为新任务或重复请求模型。
    used = 0
    target = None
    if "followup_id" in body:
        tid = body["followup_id"]
        if not conversation_id or type(tid) is not int or not 0 < tid < 2**63:
            return {"type": "error", "error": "追问需要有效的会话和任务编号"}
        with closing(connect()) as conn:
            target = chat_svc.followup_context(conn, conversation_id, tid)
        if not target:
            return {"type": "error", "error": "当前会话没有该任务的可用结果"}
        intent = "chat"
    elif message.startswith(("对话：", "对话:")):
        message = message[3:].strip()
        if not message:
            return {"type": "error", "error": "请在对话前缀后填写消息"}
        intent = "chat"
    else:
        intent, used = orchestrator.classify_with_usage(message)
    # 待办是轻量 DB 操作，不走任务机：直接执行并回执（不产生任务噪音）
    if intent == "todo_add":
        return _receipt(conversation_id, message, _todo_add(message), project_id)
    if intent == "todo_list":
        return _receipt(conversation_id, message, _todo_list(), project_id)
    # 闹钟/定时任务：同样轻量，建调度后回执（时间没解析出来时引导用户补时间）
    if intent in ("alarm", "schedule"):
        from .. import scheduler as job_sched
        kind = "alarm" if intent == "alarm" else "task"
        content = re.sub(
            r"^(帮我|请)?提醒我[:：，,\s]*"
            r"|^(帮我|请)?(定时(一个)?(任务|提醒)?|设(一个)?(倒计时|定时(任务)?))[:：，,\s]*",
            "", message, flags=0).strip() or message
        goal = content if kind == "alarm" else message  # 定时任务保留全句（后续分类依赖"日报"等词）
        row, err = job_sched.create(kind, goal, message)
        if err:
            return {"type": "todo", "reply": err + "（例如：提醒我明天 9 点开会）"}
        tj = json.loads(row["trigger_json"])
        nxt = (f"，下次 {time.strftime('%m-%d %H:%M', time.localtime(row['next_run_at']))}"
               if row["next_run_at"] else "")
        label = "闹钟已设" if kind == "alarm" else "定时任务已建"
        return _receipt(conversation_id, message, f"{label}：{row['goal'][:60]}（{job_sched.describe_trigger(tj)}{nxt}）", project_id)
    if intent != "chat":
        # 一次分类即确定入口，缺口检索留给后台进化任务，避免重复模型调用。
        intent = {"gap": "evolve", "platform": "self_improve"}.get(intent, intent)
        conn = connect()
        try:
            cid = chat_svc.get_or_create(conn, conversation_id, project_id)
            task_id = orchestrator.create_task_with_intent(conn, message, intent, project_id, initial_tokens=used)
            chat_svc.record_task(conn, cid, message, task_id)
        finally:
            conn.close()
        bg.add_task(_run, task_id)
        return {"type": "task", "id": task_id, "conversation_id": cid}

    if not provider.available():
        return {"type": "error", "error": "对话需要模型。" + provider.public_config()["reason"]}

    conn = connect()
    try:
        cid = conversation_id if target else chat_svc.get_or_create(conn, conversation_id, project_id)
        try:
            reply = chat_svc.converse(conn, cid, message, target, project_id=project_id if use_notes else None)
        except RuntimeError as exc:
            return {"type": "error", "error": str(exc), "conversation_id": cid}
        return {"type": "chat", "conversation_id": cid, "reply": reply}
    finally:
        conn.close()


async def _run(task_id: int) -> None:
    await orchestrator.execute(task_id)


@router.get("/conversations")
def conversations() -> list[dict]:
    """历史会话列表（首页面板用：切换查看旧对话）"""
    conn = connect()
    try:
        return chat_svc.list_conversations(conn)
    finally:
        conn.close()


@router.delete("/conversations/{cid}")
def delete_conversation(cid: int) -> dict:
    """删除会话及其消息（用户数据删除：不可逆，前端二次确认）"""
    from ..db import tx
    conn = connect()
    try:
        with tx(conn):
            cur = conn.execute("DELETE FROM messages WHERE conversation_id=?", (cid,))
            conn.execute("DELETE FROM conversations WHERE id=?", (cid,))
            conn.execute("DELETE FROM settings WHERE key=?", (f"notes.thread.{cid}",))
        return {"ok": cur.rowcount >= 0, "deleted_messages": cur.rowcount}
    finally:
        conn.close()


@router.get("/chat/latest")
def chat_latest() -> dict:
    """恢复最近会话（首页加载时续聊；无会话返回 null）"""
    conn = connect()
    try:
        active = chat_svc.list_conversations(conn, 1)
        cid = active[0]["id"] if active else None
        return {"conversation_id": cid, "project_id": projects.thread_project(conn, cid) if cid else None,
                "messages": chat_svc.thread(conn, cid, limit=30) if cid else []}
    finally:
        conn.close()


@router.get("/chat/{conversation_id}")
def chat_thread(conversation_id: int) -> dict:
    conn = connect()
    try:
        return {"conversation_id": conversation_id, "project_id": projects.thread_project(conn, conversation_id),
                "messages": chat_svc.thread(conn, conversation_id)}
    finally:
        conn.close()
