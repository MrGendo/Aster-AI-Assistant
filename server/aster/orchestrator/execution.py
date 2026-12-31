"""有界多步执行。计划、依赖和步骤产物均落盘，审批后只继续未完成的工作。"""
import asyncio
import json
import time
from contextlib import closing

from .. import tsm
from ..db import connect, tx
from ..gateway import core as gateway
from ..runtime import artifacts, registry, runner
from ..memory import projects
from . import continuations as queue, core, planner

PARALLEL_CAP = 3


def comparison_plan(urls: list[str]) -> list[dict]:
    """静态证据比较有固定输入和验收标准，无需先请模型猜计划。"""
    if not 2 <= len(urls) <= planner.MAX_STEPS - 1:
        raise ValueError("一次可比较 2 至 5 个不同的公开 GitHub 仓库")
    steps = [{"capability": "repo_analysis", "desc": f"采集 {url.split('github.com/')[-1]}",
              "input": {"repo_url": url}, "output_key": "report", "on_fail": "skip"}
             for url in urls]
    sources = [{"url": url, "report": f"${i}.report"} for i, url in enumerate(urls, 1)]
    return steps + [{"capability": "repo_compare", "desc": "按证据对比接入条件",
                     "input": {"repositories": sources}, "output_key": "comparison"}]


def _save(conn, tid, steps, new_steps):
    with tx(conn):
        conn.execute("UPDATE tasks SET plan_json=?,updated_at=? WHERE id=?",
                     (json.dumps(steps, ensure_ascii=False), int(time.time()), tid))
        for step in new_steps:
            conn.execute(
                "INSERT INTO task_steps(task_id,seq,step_desc,status,output_key,depends_on,input_json) "
                "VALUES(?,?,?,'pending',?,?,?)",
                (tid, step["seq"], f"{step.get('desc', '')}［能力 {step['capability']}］",
                 step["output_key"], json.dumps(planner.dependencies(step)),
                 json.dumps(step["input"], ensure_ascii=False)))


def _model_step(tid, row_id, step, payload, goal):
    # 每个并行模型调用独立记账，不能和兄弟步骤共享一个 SQLite 写事务。
    with closing(connect()) as conn:
        name = step["capability"]
        if name == "llm_task" and not registry.get_active(conn, name):
            return runner.RunResult(False, 4, {}, "文本加工能力已停用", blocked=True)
        _, call_id = gateway.authorize(conn, name, "L0", tid, gateway.digest([row_id, payload]))
        if name == "llm_verify":
            result = core._llm_verify(conn, tid, step["verify"], goal, payload)
        else:
            result = core._llm_task(conn, tid, payload)
        with tx(conn):
            conn.execute("UPDATE tool_calls SET status=?,finished_at=? WHERE id=?",
                         ("success" if result.ok else "failed", int(time.time()), call_id))
        return result


def _check_output(name, result):
    if not result.ok:
        return
    intent = {"hot_news_digest": "hot_news", "browser_browse": "browser"}.get(name, name)
    if not core._verify(intent, result.output):
        result.ok = False
        result.error = f"{name} 输出未通过结构校验"


async def _run_step(conn, tid, row, step, outputs, goal, deadline):
    name = step["capability"]
    try:
        # 仓库比较允许明确的缺失样本。普通任务不得把缺失值当真实素材交给下游。
        if name == "repo_compare":
            outputs = {**{n: {"report": None} for n in planner.dependencies(step)}, **outputs}
        local = (queue.current.get() or {}).get("kind") == "local"
        payload = {"text": goal} if local else planner.resolve(step["input"], outputs)
        with tx(conn):
            conn.execute("UPDATE task_steps SET status='running',started_at=?,input_json=?,error=NULL "
                         "WHERE id=?", (int(time.time()), json.dumps(payload, ensure_ascii=False), row["id"]))
        if name in ("llm_task", "llm_verify"):
            return await asyncio.to_thread(_model_step, tid, row["id"], step, payload, goal)
        result = runner.RunResult(False, 4, {}, "无可用能力")
        for attempt in range(2 if step["on_fail"] == "retry" else 1):
            if attempt:
                await asyncio.sleep(1)
            for candidate in [name, *step["fallback"]]:
                cap = registry.get_active(conn, candidate)
                if not cap:
                    continue
                left = deadline - time.monotonic()
                if left <= 0 or core._cancel_requested(conn, tid):
                    return runner.RunResult(False, 2, {}, "任务已取消或超时", blocked=True)
                result = await asyncio.to_thread(runner.run_capability, cap, tid, row["id"], payload,
                                                 timeout_s=min(left, 900 if candidate == "deep_research" else 300))
                _check_output(candidate, result)
                if result.ok or result.blocked or result.pending_approval or cap["risk_level"] != "L0":
                    return result
        return result
    except ValueError as exc:
        return runner.RunResult(False, 4, {}, str(exc))
    except Exception as exc:
        return runner.RunResult(False, 2, {}, f"步骤执行异常（{type(exc).__name__}）")


