"""意图路由、任务状态与交付。多步协作见 execution，能力执行统一经过 runner。"""
import asyncio
import json
import re
import sqlite3
import time
from threading import Lock
from contextlib import closing

from .. import tsm
from . import continuations as queue
from ..db import connect, tx
# planner 延迟导入（避免与 core 循环依赖）
from ..gateway import core as gateway
from ..log import get_logger
from ..memory import service as memory_svc
from ..providers import codex_cli, router as provider
from ..runtime import registry, runner

log = get_logger("orchestrator")

GITHUB_RE = re.compile(r"https?://github\.com/[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+/?", re.IGNORECASE)


def repo_urls(goal: str) -> list[str]:
    links = {}
    for match in GITHUB_RE.finditer(goal):
        url = match[0].rstrip("/.").removesuffix(".git")
        url = "https://github.com/" + url.split("/", 3)[-1]
        links.setdefault(url.casefold(), url)
    return list(links.values())


# 交付终检标准（P0 质量门）：只验对外产出内容的三类意图；确定性 L0 能力零成本不验
DELIVERY_VERIFY = {
    "report": "报告结论必须有素材支撑、来源标注真实、无编造内容；摘要忠实呈现要点",
    "deep_research": "仅核对调研摘要和引用列表的一致性，检查中文表达是否通顺",
    "hot_news": "榜单条目与输入素材一致，无编造新闻，中文标题/摘要忠实原文",
}

# 意图 → (能力名, 附加输入抽取函数)
TEMPLATES = {
    "repo_analysis": "repo_analysis",
    "text_stats": "text_stats",
    "hot_news": "hot_news_digest",
    "mem0_add": "mem0_memory",
    "mem0_search": "mem0_memory",
    "repo_quality": "repo_quality",
    "browser": "browser_browse",
    "deep_research": "deep_research",
}


def _rule_intent(goal: str, scheduled: bool) -> str | None:
    """先尝试确定性规则，只有未命中的输入才请求模型。"""
    if re.match(r"^(帮我|请)?统计(一下)?(这段文本的|文本的)?(字数|字符数|行数|词频|文本)?[:：]", goal):
        return "text_stats"
    if re.match(r"^(平台改进|平台需求|改进 Aster)[:：]", goal):
        return "self_improve"
    # 规划执行前缀绝对优先：显式多步协作不许被单能力规则劫持（实测教训）
    if goal.startswith("规划执行：") or goal.startswith("规划执行:"):
        return "planned"
    # 复合目标连接词：单能力规则遇到它们让路给规划器（"全面调研"已归 deep_research 规则）
    COMPOSITE = bool(re.search(r"同时|然后|最后|并且|综合|分别", goal))
    if re.match(r"^(记住|记一下)", goal):
        return "mem0_add"
    if re.match(r"^(回忆|你记得|查一下记忆)", goal):
        return "mem0_search"
    # 定时/闹钟：带时间语义的提醒与周期任务——比待办更具体，先判（无时间的"提醒我"仍归待办）
    from .. import scheduler as job_sched
    if (re.match(r"^(帮我|请)?提醒我", goal)
            and (job_sched.parse_when(goal) or job_sched.looks_periodic(goal))):
        return "alarm"
    # "帮我定时一个任务10分钟""设个10分钟的倒计时"——用户真实说法不含"提醒我"（实测踩坑）
    if (re.search(r"定时|倒计时", goal)
            and re.search(r"\d+\s*(分钟|小时|秒)|每天|每隔", goal)
            and not GITHUB_RE.search(goal)):
        return "alarm"
    if not scheduled and job_sched.looks_periodic(goal) and re.search(r"推送|日报|执行|跑|总结|调研|分析|抓取|任务|提醒|比较|对比|统计", goal):
        return "schedule"
    # "去github找一个高星项目"：平台有联网调研与发现评估管线——不该落 chat 被否认（实测踩坑）
    if re.search(r"github", goal, re.IGNORECASE) and re.search(r"找|搜|查|推荐|高星|star", goal, re.IGNORECASE) \
            and not GITHUB_RE.search(goal):
        return "deep_research"
    # 待办：前缀强意图（"待办：X"/"帮我加个待办 X"/"提醒我 X"）；列出用固定短语。
    # 完成勾选故意不做对话路由——口语指代易错位，UI 点击才可靠
    if (re.match(r"^(帮我|请|给我)?(待办|todo)[:：]", goal, re.IGNORECASE)
            or re.match(r"^(帮我|请|给我)?(添加|加|记|新增)(一个|条|个)?待办", goal)
            or re.match(r"^(帮我|请)?提醒我", goal)):
        return "todo_add"
    if re.search(r"看看待办|待办列表|我的待办|列出待办", goal):
        return "todo_list"
    if len(repo_urls(goal)) > 1:
        return "repo_compare"
    if GITHUB_RE.search(goal) and re.search(r"质量|评分", goal) and not COMPOSITE:
        return "repo_quality"
    # 自动进化：显式要求平台自己去找/吸收开源项目补能力（task_gap 闭环）
    if re.search(r"自己进化|自主进化|自动进化|去找(一)?个.*项目|找个能做|集成(一)?个.{0,10}项目|吸收(一)?个", goal) \
            and not GITHUB_RE.search(goal):
        return "evolve"
    # 深度调研：自主联网调研主题出报告——该能力自带研究规划，不拆多步路径。
    # "全面调研"从复合连接词移出归本规则（本身就是单能力强意图）；带仓库链接/顺序复合仍让路
    if (re.search(r"深度调研|深入调研|全面调研", goal)
            and not GITHUB_RE.search(goal)
            and not re.search(r"同时|然后|再|最后|并且|综合|分别", goal)):
        return "deep_research"
    URL_RE = re.compile(r"https?://\S+")
    if URL_RE.search(goal) and re.search(r"浏览|打开|截图|看看这个网页", goal):
        return "browser"
    if GITHUB_RE.search(goal) and re.search(r"摘要|总结|翻译|写成|点评", goal):
        return "planned"  # 复合目标（分析+加工）→ 多步协作路径
    if GITHUB_RE.search(goal):
        return "repo_analysis"
    # 报告意图优先于热点：含"报告"的热点素材应产报告而非日报（实测路由教训）
    if re.search(r"(调研|生成|输出|写).{0,6}报告|报告[:：]", goal) and not GITHUB_RE.search(goal):
        return "report"
    if re.search(r"日报|热点", goal) and (len(goal) > 12 or "日报" in goal or scheduled):
        return "hot_news"
    if re.search(r"统计|字数|行数|词频", goal) and len(goal) < 60:
        return "text_stats"
    return None


