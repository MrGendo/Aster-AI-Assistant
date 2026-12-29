# 能力运行时：worker 子进程隔离执行
# 协议：JSON 进 stdin → JSON 出 stdout，退出码表达结果类别；进程组终止防孤儿（Phase 0 PoC-2 治理模式）
import json
import os
import signal
import subprocess
import time
import uuid

from ..config import CAPABILITIES_DIR, DATA_DIR, RUNS_DIR, SANDBOX_DIR, WORKER_PYTHON
from ..db import connect, tx
from ..gateway import core as gateway
from ..log import get_logger
from .environment import public_git_env, worker_env

log = get_logger("runner")

# worker 退出码约定（与 capabilities/*/run.py 保持一致）
EXIT_OK = 0
EXIT_INVALID_INPUT = 4
EXIT_TOO_LARGE = 3
EXIT_FAILED = 2


class RunResult:
    def __init__(self, ok: bool, exit_code: int, output: dict, error: str = "", duration_ms: int = 0,
                 pending_approval: bool = False, output_path: str = ""):
        self.ok, self.exit_code, self.output, self.error = ok, exit_code, output, error
        self.duration_ms = duration_ms
        self.pending_approval = pending_approval  # 网关挂起：任务应转等待用户而非失败
        self.output_path = output_path  # 结果落盘路径：任务 result_ref 用（详情页可展开）


def run_capability(
    cap_row,
    task_id: int | None,
    step_id: int | None,
    payload: dict,
    timeout_s: int = 300,
) -> RunResult:
    """执行一个能力。**内部自开/自关 sqlite 连接**（并行安全的前提：跨线程共享
    一条连接会在并发写下互相踩），执行前过网关，结果与审计落库。
    返回 RunResult；被网关拦下时 ok=False 且 error 给出可直接展示给用户的原因。
    """
    conn = connect()
    try:
        return _run_with_conn(conn, cap_row, task_id, step_id, payload, timeout_s)
    finally:
        conn.close()


def cancelled(conn, task_id: int | None) -> bool:
    if task_id is None:
        return False
    row = conn.execute("SELECT cancel_requested, status FROM tasks WHERE id=?", (task_id,)).fetchone()
    return not row or bool(row["cancel_requested"]) or row["status"] == "cancelled"


def _stop(proc) -> None:
    # 即使父进程先退出，孙进程仍可能持有管道，超时后需要终止整个进程组。
    for sig in (signal.SIGTERM, signal.SIGKILL):
        try:
            os.killpg(proc.pid, sig)
        except ProcessLookupError:
            break
        try:
            proc.communicate(timeout=2)
            break
        except subprocess.TimeoutExpired:
            continue
    proc.wait()


def _invoke(conn, task_id, script, py, env, sandbox, payload, timeout_s):
    deadline = time.monotonic() + timeout_s
    data = json.dumps(payload, ensure_ascii=False)
    with subprocess.Popen(
        [py, str(script)], stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
        cwd=sandbox, env=env, text=True, encoding="utf-8", errors="replace", start_new_session=True,
    ) as proc:
        try:
            while True:
                remaining = deadline - time.monotonic()
                if remaining <= 0 or cancelled(conn, task_id):
                    _stop(proc)
                    return -1, {}, "执行超时，进程已终止" if remaining <= 0 else "已取消"
                try:
                    stdout, _ = proc.communicate(data, timeout=min(0.25, remaining))
                    break
                except subprocess.TimeoutExpired:
                    # communicate 会保留已发送的进度和接收缓冲区，不能重发输入。
                    data = None
        except BaseException:
            _stop(proc)
            raise

    # 工人可以先打印日志，但末行必须是非空对象，不能误收前面的进度日志。
    try:
        output = json.loads(stdout.rstrip().rsplit("\n", 1)[-1])
        if not isinstance(output, dict) or not output:
            raise ValueError
    except ValueError:
        return proc.returncode, {}, f"工人未返回有效 JSON，请检查依赖与输入（退出码 {proc.returncode}）"
    error = ""
    # 部分适配器会返回结构化错误并正常退出。退出码不能覆盖业务失败。
    if proc.returncode != EXIT_OK or output.get("error"):
        error = str(output.get("error") or f"工人执行失败（退出码 {proc.returncode}）")[:500]
    return proc.returncode, output, error