def _record(conn, tid, step, row, result):
    status = "failed"
    if result.ok:
        status = "done"
    elif result.pending_approval:
        status = "pending"
    elif step["on_fail"] == "skip" and not result.blocked:
        status = "skipped"
    if result.output and not result.output_path:
        result.output_path = artifacts.write_result(tid, result.output)
    with tx(conn):
        conn.execute("UPDATE task_steps SET status=?,output_ref=?,error=?,finished_at=? WHERE id=?",
                     (status, result.output_path or None, result.error or None,
                      None if status == "pending" else int(time.time()), row["id"]))
        if status == "done":
            queue.checkpoint(conn, tid, step["seq"], result.output)
    cost = result.output.get("costs")
    if type(cost) in (float, int) and cost > 0:
        core._add_usage(conn, tid, usd=cost)
    return status


def _deliver(conn, tid, steps, results, replanned, reason=""):
    # 评审结论是质量证据，不能取代用户要的正文。
    content = [s for s in steps if s["seq"] in results and s["capability"] != "llm_verify"]
    if not content:
        return core._fail(conn, tid, reason or "没有可交付结果，请检查上游输出与执行条件")
    last = content[-1]
    value = results[last["seq"]]
    summary = next((value[k] for k in ("digest_markdown", "text", "summary", "result")
                    if isinstance(value.get(k), str) and value[k].strip()), None)
    if not summary:
        summary = core._deliver(last["capability"], value)
    rows = conn.execute("SELECT seq,status,output_ref,error FROM task_steps WHERE task_id=?", (tid,)).fetchall()
    ref = next(r["output_ref"] for r in rows if r["seq"] == last["seq"])
    skipped = [r["seq"] for r in rows if r["status"] == "skipped"]
    reviews = [{"step": s["seq"], "pass": results[s["seq"]].get("pass") is True}
               for s in steps if s["capability"] == "llm_verify" and type(results.get(s["seq"], {}).get("pass")) is bool]
    if value.get("missing"):
        reason = "部分仓库采集失败，比较范围已缩小"
    if last["capability"] == "llm_task" and not any(
            s["capability"] == "llm_verify" and any(n == last["seq"] for n, _ in planner.references(s["input"]))
            and results.get(s["seq"], {}).get("pass") is True for s in steps):
        reason = reason or "文本加工结果缺少通过的独立评审"
    core._set_status(conn, tid, tsm.VERIFYING)
    core._write_quality(conn, tid, {"type": "planned", "steps_total": len(steps),
                                   "reviews": reviews, "skipped": skipped, "replanned": replanned,
                                   "evidence_sources": len(value.get("sources") or []),
                                   "gate_reason": reason, "delivery_step": last["seq"]})
    core._finish(conn, tid, summary, ref, partial=reason)


async def run_plan(conn, task):
    tid, goal = task["id"], task["goal"]
    explicit = not queue.current.get() and goal.startswith(("规划执行：", "规划执行:"))
    if explicit:
        goal = goal[5:]
    pid = task["project_id"]
    # 只有实际挂在项目会话里的显式规划才可以读取笔记，不能凭用户传入的任务字段授权。
    project_plan = False
    if explicit and pid and core.provider.codex_test():
        thread = conn.execute("SELECT conversation_id FROM messages WHERE role='task' AND content=? LIMIT 1",
                              (str(tid),)).fetchone()
        if thread and projects.thread_project(conn, thread[0]) == pid:
            project_plan = True
            info = projects.context(pid)
            if info:
                goal += "\n\n" + info
    guard = queue.restricted.set(project_plan or bool(queue.current.get()))
    try:
        await _run_plan(conn, task, goal)
    finally:
        queue.restricted.reset(guard)


