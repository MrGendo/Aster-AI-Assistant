# 自动进化模式：task_gap 闭环（PRD 原始设想，设计见 docs/superpowers/specs/2026-11-06-autoevolve-design.md）
# 请求缺能力 → GitHub 搜索 → 评估吸收 → 用新能力完成原请求；8 阶段即任务步骤，进度在聊天卡可见
# 可续跑：按 task_steps 已完成状态跳过（审批通过后的重试不重跑前五阶段——
# retry 端点对 evolve 意图保留步骤，重跑从断点继续）
import asyncio
import json
import time

from ..db import tx
from ..discovery.gh import search_repos
from ..log import get_logger

log = get_logger("autoevolve")

STAGES = [
    ("明确缺口", "提取需求描述与英文检索词"),
    ("GitHub 搜索", "按检索词找高星候选（top5）"),
    ("候选初筛", "星数/许可证/活跃度规则闸，择优"),
    ("项目评估", "从 README、源码和同类仓库采集证据"),
    ("适配生成", "登记候选（task_gap）并生成适配草稿"),
    ("审批与测试", "L2 人工确认后在独立目录运行样例"),
    ("接入验证", "候选能力转正（active）"),
    ("原请求重放", "用新能力直接执行原始请求"),
]

# 初筛规则闸：宁可错过不可错收（daytona 死仓库教训——错收引入死重依赖）
# 星数门槛 5000：用户 2026-11-06 定标（低于此直接丢弃，不进评估）
MIN_STARS = 5000
BAD_LICENSES = {"GPL-2.0", "GPL-3.0", "AGPL-3.0", "AGPL-1.0", "NOASSERTION", "未知", None}


def detect_gap(conn, message: str) -> dict | None:
    """缺口检测：全标签分类落到 chat 时的兜底闸——是"现有能力做不了、但有现成开源库可补"
    的任务缺口吗？返回 {need, query} 或 None（普通对话照常）。"""
    from ..providers import router as provider
    if not provider.available():
        return None
    caps = "\n".join(f"- {r['name']}：{json.loads(r['descriptor_json']).get('purpose', '')[:50]}"
                     for r in conn.execute(
                         "SELECT name, descriptor_json FROM capabilities WHERE status='active'"))
    try:
        raw = provider.chat(
            [{"role": "user", "content": message}],
            system="判断这条消息是否是\"平台现有能力清单做不了、但存在现成开源库可补充\"的任务请求。\n"
                   f"现有能力：\n{caps}\n"
                   '是任务缺口输出 JSON：{"gap":true,"need":"缺什么能力（中文一句话）",'
                   '"query":"GitHub 英文检索词（1-4 个英文词）"}；'
                   '普通对话/现有能力已覆盖/需要原创代码而非开源库 → {"gap":false}。只输出 JSON。',
            max_tokens=200)
        d = json.loads(raw[raw.index("{"): raw.rindex("}") + 1])
        if d.get("gap") and d.get("query"):
            return {"need": d.get("need") or message[:60], "query": str(d["query"]).strip()}
    except Exception as e:
        log.info("缺口检测失败（按普通对话处理）: %s", e)
    return None


def sanitize_query(message: str, query: str) -> str:
    """检索词质检：gh 搜索喂中文原句会返回关键词碰瓷的垃圾结果（实测：政治碰瓷库）；
    纯中文且无英文技术词时会得到空串（实测：「转成拼音」零结果）。三级兜底：
    英文检索词直用 → 抽消息英文技术词 → LLM 翻译成英文领域检索词。"""
    import re as _re
    q = (query or "").strip()
    if q and not _re.search(r"[一-鿿]", q):
        return q
    tokens = [t for t in _re.findall(r"[A-Za-z][A-Za-z0-9+#._-]{1,}", message)
              if t.lower() not in {"http", "https", "github", "com", "www"}]
    if tokens:
        return " ".join(tokens[:4]) + " library"
    try:
        from ..providers import router as provider
        if provider.available():
            raw = provider.chat(
                [{"role": "user", "content": message}],
                system="把这句话的核心技术需求翻译成 GitHub 英文检索词（1-4 个词，"
                       "领域惯用词，如 pinyin/markdown/converter）。只输出检索词。",
                max_tokens=30).strip().strip('"`')
            if raw and 2 < len(raw) < 60:
                return raw
    except Exception:
        pass
    return q


def _relevant(need: str, cand: dict) -> bool:
    """语义适配闸（实测教训：检索词 chinese pinyin converter 撞回 HowToCook★103k
    做饭指南——星数/许可证/活跃三闸全绿但驴唇不对马嘴）。一次 LLM 判断候选与需求
    是否同一件事；失败时保守放行（误杀由文档研读与人工审批兜底）。"""
    from ..providers import router as provider
    if not provider.available():
        return True
    try:
        raw = provider.chat(
            [{"role": "user",
              "content": f"需求：{need}\n候选：{cand.get('name')}——{(cand.get('description') or '')[:120]}"}],
            system="这个开源仓库的核心功能是否正是满足该需求的能力来源？"
                   '是输出 {"fit":true}，不是/仅名字沾边输出 {"fit":false}。只输出 JSON。',
            max_tokens=60)
        return json.loads(raw[raw.index("{"): raw.rindex("}") + 1]).get("fit") is True
    except Exception:
        return True


