"""离线验证评估证据、重复提交和归档竞态。"""
import asyncio
import json
from contextlib import closing

import pytest
from fastapi import BackgroundTasks

from aster.api import discovery
from aster.db import connect
from aster.evaluation import lifecycle, pipeline
from aster.integration import scaffold

URL = "https://github.com/demo/main"
OTHER = "https://github.com/demo/other"


def snapshot(url):
    return {"repo_url": url, "verified": {"commit": "a" * 40, "test_files": 2, "languages": "Python",
                                          "manifests": ["pyproject.toml"], "license_files": ["LICENSE"]}}


def model_report():
    return {"dimensions": dict.fromkeys(pipeline.DIMENSIONS, "已经运行通过"),
            "evidence": {"verified": ["虚构证据"], "sources": [{"commit": "伪造"}], "inferred": ["可能适用"]},
            "recommendation": "test", "reason": "需要试用", "confidence": 0.6}


@pytest.fixture
def candidate(database, monkeypatch):
    # 每个测试的临时数据库都从同一 ID 起步，断言中断也不能污染下一个数据库。
    monkeypatch.setattr(pipeline, "_evaluating", set())
    monkeypatch.setattr(pipeline, "_collect_facts", snapshot)
    monkeypatch.setattr(pipeline.gh, "search_repos", lambda *_: [])
    monkeypatch.setattr(pipeline.provider, "available", lambda: True)
    monkeypatch.setattr(pipeline.provider, "chat", lambda *a, **kw: json.dumps(model_report()))
    monkeypatch.setattr(pipeline.runner, "run_capability", lambda *a, **kw: pipeline.runner.RunResult(
        True, 0, {"repo": "demo/main", "score": 8.2}))
    return pipeline.register_candidate(database, URL)


def test_evidence_sources_only_come_from_tools(database, candidate, monkeypatch):
    missing = "https://github.com/demo/unavailable"
    peers = [URL + ".git", OTHER, OTHER + ".git", missing, "https://github.com/demo/overflow"]
    monkeypatch.setattr(pipeline.gh, "search_repos", lambda *_: [{"repo_url": u} for u in peers])
    monkeypatch.setattr(pipeline, "_collect_facts", lambda u: {} if u == missing else snapshot(u))
    report = asyncio.run(pipeline.evaluate(database, candidate))
    evidence = report["evidence"]
    assert report["recommendation"] == "test"
    assert "尚未运行" in report["dimensions"]["实际效果"]
    assert evidence["inferred"] == ["可能适用"]
    assert [s["url"] for s in evidence["sources"]] == [URL, OTHER]
    assert evidence["missing"] == [missing] and evidence["scorecard"]["score"] == 8.2
    assert len(evidence["verified"]) == 2 and "虚构证据" not in str(evidence)
    row = discovery.list_candidates()[0]
    assert row["lifecycle"] == "compared" and row["report_id"] == discovery.candidate_report(candidate)["id"]


@pytest.mark.parametrize("bad", [None, {}, snapshot(OTHER), {"repo_url": URL, "verified": {"commit": "bad"}}])
def test_missing_primary_cannot_advance(database, candidate, monkeypatch, bad):
    def forbidden(*args, **kwargs):
        pytest.fail("主仓失败时不应拉取对照仓、评分或调用模型")

    monkeypatch.setattr(pipeline, "_collect_facts", lambda _: bad)
    monkeypatch.setattr(pipeline.gh, "search_repos", forbidden)
    monkeypatch.setattr(pipeline.provider, "available", forbidden)
    monkeypatch.setattr(pipeline.runner, "run_capability", forbidden)
    report = asyncio.run(pipeline.evaluate(database, candidate))
    assert report["recommendation"] == "hold" and report["evidence"]["missing"] == [URL]
    assert discovery.list_candidates()[0]["lifecycle"] == "discovered"