async def _run_plan(conn, task, goal):
    tid = task["id"]
    job = queue.current.get()
    remaining_time = min(1800, job["expires_at"] - time.time()) if job else 1800
    deadline = time.monotonic() + remaining_time
    if task["plan_json"]:
        steps = json.loads(task["plan_json"])
        if queue.restricted.get() and (not planner.validate_plan({"steps": steps}, conn)
                                        or not queue.allowed_steps(conn, steps)):
            return core._fail(conn, tid, "保存的计划无法通过当前工具限制，已停止")
    else:
        if task["intent"] == "repo_compare":
            try:
                plan = comparison_plan(core.repo_urls(goal))
            except ValueError as exc:
                return core._fail(conn, tid, str(exc))
            steps = planner.validate_plan({"steps": plan}, conn)
        else:
            if core.provider.codex_test():
                model = await asyncio.to_thread(core.provider.public_config)
                if not model["ready"]:
                    return core._fail(conn, tid, "无法生成计划。" + model["reason"])
            steps = await asyncio.to_thread(planner.make_plan, conn, goal, tid)
            if core._stop_requested(conn, tid):
                return
            if steps:
                steps = await asyncio.to_thread(planner.review_plan, conn, tid, goal, steps)
        if not steps:
            return core._fail(conn, tid, "未能生成有效计划，请检查模型配置、能力启用状态或简化目标")
        if queue.restricted.get() and not queue.allowed_steps(conn, steps):
            return core._fail(conn, tid, "计划包含未允许的工具，已停止")
        _save(conn, tid, steps, steps)
    if core._stop_requested(conn, tid, finishing=bool(job and job["finishing"])):
        return
    core._set_status(conn, tid, tsm.EXECUTING)
    rows = {r["seq"]: r for r in conn.execute("SELECT * FROM task_steps WHERE task_id=?", (tid,))}
    finished = {n for n, r in rows.items() if r["status"] in ("done", "skipped", "failed")}
    replanned = any(r["status"] == "failed" for r in rows.values())
    results, outputs = {}, {}
    for s in steps:
        n = s["seq"]
        if rows[n]["status"] == "done":
            try:
                results[n] = artifacts.read_result(rows[n]["output_ref"])
                queue.verify_checkpoint(n, results[n])
            except (ValueError, OSError, TypeError):
                return core._fail(conn, tid, f"步骤 {n} 的历史产物不可用，请核实后重新执行")
            outputs[n] = {s["output_key"]: results[n].get(s["output_key"], results[n])}

    remaining = {s["seq"]: s for s in steps if s["seq"] not in finished}
    if job and job["finishing"] and remaining:
        return core._fail(conn, tid, "检查点与任务计划不一致，已停止")
    while remaining:
        if core._stop_requested(conn, tid) or queue.pause_at_boundary(conn, tid):
            return
        if time.monotonic() >= deadline:
            return core._fail(conn, tid, "任务超过总时限（30 分钟）")
        ready = []
        for n, step in list(remaining.items()):
            if not finished.issuperset(planner.dependencies(step)):
                continue
            if step["run_if"] and not core._eval_run_if(step["run_if"], outputs):
                with tx(conn):
                    conn.execute("UPDATE task_steps SET status='skipped',error=?,finished_at=? WHERE id=?",
                                 ("执行条件不满足", int(time.time()), rows[n]["id"]))
                finished.add(n)
                del remaining[n]
            else:
                ready.append(step)
        if not remaining:
            break
        if not ready:
            return core._fail(conn, tid, "剩余步骤的依赖无法满足")
        batch = ready[:PARALLEL_CAP]
        if core.provider.codex_test():
            # 模型通道串行。每次推理入账后再调度下一次，本地工具仍可并行。
            models = [s for s in batch if s["capability"] in ("llm_task", "llm_verify")]
            batch = [s for s in batch if s not in models[1:]]
        runs = await asyncio.gather(*(
            _run_step(conn, tid, rows[s["seq"]], s, outputs, goal, deadline) for s in batch))
        errors, waiting = [], []
        # 先收齐整批结果，再决定是否挂起/重排，避免丢掉同批已经完成的产物。
        for step, result in zip(batch, runs):
            n = step["seq"]
            state = _record(conn, tid, step, rows[n], result)
            if state == "pending":
                waiting.append(result.error)
                continue
            if state == "failed":
                # 已失败步骤单独交给重规划器，不能同时出现在“尚未执行”的清单中。
                del remaining[n]
                errors.append((step, result))
                continue
            finished.add(n)
            del remaining[n]
            if state == "done":
                results[n] = result.output
                key = step["output_key"]
                outputs[n] = {key: result.output.get(key, result.output)}
        if core._stop_requested(conn, tid, finishing=not (remaining or errors or waiting)):
            return
        if errors:
            if job and not any(s["capability"] == "llm_verify" for s, _ in errors):
                return queue.on_failure(conn, tid, errors)
            step, result = errors[0]
            reason = f"步骤 {step['seq']} 失败：{result.error}"
            if any(r.blocked for _, r in errors) or waiting:
                return core._fail(conn, tid, reason)
            for failed, review in errors:
                if failed["capability"] == "llm_verify":
                    results[failed["seq"]] = review.output
                    return _deliver(conn, tid, steps, results, replanned, review.error)
            if (replanned or task["intent"] == "repo_compare" or any(
                    (registry.get_active(conn, s["capability"]) or {"risk_level": "L1"})["risk_level"]
                    != "L0" for s, _ in errors)):
                return core._fail(conn, tid, reason)
            done = [{"seq": n, "desc": rows[n]["step_desc"], "keys": list(out)} for n, out in outputs.items()]
            new = await asyncio.to_thread(planner.replan, conn, goal, done,
                                          {"seq": step["seq"], "error": result.error},
                                          list(remaining.values()), max(rows) + 1, tid)
            if not new:
                return core._fail(conn, tid, reason)
            with tx(conn):
                conn.execute("UPDATE task_steps SET status='skipped',error='已重规划',finished_at=? "
                             "WHERE task_id=? AND status='pending'", (int(time.time()), tid))
            replanned = True
            steps.extend(new)
            _save(conn, tid, steps, new)
            rows = {r["seq"]: r for r in conn.execute("SELECT * FROM task_steps WHERE task_id=?", (tid,))}
            remaining = {s["seq"]: s for s in new}
        elif waiting:
            return core._await_approval(conn, tid, "；".join(waiting))
    _deliver(conn, tid, steps, results, replanned)