def classify(goal: str, *, scheduled: bool = False) -> str:
    return classify_with_usage(goal, scheduled=scheduled)[0]


def classify_with_usage(goal: str, *, scheduled: bool = False) -> tuple[str, int]:
    """建任务之前的推理也消耗额度，调用方在任务入库时一并记账。"""
    intent = _rule_intent(goal, scheduled)
    if intent:
        return intent, 0
    used = 0
    if provider.available():
        try:
            answer, used = provider.chat_with_usage(
                [{"role": "user", "content": goal}],
                system=(
                    "你是任务意图分类器。只输出以下标签之一，不要解释：\n"
                    "repo_analysis（输入是 GitHub 仓库链接做分析）/ repo_quality（仓库健康度评分）/ "
                    "text_stats（仅限：统计字符数/行数/词频）/ hot_news（把给定的热点素材整理成日报）/ "
                    "report（把给定素材写成报告）/ deep_research（联网调研某主题出报告）/ "
                    "mem0_add（记住某事）/ mem0_search（查询记忆）/ "
                    "browser（浏览某网页）/ planned（能用上述能力组合完成的多步目标）/ "
                    "gap（是明确的任务请求，但上述任何能力在语义上都做不了——"
                    "比如格式转换/生成/计算/编码等平台没有的能力）/ "
                    "platform（对 Aster 平台自身的功能需求或改进建议，如界面、通知、设置、交互）/ "
                    "chat（普通对话，其他所有）。\n"
                    "关键：不要凑近似的标签——\"转成摩尔斯电码\"不是 text_stats（不是统计字数），"
                    "应选 gap。只有语义精确匹配才选对应能力。"
                ),
                max_tokens=20,
            )
            label = answer.strip().lower()
            if label in ("repo_analysis", "repo_quality", "text_stats", "hot_news",
                         "report", "deep_research", "mem0_add", "mem0_search",
                         "browser", "planned", "gap", "platform", "chat"):
                return label, used
        except codex_cli.CodexError:
            raise
        except Exception as e:  # 兼容旧模型的回退策略
            log.warning("意图分类模型调用失败，回落 chat: %s", e)
    return "chat", used


def create_task(conn: sqlite3.Connection, goal: str, project_id=None) -> int:
    intent, used = classify_with_usage(goal)
    return create_task_with_intent(conn, goal, intent, project_id, initial_tokens=used)


def create_task_with_intent(conn: sqlite3.Connection, goal: str, intent: str,
                            project_id=None, *, initial_tokens=0) -> int:
    now = int(time.time())
    with tx(conn):
        cur = conn.execute(
            "INSERT INTO tasks(goal, intent, status, project_id, created_at, updated_at, tokens_used) "
            "VALUES(?,?,?,?,?,?,?)",
            (goal.strip(), intent, tsm.PENDING, project_id, now, now, initial_tokens),
        )
        task_id = cur.lastrowid
        # 规划：Phase 1 即固定单步（能力型）或零步（chat 型）
        if intent in TEMPLATES:
            conn.execute(
                "INSERT INTO task_steps(task_id, seq, step_desc, status) VALUES(?,?,?,?)",
                (task_id, 1, f"调用能力 {TEMPLATES[intent]}", "pending"),
            )
    return task_id


def request_cancel(conn: sqlite3.Connection, task_id: int) -> bool:
    """无执行器的状态即时取消。已开始的任务先发信号，待进程停止再落终态。"""
    now = int(time.time())
    with tx(conn):
        cur = conn.execute(
            "UPDATE tasks SET cancel_requested=1, updated_at=? WHERE id=? AND status IN "
            "('pending','planning','executing','verifying','awaiting_user')", (now, task_id))
        if not cur.rowcount:
            return False
        idle = conn.execute(
            "UPDATE tasks SET status='cancelled',error=NULL WHERE id=? AND status IN ('pending','awaiting_user')",
            (task_id,))
        if idle.rowcount:
            _close_open_steps(conn, task_id, "已取消")
            gateway.invalidate(conn, task_id)
    return True


def _close_open_steps(conn, task_id, reason):
    conn.execute("UPDATE task_steps SET status='skipped',error=?,finished_at=? "
                 "WHERE task_id=? AND status IN ('pending','running')",
                 (reason, int(time.time()), task_id))


def _cancel_requested(conn, task_id):
    row = conn.execute("SELECT cancel_requested FROM tasks WHERE id=?", (task_id,)).fetchone()
    return not row or bool(row[0])


def _stop_requested(conn, task_id, *, finishing=False):
    if _cancel_requested(conn, task_id):
        _fail(conn, task_id, "已取消")
        return True
    reason = _budget_exceeded(conn, task_id, finishing=finishing)
    if reason:
        _fail(conn, task_id, reason)
        return True
    return False


