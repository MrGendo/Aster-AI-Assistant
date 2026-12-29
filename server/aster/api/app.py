# FastAPI 应用：REST + SSE（任务进度轮询推送）
import fcntl
from contextlib import asynccontextmanager, closing

from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse
from starlette.middleware.trustedhost import TrustedHostMiddleware

from .. import scheduler
from ..config import DATA_DIR
from ..db import connect, migrate
from ..gateway import core as gateway
from ..runtime import registry
from ..orchestrator import core
from ..watch import loop as watch_loop
from . import caps, chat, discovery, evals, evolution, memories, schedules, system, tasks, todos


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
        core.recover_interrupted(conn)
        with conn:
            for name, goal, ctrl in [
                ("仓库分析", "分析 https://github.com/asg017/sqlite-vec 的基本情况", 0),
                ("热点日报", "把这几条热点整理成日报：A 发布新模型；B 发布新模型引起讨论；C 通过新法案", 0),
                ("对照-文本统计", "统计这段文本的字数：受控进化对照任务", 1),
            ]:
                cur = conn.execute("INSERT OR IGNORE INTO replay_set(name, task_goal, is_control) "
                                   "VALUES(?,?,?)", (name, goal, ctrl))
                # 0009 先于种子执行，新安装需要在第一次登记回放项时同步生成用例。
                if cur.rowcount:
                    conn.execute("INSERT INTO eval_cases(capability,name,goal,expect,source,created_at) "
                                 "VALUES('*',?,?,?,'replay_seed',strftime('%s','now'))",
                                 (name, goal, "输出切题且包含具体事实或结果"))
    stop_watch = watch_loop.start()
    try:
        scheduler.start()
        yield
    finally:
        scheduler.stop()
        stop_watch.set()


def create_app() -> FastAPI:
    app = FastAPI(title="Aster Platform", version="0.2.0", lifespan=lifespan)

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
    app.include_router(system.router, prefix="/api")
    app.include_router(discovery.router, prefix="/api")
    app.include_router(evolution.router, prefix="/api")
    app.include_router(chat.router, prefix="/api")
    app.include_router(todos.router, prefix="/api")
    app.include_router(schedules.router, prefix="/api")
    app.include_router(evals.router, prefix="/api")

    # 前端产物：构建后由服务直接托管（API 路由先注册，静态挂载兜底其余路径）
    from starlette.staticfiles import StaticFiles
    from ..config import ROOT
    dist = ROOT / "web" / "dist"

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
