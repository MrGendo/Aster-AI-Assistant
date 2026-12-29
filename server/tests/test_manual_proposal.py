"""用户提出平台需求时，不能启动外部编程工具、切分支或自动应用。"""
import asyncio
import subprocess

from aster.db import connect, migrate
from aster.evolution import service
from aster.orchestrator import core


def test_platform_request_records_manual_proposal_only(monkeypatch):
    def forbidden(*args, **kwargs):
        raise AssertionError("人工提案不应执行命令或调用模型")

    monkeypatch.setattr(subprocess, "Popen", forbidden)
    monkeypatch.setattr(core.provider, "chat", forbidden)
    monkeypatch.setattr(core.provider, "chat_with_usage", forbidden)
    conn = connect()
    try:
        migrate(conn)
        tid = core.create_task(conn, "平台改进：支持导出任务")
        asyncio.run(core.execute(tid))
        task = conn.execute("SELECT * FROM tasks WHERE id=?", (tid,)).fetchone()
        assert task["status"] == "completed" and "未修改代码" in task["result_summary"]
        proposal = conn.execute("SELECT * FROM improvement_proposals WHERE status='manual_review' "
                                "ORDER BY id DESC LIMIT 1").fetchone()
        assert "支持导出任务" in proposal["hypothesis"]
        assert not service.apply(conn, proposal["id"], actor="human")["ok"]
        assert not asyncio.run(service.run_replay(conn, proposal["id"]))["ok"]
        assert not conn.execute("SELECT id FROM tool_calls WHERE task_id=?", (tid,)).fetchone()
    finally:
        conn.close()