def _set_status(conn, task_id, nxt):
    with tx(conn):
        row = conn.execute("SELECT status FROM tasks WHERE id=?", (task_id,)).fetchone()
        tsm.transition(row["status"], nxt)
        conn.execute("UPDATE tasks SET status=?, updated_at=? WHERE id=?",
                     (nxt, int(time.time()), task_id))


def _await_approval(conn, task_id, reason):
    with tx(conn):
        conn.execute("BEGIN IMMEDIATE")
        if _cancel_requested(conn, task_id):
            return _fail(conn, task_id, "已取消")
        if not gateway.has_pending(conn, task_id):
            return _fail(conn, task_id, "执行已被拒绝或审批超时")
        conn.execute("UPDATE tasks SET status='awaiting_user',error=?,updated_at=? WHERE id=?",
                     (reason, int(time.time()), task_id))


_running_tasks = set()
_lock = Lock()


def is_running(task_id: int) -> bool:
    with _lock:
        return task_id in _running_tasks


async def execute(task_id: int) -> None:
    with _lock:
        if task_id in _running_tasks:
            return
        _running_tasks.add(task_id)
    token = codex_cli.task_context.set(task_id)
    try:
        await _execute_locked(task_id)
        with closing(connect()) as conn:
            if not provider.codex_test() and gateway._get_setting(conn, "memory.distill", "0") == "1":
                row = conn.execute("SELECT result_summary FROM tasks WHERE id=? AND status='completed' "
                                   "AND intent NOT IN ('self_improve','platform','chat')", (task_id,)).fetchone()
                if row:
                    await asyncio.to_thread(_distill_memory, conn, task_id, row["result_summary"])
    finally:
        codex_cli.task_context.reset(token)
        with _lock:
            _running_tasks.discard(task_id)