def _screen(cands: list[dict], need: str = "") -> tuple[dict | None, str]:
    """三重闸：星数/许可证/活跃度规则 + 语义适配（防高星蹭词库）。返回 (入选, 理由)"""
    if not cands:
        return None, "GitHub 搜索零结果"
    ranked = sorted(cands, key=lambda c: -(c.get("stars") or 0))
    for c in ranked:
        why = []
        if (c.get("stars") or 0) < MIN_STARS:
            why.append(f"星数 {c.get('stars')} < {MIN_STARS}")
        if c.get("license") in BAD_LICENSES:
            why.append(f"许可证 {c.get('license')} 不可用或未知")
        if str(c.get("pushed_at") or "")[:4] < "2025":
            why.append(f"最后推送 {str(c.get('pushed_at'))[:10]}，超过一年未活跃")
        if not why and need and not _relevant(need, c):
            why.append("语义不适配（高星蹭词，非该需求的能力来源）")
        if not why:
            return c, f"{c.get('stars')} 星 · {c.get('license')} · 活跃 · 语义适配"
        log.info("候选 %s 被筛除：%s", c.get("name"), "；".join(why))
    return None, f"top{len(ranked)} 候选全被筛除（星数/许可证/活跃度/语义适配不达标），该需求暂无合格开源候选"


def ensure_steps(conn, task_id: int) -> None:
    """8 阶段落为任务步骤（幂等：已有则不重插）"""
    if conn.execute("SELECT 1 FROM task_steps WHERE task_id=?", (task_id,)).fetchone():
        return
    with tx(conn):
        for i, (name, desc) in enumerate(STAGES, 1):
            conn.execute("INSERT INTO task_steps(task_id, seq, step_desc, status) "
                         "VALUES(?,?,?,?)", (task_id, i, f"{name}：{desc}", "pending"))


