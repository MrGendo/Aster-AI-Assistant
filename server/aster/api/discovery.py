# 发现与评估 API（Stage 2）：候选看板 / 评估 / 草稿 / 隔离测试 / 接入 / 版本 / 巡检
import json
import re
import time

from fastapi import APIRouter, BackgroundTasks, HTTPException

from ..db import connect, tx
from ..evaluation import lifecycle, pipeline
from ..integration import scaffold
from ..log import get_logger
from ..runtime import sandbox

log = get_logger("api:discovery")
router = APIRouter(tags=["discovery"])


@router.post("/candidates")
def submit_candidate(body: dict, bg: BackgroundTasks) -> dict:
    """提交仓库链接：登记候选（幂等）→ 后台跑评估流水线"""
    if sandbox.enabled():
        raise HTTPException(409, "严格沙箱不采集外部仓库，请使用普通实例")
    url = pipeline.repo_address(str(body.get("repo_url") or ""))
    if not re.fullmatch(r"https://github\.com/[A-Za-z0-9_-]{1,100}/(?!\.{1,2}$)[A-Za-z0-9_.-]{1,100}", url) or url.lower().endswith(".git"):
        raise HTTPException(422, "需要 https://github.com/<owner>/<repo> 链接")
    conn = connect()
    try:
        cid = pipeline.register_candidate(conn, url, trigger="user")
        if conn.execute("SELECT lifecycle FROM candidates WHERE id=?", (cid,)).fetchone()[0] == lifecycle.ARCHIVED:
            raise HTTPException(409, "候选已归档，未启动评估")
        if not pipeline.reserve_evaluation(cid):
            return {"id": cid, "started": False}
        bg.add_task(_run_evaluate, cid)
        return {"id": cid, "started": True}
    finally:
        conn.close()


async def _run_evaluate(cid: int) -> None:
    try:
        await pipeline.evaluate(None, cid, reserved=True)
    except Exception as exc:
        log.error("候选 %s 评估失败（%s）", cid, type(exc).__name__)
        _record_lesson(cid, "evaluate", "评估未完成，请核对网络与工具状态后重试")


def _record_lesson(cid: int, stage: str, reason: str) -> None:
    conn = connect()
    try:
        row = conn.execute("SELECT repo_url FROM candidates WHERE id=?", (cid,)).fetchone()
        if row:
            with tx(conn):
                conn.execute(
                    "INSERT INTO integration_lessons(repo_url, stage_failed, reason, created_at) "
                    "VALUES(?,?,?,?)", (row["repo_url"], stage, reason[:500], int(time.time())))
    finally:
        conn.close()


@router.get("/candidates")
def list_candidates() -> list[dict]:
    conn = connect()
    try:
        rows = conn.execute(
            "SELECT c.*, r.id AS report_id, r.recommendation FROM candidates c "
            "LEFT JOIN evaluation_reports r ON r.id=(SELECT MAX(id) FROM evaluation_reports "
            "WHERE candidate_id=c.id) ORDER BY c.updated_at DESC, c.id DESC"
        ).fetchall()
        return [dict(r, evaluating=pipeline.is_evaluating(r["id"])) for r in rows]
    finally:
        conn.close()


@router.get("/candidates/{cid}/report")
def candidate_report(cid: int) -> dict:
    conn = connect()
    try:
        r = conn.execute(
            "SELECT * FROM evaluation_reports WHERE candidate_id=? ORDER BY id DESC LIMIT 1",
            (cid,),
        ).fetchone()
        if not r:
            raise HTTPException(404, "尚无评估报告（评估可能仍在进行）")
        d = dict(r)
        for k in ("dimensions_json", "evidence_json", "peers_json"):
            d[k] = json.loads(d.get(k) or "{}")
        return d
    finally:
        conn.close()


@router.post("/candidates/{cid}/scaffold")
def gen_scaffold(cid: int) -> dict:
    """生成适配草稿（调用配置的模型；运行草稿另行 L2 审批）"""
    conn = connect()
    try:
        return scaffold.generate(conn, cid)
    finally:
        conn.close()


@router.get("/candidates/{cid}/draft")
def get_draft(cid: int) -> dict:
    from ..integration.scaffold import DRAFT_DIR
    meta = DRAFT_DIR / str(cid) / "meta.json"
    script = DRAFT_DIR / str(cid) / "adapter.py"
    if not meta.is_file() or not script.is_file():
        raise HTTPException(404, "草稿不存在")
    return json.loads(meta.read_text()) | {"script": script.read_text()}


@router.post("/candidates/{cid}/test_adapter")
def test_adapter(cid: int) -> dict:
    """隔离测试（L2）：执行经人工审阅的草稿并记录 candidate_tests"""
    conn = connect()
    try:
        result = scaffold.run_isolated_test(conn, cid)
        if result.get("ok"):
            try:
                pipeline.advance(conn, cid, lifecycle.ISOLATED_TEST)
                pipeline.advance(conn, cid, lifecycle.INTEGRATION_EVAL)
                pipeline.advance(conn, cid, lifecycle.PENDING_APPROVAL)
            except lifecycle.IllegalLifecycle as e:
                log.warning("生命周期推进跳过: %s", e)
        return result
    finally:
        conn.close()