async def _execute_locked(task_id: int) -> None:
    conn = connect()
    try:
        # 条件更新领取任务。晚到的后台回调不能重放已结束或仍待批准的任务。
        with tx(conn):
            conn.execute("BEGIN IMMEDIATE")
            if not queue.claim(conn, task_id):
                return
            claimed = conn.execute("UPDATE tasks SET status='planning',updated_at=? "
                                   "WHERE id=? AND status='pending'", (int(time.time()), task_id))
        finishing = bool((queue.current.get() or {}).get("finishing"))
        if not claimed.rowcount or _stop_requested(conn, task_id, finishing=finishing):
            return
        task = conn.execute("SELECT * FROM tasks WHERE id=?", (task_id,)).fetchone()
        intent = task["intent"]
        if intent == "evolve":
            if provider.codex_test():
                return _fail(conn, task_id, "Codex 测试模式不接入外部适配器，未执行搜索或安装")
            from ..evolution import autoevolve
            autoevolve.ensure_steps(conn, task_id)
            await autoevolve.run(conn, task_id, task["goal"])
            return
        if intent in ("self_improve", "platform"):
            from ..evolution import selfimprove
            selfimprove.ensure_steps(conn, task_id)
            await selfimprove.run(conn, task_id, task["goal"])
            return
        if intent in ("planned", "repo_compare"):
            from .execution import run_plan
            await run_plan(conn, task)
            return

        if intent in ("schedule", "alarm", "todo_add", "todo_list", "gap"):
            return _fail(conn, task_id, "该请求需要通过对话入口确认，未执行任何操作")

        # 展示摘要和完整下载件分开处理，只有完整正文经评审才能标记通过。
        if intent == "report":
            _set_status(conn, task_id, tsm.EXECUTING)
            materials = re.sub(r"^(帮我|请)?(用|把|将|根据|基于)?(.{0,12}?)?(调研|生成|输出|写)(一份|一个)?(.{0,8}?)报告[:：，,\s]*", "", task["goal"]).strip() or task["goal"]
            try:
                md, used = await asyncio.to_thread(_make_report, task["goal"], materials)
                _add_usage(conn, task_id, tokens=used)
                if _stop_requested(conn, task_id, finishing=True):
                    return
                from ..config import DATA_DIR
                rp = DATA_DIR / "reports"
                rp.mkdir(exist_ok=True)
                path = rp / f"report_task{task_id}_{int(time.time())}.md"
                path.write_text(md, encoding="utf-8")
                _set_status(conn, task_id, tsm.VERIFYING)
                if len(md) > 200:
                    summary = f"{md[:1200]}\n\n（完整报告见下载件）"
                    verdict, reason = await asyncio.to_thread(
                        _delivery_review, conn, task_id, intent, task["goal"], {"report": md})
                    summary += ("\n\n✓ 全文已通过模型评审，外部事实仍需核实。" if verdict == "通过"
                                else "\n\n⚠ 全文尚未通过评审，请核对下载件。")
                    _write_quality(conn, task_id, {"type": "report", "交付终检": verdict,
                                                   "长度校验": True, "gate_reason": reason})
                    _finish(conn, task_id, summary=summary, ref=str(path), partial=reason)
                else:
                    _fail(conn, task_id, "报告生成过短，未通过验证")
            except Exception as e:
                _fail(conn, task_id, f"报告生成失败：{e}")
            return

        # chat 型：无步骤，直接给交付（Phase 1 的对话即任务）
        if intent not in TEMPLATES:
            _set_status(conn, task_id, tsm.EXECUTING)
            if conn.execute("SELECT cancel_requested FROM tasks WHERE id=?", (task_id,)).fetchone()[0]:
                _fail(conn, task_id, "已取消")
                return
            goal = task["goal"]
            injection = "" if provider.codex_test() else memory_svc.context_injection(conn, goal)
            try:
                if await asyncio.to_thread(provider.available):
                    answer, used = await asyncio.to_thread(provider.chat_with_usage,
                        [{"role": "user", "content": goal}],
                        system=("你是 Aster，一个务实、诚实的任务助手。"
                                + ("无法完成任务时明确说明，不伪装成功。" )
                                + (f"\n\n{injection}" if injection else "")),
                    )
                    _add_usage(conn, task_id, tokens=used)
                else:
                    return _fail(conn, task_id, "未配置模型，请配置后重试，或使用文本统计、公开仓库分析等本地工具")
                # chat 的验证即"有非空回答"（轻量但语义完整：不验证不算成功）
                _set_status(conn, task_id, tsm.VERIFYING)
                if answer and answer.strip():
                    _finish(conn, task_id, summary=answer)
                else:
                    _fail(conn, task_id, "模型返回为空，任务未通过验证")
            except Exception as e:
                _fail(conn, task_id, f"对话失败：{e}")
            return

        # 能力型任务
        _set_status(conn, task_id, tsm.EXECUTING)
        cap_name = TEMPLATES[intent]
        cap = registry.get_active(conn, cap_name)
        step = conn.execute(
            "SELECT * FROM task_steps WHERE task_id=? ORDER BY seq LIMIT 1", (task_id,)
        ).fetchone()
        if not cap:
            _fail(conn, task_id, f"能力 {cap_name} 不可用（不存在或未启用）")
            return

        payload = await asyncio.to_thread(_build_payload, intent, task["goal"], conn, task_id)
        if _stop_requested(conn, task_id):
            return
        # 没有条目 → 尝试用 news_fetch 抓取（两能力串联的最小协作：抓原料→筛选排序）
        # 用户消息里的方向词（如"ai agent方向的"）作为抓取检索词
        if payload.get("_empty"):
            fetch_cap = registry.get_active(conn, "news_fetch")
            if not fetch_cap:
                _fail(conn, task_id,
                      "没有从你的消息中提取到热点条目，且热点抓取能力不可用。请直接粘贴条目。")
                return
            query = re.sub(r"^(帮我|请)?(把|将|用)?.{0,12}?(热点|新闻)?(整理|汇总|生成|做成)(成)?(一份)?(今日|今天|行业|AI)?(热点)?日报", "", task["goal"]).strip("，,。：: ")
            # HN 是英文源：方向词交 LLM 提取纯主题检索词（不带任务语义）
            topic_cn = query or "科技热点"
            if query and await asyncio.to_thread(provider.available):
                try:
                    q = (await asyncio.to_thread(_task_chat, conn, task_id,
                        [{"role": "user", "content": task["goal"]}],
                        system="提取用户想了解的主题的英文检索词（1-4个单词，只要主题本身，"
                               "不要任务动词如 digest/generator/news/summarize）。只输出检索词。",
                        max_tokens=20,
                    )).strip().strip('"`\n')
                    if 2 < len(q) < 60:
                        query = q
                except codex_cli.CodexError:
                    raise
                except Exception:
                    pass
                if _stop_requested(conn, task_id):
                    return
            fetch_res = await asyncio.to_thread(
                runner.run_capability, fetch_cap, task_id, None,
                {"query": query or None, "limit": 30}, timeout_s=60,
            )
            items = fetch_res.output.get("items") if fetch_res.ok else None
            if not items:
                # 定向检索零命中 → 回退抓 HN 首页（泛热点），仍失败才认输
                fetch_res = await asyncio.to_thread(
                    runner.run_capability, fetch_cap, task_id, None,
                    {"query": None, "limit": 30}, timeout_s=60,
                )
                items = fetch_res.output.get("items") if fetch_res.ok else None
                query = None
            if items:
                payload = {"topic": topic_cn, "top_n": 5, "items": items}
            else:
                _fail(conn, task_id, f"条目抓取失败：{fetch_res.error or '无结果'}。也可直接粘贴新闻条目重试。")
                return
        with tx(conn):
            conn.execute(
                "UPDATE task_steps SET status='running', input_json=?, started_at=? WHERE id=?",
                (json.dumps(payload, ensure_ascii=False), int(time.time()), step["id"]),
            )
        result = await asyncio.to_thread(
            runner.run_capability, cap, task_id, step["id"], payload,
            # 深度调研自带多轮检索+写作，普通能力 5 分钟上限对它不够
            timeout_s=900 if intent == "deep_research" else 300,
        )
        if _stop_requested(conn, task_id):
            return
        verified = result.ok and _verify(intent, result.output)
        error = result.error or ("" if verified else "结果未通过结构校验，请检查能力输出")
        with tx(conn):
            conn.execute(
                "UPDATE task_steps SET status=?,output_ref=?,error=?,finished_at=? WHERE id=?",
                ("pending" if result.pending_approval else "done" if verified else "failed",
                 result.output_path or None, error or None,
                 None if result.pending_approval else int(time.time()), step["id"]))
        if result.pending_approval:
            return _await_approval(conn, task_id, error)
        if not verified:
            return _fail(conn, task_id, error)
        cost = result.output.get("costs")
        if type(cost) in (int, float) and cost > 0:
            _add_usage(conn, task_id, usd=cost)
        if _stop_requested(conn, task_id):
            return
        if intent == "hot_news" and await asyncio.to_thread(provider.available):
            result.output = await _prefetch_pages(conn, task_id, result.output)
            if _stop_requested(conn, task_id):
                return
            result.output = await asyncio.to_thread(_enrich_hot_news, conn, task_id, result.output, result.output_path)
            if _stop_requested(conn, task_id):
                return
        _set_status(conn, task_id, tsm.VERIFYING)
        summary = _deliver(intent, result.output)
        sources = result.output.get("sources") or []
        verdict, reason = "未适用", ""
        if intent in DELIVERY_VERIFY:
            verdict, reason = await asyncio.to_thread(
                _delivery_review, conn, task_id, intent, task["goal"], {"summary": summary, "sources": sources})
        ref = result.output["report_path"] if intent == "deep_research" else result.output_path
        quality = {"type": "capability", "结构校验": True, "交付终检": verdict,
                   "evidence_sources": len(sources), "gate_reason": reason}
        if intent == "deep_research" and verdict != "未执行":
            quality["评审范围"] = "调研摘要和引用列表，不含报告全文"
            summary += "\n模型仅评审调研摘要和引用列表，报告全文请自行核验。"
        _write_quality(conn, task_id, quality)
        _finish(conn, task_id, summary=summary, ref=ref, partial=reason)
    except Exception as exc:
        if isinstance(exc, codex_cli.CodexError):
            return _fail(conn, task_id, str(exc))
        log.error("任务 %s 执行异常（%s）", task_id, type(exc).__name__)
        _fail(conn, task_id, f"任务执行异常（{type(exc).__name__}），请检查输入、模型与能力配置")
    finally:
        conn.close()


