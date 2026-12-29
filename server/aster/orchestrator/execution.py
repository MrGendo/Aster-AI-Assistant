"""执行受限计划。输入、条件和依赖来自同一份已验证的计划。"""
import asyncio
import json
import time

from .. import tsm
from ..config import RUNS_DIR
from ..db import connect, tx
from ..runtime import registry, runner
from ..runtime.artifacts import artifact_path
from . import core, planner

PARALLEL_CAP = 3


def comparison_plan(goal):
    urls = list(dict.fromkeys(url.rstrip("/") for url in core.GITHUB_RE.findall(goal)))
    if not 2 <= len(urls) <= 4:
        raise ValueError("一次请提供 2 至 4 个不同的 GitHub 仓库")
    steps, repos = [], []
    for i, url in enumerate(urls, 1):
        steps.append({"seq": i, "desc": "分析 " + url.split("github.com/")[-1],
                      "capability": "repo_analysis", "input": {"repo_url": url}, "output_key": "report"})
        repos.append({"url": url, "report": "$%d.report" % i})
    steps.append({"seq": len(urls) + 1, "desc": "对照证据并汇总接入建议",
                  "capability": "repo_compare", "input": {"repos": repos}, "output_key": "summary"})
    return steps


def _save_plan(conn, tid, steps, additions):
    with tx(conn):
        conn.execute("UPDATE tasks SET plan_json=?,updated_at=? WHERE id=?",
                     (json.dumps(steps, ensure_ascii=False), int(time.time()), tid))
        for step in additions:
            deps = sorted({n for n, _ in planner.references(step)})
            conn.execute(
                "INSERT INTO task_steps(task_id,seq,step_desc,status,output_key,depends_on,input_json) "
                "VALUES(?,?,?,'pending',?,?,?)",
                (tid, step["seq"], f"{step.get('desc', '')}［能力 {step['capability']}］",
                 step["output_key"], json.dumps(deps), json.dumps(step["input"], ensure_ascii=False)))


def _store_output(tid, step_id, result):
    # 模型步骤没有工人文件，保留完整 JSON，避免从截断的展示文本恢复上下文。
    if result.output_path:
        return result.output_path
    path = RUNS_DIR / f"t{tid}_step{step_id}.json"
    path.write_text(json.dumps(result.output, ensure_ascii=False), encoding="utf-8")
    return str(path)


def _model_step(tid, goal, step, payload):
    # 每个并行模型调用独立记账，不能共用执行器的连接和事务。
    conn = connect()
    try:
        if step["capability"] == "llm_verify":
            return core._llm_verify(conn, tid, step["verify"], goal, payload)
        return core._llm_task(conn, tid, payload)
    finally:
        conn.close()


async def _run(conn, tid, goal, step, step_id, outputs, deadline):
    try:
        payload = planner.resolve(step["input"], outputs)
    except ValueError as exc:
        return runner.RunResult(False, 4, {}, str(exc))
    with tx(conn):
        conn.execute("UPDATE task_steps SET status='running',input_json=?,started_at=?,error=NULL "
                     "WHERE id=?", (json.dumps(payload, ensure_ascii=False), int(time.time()), step_id))
    name = step["capability"]
    if name == "llm_verify":
        return await asyncio.to_thread(_model_step, tid, goal, step, payload)
    result = runner.RunResult(False, 2, {}, "能力不可用或已停用")
    for attempt in range(2 if step["on_fail"] == "retry" else 1):
        if attempt:
            await asyncio.sleep(1)
        for candidate in [name, *step.get("fallback", [])]:
            core._checkpoint(conn, tid)
            cap = registry.get_active(conn, candidate)
            if not cap:
                continue
            if time.monotonic() >= deadline or core._budget_exceeded(conn, tid):
                return runner.RunResult(False, 2, {}, "任务已达时限或预算上限")
            if candidate == "llm_task":
                return await asyncio.to_thread(_model_step, tid, goal, step, payload)
            result = await asyncio.to_thread(
                runner.run_capability, cap, tid, step_id, payload,
                timeout_s=min(900 if candidate == "deep_research" else 300, deadline - time.monotonic()))
            if result.ok:
                intent = next((k for k, v in core.TEMPLATES.items() if v == candidate), candidate)
                if not core._verify(intent, result.output):
                    return runner.RunResult(False, 2, {}, f"{candidate} 未通过结构校验")
            # 审批、拒绝和有副作用的调用不应被重试或接管绕开。
            if result.ok or result.pending_approval or cap["risk_level"] != "L0":
                return result
    return result


