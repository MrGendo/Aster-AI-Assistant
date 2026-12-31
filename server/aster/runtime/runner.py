"""能力执行器。每次调用独占数据库连接、工作目录、进程组与审计记录。"""
import json
import os
import signal
import subprocess
import sys
import tempfile
import time
from pathlib import Path
from uuid import uuid4

from ..config import CAPABILITIES_DIR, DATA_DIR, SANDBOX_DIR, WORKER_PYTHON
from ..db import connect, tx
from ..gateway import core as gateway
from ..log import get_logger
from . import sandbox as tool_sandbox
from .artifacts import write_result

log = get_logger("runner")
MAX_OUTPUT = 4 * 1024 * 1024


class RunResult:
    def __init__(self, ok: bool, exit_code: int, output: dict, error: str = "", duration_ms: int = 0,
                 pending_approval: bool = False, output_path: str = "", blocked: bool = False):
        self.ok, self.exit_code, self.output, self.error = ok, exit_code, output, error
        self.duration_ms = duration_ms
        self.pending_approval = pending_approval
        self.output_path = output_path
        self.blocked = blocked  # 审批、暂停和取消不得进入自动重试或重规划


def _entry(entry: str) -> Path:
    root = CAPABILITIES_DIR
    if entry.startswith("_drafts/"):
        root = DATA_DIR / "drafts"
        entry = entry.removeprefix("_drafts/")
    path = (root / entry).resolve()
    if not path.is_relative_to(root.resolve()) or path.suffix != ".py" or not path.is_file():
        raise ValueError("能力入口无效或缺失，请检查安装")
    return path


def _stop_group(proc):
    # 即使组长先退出，也要终止同组内仍持有资源的后代。
    try:
        os.killpg(proc.pid, signal.SIGTERM)
        try:
            proc.wait(timeout=2)
        except subprocess.TimeoutExpired:
            pass
        os.killpg(proc.pid, signal.SIGKILL)
    except ProcessLookupError:
        pass
    proc.wait()


def _cancelled(conn, task_id):
    if task_id is None:
        return False
    row = conn.execute("SELECT cancel_requested, status FROM tasks WHERE id=?", (task_id,)).fetchone()
    return not row or row["cancel_requested"] or row["status"] == "cancelled"


def _invoke(conn, task_id, cmd, env, payload, timeout_s):
    # 文件承接输出，避免日志填满管道阻塞取消。只接受最后一个非空行上的 JSON 对象。
    with tempfile.TemporaryFile() as stdin, tempfile.TemporaryFile() as stdout:
        stdin.write(json.dumps(payload, ensure_ascii=False).encode())
        stdin.seek(0)
        deadline = time.monotonic() + timeout_s
        proc = subprocess.Popen(cmd, stdin=stdin, stdout=stdout, stderr=subprocess.DEVNULL,
                                cwd=env["ASTER_SANDBOX"], start_new_session=True, env=env)
        try:
            while proc.poll() is None:
                if _cancelled(conn, task_id):
                    return RunResult(False, -15, {}, "任务已取消", blocked=True)
                if time.monotonic() >= deadline:
                    return RunResult(False, -15, {}, "执行超时被终止")
                if os.fstat(stdout.fileno()).st_size > MAX_OUTPUT:
                    return RunResult(False, 3, {}, "能力输出超过 4 MiB")
                try:
                    proc.wait(timeout=0.2)
                except subprocess.TimeoutExpired:
                    continue
        finally:
            if proc.poll() is None:
                _stop_group(proc)
        stdout.seek(0)
        data = stdout.read(MAX_OUTPUT + 1)
        if len(data) > MAX_OUTPUT:
            return RunResult(False, 3, {}, "能力输出超过 4 MiB")
        try:
            output = json.loads(data.rstrip().rsplit(b"\n", 1)[-1])
        except (ValueError, UnicodeError):
            output = None
        if not isinstance(output, dict) or not output:
            return RunResult(False, proc.returncode, {},
                             f"能力未返回有效 JSON（退出码 {proc.returncode}），请检查依赖与输入")
        if proc.returncode or output.get("error"):
            return RunResult(False, proc.returncode, output,
                             str(output.get("error") or f"能力退出码 {proc.returncode}")[:500])
        return RunResult(True, 0, output)


def run_capability(cap_row, task_id, step_id, payload: dict, timeout_s: int = 300) -> RunResult:
    if not cap_row:
        return RunResult(False, 4, {}, "能力未启用")
    conn = connect()
    try:
        return _run_with_conn(conn, cap_row, task_id, step_id, payload, timeout_s)
    finally:
        conn.close()