def _write_quality(conn: sqlite3.Connection, task_id: int, report: dict) -> None:
    """质量报告落库（各执行路径统一出口；失败不影响交付）"""
    try:
        with tx(conn):
            conn.execute("UPDATE tasks SET quality_json=? WHERE id=?",
                         (json.dumps(report, ensure_ascii=False), task_id))
    except Exception as e:
        log.info("质量报告写入失败（不影响交付）: %s", e)


async def _prefetch_pages(conn, task_id: int, output: dict) -> dict:
    """抓取榜单前 3 条的原文（web_fetch 能力），供摘要基于事实而非仅标题。
    任何失败静默跳过——原文是增强，不是依赖。"""
    items = output.get("top_items") or []
    targets = [it for it in items[:3] if it.get("url")]
    if not targets:
        return output
    cap = registry.get_active(conn, "web_fetch")
    if not cap:
        return output
    try:
        res = await asyncio.to_thread(
            runner.run_capability, cap, task_id, None,
            {"urls": [it["url"] for it in targets]}, timeout_s=60,
        )
        if not res.ok:
            return output
        by_url = {p.get("url"): p for p in res.output.get("pages", []) if p.get("ok")}
        for it in items:
            page = by_url.get(it.get("url"))
            if page:
                it["page_text"] = (page.get("text") or "")[:1500]
    except Exception as e:
        log.info("原文抓取跳过: %s", e)
    return output


def _make_report(goal: str, materials: str) -> tuple[str, int]:
    """结构化报告生成：固定模板约束（标题/日期/摘要/正文/结论/来源分级/未验证事项）"""
    md, used = provider.chat_with_usage(
        [{"role": "user", "content": f"原始请求：{goal}\n\n素材：\n{materials[:8000]}"}],
        system="你是分析报告撰写人。基于给定素材输出 Markdown 报告，结构固定："
               "# 标题\n> 日期与主题一行\n## 摘要（3句内）\n## 正文（2-4个小节，"
               "只使用素材中的事实，标注【素材】）\n## 结论与建议\n"
               "## 来源与证据分级（哪些来自素材事实、哪些是推断）\n## 未验证事项。\n"
               "素材没有的内容写明'素材未提供'，禁止编造数据。直接输出报告正文。",
        max_tokens=3000,
    )
    return md.strip(), used


def _task_chat(conn, task_id, messages, **options):
    """辅助调用也要在解析前记账，包括输出不符合约定的情况。"""
    text, used = provider.chat_with_usage(messages, **options)
    _add_usage(conn, task_id, tokens=used)
    return text


def _enrich_hot_news(conn, task_id, output: dict, output_path: str = "") -> dict:
    """热点榜单富化：逐条生成中文标题（翻译）+ 一句话摘要（≤60字）。
    成功后回写落盘文件——详情页/答案卡从文件加载，不回写则 UI 拿不到富化结果。
    失败静默降级回原始榜单——富化是增强不是前置条件。"""
    items = output.get("top_items") or []
    if not items or not provider.available():
        return output
    try:
        raw = _task_chat(conn, task_id,
            [{"role": "user", "content": json.dumps(
                [{"idx": i, "title": it.get("title", ""), "source": it.get("source", ""),
                  "page_text": it.get("page_text", "")}
                 for i, it in enumerate(items)], ensure_ascii=False)}],
            system="为每个条目输出 JSON：{\"items\":[{\"idx\":0,\"title_cn\":\"标题的忠实中文翻译\","
                   "\"summary_cn\":\"一句话中文摘要≤60字\",\"based_on\":\"原文|标题\"}]}。"
                   "规则：给了 page_text 的条目摘要必须基于原文事实并在 based_on 标“原文”；"
                   "没有原文的只依据标题，标“标题”，不得编造。只输出 JSON。",
            max_tokens=1500,
        )
        enriched = json.loads(raw[raw.index("{"): raw.rindex("}") + 1]).get("items", [])
        for e in enriched:
            i = e.get("idx")
            if isinstance(i, int) and 0 <= i < len(items):
                if e.get("title_cn"):
                    items[i]["title_cn"] = e["title_cn"]
                if e.get("summary_cn"):
                    items[i]["summary_cn"] = e["summary_cn"]
                    items[i]["summary_based"] = e.get("based_on", "标题")
        # 榜单 markdown 同步用中文标题重建，保持两处一致
        lines = [f"# {output.get('topic', '热点')} 日报"]
        for n, it in enumerate(items, 1):
            title = it.get("title_cn") or it.get("title", "")
            extra = f"——{it['summary_cn']}" if it.get("summary_cn") else ""
            lines.append(f"{n}. {title}（{it.get('source', '')}，热度 {it.get('weighted_score', 0)}）{extra}")
        output["digest_markdown"] = "\n".join(lines)
        output["enriched"] = True
        if output_path:
            from pathlib import Path
            Path(output_path).write_text(
                json.dumps(output, ensure_ascii=False, indent=2), encoding="utf-8")
    except codex_cli.CodexError:
        raise
    except Exception as e:
        log.info("热点富化失败，降级原榜单: %s", e)
    return output


