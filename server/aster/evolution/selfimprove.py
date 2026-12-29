"""平台自改默认关闭。启用后分两次确认，分别授权实现与应用已测试的提交。"""
import asyncio
import json
import os
import subprocess
import sys
import time
from pathlib import Path

from .. import tsm
from ..config import DATA_DIR, LOG_DIR, ROOT
from ..db import tx
from ..gateway import core as gateway
from ..providers import router as provider
from ..runtime.environment import command_env, worker_env

STAGES = ["分析需求", "审批实现并创建独立工作树", "生成代码", "测试和前端构建", "审批提交", "合并与重启"]


def _restart_env():
    # 重启只恢复 Aster 用到的配置。构建和 Git 命令还会在脚本中单独清空环境。
    env = command_env("HOME", "GH_TOKEN", "GITHUB_TOKEN", "GH_CONFIG_DIR", "XDG_CONFIG_HOME",
                      "ANTHROPIC_API_KEY", "ANTHROPIC_AUTH_TOKEN", "ANTHROPIC_BASE_URL",
                      "ASTER_MODEL", "ASTER_MODEL_DISABLED", "ASTER_PORT", "ASTER_USE_CLAUDE_SETTINGS",
                      "ASTER_ENABLE_AUTO_INSTALL", "ASTER_ENABLE_SELF_IMPROVE", "ASTER_WORKER_PYTHON",
                      *(key for key in os.environ if key.startswith("ASTER_WORKER_PYTHON_")))
    return {**env, "ASTER_DATA_DIR": str(DATA_DIR), "ASTER_SERVER_PYTHON": sys.executable}


def ensure_steps(conn, task_id):
    if conn.execute("SELECT 1 FROM task_steps WHERE task_id=?", (task_id,)).fetchone():
        return
    with tx(conn):
        conn.executemany("INSERT INTO task_steps(task_id,seq,step_desc) VALUES(?,?,?)",
                         [(task_id, i, name) for i, name in enumerate(STAGES, 1)])