def _expose(step, result):
    key = step["output_key"]
    return {key: result.get(key, result)}


def _deliver(conn, tid, steps, raw, paths, statuses, issue=""):
    core._set_status(conn, tid, tsm.VERIFYING)
    deliverables = [s for s in steps if s["seq"] in raw and s["capability"] != "llm_verify"]
    if not deliverables:
        return core._fail(conn, tid, issue or "计划结束，所有产出步骤均被跳过")
    last = deliverables[-1]
    seq = last["seq"]
    output = raw[seq]
    summary = next((output.get(k) for k in ("digest_markdown", "text", "summary", "result")
                    if isinstance(output.get(k), str) and output[k].strip()), None)
    if not summary:
        intent = next((k for k, v in core.TEMPLATES.items() if v == last["capability"]), None)
        summary = core._deliver(intent, output) if intent else json.dumps(output, ensure_ascii=False)[:2000]
    reviews = [{"step": s["seq"], "pass": raw.get(s["seq"], {}).get("pass") is True}
               for s in steps if s["capability"] == "llm_verify"
               and statuses[s["seq"]] in ("done", "failed")]
    if last["capability"] == "llm_task" and not any(
        s["capability"] == "llm_verify" and any(n == seq for n, _ in planner.input_references(s))
        and raw.get(s["seq"], {}).get("pass") is True for s in steps
    ):
        issue = issue or "生成结果未通过独立评审，请人工核验"
    core._write_quality(conn, tid, {
        "type": "planned", "steps_total": len(steps), "reviews": reviews,
        "skipped": [n for n, status in statuses.items() if status == "skipped"],
        "replanned": any(statuses[s["seq"]] == "failed" and s["capability"] != "llm_verify"
                         for s in steps), "gate_reason": issue,
        "evidence_sources": len(output.get("sources") or []),
    })
    if issue:
        summary += "\n\n待核验：" + issue
    core._finish(conn, tid, summary, paths[seq], partial=bool(issue))