def _eval_run_if(cond: str, outs: dict) -> bool | None:
    """run_if 求值：$N.key 真值 / == / != / contains 字面值。
    语法非法返回 None（校验层已挡，这里兜底当无条件执行）。"""
    from . import planner as planner_mod
    m = planner_mod.RUN_IF_RE.match(cond.strip())
    if not m:
        return None
    n, key, op, lit = int(m.group(1)), m.group(2), m.group(3), (m.group(4) or "")
    val = outs.get(n, {}).get(key)
    sval = (json.dumps(val, ensure_ascii=False) if isinstance(val, (dict, list))
            else str(val))
    if val is None:
        return False
    if not op:
        return bool(val) and sval not in ("None", "（上游输出缺失）")
    lit = lit.strip().strip("'\"")
    return {"==": sval == lit, "!=": sval != lit,
            "contains": lit in sval}.get(op, True)


# ---------- 成本护栏（设计：2026-11-05-batch-hardening §2） ----------
def _budgets(conn: sqlite3.Connection) -> tuple[int, float]:
    """预算阈值（settings 可调）：token 与美元双闸。默认值取保守档"""
    def _int(key, d):
        row = conn.execute("SELECT value FROM settings WHERE key=?", (key,)).fetchone()
        try:
            return int(row["value"]) if row else d
        except (TypeError, ValueError):
            return d
    def _float(key, d):
        row = conn.execute("SELECT value FROM settings WHERE key=?", (key,)).fetchone()
        try:
            return float(row["value"]) if row else d
        except (TypeError, ValueError):
            return d
    return _int("budget.max_tokens", 300000), _float("budget.max_cost_usd", 1.0)


def _add_usage(conn: sqlite3.Connection, task_id: int,
               tokens: int = 0, usd: float = 0.0) -> None:
    """任务用量记账（线程安全：自开短事务累加）"""
    if not task_id or (not tokens and not usd):
        return
    with tx(conn):
        conn.execute("UPDATE tasks SET tokens_used=tokens_used+?, cost_usd=cost_usd+? "
                     "WHERE id=?", (tokens, usd, task_id))


def _budget_exceeded(conn: sqlite3.Connection, task_id: int, *, finishing=False) -> str | None:
    """达到上限不能再发请求，但允许交付恰好用完预算的最后一步。"""
    row = conn.execute("SELECT tokens_used, cost_usd FROM tasks WHERE id=?",
                       (task_id,)).fetchone()
    if not row:
        return None
    max_tok, max_usd = _budgets(conn)
    job = queue.current.get()
    if job and job["task_id"] == task_id:
        if time.time() >= job["expires_at"]:
            return "后台任务已超过时间上限"
        max_tok = min(max_tok, job["max_tokens"])
    if row["tokens_used"] > max_tok or (not finishing and row["tokens_used"] == max_tok):
        return f"预算熔断：本任务已用 {row['tokens_used']} tokens（上限 {max_tok}）"
    if row["cost_usd"] > max_usd or (not finishing and row["cost_usd"] == max_usd):
        return f"预算熔断：本任务已耗 ${row['cost_usd']:.2f}（上限 ${max_usd:.2f}）"
    return None


def _llm_task(conn: sqlite3.Connection, task_id: int, payload: dict) -> "runner.RunResult":
    """通用文本加工步：prompt 作系统指令，text 作待加工内容"""
    from ..runtime.runner import RunResult
    try:
        text = payload.get("text", "")
        if isinstance(text, (dict, list)):
            text = json.dumps(text, ensure_ascii=False)
        ans, used = provider.chat_with_usage(
            [{"role": "user", "content": str(text)[:12000]}],
            system=str(payload.get("prompt") or "整理要点，输出简洁中文"),
        )
        _add_usage(conn, task_id, tokens=used)
        if not ans.strip():
            return RunResult(False, 2, {}, "模型没有返回文本")
        return RunResult(True, 0, {"text": ans.strip()})
    except codex_cli.CodexError as exc:
        return RunResult(False, 2, {}, str(exc), blocked=True)
    except Exception as e:
        return RunResult(False, 0, {}, f"文本加工失败：{e}")


def _delivery_review(conn, task_id, intent, goal, outputs):
    """在工作线程完成登录探测与评审，不能阻塞用户取消任务。"""
    reason = _budget_exceeded(conn, task_id)
    if reason:
        return "未执行", reason
    if not provider.available():
        return "未执行", "未配置模型或模型已停用，仅提供原始结果，未经模型复核"
    gate = _llm_verify(conn, task_id, DELIVERY_VERIFY[intent], goal, outputs)
    if not gate.output:
        return "未执行", gate.error or "未获得完整评审结果"
    if not gate.ok:
        return "未通过", gate.error or "模型评审未通过"
    return "通过", ""