async def run(conn, task_id, message):
    from ..orchestrator import core as orch

    if os.getenv("ASTER_ENABLE_SELF_IMPROVE") != "1":
        return orch._fail(conn, task_id, "平台自改默认关闭，未修改代码")
    branch = f"evolve/self-{task_id}"
    base_dir = DATA_DIR / "self_improve" / str(task_id)
    tree = base_dir / "worktree"
    base_dir.mkdir(parents=True, exist_ok=True)
    env = worker_env(base_dir)
    env["ASTER_MODEL_DISABLED"] = "1"
    ctx = json.loads(conn.execute("SELECT plan_json FROM tasks WHERE id=?", (task_id,)).fetchone()[0] or "{}")
    if ctx and ctx.get("workflow") != 2:
        return orch._fail(conn, task_id, "旧版自改任务不能沿用审批，请新建任务")

    async def command(*args, cwd=tree, timeout=120, cli=False):
        orch._checkpoint(conn, task_id)
        if gateway.is_paused(conn):
            raise ValueError("系统已暂停")
        # 仅受信任的编码工具使用本机登录目录，测试与构建不继承宿主凭证。
        child_env = {**env, "HOME": str(Path.home())} if cli else env
        proc = await asyncio.to_thread(subprocess.run, args, cwd=cwd, env=child_env, text=True,
                                       capture_output=True, timeout=timeout, check=True)
        return proc.stdout.strip()

    async def check_main():
        if (await command("git", "branch", "--show-current", cwd=ROOT) != "main"
                or await command("git", "status", "--porcelain", cwd=ROOT)):
            raise ValueError("主工作区需处于干净的 main 分支，未切换分支或清理改动")
        return await command("git", "rev-parse", "HEAD", cwd=ROOT)

    orch._set_status(conn, task_id, tsm.EXECUTING)
    for seq, name in enumerate(STAGES, 1):
        orch._checkpoint(conn, task_id)
        row = conn.execute("SELECT * FROM task_steps WHERE task_id=? AND seq=?", (task_id, seq)).fetchone()
        if row["status"] == "done":
            continue
        with tx(conn):
            conn.execute("UPDATE task_steps SET status='running',started_at=? WHERE id=?",
                         (int(time.time()), row["id"]))
        call_id = None
        try:
            if seq == 1:
                spec = await asyncio.to_thread(provider.chat, [{"role": "user", "content": message}],
                                               system="用中文简述实现方案与可验证的验收标准。", max_tokens=500)
                ctx = {"workflow": 2, "spec": spec}
                output = spec
            if seq in (2, 5):
                base = await check_main()
                if seq == 2:
                    ctx["base"] = base
                    reason = ("将在新工作树调用 Claude 编码并运行生成代码的测试和构建，可能产生费用。"
                              "以本机用户身份执行，无系统级隔离。请核验需求和方案。")
                else:
                    if base != ctx["base"] or await command("git", "rev-parse", "HEAD") != ctx["head"]:
                        raise ValueError("主分支或测试提交已变化，请重新验证")
                    reason = (f"请先核对 git diff {base} {ctx['head']}。测试和构建已通过，"
                              f"批准后将合并 {branch} 并重启当前服务。")
                verdict, call_id = gateway.authorize(conn, f"self_improve:{seq}", "L2", task_id,
                                                      gateway.fingerprint([message, ctx]), reason)
                if verdict == "pending":
                    with tx(conn):
                        conn.execute("UPDATE task_steps SET status='pending' WHERE id=?", (row["id"],))
                    return orch.wait_for_approval(conn, task_id, reason)
                if verdict != "allowed":
                    raise ValueError("自改审批未通过或系统暂停")
                if seq == 2:
                    await command("git", "worktree", "add", "-b", branch, str(tree), base, cwd=ROOT)
                output = reason
            elif seq == 3:
                prompt = (f"需求：{message}\n方案：{ctx['spec']}\n只编辑本工作树中的业务代码，"
                          "不操作 Git，不读取凭证或用户数据，不修改测试和安全策略。")
                await command("claude", "-p", prompt, "--tools", "Read,Edit,Write,Glob,Grep",
                              "--permission-mode", "acceptEdits", timeout=1200, cli=True)
                await command("git", "add", "--", "server/aster", "web/src", "capabilities")
                await command("git", "-c", "user.name=Aster", "-c", "user.email=aster@local",
                              "commit", "-m", f"平台改进 #{task_id}")
                output = await command("git", "rev-parse", "HEAD")
                ctx["head"] = output
            elif seq == 4:
                env.update(PYTHONPATH=str(tree / "server"), ASTER_DATA_DIR=str(base_dir / "test-data"))
                await command(sys.executable, "-m", "pytest", "server/tests", "-q", timeout=600)
                await command("pnpm", "install", "--offline", "--frozen-lockfile", "--ignore-scripts",
                              cwd=tree / "web", timeout=300)
                await command("pnpm", "build", cwd=tree / "web", timeout=300)
                if await command("git", "status", "--porcelain"):
                    raise ValueError("工作树有未提交变更，停止应用")
                output = "测试与构建通过\n" + await command("git", "diff", "--stat", ctx["base"], ctx["head"])
            elif seq == 6:
                if await check_main() != ctx["base"] or not ctx.get("approved"):
                    raise ValueError("审批后主分支发生变化，未合并")
                if conn.execute("SELECT 1 FROM tasks WHERE id!=? AND status IN "
                                "('pending','executing','planning','verifying')", (task_id,)).fetchone():
                    raise ValueError("还有其他任务运行，暂不重启")
                await command("git", "-c", "user.name=Aster", "-c", "user.email=aster@local", "merge",
                              "--no-ff", "--no-edit", ctx["head"], cwd=ROOT)
                merge = await command("git", "rev-parse", "HEAD", cwd=ROOT)
                with (LOG_DIR / f"selfapply-{task_id}.log").open("a") as log:
                    subprocess.Popen(["bash", str(ROOT / "tools/selfapply.sh"), str(task_id),
                                      str(os.getpid()), merge], cwd=ROOT, start_new_session=True,
                                     env=_restart_env(), stdout=log,
                                     stderr=subprocess.STDOUT)
                output = "已提交给重启脚本，等待健康检查"
            if seq == 5:
                ctx["approved"] = True
            with tx(conn):
                conn.execute("UPDATE tasks SET plan_json=? WHERE id=?",
                             (json.dumps(ctx, ensure_ascii=False), task_id))
                conn.execute("UPDATE task_steps SET status='done',output_ref=?,finished_at=? WHERE id=?",
                             (output[:2000], int(time.time()), row["id"]))
                if call_id:
                    conn.execute("UPDATE tool_calls SET status='success',finished_at=? WHERE id=?",
                                 (int(time.time()), call_id))
        except (OSError, subprocess.SubprocessError, ValueError, RuntimeError) as exc:
            if call_id:
                with tx(conn):
                    conn.execute("UPDATE tool_calls SET status='failed',finished_at=? WHERE id=?",
                                 (int(time.time()), call_id))
            reason = str(exc) if isinstance(exc, (ValueError, RuntimeError)) else type(exc).__name__
            return orch._fail(conn, task_id, f"{name}失败（{reason}），请核对分支和工作树")
