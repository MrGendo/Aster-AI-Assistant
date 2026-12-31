"""单实例后台执行。复用原任务与步骤，只有在已知安全的检查点才继续。"""
import asyncio
import json
import time
from contextlib import closing
from contextvars import ContextVar

from ..db import connect, tx
from ..gateway import core as gateway
from ..log import get_logger
from ..providers import router as provider
from ..runtime import sandbox

log = get_logger("continuations")
KEY = "continuations.enabled"
MAX_CALLS = 8
current = ContextVar("continuation", default=None)
restricted = ContextVar("local_plan", default=False)
LOCAL_TOOLS = {"text_stats", "hot_news_digest"}
PLAN_TOOLS = LOCAL_TOOLS | {"llm_task", "llm_verify"}


def enabled(conn):
    return gateway._get_setting(conn, KEY) == "1"


def lookup(conn, tid):
    return conn.execute("SELECT * FROM continuations WHERE task_id=?", (tid,)).fetchone()


def allowed_steps(conn, steps):
    """检查所有备用路径。旧计划在恢复时也要遵守当前工具策略。"""
    job = current.get()
    allowed = {"text_stats"} if job and job["kind"] == "local" else PLAN_TOOLS
    from ..runtime import registry
    for step in steps:
        for name in [step["capability"], *step.get("fallback", [])]:
            if name not in allowed:
                return False
            if name != "llm_verify":
                cap = registry.get_active(conn, name)
                if not cap or cap["source"] != "builtin" or cap["risk_level"] != "L0":
                    return False
    return True


def claim(conn, tid):
    """和任务 pending → planning 在同一写事务里领取，普通回调不能抢后台任务。"""
    job = lookup(conn, tid)
    if not job:
        return current.get() is None
    if (not current.get() or current.get()["task_id"] != tid or not provider.codex_test()
            or not sandbox.enabled() or not enabled(conn) or gateway.is_paused(conn)):
        return False
    now = int(time.time())
    return bool(conn.execute(
        "UPDATE continuations SET attempts=attempts+1 WHERE task_id=? AND attempts<max_attempts "
        "AND next_run_at<=? AND expires_at>? AND EXISTS(SELECT 1 FROM tasks "
        "WHERE id=? AND status='pending' AND cancel_requested=0)", (tid, now, now, tid)).rowcount)


def checkpoint(conn, tid, seq, output):
    # 产物摘要和步骤完成标记一起提交。重启后拒绝丢失、替换或损坏的输入。
    if current.get():
        hashes = json.loads(lookup(conn, tid)["checkpoints"])
        hashes[str(seq)] = gateway.digest(output)
        conn.execute("UPDATE continuations SET checkpoints=? WHERE task_id=?", (json.dumps(hashes), tid))


def verify_checkpoint(seq, result):
    job = current.get()
    if job and json.loads(job["checkpoints"]).get(str(seq)) != gateway.digest(result):
        raise ValueError("检查点产物不匹配")


def recover(conn, task):
    """只重放可重复的计算。推理可能已计费，工具调用审批也不能自动复用。"""
    tid = task["id"]
    job = lookup(conn, tid)
    if not job:
        return False
    from . import core
    full = conn.execute("SELECT * FROM tasks WHERE id=?", (tid,)).fetchone()
    if full["cancel_requested"] or job["expires_at"] <= time.time() or job["attempts"] >= job["max_attempts"]:
        core._fail(conn, tid, "后台任务已过期或达到尝试次数上限")
        return True
    if full["status"] == "pending":
        return True
    unsafe = not full["plan_json"] and job["model_calls"] > 0
    try:
        steps = {s["seq"]: s["capability"] for s in json.loads(full["plan_json"] or "[]")}
        for row in conn.execute("SELECT seq,status FROM task_steps WHERE task_id=?", (tid,)):
            if row["status"] == "failed" or (row["status"] == "running" and steps[row["seq"]] not in LOCAL_TOOLS):
                unsafe = True
    except (ValueError, TypeError, KeyError):
        unsafe = True
    if unsafe or conn.execute("SELECT 1 FROM tool_calls WHERE task_id=? AND risk!='L0'", (tid,)).fetchone():
        core._fail(conn, tid, "中断时的模型或外部操作结果未知，已停止续跑，请人工核对")
        return True
    _defer(conn, tid, "服务重启，从上次检查点继续", 0)
    return True


