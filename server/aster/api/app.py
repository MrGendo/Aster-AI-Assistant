# FastAPI 应用：REST + SSE（任务进度轮询推送）
import asyncio
import fcntl
import time
from contextlib import asynccontextmanager, closing

from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse
from starlette.middleware.trustedhost import TrustedHostMiddleware

from .. import scheduler
from ..config import DATA_DIR
from ..db import connect, migrate
from ..gateway import core as gateway
from ..memory.projects import ProjectError
from ..orchestrator import continuations as queue
from ..providers import router as provider
from ..providers.codex_cli import CodexError
from ..runtime import registry, sandbox
from ..watch import loop as watch_loop
from . import caps, chat, continuations, discovery, evals, evolution, memories, projects, schedules, system, tasks, todos


@asynccontextmanager
async def lifespan(app):
    # 服务恢复只能由该目录的唯一实例执行，否则第二个进程会把仍在运行的任务置为失败。
    with (DATA_DIR / "service.lock").open("a") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise RuntimeError("此数据目录已有 Aster 实例，请使用不同的 ASTER_DATA_DIR") from None
        async with _services():
            yield


@asynccontextmanager
async def _services():
    with closing(connect()) as conn:
        migrate(conn)
        registry.ensure_builtin(conn)
        gateway.expire_stale(conn)
        _recover(conn)
        _seed(conn)
    stop_watch = watch_loop.start()
    stop = asyncio.Event()
    worker = None
    try:
        scheduler.start()
        if provider.codex_test():
            worker = asyncio.create_task(queue.supervise(stop))
        yield
    finally:
        stop.set()
        if worker:
            await worker
        scheduler.stop()
        stop_watch.set()


def create_app() -> FastAPI:
    app = FastAPI(title="Aster Platform", version="0.2.0", lifespan=lifespan)

    @app.exception_handler(ProjectError)
    async def unavailable_project(request: Request, exc: ProjectError):
        return JSONResponse({"type": "error", "error": str(exc), "detail": str(exc)}, status_code=409)

    @app.exception_handler(CodexError)
    async def codex_unavailable(request: Request, exc: CodexError):
        return JSONResponse({"type": "error", "error": str(exc), "detail": str(exc)}, status_code=503)

    @app.middleware("http")
    async def local_only(request: Request, call_next):
        # 仅同源浏览器和本地 CLI。CORS 单独使用不能阻止跨站写入。
        origin = request.headers.get("origin")
        if origin and origin != f"{request.url.scheme}://{request.headers['host']}":
            return JSONResponse({"detail": "请从 Aster 本地页面访问"}, status_code=403)
        response = await call_next(request)
        response.headers["X-Frame-Options"] = "DENY"
        response.headers["X-Content-Type-Options"] = "nosniff"
        response.headers["Referrer-Policy"] = "no-referrer"
        response.headers["Content-Security-Policy"] = "img-src 'self' data:; frame-ancestors 'none'"
        return response

    app.add_middleware(TrustedHostMiddleware, allowed_hosts=["localhost", "127.0.0.1"])

    app.include_router(tasks.router, prefix="/api")
    app.include_router(caps.router, prefix="/api")
    app.include_router(memories.router, prefix="/api")
    app.include_router(projects.router, prefix="/api")
    app.include_router(system.router, prefix="/api")
    app.include_router(discovery.router, prefix="/api")
    app.include_router(evolution.router, prefix="/api")
    app.include_router(chat.router, prefix="/api")
    app.include_router(continuations.router, prefix="/api")
    app.include_router(todos.router, prefix="/api")
    app.include_router(schedules.router, prefix="/api")
    app.include_router(evals.router, prefix="/api")

    # 前端产物：构建后由服务直接托管（API 路由先注册，静态挂载兜底其余路径）
    from starlette.staticfiles import StaticFiles
    from ..config import ROOT
    dist = ROOT / "web" / "dist"
    # 独立构建供现有服务并行试用，日常实例始终使用原来的静态文件。
    test_dist = ROOT / "web" / "codex-test" / "dist"
    strict_dist = ROOT / "web" / "autonomy" / "dist"
    if provider.codex_test() and sandbox.enabled() and (strict_dist / "index.html").is_file():
        dist = strict_dist
    elif provider.codex_test() and (test_dist / "index.html").is_file():
        dist = test_dist

    # 缓存策略（vite 部署标准）：index.html 必须每次回源校验，否则浏览器会
    # 启发式缓存旧页面、引用已被新构建删除的旧哈希资源——DAG 箭头"改了却
    # 看不到"两次返工的直接原因；哈希资源内容变名字变，可永久缓存
    class CachedStatic(StaticFiles):
        def file_response(self, *args, **kwargs):
            resp = super().file_response(*args, **kwargs)
            immutable = "public, max-age=31536000, immutable" if "/assets/" in str(
                getattr(resp, "path", "")
            ) else "no-cache"
            resp.headers["Cache-Control"] = immutable
            return resp

    if dist.exists():
        app.mount("/", CachedStatic(directory=dist, html=True), name="web")
    return app


def _recover(conn):
    """单实例启动时收束前次中断的任务。保留产物和等待人工确认的任务，不自动重放副作用。"""
    from ..orchestrator import core
    now = int(time.time())
    for row in conn.execute("SELECT id FROM tasks WHERE status IN "
                            "('pending','planning','executing','verifying')").fetchall():
        if queue.recover(conn, row):
            continue
        core._fail(conn, row["id"], "服务在执行期间中断，请核对已有结果后手动重试")
    with conn:
        conn.execute("UPDATE runs SET finished_at=?,error='服务中断' WHERE finished_at IS NULL", (now,))
        conn.execute("UPDATE tool_calls SET finished_at=?,status='failed' "
                     "WHERE status IN ('running','approved_auto') AND finished_at IS NULL", (now,))


def _seed(conn):
    # 初装时迁移 0009 早于回放集写入。只在空库首次引导，不能复活用户删掉的回归用例。
    with conn:
        first = not conn.execute("SELECT 1 FROM replay_set LIMIT 1").fetchone()
        for name, goal, control in [
            ("仓库分析", "分析 https://github.com/asg017/sqlite-vec 的基本情况", 0),
            ("热点日报", "日报：A 发布新模型；B 发布新模型引起讨论；C 通过新法案", 0),
            ("对照-文本统计", "统计这段文本的字数：受控进化对照任务", 1),
        ]:
            conn.execute("INSERT OR IGNORE INTO replay_set(name,task_goal,is_control) VALUES(?,?,?)",
                         (name, goal, control))
        if first and not conn.execute("SELECT 1 FROM eval_cases LIMIT 1").fetchone():
            conn.execute("INSERT INTO eval_cases(capability,name,goal,expect,source,created_at) "
                         "SELECT '*',name,task_goal,?,'replay_seed',? FROM replay_set",
                         ("回答切题，包含可检查的事实，不能是空结果、拒绝或报错", int(time.time())))