def _llm_verify(conn: sqlite3.Connection, task_id: int, criteria: str,
                goal: str, outputs: dict) -> "runner.RunResult":
    """评审步（PRD §7.5）：LLM 按预设标准独立检查，不通过即失败——不伪装成功"""
    from ..runtime.runner import RunResult
    try:
        # 截断会让模型给没看到的内容背书，超出输入上限时明确保留待核对的结果。
        material = json.dumps(outputs, ensure_ascii=False)
        if len(material) > 16000:
            return RunResult(False, 4, {}, "评审材料超过 16000 字符，未执行完整评审")
        raw, used = provider.chat_with_usage(
            [{"role": "user",
              "content": f"目标：{goal}\n上游产出：{material}"}],
            system=f"你是独立评审。按标准判断产出是否合格：{criteria}\n"
                   f'只输出 JSON：{{"pass": true/false, "reason": "理由"}}',
            max_tokens=300,
        )
        _add_usage(conn, task_id, tokens=used)
        d = json.loads(raw[raw.index("{"): raw.rindex("}") + 1])
        ok = d.get("pass") is True
        return RunResult(ok, 0, {"pass": ok, "reason": d.get("reason", "")},
                         "" if ok else f"评审未通过：{d.get('reason', '')}")
    except Exception as e:
        return RunResult(False, 0, {}, f"评审执行失败：{e}")


def _build_payload(intent: str, goal: str, conn=None, task_id=None) -> dict:
    if intent == "repo_analysis":
        return {"repo_url": next(iter(repo_urls(goal)), "")}
    if intent == "hot_news":
        material = re.match(r"^[^：:\n]{0,60}日报[：:]\s*(.+)", goal, re.S)
        if material:
            titles = [t.strip() for t in re.split(r"[；;\n]+", material[1]) if t.strip()]
            return {"topic": "热点", "items": [{"title": title} for title in titles]}
        # 用 LLM 把用户粘贴的热点文本结构化为条目；没有可提取内容则如实失败（不编新闻）
        body = re.sub(r"^.{0,40}?[:：]", "", goal, count=1).strip() or goal
        if provider.available():
            try:
                raw = _task_chat(conn, task_id,
                    [{"role": "user", "content": body}],
                    system="从文本中提取新闻/热点条目，输出 JSON：{\"items\":[{\"title\":\"\",\"source\":\"\",\"category\":\"\",\"score\":热度数字0-100,\"age_hours\":发布距今小时数}]}。"
                           "score/age_hours 缺失时按内容合理估计。若文本中没有任何具体条目，输出 {\"items\":[]}。只输出 JSON。",
                    max_tokens=1500,
                )
                items = json.loads(raw[raw.index("{"): raw.rindex("}") + 1]).get("items", [])
                if items:
                    return {"topic": "行业热点", "top_n": 5, "items": items}
            except codex_cli.CodexError:
                raise
            except Exception as e:
                log.warning("热点条目结构化失败: %s", e)
        return {"_empty": True}  # 标记无条目：由执行层给出诚实失败说明
    if intent == "text_stats":
        # 去掉指令词，取余下文本为对象
        text = re.sub(r"^(帮我|请)?(统计|分析)?(一下)?(这段文本的?|这段话的?|文本的?)?(字符数|字数|行数|词频)?[:：，,\s]*", "", goal).strip()
        return {"text": text or goal}
    if intent == "mem0_add":
        return {"action": "add", "text": re.sub(r"^(记住|记一下)[:：，,\s]*", "", goal)}
    if intent == "deep_research":
        # 剥掉指令词取纯主题（如"帮我深度调研：Rust 生态趋势"→"Rust 生态趋势"）
        topic = re.sub(r"^(帮我|请)?(对我|对|关于)?(做|进行|来)?(一次|一个)?"
                       r"(深度|深入|全面)?调研[:：，,\s]*", "", goal).strip()
        return {"topic": topic or goal}
    if intent == "mem0_search":
        return {"action": "search",
                "query": re.sub(r"^(回忆|你记得|查一下记忆)(一下)?[:：，,\s]*", "", goal)}
    if intent == "repo_quality":
        return {"repo_url": next(iter(repo_urls(goal)), "")}
    if intent == "browser":
        url = re.search(r"https?://\S+", goal).group(0)
        instruction = re.sub(r"https?://\S+", "", goal)
        instruction = re.sub(r"^(帮我|请)?(用浏览器)?(浏览|打开|看看)(这个)?(网页)?", "",
                             instruction).strip("，,。:： ")
        return {"url": url, "instruction": instruction or "读取页面主要内容并总结要点"}
    return {}


def _verify(intent: str, output: dict) -> bool:
    """轻量结构校验：旗舰能力要求证据分级的两侧字段都存在"""
    if intent == "repo_analysis":
        return isinstance(output.get("verified"), dict) and isinstance(output.get("inferred"), dict)
    if intent == "text_stats":
        return type(output.get("chars")) is int and output["chars"] >= 0
    if intent == "hot_news":
        return bool(output.get("digest_markdown") and output.get("top_items"))
    if intent in ("mem0_add", "mem0_search"):
        return "added" in output or "results" in output
    if intent == "repo_quality":
        return type(output.get("score")) in (int, float)
    if intent == "browser":
        return isinstance(output.get("result"), str) and bool(output["result"].strip())
    if intent == "deep_research":
        # 报告文件与引用来源是证据底线：缺来源的报告无法核验，不算通过
        from ..runtime.artifacts import artifact
        try:
            return bool(output.get("sources")) and artifact(output["report_path"]).is_file()
        except (OSError, KeyError, TypeError):
            return False
    if intent == "repo_compare":
        return bool(output.get("summary") and output.get("repositories"))
    if intent == "web_fetch":
        return any(p.get("ok") for p in output.get("pages", []))
    return True