def _defer(conn, tid, reason, delay):
    from . import core
    now = int(time.time())
    with tx(conn):
        conn.execute("BEGIN IMMEDIATE")
        if core._cancel_requested(conn, tid):
            return core._fail(conn, tid, "已取消")
        job = lookup(conn, tid)
        if job["attempts"] >= job["max_attempts"] or now + delay >= job["expires_at"]:
            return core._fail(conn, tid, reason + "，已达到尝试次数或时间上限")
        conn.execute("UPDATE task_steps SET status='pending',error=NULL,started_at=NULL,finished_at=NULL "
                     "WHERE task_id=? AND status IN ('running','failed')", (tid,))
        conn.execute("UPDATE continuations SET next_run_at=? WHERE task_id=?", (now + delay, tid))
        conn.execute("UPDATE tasks SET status='pending',error=?,updated_at=? WHERE id=?",
                     (reason, now, tid))


def pause_at_boundary(conn, tid):
    job = current.get()
    if not job:
        return False
    if job["stop"].is_set() or gateway.is_paused(conn) or not enabled(conn):
        _defer(conn, tid, "后台队列已暂停，等待继续", 0)
        return True
    return False


def on_failure(conn, tid, errors):
    """仅对本地计算进程的暂时失败退避。输入错误、评审、取消及模型异常直接停止。"""
    from . import core
    if not all(s["capability"] in LOCAL_TOOLS and r.exit_code in (2, -9, -15, 124)
               and not r.blocked and not r.pending_approval for s, r in errors):
        return core._fail(conn, tid, f"步骤 {errors[0][0]['seq']} 失败：{errors[0][1].error}")
    attempt = lookup(conn, tid)["attempts"]
    delay = 10 * 2 ** max(0, attempt - 1)
    _defer(conn, tid, f"本地工具暂时失败，{delay} 秒后重试", delay)


def reserve_call(conn, job):
    """按实际发起次数计数，失败和中途退出也占用一次。"""
    if job["stop"].is_set() or not enabled(conn) or gateway.is_paused(conn):
        return False
    with tx(conn):
        return bool(conn.execute(
            "UPDATE continuations SET model_calls=model_calls+1 WHERE task_id=? AND kind='planned' "
            "AND model_calls<? AND expires_at>? AND max_tokens>(SELECT tokens_used FROM tasks WHERE id=?)",
            (job["task_id"], MAX_CALLS, time.time(), job["task_id"])).rowcount)


def _next(conn, now, *, offline=False):
    # 已提交全部步骤、只差交付的任务不再需要模型，不能因为离线或正好用完额度而丢失。
    return conn.execute(
        "SELECT q.*, (t.plan_json IS NOT NULL AND EXISTS "
        "(SELECT 1 FROM task_steps WHERE task_id=t.id AND status='done') AND NOT EXISTS "
        "(SELECT 1 FROM task_steps WHERE task_id=t.id AND status NOT IN ('done','skipped'))) AS finishing "
        "FROM continuations q JOIN tasks t ON t.id=q.task_id WHERE t.status='pending' "
        "AND q.next_run_at<=? AND q.expires_at>? AND q.attempts<q.max_attempts "
        "AND (?=0 OR q.kind='local' OR finishing) ORDER BY q.next_run_at,q.task_id LIMIT 1",
        (now, now, offline)).fetchone()


async def run_one(stop):
    from . import core
    now = int(time.time())
    with closing(connect()) as conn:
        expired = conn.execute(
            "SELECT t.id FROM tasks t JOIN continuations q ON q.task_id=t.id WHERE t.status='pending' "
            "AND (q.expires_at<=? OR q.attempts>=q.max_attempts) LIMIT 100", (now,)).fetchall()
        for row in expired:
            core._fail(conn, row[0], "后台任务已过期或达到尝试次数上限")
        if not enabled(conn) or gateway.is_paused(conn) or not provider.codex_test() or not sandbox.enabled():
            return False
        selected = _next(conn, now)
    if not selected or not (await asyncio.to_thread(sandbox.status))["available"]:
        return False
    if selected["kind"] == "planned" and not selected["finishing"] and not await asyncio.to_thread(provider.available):
        with closing(connect()) as conn:
            selected = _next(conn, now, offline=True)
    if not selected or stop.is_set():
        return False
    job = dict(selected, stop=stop)
    token = current.set(job)
    try:
        await core.execute(job["task_id"])
    finally:
        current.reset(token)
    return True


async def supervise(stop):
    while not stop.is_set():
        try:
            ran = await run_one(stop)
        except Exception as exc:
            log.error("后台队列本轮异常（%s），稍后重新检查", type(exc).__name__)
            ran = False
        try:
            await asyncio.wait_for(stop.wait(), timeout=0.2 if ran else 2)
        except asyncio.TimeoutError:
            pass