def _run_with_conn(conn, cap_row, task_id, step_id, payload, timeout_s):
    from ..providers import router as provider
    from . import registry
    from .environment import public_git_env, worker_env

    name, risk, entry = cap_row["name"], cap_row["risk_level"], cap_row["entry"]
    if _cancelled(conn, task_id):
        return RunResult(False, -15, {}, "任务已取消", blocked=True)
    trusted = cap_row["source"] == "builtin" and entry == f"{name}/run.py"
    strict = tool_sandbox.enabled()
    if strict and (not trusted or name not in tool_sandbox.ALLOWED):
        return RunResult(False, 4, {}, "严格工具沙箱只支持内置文本统计和本地日报整理", blocked=True)
    if provider.codex_test() and (not trusted or registry.unavailable_in_test(name)):
        return RunResult(False, 4, {}, f"Codex 测试模式未开放 {name}，未启动扩展或外部模型", blocked=True)
    try:
        script = _entry(entry)
        if strict and script != CAPABILITIES_DIR.resolve() / name / "run.py":
            return RunResult(False, 4, {}, "严格工具沙箱拒绝重定向的能力入口", blocked=True)
        version = gateway.digest(script.read_text(encoding="utf-8"))
        draft = entry.startswith("_drafts/")
        if draft:
            expected = json.loads(cap_row["descriptor_json"]).get("script_digest")
            if expected and expected != version:
                return RunResult(False, 4, {}, "适配代码与已测试版本不符，请重新审阅", blocked=True)
        fingerprint = gateway.digest([step_id, entry, cap_row["version"], payload, version])
    except (ValueError, OSError) as exc:
        return RunResult(False, 4, {}, str(exc), blocked=strict)
    reason = f"运行 {name}（{risk}），请核对本次输入和资源消耗。"
    verdict, call_id = gateway.authorize(conn, name, risk, task_id, fingerprint, reason)
    if verdict != "allowed":
        error = {"paused": "系统已暂停，请先在设置中恢复",
                 "pending": f"能力 {name}（{risk}）等待确认",
                 "denied": f"能力 {name} 的执行已被拒绝或审批超时"}[verdict]
        return RunResult(False, 0, {}, error, pending_approval=verdict == "pending", blocked=True)

    started = time.monotonic()
    with tx(conn):
        run_id = conn.execute(
            "INSERT INTO runs(task_id,step_id,capability_id,started_at) VALUES(?,?,?,?)",
            (task_id, step_id, cap_row["id"], int(time.time()))).lastrowid
        conn.execute("UPDATE tool_calls SET run_id=?,status='running' WHERE id=?", (run_id, call_id))
        conn.execute("UPDATE task_steps SET capability_id=? WHERE id=?", (cap_row["id"], step_id))

    try:
        if strict:
            # 白名单工具只通过标准输出交付。jieba 每次可能产生近 9 MiB 词典缓存，
            # 工具退出即可回收临时目录，检查点和审计另存于 runs 及主库。
            with tempfile.TemporaryDirectory(prefix=f"t{task_id or 'adhoc'}_", dir=SANDBOX_DIR) as work:
                cmd, env = tool_sandbox.prepare(name, script, Path(work))
                result = _invoke(conn, task_id, cmd, env, payload, timeout_s)
        else:
            sandbox = SANDBOX_DIR / f"t{task_id or 'adhoc'}_{uuid4().hex}"
            sandbox.mkdir(parents=True, mode=0o700)
            dedicated = CAPABILITIES_DIR.parent / ".venvs" / name / "bin/python"
            default = dedicated if trusted and dedicated.is_file() else WORKER_PYTHON
            py = os.environ.get(f"ASTER_WORKER_PYTHON_{name.upper()}", str(default)) if not draft else str(default)
            if provider.codex_test():
                py = sys.executable
            env = public_git_env(sandbox) if trusted and name == "repo_analysis" else worker_env(
                name, sandbox, draft=not trusted)
            cmd = [py, str(script)]
            result = _invoke(conn, task_id, cmd, env, payload, timeout_s)
        if result.output:
            result.output_path = write_result(task_id, result.output)
    except tool_sandbox.SandboxError as exc:
        result = RunResult(False, 4, {}, str(exc), blocked=True)
    except FileNotFoundError:
        result = RunResult(False, 2, {}, "严格工具沙箱启动失败，请检查系统支持" if strict else
                           f"能力 {name} 启动失败，请检查 Python 解释器和安装路径", blocked=strict)
    except RuntimeError:
        result = RunResult(False, 2, {}, f"能力 {name} 未就绪，请检查模型配置与扩展依赖")
    except (OSError, ValueError) as exc:
        result = RunResult(False, 2, {}, f"能力 {name} 运行失败（{type(exc).__name__}），请检查配置和依赖",
                           blocked=strict)
    result.duration_ms = int((time.monotonic() - started) * 1000)
    now = int(time.time())
    state = "success" if result.ok else "cancelled" if result.blocked else "failed"
    with tx(conn):
        conn.execute(
            "UPDATE runs SET exit_code=?,duration_ms=?,output_path=?,error=?,finished_at=? WHERE id=?",
            (result.exit_code, result.duration_ms, result.output_path or None, result.error or None, now, run_id))
        conn.execute("UPDATE tool_calls SET status=?,finished_at=? WHERE id=?", (state, now, call_id))
        if state != "cancelled":
            conn.execute(
                "INSERT INTO capability_stats(capability_id,calls,ok,avg_ms,updated_at) "
                "VALUES(?,?,?,?,?) ON CONFLICT(capability_id) DO UPDATE SET "
                "calls=calls+1, ok=ok+excluded.ok, "
                "avg_ms=CAST((avg_ms*calls+excluded.avg_ms)/(calls+1) AS INTEGER), "
                "updated_at=excluded.updated_at",
                (cap_row["id"], 1, int(result.ok), result.duration_ms, now))
    log.info("能力 %s 状态=%s 用时=%sms", name, state, result.duration_ms)
    return result