def _run_with_conn(conn, cap_row, task_id, step_id, payload, timeout_s):
    name, risk, entry = cap_row["name"], cap_row["risk_level"], cap_row["entry"]
    if cancelled(conn, task_id):
        return RunResult(False, -1, {}, "已取消")
    draft = entry.startswith("_drafts/")
    root = DATA_DIR / "drafts" if draft else CAPABILITIES_DIR
    script = (root / entry.removeprefix("_drafts/")).resolve()
    if not script.is_relative_to(root.resolve()) or not script.is_file():
        return RunResult(False, EXIT_FAILED, {}, f"能力 {name} 的入口不可用，请检查安装")
    # 只给真实内置脚本注入相应模型配置，不能仅凭生成能力的名字判断。
    trusted = not draft and entry == f"{name}/run.py" and cap_row["source"] == "builtin"
    script_digest = gateway.fingerprint(script.read_text(encoding="utf-8"))
    expected = None
    if draft:
        expected = json.loads(cap_row["descriptor_json"]).get("script_digest")
        if expected and expected != script_digest:
            return RunResult(False, 2, {}, "已验证的适配器发生变更，请重新审核")
    digest = gateway.fingerprint([step_id, entry, cap_row["version"], payload, script_digest])
    reason = f"执行 {name}（{risk}），请先核对步骤输入"
    if step_id:
        with tx(conn):
            conn.execute("UPDATE task_steps SET capability_id=? WHERE id=? AND task_id=?",
                         (cap_row["id"], step_id, task_id))
        reason += f"（步骤 ID {step_id}，摘要 {digest[:12]}）"
    if name == "deep_research":
        reason += "。将联网检索并产生模型费用"
    if draft:
        reason += "。将以当前用户身份运行生成的 Python 代码"
    verdict, call_id = gateway.authorize(conn, name, risk, task_id, digest, reason)
    if verdict != "allowed":
        error = {"paused": "系统处于暂停状态，请恢复后重试", "pending": "等待确认后继续",
                 "denied": "执行被拒绝或审批超时"}[verdict]
        return RunResult(False, 0, {}, f"{name}：{error}", pending_approval=verdict == "pending")

    started = time.monotonic()
    with tx(conn):
        run_id = conn.execute(
            "INSERT INTO runs(task_id, step_id, capability_id, started_at) VALUES(?,?,?,?)",
            (task_id, step_id, cap_row["id"], int(time.time())),
        ).lastrowid
        conn.execute("UPDATE tool_calls SET run_id=?, status='running' WHERE id=?", (run_id, call_id))

    stamp = f"t{task_id or 'adhoc'}_{run_id}_{uuid.uuid4().hex[:10]}"
    sandbox, out_dir = SANDBOX_DIR / stamp, RUNS_DIR / stamp
    output_path = ""
    code, output, error = EXIT_FAILED, {}, ""
    try:
        sandbox.mkdir(parents=True)
        out_dir.mkdir(parents=True)
        if trusted and name == "repo_analysis":
            env = public_git_env(sandbox)
        else:
            env = worker_env(sandbox, name if trusted else "")
        venv = script.parent / "venv/bin/python"
        py = str(venv) if draft and expected and venv.is_file() else WORKER_PYTHON
        if trusted:
            dedicated = CAPABILITIES_DIR.parent / ".venvs" / name / "bin" / "python"
            py = os.getenv(f"ASTER_WORKER_PYTHON_{name.upper()}",
                           str(dedicated if dedicated.is_file() else WORKER_PYTHON))
        code, output, error = _invoke(conn, task_id, script, py, env, sandbox, payload, timeout_s)
        if output:
            path = out_dir / "result.json"
            path.write_text(json.dumps(output, ensure_ascii=False, indent=2), encoding="utf-8")
            output_path = str(path)
    except ValueError:
        error = "请先配置模型环境变量，重启服务后重试"
    except OSError as exc:
        error = f"工人启动或写入失败（{type(exc).__name__}），请检查解释器及目录"
    except Exception as exc:
        error = f"工人异常（{type(exc).__name__}）"

    duration_ms = int((time.monotonic() - started) * 1000)
    ok = code == EXIT_OK and not error and bool(output)
    now = int(time.time())
    with tx(conn):
        conn.execute(
            "UPDATE runs SET exit_code=?, duration_ms=?, output_path=?, error=?, finished_at=? WHERE id=?",
            (code, duration_ms, output_path or None, error or None, now, run_id),
        )
        conn.execute("UPDATE tool_calls SET status=?, finished_at=? WHERE id=?",
                     ("success" if ok else "cancelled" if cancelled(conn, task_id) else "failed",
                      now, call_id))
        conn.execute(
            "INSERT INTO capability_stats(capability_id, calls, ok, avg_ms, updated_at) "
            "VALUES(?,?,?,?,?) ON CONFLICT(capability_id) DO UPDATE SET "
            "calls=calls+1, ok=ok+excluded.ok, "
            "avg_ms=CAST((avg_ms*calls+excluded.avg_ms)/(calls+1) AS INTEGER), "
            "updated_at=excluded.updated_at",
            (cap_row["id"], 1, int(ok), duration_ms, now),
        )
    log.info("能力 %s 结束 ok=%s duration=%sms", name, ok, duration_ms)
    return RunResult(ok, code, output, error, duration_ms, output_path=output_path)