@pytest.mark.parametrize("change", [{"dimensions": {}}, {"recommendation": "install"}, {"confidence": True},
                                    {"confidence": float("nan")}, {"confidence": 2}, {"reason": "  "}])
def test_bad_model_output_retains_primary(database, candidate, monkeypatch, change):
    monkeypatch.setattr(pipeline.provider, "chat", lambda *a, **kw: json.dumps(model_report() | change))
    report = asyncio.run(pipeline.evaluate(database, candidate))
    assert report["recommendation"] == "hold" and report["confidence"] == 0
    assert report["evidence"]["sources"][0]["commit"] == "a" * 40


def test_latest_missing_primary_prevents_draft(database, candidate, monkeypatch):
    monkeypatch.setattr(pipeline.provider, "available", lambda: False)
    report = asyncio.run(pipeline.evaluate(database, candidate))
    assert report["evidence"]["sources"] and report["recommendation"] == "hold"
    monkeypatch.setattr(pipeline, "_collect_facts", lambda _: {})
    asyncio.run(pipeline.evaluate(database, candidate))
    assert "缺少主仓快照" in scaffold.generate(database, candidate)["error"]


def test_archive_during_collection_wins(database, candidate, monkeypatch):
    def archive(url):
        with closing(connect()) as conn:
            pipeline.advance(conn, candidate, lifecycle.ARCHIVED)
        return snapshot(url)

    monkeypatch.setattr(pipeline, "_collect_facts", archive)
    monkeypatch.setattr(pipeline.gh, "search_repos", lambda *_: pytest.fail("已归档，不能继续搜索"))
    monkeypatch.setattr(pipeline.provider, "chat", lambda *_a, **_kw: pytest.fail("已归档，不能继续推理"))
    assert "已归档" in asyncio.run(pipeline.evaluate(database, candidate))["error"]
    row = discovery.list_candidates()[0]
    assert row["lifecycle"] == "archived" and row["report_id"] is None


def test_old_address_variants_share_first_candidate(candidate, database):
    with database:
        database.execute("UPDATE candidates SET repo_url=? WHERE id=?", ("https://github.com/Demo/Main.GIT/", candidate))
    assert pipeline.register_candidate(database, URL) == candidate
    assert len(discovery.list_candidates()) == 1


def test_duplicate_submission_is_coalesced(candidate, database):
    queue = BackgroundTasks()
    assert discovery.submit_candidate({"repo_url": URL}, queue) == {"id": candidate, "started": True}
    duplicate = discovery.submit_candidate({"repo_url": "https://github.com/Demo/Main.GIT/"}, queue)
    assert duplicate == {"id": candidate, "started": False}
    assert discovery.list_candidates()[0]["evaluating"] and len(queue.tasks) == 1
    assert "正在评估" in asyncio.run(pipeline.evaluate(database, candidate))["error"]
    asyncio.run(queue())
    assert not discovery.list_candidates()[0]["evaluating"]
    assert len(discovery.list_candidates()) == 1
    assert database.execute("SELECT count(*) FROM evaluation_reports").fetchone()[0] == 1


def test_archive_during_login_prevents_inference(database, candidate, monkeypatch):
    def archive():
        with closing(connect()) as conn:
            pipeline.advance(conn, candidate, lifecycle.ARCHIVED)
        return True

    monkeypatch.setattr(pipeline.provider, "available", archive)
    monkeypatch.setattr(pipeline.provider, "chat", lambda *a, **kw: pytest.fail("归档后不能调用模型"))
    assert "已归档" in asyncio.run(pipeline.evaluate(database, candidate))["error"]
    assert not pipeline.is_evaluating(candidate)


def test_evaluation_error_releases_slot(database, candidate, monkeypatch):
    def fail(url):
        raise OSError("模拟网络中断")

    monkeypatch.setattr(pipeline, "_collect_facts", fail)
    with pytest.raises(OSError):
        asyncio.run(pipeline.evaluate(database, candidate))
    assert not pipeline.is_evaluating(candidate)