async def run(conn, task_id: int, message: str) -> None:
    """进化任务主体：按阶段推进，已完成（done）的阶段直接跳过——审批通过后
    的重试从断点续跑，不重烧前五阶段的搜索与生成。"""
    from .. import tsm
    from ..evaluation import lifecycle, pipeline
    from ..integration import scaffold
    from ..orchestrator import core as orch

    def _row(seq: int):
        return conn.execute("SELECT * FROM task_steps WHERE task_id=? AND seq=?",
                            (task_id, seq)).fetchone()

    def _done(seq: int, output: str) -> None:
        with tx(conn):
            conn.execute("UPDATE task_steps SET status='done', output_ref=?, finished_at=? "
                         "WHERE id=?", (str(output)[:2000], int(time.time()), _row(seq)["id"]))

    def _fail(seq: int, reason: str) -> None:
        with tx(conn):
            conn.execute("UPDATE task_steps SET status='failed', error=?, finished_at=? WHERE id=?",
                         (reason, int(time.time()), _row(seq)["id"]))
        orch._fail(conn, task_id, f"阶段「{STAGES[seq - 1][0]}」失败：{reason}")

    # 断点上下文：前次运行的关键产物从步骤输出恢复（重试不重跑）
    ctx = json.loads(conn.execute("SELECT plan_json FROM tasks WHERE id=?",
                                  (task_id,)).fetchone()["plan_json"] or "{}")
    need, query = ctx.get("need"), ctx.get("query")
    cand_id = ctx.get("cand_id")
    chosen = ({"repo_url": ctx["chosen_repo"], "name": str(ctx["chosen_repo"]).split("/")[-1]}
              if ctx.get("chosen_repo") else None)

    orch._set_status(conn, task_id, tsm.EXECUTING)
    for seq, (name, _) in enumerate(STAGES, 1):
        if orch._stop_requested(conn, task_id):
            return
        row = _row(seq)
        if row and row["status"] == "done":          # 断点续跑：跳过已完成阶段（产物走 ctx 恢复）
            continue
        with tx(conn):
            conn.execute("UPDATE task_steps SET status='running',started_at=? WHERE id=?",
                         (int(time.time()), row["id"]))
        try:
            if seq == 1:
                gap = {"need": need, "query": query}
                if not (need and query):
                    gap = await asyncio.to_thread(detect_gap, conn, message) or {}
                    need, query = gap.get("need", message[:60]), gap.get("query", "")
                query = await asyncio.to_thread(sanitize_query, message, query)
                if not query:
                    return _fail(1, "缺少有效检索词，请配置模型或在需求中提供项目关键词")
                ctx.update(need=need, query=query)
                with tx(conn):
                    conn.execute("UPDATE tasks SET plan_json=? WHERE id=?",
                                 (json.dumps({"need": need, "query": query}, ensure_ascii=False),
                                  task_id))
                _done(1, f"需求：{need}\n检索词：{query}")
            elif seq == 2:
                # 多轮检索（实测收敛策略）：精确短语常只命中同名小库（"chinese pinyin
                # converter"→★9 级同名库，python-pinyin★5391 不含该词不在 top5）；
                # 逐词单搜（pinyin）才能让高星主库浮上来。原词→每个词各搜一轮
                attempts = [query] + (query.split() if " " in query else [])
                seen_lists, chosen, why = [], None, ""
                for qi, q in enumerate(dict.fromkeys(attempts)):
                    cands = await asyncio.to_thread(search_repos, q, 5)
                    seen_lists.append(f"【{q}】\n" + "\n".join(
                        f"- {c['name']} ★{c['stars']} {c['license']}：{(c['description'] or '')[:50]}"
                        for c in cands) or "（零结果）")
                    chosen, why = await asyncio.to_thread(_screen, cands, need)
                    if chosen:
                        ctx.update(chosen_repo=chosen["repo_url"], why=why)
                        with tx(conn):
                            conn.execute("UPDATE tasks SET plan_json=? WHERE id=?",
                                         (json.dumps(ctx, ensure_ascii=False), task_id))
                        break
                if not chosen:
                    return _fail(2, why + "——两轮检索均无合格候选，该需求暂无 5000★ 级开源方案")
                _done(2, "\n\n".join(seen_lists))
            elif seq == 3:
                why = ctx.get("why", "上次筛选通过")
                _done(3, f"入选：{chosen['repo_url']}（{why}）")
            elif seq == 4:
                cand_id = pipeline.register_candidate(conn, chosen["repo_url"], trigger="task_gap",
                                                       trigger_ref=str(task_id), metadata=chosen)
                cand = conn.execute("SELECT lifecycle FROM candidates WHERE id=?", (cand_id,)).fetchone()
                if cand["lifecycle"] in ("active", "archived"):
                    return _fail(4, "该候选已接入或归档，不能覆盖既有版本")
                report = await pipeline.evaluate(conn, cand_id)
                if report.get("recommendation") not in ("test", "integrate"):
                    return _fail(4, report.get("reason") or "评估证据不足，未进入适配阶段")
                ctx["cand_id"] = cand_id
                with tx(conn):
                    conn.execute("UPDATE tasks SET plan_json=? WHERE id=?",
                                 (json.dumps(ctx, ensure_ascii=False), task_id))
                _done(4, report.get("reason", "候选比较完成"))
            elif seq == 5:
                result = await asyncio.to_thread(scaffold.generate, conn, cand_id)
                if not result.get("ok"):
                    return _fail(5, result.get("error", "未生成适配草稿"))
                _done(5, f"候选 #{cand_id} 的适配草稿已生成，请在发现与评估中审阅源码和依赖。")
            elif seq == 6:
                result = await asyncio.to_thread(scaffold.run_isolated_test, conn, cand_id, task_id)
                if result.get("pending"):
                    return orch._await_approval(conn, task_id, result["error"])
                if not result.get("ok"):
                    return _fail(6, result["error"])
                for state in (lifecycle.ISOLATED_TEST, lifecycle.INTEGRATION_EVAL, lifecycle.PENDING_APPROVAL):
                    current = conn.execute("SELECT lifecycle FROM candidates WHERE id=?", (cand_id,)).fetchone()
                    if state in lifecycle.TRANSITIONS.get(current["lifecycle"], set()):
                        pipeline.advance(conn, cand_id, state)
                _done(6, "人工批准的版本已通过样例测试")
            elif seq == 7:
                result = scaffold.activate(conn, cand_id)
                ctx["cap_name"] = result["capability"]
                with tx(conn):
                    conn.execute("UPDATE tasks SET plan_json=? WHERE id=?",
                                 (json.dumps(ctx, ensure_ascii=False), task_id))
                _done(7, f"已接入 {ctx['cap_name']}")
            elif seq == 8:
                from ..runtime import registry, runner
                cap = registry.get_active(conn, ctx["cap_name"])
                payload = {"input": message, "text": message}
                with tx(conn):
                    conn.execute("UPDATE task_steps SET input_json=? WHERE id=?",
                                 (json.dumps(payload, ensure_ascii=False), row["id"]))
                res = await asyncio.to_thread(runner.run_capability, cap, task_id, row["id"], payload)
                if res.pending_approval:
                    return orch._await_approval(conn, task_id, res.error)
                if not res.ok:
                    return _fail(8, res.error)
                _done(8, res.output_path)
                orch._set_status(conn, task_id, tsm.VERIFYING)
                orch._write_quality(conn, task_id, {"type": "autoevolve", "new_capability": cap["name"],
                                                   "absorbed": chosen["repo_url"], "stages": len(STAGES)})
                orch._finish(conn, task_id, summary=f"已接入 {cap['name']}，执行结果如下。\n"
                             + json.dumps(res.output, ensure_ascii=False)[:1500], ref=res.output_path)
                return
        except Exception as e:
            log.error("进化任务 %s 阶段 %s 异常（%s）", task_id, name, type(e).__name__)
            return _fail(seq, str(e) if isinstance(e, ValueError) else f"执行异常（{type(e).__name__}）")
    # 循环走完仍未 return（理论不到这）：诚实兜底
    orch._fail(conn, task_id, "进化流程异常结束")
