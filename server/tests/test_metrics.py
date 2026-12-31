"""任务指标只读临时数据库。验收 CLI 只跑禁模型模式。"""
import json
import subprocess
import sys
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from types import SimpleNamespace

import pytest

from aster import config
from aster.evaluation import metrics

NOW = 1_800_000_000
URL = "/api/evals/metrics"


@pytest.fixture(autouse=True)
def isolated(monkeypatch, tmp_path):
    monkeypatch.setattr(config, "ROOT", tmp_path)
    monkeypatch.setattr(metrics, "time", SimpleNamespace(time=lambda: NOW))


def insert(database, intent, status, quality=None, *, age=3600, duration=1):
    with database:
        database.execute(
            "INSERT INTO tasks(goal,intent,status,quality_json,result_summary,error,"
            "created_at,updated_at,tokens_used,cost_usd) VALUES(?,?,?,?,?,?,?,?,?,?)",
            ("PRIVATE", intent, status, quality, "PRIVATE", "PRIVATE", NOW - age,
             NOW - age + duration, 11, 0.03))


@pytest.mark.parametrize("days", ["0", "-1", "91", "1.5", "invalid"])
def test_metrics_reject_invalid_window(client, days):
    assert client.get(URL, params={"days": days}).status_code == 422


def test_empty_window_does_not_invent_rates(client):
    report = client.get(URL).json()
    assert report["days"] == 7 and report["total"] == report["terminal"] == 0
    assert report["completion_rate"] is None and report["by_intent"] == []
    assert report["quality"]["pass_rate"] is None and report["duration"]["avg_seconds"] is None
    assert report["duration"]["p95_seconds"] is None


def test_metrics_separate_quality_from_execution(client, database):
    insert(database, "report", "completed", '{"交付终检":"通过"}', duration=2)
    insert(database, "planned", "completed", '{"reviews":[{"pass":true},{"pass":true}]}', duration=4)
    insert(database, "text_stats", "completed", '{"结构校验":true}', duration=0)
    insert(database, "planned", "partial", '{"reviews":[{"pass":true},{"pass":false}]}', duration=6)
    insert(database, "report", "partial", '{"交付终检":"未执行"}', duration=8)
    insert(database, "planned", "failed", duration=10)
    insert(database, "planned", "cancelled", duration=12)
    insert(database, "report", "verifying", '{"交付终检":"通过"}')
    insert(database, "chat", "awaiting_user")
    result = client.get(URL).json()
    assert result["total"] == 9 and result["terminal"] == 7
    assert result["completed"] == 3 and result["partial"] == 2 and result["cancelled"] == result["failed"] == 1
    assert result["completion_rate"] == 3 / 7 and result["by_status"]["awaiting_user"] == 1
    assert result["quality"] == {"reviewed": 3, "passed": 2, "failed": 1, "unreviewed": 4, "pass_rate": 2 / 3}
    assert result["duration"] == {"samples": 7, "avg_seconds": 6, "p95_seconds": 12}
    assert result["tokens_used"] == 99 and result["cost_usd"] == 0.27
    intents = {row["intent"]: row for row in result["by_intent"]}
    assert intents["planned"]["completion_rate"] == 1 / 4 and intents["chat"]["completion_rate"] is None


def test_metrics_window_percentile_and_redaction(client, database):
    for i in range(1, 21):
        insert(database, "text_stats", "completed", '{"备注":"PRIVATE"}', duration=i, age=86400)
    insert(database, "PRIVATE", "PRIVATE")
    insert(database, "PRIVATE", "failed", duration=-1)
    insert(database, "planned", "failed", age=86401)
    insert(database, "report", "completed", age=-1)
    result = client.get(URL, params={"days": 1}).json()
    assert result["duration"] == {"samples": 20, "avg_seconds": 10.5, "p95_seconds": 19}
    assert result["total"] == 22 and result["terminal"] == 21 and result["by_status"]["other"] == 1
    assert "PRIVATE" not in json.dumps(result)
    assert client.get(URL, params={"days": 90}).json()["total"] == 23


def test_corrupt_or_incomplete_quality_is_not_a_pass(client, database):
    for raw in ('{', 'null', '[]', '{"reviews":[{"pass":"true"}]}', '{"reviews":[{},{"pass":true}]}',
                '{"reviews":[]}', '{"交付终检":"未适用"}'):
        insert(database, "planned", "completed", raw)
    insert(database, "planned", "partial", '{"reviews":[{"pass":true}],"gate_reason":"缺少全文终检"}')
    insert(database, "report", "partial", '{"交付终检":"未通过"}')
    assert client.get(URL).json()["quality"] == {
        "reviewed": 1, "passed": 0, "failed": 1, "unreviewed": 8, "pass_rate": 0}


@pytest.mark.parametrize("sandbox", ["off", "invalid"])
def test_benchmark_uses_only_synthetic_data_and_local_tools(tmp_path, sandbox):
    root = Path(__file__).resolve().parents[2]
    fake = tmp_path / "codex"
    fake.write_text('#!/bin/sh\necho invoked > "$HOME/called"\nexit 1\n')
    fake.chmod(0o700)
    ordinary = tmp_path / "ordinary"
    env = {"PATH": str(tmp_path), "HOME": str(tmp_path), "TMPDIR": str(tmp_path), "PYTHONUTF8": "1",
           "ASTER_DATA_DIR": str(ordinary), "ASTER_MODEL_PROVIDER": "anthropic", "ASTER_TOOL_SANDBOX": sandbox,
           "ANTHROPIC_API_KEY": "PRIVATE", "OPENAI_API_KEY": "PRIVATE", "PYTHONDONTWRITEBYTECODE": "1"}
    proc = subprocess.run([sys.executable, str(root / "tools/benchmark_agent.py")],
                          capture_output=True, text=True, env=env, cwd=tmp_path, timeout=45)
    assert not (tmp_path / "called").exists() and not ordinary.exists()
    assert "PRIVATE" not in proc.stdout + proc.stderr
    result = json.loads(proc.stdout)
    assert result["tool_sandbox"] == sandbox and result["mode"] == "offline"
    if sandbox == "invalid":
        assert proc.returncode == 1 and result["failed"] > 0
        assert any("沙箱" in case["reason"] for case in result["cases"])
        return
    assert proc.returncode == 0
    assert result["total"] == result["passed"] == len(result["cases"]) >= 6 and result["failed"] == 0
    assert result["success_rate"] == 1 and result["model_calls"] == result["tokens_used"] == 0
    assert result["coverage"]["tools"] == ["hot_news_digest", "text_stats"]
    assert result["metrics"]["completion_rate"] < 1  # 故障处理也有验收项，不是所有任务都应成功。


def test_limit_includes_failures_and_parallel_calls(monkeypatch):
    from aster.providers.codex_cli import CodexError
    monkeypatch.syspath_prepend(str(Path(__file__).resolve().parents[2] / "tools"))
    from benchmark_agent import limited, LIMIT

    calls, usage = [], []

    def synthetic(i):
        calls.append(i)
        if i == 0:
            raise RuntimeError("合成失败")
        return "合成结果", i

    measured = limited(synthetic, LIMIT, usage)
    with pytest.raises(RuntimeError, match="合成失败"):
        measured(0)
    with ThreadPoolExecutor(8) as pool:
        jobs = [pool.submit(measured, i) for i in range(1, 11)]
    assert sum(isinstance(job.exception(), CodexError) for job in jobs) == 6
    assert len(calls) == len(usage) == LIMIT == 5 and sum(usage) == sum(calls)
    with pytest.raises(CodexError):
        limited(synthetic, 0, [])(99)
    assert len(calls) == 5