@router.post("/candidates/{cid}/integrate")
def integrate(cid: int) -> dict:
    """正式接入：candidate→capability（首个版本），生命周期走完并登记版本历史"""
    conn = connect()
    try:
        try:
            return scaffold.activate(conn, cid)
        except (OSError, ValueError) as exc:
            raise HTTPException(409, str(exc)) from None
    finally:
        conn.close()


@router.post("/candidates/{cid}/archive")
def archive_candidate(cid: int, body: dict | None = None) -> dict:
    """归档（拒绝/放弃），原因记入经验库"""
    conn = connect()
    try:
        cand = conn.execute("SELECT lifecycle FROM candidates WHERE id=?", (cid,)).fetchone()
        if not cand:
            raise HTTPException(404, "候选不存在")
        if cand[0] == lifecycle.ARCHIVED:
            return {"ok": True}
        try:
            pipeline.advance(conn, cid, lifecycle.ARCHIVED)
        except lifecycle.IllegalLifecycle:
            raise HTTPException(409, "候选状态已改变，请刷新后重试") from None
        if body and body.get("reason"):
            with tx(conn):
                conn.execute(
                    "INSERT INTO integration_lessons(repo_url, stage_failed, reason, created_at) "
                    "SELECT repo_url, lifecycle, ?, ? FROM candidates WHERE id=?",
                    (body["reason"][:500], int(time.time()), cid))
        return {"ok": True}
    finally:
        conn.close()


@router.get("/capabilities/{name}/versions")
def cap_versions(name: str) -> list[dict]:
    conn = connect()
    try:
        cap = conn.execute("SELECT id FROM capabilities WHERE name=?", (name,)).fetchone()
        if not cap:
            raise HTTPException(404, "能力不存在")
        rows = conn.execute(
            "SELECT * FROM capability_versions WHERE capability_id=? ORDER BY id DESC",
            (cap["id"],),
        ).fetchall()
        return [dict(r) for r in rows]
    finally:
        conn.close()


@router.post("/capabilities/{name}/rollback/{version_id}")
def rollback(name: str, version_id: int) -> dict:
    """回滚到历史版本：当前版本归档，目标版本恢复 active 并写回 capabilities"""
    conn = connect()
    try:
        cap = conn.execute("SELECT * FROM capabilities WHERE name=?", (name,)).fetchone()
        if not cap:
            raise HTTPException(404, "能力不存在")
        target = conn.execute("SELECT * FROM capability_versions WHERE id=? AND capability_id=? "
                              "AND status IN ('active','archived')",
                              (version_id, cap["id"])).fetchone()
        if not target:
            raise HTTPException(404, "目标版本不存在")
        now = int(time.time())
        with tx(conn):
            conn.execute("UPDATE capability_versions SET status='archived' WHERE capability_id=? "
                         "AND status='active'", (cap["id"],))
            conn.execute("UPDATE capability_versions SET status='active' WHERE id=?", (version_id,))
            conn.execute(
                "UPDATE capabilities SET entry=?, version=?, descriptor_json=?, updated_at=? "
                "WHERE id=?",
                (target["entry"], target["version"], target["descriptor_json"], now, cap["id"]),
            )
        return {"ok": True, "version": target["version"]}
    finally:
        conn.close()


@router.get("/watchlist")
def get_watchlist() -> list[dict]:
    conn = connect()
    try:
        return [dict(r) for r in conn.execute("SELECT * FROM watchlist ORDER BY id")]
    finally:
        conn.close()


@router.post("/watchlist")
def add_watch(body: dict) -> dict:
    if sandbox.enabled():
        raise HTTPException(409, "严格沙箱不采集外部仓库，请使用普通实例")
    url = pipeline.repo_address(str(body.get("repo_url") or ""))
    if not re.fullmatch(r"https://github\.com/[A-Za-z0-9_-]{1,100}/(?!\.{1,2}$)[A-Za-z0-9_.-]{1,100}", url) or url.lower().endswith(".git"):
        raise HTTPException(422, "需要 GitHub 仓库链接")
    conn = connect()
    try:
        with tx(conn):
            conn.execute(
                "INSERT OR IGNORE INTO watchlist(repo_url, note) VALUES(?,?)",
                (url, body.get("note", "")),
            )
        return {"ok": True}
    finally:
        conn.close()


@router.delete("/watchlist/{wid}")
def del_watch(wid: int) -> dict:
    conn = connect()
    try:
        with tx(conn):
            conn.execute("DELETE FROM watchlist WHERE id=?", (wid,))
        return {"ok": True}
    finally:
        conn.close()


@router.get("/lessons")
def lessons() -> list[dict]:
    conn = connect()
    try:
        return [dict(r) for r in conn.execute(
            "SELECT * FROM integration_lessons ORDER BY id DESC LIMIT 50")]
    finally:
        conn.close()