def _deliver(intent: str, output: dict) -> str:
    """交付摘要：结果优先、直给结论（PRD §4.5）"""
    if intent == "hot_news":
        return (f"{output.get('digest_markdown', '')}\n"
                f"（输入 {output.get('total_input')} 条，去重移除 {output.get('removed_duplicates')} 条同题报道）")
    if intent == "mem0_add":
        return f"已记住：{output.get('detail', '入库完成')}"
    if intent == "mem0_search":
        hits = output.get("results") or []
        if not hits:
            return "语义记忆里没有相关内容"
        return "召回记忆：\n" + "\n".join(f"- {h['memory']}（相似度 {h.get('score', 0):.2f}）"
                                        for h in hits[:5])
    if intent == "repo_quality":
        if "error" in output:
            return f"质量评分不可用：{output['error']}"
        checks = output.get("key_checks") or {}
        lines = [f"OpenSSF Scorecard 综合分：{output.get('score')}（{output.get('repo')}）"]
        for k, v in list(checks.items())[:6]:
            lines.append(f"  {k}: {v['score']}")
        return "\n".join(lines)
    if intent == "browser":
        return f"[浏览器] {output.get('result', '')[:800]}"
    if intent == "deep_research":
        # 摘要先行 + 来源数（PRD 证据分级：报告可下载，来源可核验）
        srcs = output.get("sources") or []
        return (f"{output.get('summary', '调研完成')}\n\n"
                f"（全文报告可下载：{output.get('report_path', '').split('/')[-1]}；"
                f"引用来源 {len(srcs)} 条）")
    if intent == "repo_analysis":
        v = output.get("verified", {})
        inf = output.get("inferred", {})
        lines = [
            f"项目定位：{inf.get('positioning', '（未识别）')}",
            f"语言构成：{v.get('languages', '')}",
            f"测试情况：{v.get('tests', '')}；许可证：{v.get('license', '未检出')}",
            f"最近提交：{v.get('last_commit', '')}",
            f"规模：约 {v.get('total_files', '?')} 个文件",
        ]
        risks = output.get("risks") or []
        if risks:
            lines.append("风险与限制：" + "；".join(risks[:3]))
        lines.append("（完整报告见任务详情，事实与推测已分级标注）")
        return "\n".join(lines)
    if intent == "text_stats":
        return (f"字符 {output.get('chars')}，行数 {output.get('lines')}，"
                f"分词 {output.get('tokens')} 个，高频词：{output.get('top_tokens', '')}")
    return str(output)[:500]


def _finish(conn, task_id: int, summary: str, ref: str = "", partial: str = "") -> None:
    """终态和结果必须原子可见，避免 SSE 收到完成后仍拿不到产物。"""
    with tx(conn):
        conn.execute("BEGIN IMMEDIATE")
        if _stop_requested(conn, task_id, finishing=True):
            return
        status = tsm.PARTIAL if partial else tsm.COMPLETED
        tsm.transition(conn.execute("SELECT status FROM tasks WHERE id=?", (task_id,)).fetchone()[0], status)
        _close_open_steps(conn, task_id, "未执行")
        conn.execute("UPDATE tasks SET status=?,result_summary=?,result_ref=?,error=?,updated_at=? WHERE id=?",
                     (status, summary, ref or None, partial or None, int(time.time()), task_id))


def _distill_memory(conn: sqlite3.Connection, task_id: int, summary: str) -> None:
    """P1 记忆蒸馏：任务结论回流 mem0（"跑过即学会"，此前结论只躺在任务库）。
    仅任务型（chat 不蒸）、由 memory.distill=1 启用；任何失败静默降级不影响交付。"""
    try:
        row = conn.execute("SELECT intent, goal FROM tasks WHERE id=?", (task_id,)).fetchone()
        if not row or row["intent"] == "chat" or not summary or len(summary) < 30:
            return
        s = conn.execute("SELECT value FROM settings WHERE key='memory.distill'").fetchone()
        if not s or s["value"] != "1":
            return
        cap = registry.get_active(conn, "mem0_memory")
        if not cap:
            return
        fact, used = provider.chat_with_usage(
            [{"role": "user",
              "content": f"目标：{row['goal'][:200]}\n结论：{summary[:1500]}"}],
            system="把任务目标与结论蒸馏成一条不超过 120 字的中文事实句（关键数字保留，"
                   "不带评价与推测，之后可用语义检索召回）。只输出这句句子。",
            max_tokens=200,
        )
        _add_usage(conn, task_id, tokens=used)
        if fact.strip():
            from ..runtime import runner as runner_mod
            runner_mod.run_capability(cap, task_id, None,
                                      {"action": "add", "text": fact.strip()}, timeout_s=90)
            log.info("任务 %s 结论已蒸馏入记忆", task_id)
    except Exception as e:
        log.info("任务 %s 记忆蒸馏降级跳过: %s", task_id, e)


def _fail(conn, task_id: int, error: str) -> None:
    with tx(conn):
        if not conn.in_transaction:
            conn.execute("BEGIN IMMEDIATE")
        row = conn.execute("SELECT status,cancel_requested FROM tasks WHERE id=?", (task_id,)).fetchone()
        if not row or row["status"] in tsm.TERMINAL:
            return
        cancelled = bool(row["cancel_requested"])
        _close_open_steps(conn, task_id, "已取消" if cancelled else "执行已停止")
        gateway.invalidate(conn, task_id)
        conn.execute("UPDATE tasks SET status=?, error=?, updated_at=? WHERE id=?",
                     (tsm.CANCELLED if cancelled else tsm.FAILED, None if cancelled else error,
                      int(time.time()), task_id))