async def execute_plan(conn, task):
    tid = task["id"]
    goal = task["goal"].removeprefix("规划执行：").removeprefix("规划执行:").strip()
    if task["plan_json"]:
        steps = json.loads(task["plan_json"])
    else:
        if task["intent"] == "compare":
            steps = planner.validate_plan({"steps": comparison_plan(goal)}, conn)
        else:
            if not core.provider.available():
                return core._fail(conn, tid, "多步规划需要模型，请配置后重试。仓库对比可直接输入两个链接")
            steps = await asyncio.to_thread(planner.make_plan, conn, goal, tid)
            core._checkpoint(conn, tid)
            if steps and not core._budget_exceeded(conn, tid):
                steps = await asyncio.to_thread(planner.review_plan, conn, tid, goal, steps)
        if not steps:
            return core._fail(conn, tid, "无法生成有效计划，请检查已启用的能力并明确目标后重试")
        _save_plan(conn, tid, steps, steps)
    core._set_status(conn, tid, tsm.EXECUTING)
    rows = {r["seq"]: r for r in conn.execute("SELECT * FROM task_steps WHERE task_id=?", (tid,))}
    statuses = {n: r["status"] for n, r in rows.items()}
    raw, paths, outputs = {}, {}, {}
    for step in steps:
        n = step["seq"]
        if statuses[n] == "done":
            path = artifact_path(rows[n]["output_ref"])
            if not path:
                return core._fail(conn, tid, f"步骤 {n} 的记录不完整，无法安全续跑")
            paths[n] = str(path)
            raw[n] = json.loads(path.read_text(encoding="utf-8"))
            outputs[n] = _expose(step, raw[n])
    replanned = "failed" in statuses.values()
    deadline = time.monotonic() + 1800
    while "pending" in statuses.values():
        core._checkpoint(conn, tid)
        if time.monotonic() >= deadline:
            return core._fail(conn, tid, "计划超过 30 分钟时限")
        if over := core._budget_exceeded(conn, tid):
            return core._fail(conn, tid, over)
        ready = []
        for step in steps:
            n = step["seq"]
            if statuses[n] != "pending" or any(statuses[dep] not in ("done", "skipped")
                                               for dep, _ in planner.references(step)):
                continue
            if step.get("run_if") and not core._eval_run_if(step["run_if"], outputs):
                statuses[n] = "skipped"
                with tx(conn):
                    conn.execute("UPDATE task_steps SET status='skipped',error=?,finished_at=? WHERE id=?",
                                 ("条件不满足：" + step["run_if"], int(time.time()), rows[n]["id"]))
            else:
                ready.append(step)
        if not ready:
            if "pending" in statuses.values():
                return core._fail(conn, tid, "计划依赖无法满足")
            break
        batch = ready[:PARALLEL_CAP]
        results = await asyncio.gather(*(
            _run(conn, tid, goal, s, rows[s["seq"]]["id"], outputs, deadline) for s in batch
        ), return_exceptions=True)
        core._checkpoint(conn, tid)
        failed, waiting, review_error = [], [], ""
        # 必须收齐同批所有结果后才能决定是否挂起或重规划。
        for step, result in zip(batch, results):
            n = step["seq"]
            if isinstance(result, BaseException):
                result = runner.RunResult(False, 2, {}, f"步骤异常（{type(result).__name__}）")
            if result.ok:
                statuses[n] = "done"
                raw[n] = result.output
                outputs[n] = _expose(step, result.output)
                paths[n] = _store_output(tid, rows[n]["id"], result)
                if isinstance(result.output.get("costs"), (int, float)):
                    core._add_usage(conn, tid, usd=float(result.output["costs"]))
            elif result.pending_approval:
                waiting.append(result.error)
                statuses[n] = "pending"
            elif step["on_fail"] == "skip":
                statuses[n] = "skipped"
            else:
                statuses[n] = "failed"
                failed.append((step, result.error or "步骤无有效输出"))
                if step["capability"] == "llm_verify":
                    review_error = result.error or "评审未通过"
            with tx(conn):
                conn.execute("UPDATE task_steps SET status=?,output_ref=?,error=?,finished_at=? WHERE id=?",
                             (statuses[n], paths.get(n), result.error or None,
                              None if result.pending_approval else int(time.time()), rows[n]["id"]))
        if review_error:
            with tx(conn):
                core.gateway.invalidate(conn, tid)
            return _deliver(conn, tid, steps, raw, paths, statuses, review_error)
        if not failed:
            if waiting:
                return core.wait_for_approval(conn, tid, "、".join(waiting))
            continue
        step, reason = failed[0]
        if (replanned or waiting or task["intent"] == "compare" or core._budget_exceeded(conn, tid)
                or any((registry.get_active(conn, s["capability"]) or {"risk_level": "L1"})["risk_level"]
                       != "L0" for s, _ in failed)):
            return core._fail(conn, tid, f"步骤 {step['seq']} 失败：{reason}")
        done = [{"seq": s["seq"], "desc": s.get("desc", ""), "keys": list(outputs[s["seq"]])}
                for s in steps if s["seq"] in outputs]
        rest = [s for s in steps if statuses[s["seq"]] == "pending"]
        more = await asyncio.to_thread(
            planner.replan, conn, goal, done,
            {"seq": step["seq"], "desc": step.get("desc", ""), "error": reason},
            rest, max(rows) + 1, tid)
        if not more:
            return core._fail(conn, tid, f"步骤 {step['seq']} 失败：{reason}")
        with tx(conn):
            conn.execute("UPDATE task_steps SET status='skipped',error='被新计划替代',finished_at=? "
                         "WHERE task_id=? AND status='pending'", (int(time.time()), tid))
        steps.extend(more)
        _save_plan(conn, tid, steps, more)
        rows = {r["seq"]: r for r in conn.execute("SELECT * FROM task_steps WHERE task_id=?", (tid,))}
        statuses = {n: r["status"] for n, r in rows.items()}
        replanned = True
    _deliver(conn, tid, steps, raw, paths, statuses)
