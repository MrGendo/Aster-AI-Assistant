# Stage 3 规划器：目标 + 能力清单 → 多步计划（DAG-lite，顺序引用即无环）
# 铁律：计划必过硬校验；非法计划返回 None，由执行器明确记录失败原因
import json
import re
import sqlite3

from ..gateway.core import _get_setting
from ..log import get_logger
from ..providers import router as provider
from ..runtime import registry

log = get_logger("planner")
REF_RE = re.compile(r"\$(\d{1,6})\.(\w+)")

MAX_STEPS = 6  # 失控闸一：步数上限（PRD §7.6）

# run_if 条件语法：$N.key（真值）/ == / != / contains 字面值（P1 条件步骤）
RUN_IF_RE = re.compile(r"^\$(\d{1,6})\.(\w+)(?:\s*(==|!=|contains)\s*(.+))?$")

PLAN_PROMPT = """你是任务规划器。基于目标与可用能力清单，产出多步协作计划。
只输出 JSON：{{"steps":[{{"seq":1,"capability":"能力名","desc":"这步做什么",
 "input":{{"键":"字面值 或 $步骤序号.输出键"}},"output_key":"本步产出的键名",
 "fallback":["备用能力名"],"on_fail":"abort|skip|retry",
 "run_if":"$前步序号.输出键 == 字面值（可选，条件不满足自动跳过该步）",
 "verify":"通过标准（llm_verify 步必填）"}}]}}
规则：只使用清单内的能力；每步必须声明 output_key；input 引用格式为 $步骤序号.输出键，
且输出键必须是被引用步声明的 output_key（引用整份输出就用那步的 output_key）；不超过 {n} 步；
简单目标用单步；无法用清单能力完成的部分不要编造步骤。
on_fail 策略：核心产出步骤用 abort（失败终止）；富化/评分等辅助步骤用 skip（失败跳过不阻断）；
网络类不稳定步骤可用 retry（失败重试一次）。
run_if 用于"上游结果不同走不同分支"（如 $1.found == 否 则跳过深加工）；不需要条件就不填。
质量门：产出报告/综合结论/对外引用数据的步骤之后，必须跟一个 llm_verify 评审步
（capability 填 llm_verify，verify 写明基于用户目标的通过标准，input 引用该步产出）。
目标：{goal}
可用能力（含近期成功率）：{caps}"""

REPLAN_PROMPT = """你是任务重规划器。原计划执行中失败，基于已完成产出重新规划**剩余**步骤。
只输出 JSON（同计划格式）。
规则：新步骤 seq 从 {next_seq} 开始连续编号（避免与已完成步骤撞号）；
引用已完成步骤的产出处用 $原序号.输出键（见下方已完成清单）；只产出剩余工作；
失败根因要规避（换能力或换输入）；不超过 {n} 步；每步声明 output_key 与 on_fail。
原目标：{goal}
已完成步骤（seq: 描述 → 可引用键）：{done}
失败步骤：{failed}
原计划未执行的步骤（供参考，可改写）：{remaining}
可用能力（含近期成功率）：{caps}"""


def _cap_lines(conn: sqlite3.Connection) -> str:
    rows = conn.execute(
        "SELECT c.name, c.descriptor_json, c.risk_level, s.ok, s.calls "
        "FROM capabilities c LEFT JOIN capability_stats s ON s.capability_id=c.id "
        "WHERE c.status='active'"
    ).fetchall()
    # 提案只改变规划器看到的候选集，不得借提示或排序启用已停用的能力。
    order = json.loads(_get_setting(conn, "evo.cap_order", "[]"))
    enabled = json.loads(_get_setting(conn, "evo.cap_enabled", "[]"))
    hint = json.loads(_get_setting(conn, "evo.route_hint", '""'))
    lines = []
    if isinstance(hint, str) and hint:
        lines.append(f"人工审核的路由偏好（仅供参考）：{hint[:300]}")
    if isinstance(order, list) and order:
        rows.sort(key=lambda r: order.index(r["name"]) if r["name"] in order else len(order))
    for r in rows:
        if isinstance(enabled, list) and enabled and r["name"] not in enabled:
            continue
        d = json.loads(r["descriptor_json"])
        rate = f"{r['ok']}/{r['calls']}" if r["calls"] else "新"
        lines.append(f"- {r['name']}：{d.get('purpose', '')}｜输入 {d.get('input', '')}"
                     f"｜成功率 {rate}")
    return "\n".join(lines)


def _strings(value):
    if isinstance(value, dict):
        for child in value.values():
            yield from _strings(child)
    elif isinstance(value, list):
        for child in value:
            yield from _strings(child)
    elif isinstance(value, str):
        yield value


def input_references(step: dict) -> set[tuple[int, str]]:
    """评审必须实际收到被评审的产物，用产物判断是否运行不算传入材料。"""
    return {(int(n), key) for value in _strings(step.get("input"))
            for n, key in REF_RE.findall(value)}


def references(step: dict) -> set[tuple[int, str]]:
    """校验、建图和调度共用一套引用规则，条件本身也是依赖。"""
    refs = input_references(step)
    if cond := step.get("run_if"):
        match = RUN_IF_RE.fullmatch(cond.strip())
        refs.add((int(match[1]), match[2]))
    return refs


def resolve(value, outputs: dict):
    """整值引用保留数组和对象类型，只有嵌入句子的引用才转成文本。"""
    if isinstance(value, dict):
        return {k: resolve(v, outputs) for k, v in value.items()}
    if isinstance(value, list):
        return [resolve(v, outputs) for v in value]
    if not isinstance(value, str):
        return value

    def lookup(match):
        n, key = int(match[1]), match[2]
        if n not in outputs or key not in outputs[n]:
            raise ValueError(f"缺少上游产出 {match[0]}")
        return outputs[n][key]

    def render(match):
        obj = lookup(match)
        return obj if isinstance(obj, str) else json.dumps(obj, ensure_ascii=False)

    exact = REF_RE.fullmatch(value)
    return lookup(exact) if exact else REF_RE.sub(render, value)


def validate_plan(plan: dict, conn: sqlite3.Connection, known_keys: dict[int, set] | None = None,
                  start: int | None = None) -> list[dict]:
    """只接受连续、唯一的步骤和已声明的前向数据流。重规划从指定的新序号开始。"""
    steps = plan.get("steps") if isinstance(plan, dict) else None
    if not isinstance(steps, list) or not 1 <= len(steps) <= MAX_STEPS:
        return []
    seen = dict(known_keys or {})
    if start is None:
        start = steps[0].get("seq", max(seen) + 1) if seen and isinstance(steps[0], dict) else 1
    if type(start) is not int or start <= max(seen, default=0):
        return []
    checked = []
    for seq, raw in enumerate(steps, start):
        if not isinstance(raw, dict):
            return []
        st = {"seq": seq, "input": {}, "output_key": "output", **raw}
        if type(st["seq"]) is not int or st["seq"] != seq or not isinstance(st["input"], dict):
            return []
        if not isinstance(st["output_key"], str) or not re.fullmatch(r"\w{1,64}", st["output_key"]):
            return []
        name = st.get("capability")
        if not isinstance(name, str) or not isinstance(st.get("desc", ""), str):
            return []
        if name == "llm_verify":
            if not isinstance(st.get("verify"), str) or not st["verify"].strip():
                return []
            if not input_references(st):
                return []
        elif not registry.get_active(conn, name):
            return []
        fallback = st.get("fallback", [])
        if (not isinstance(fallback, list) or len(fallback) > 3
                or any(not isinstance(c, str) or c in (name, "llm_task", "llm_verify")
                       or not registry.get_active(conn, c) for c in fallback)
                or (fallback and name in ("llm_task", "llm_verify"))):
            return []
        cond = st.get("run_if")
        if cond and (not isinstance(cond, str) or not RUN_IF_RE.fullmatch(cond.strip())):
            return []
        if any(key not in seen.get(n, ()) for n, key in references(st)):
            return []
        mode = str(st.get("on_fail") or "abort")
        st["on_fail"] = ("skip" if "skip" in mode else "retry" if "retry" in mode else "abort")
        if name == "llm_verify":
            st["on_fail"] = "abort"
        checked.append(st)
        seen[seq] = {st["output_key"]}
    return checked


def make_plan(conn: sqlite3.Connection, goal: str,
               task_id: int | None = None) -> list[dict] | None:
    """LLM 生成计划 → 硬校验 → 合法步骤列表；任何失败返回 None"""
    if not provider.available():
        return None
    try:
        raw, used = provider.chat_with_usage(
            [{"role": "user", "content": goal}],
            system=PLAN_PROMPT.format(n=MAX_STEPS, goal=goal, caps=_cap_lines(conn)),
            max_tokens=1200,
        )
        if task_id and used:
            from .core import _add_usage
            _add_usage(conn, task_id, tokens=used)
        plan = json.loads(raw[raw.index("{"): raw.rindex("}") + 1])
    except Exception as e:
        log.info("计划生成失败: %s", e)
        return None
    return validate_plan(plan, conn) or None


def replan(conn: sqlite3.Connection, goal: str, done: list[dict],
           failed: dict, remaining: list[dict], next_seq: int,
           task_id: int | None = None) -> list[dict] | None:
    """重规划：失败后基于已完成产出生成剩余步骤。新步 seq 从 next_seq 续编（防撞号），
    引用已完成步用原 seq。done 项形如 {"seq","desc","keys":[输出键]}；失败返回 None。"""
    if not provider.available():
        return None
    done_lines = [f"{d['seq']}: {d['desc']} → 可引用键 {','.join(d['keys'])}" for d in done]
    try:
        raw, used = provider.chat_with_usage(
            [{"role": "user", "content": goal}],
            system=REPLAN_PROMPT.format(
                n=MAX_STEPS, next_seq=next_seq, goal=goal,
                done="\n".join(done_lines) or "（无）",
                failed=f"步骤{failed.get('seq')}（{failed.get('desc')}）失败：{failed.get('error')}",
                remaining=json.dumps(
                    [{k: st.get(k) for k in ("capability", "desc", "input", "output_key")}
                     for st in remaining], ensure_ascii=False),
                caps=_cap_lines(conn)),
            max_tokens=1200,
        )
        if task_id and used:
            from .core import _add_usage
            _add_usage(conn, task_id, tokens=used)
        plan = json.loads(raw[raw.index("{"): raw.rindex("}") + 1])
        # 键名宽容：LLM 常把 steps 写成 plan（实测两次拒因之一）
        if isinstance(plan, dict) and not plan.get("steps") and isinstance(plan.get("plan"), list):
            plan = {"steps": plan["plan"]}
    except Exception as e:
        log.info("重规划失败: %s", e)
        return None
    known = {d["seq"]: set(d["keys"]) for d in done}
    steps = validate_plan(plan, conn, known_keys=known, start=next_seq)
    if not steps:
        # 拒因留痕：没有它只能盲猜 LLM 违了哪条契约
        log.info("重规划未通过硬校验")
    return steps or None


REVIEW_PROMPT = """你是计划质量评审（对应"方案设计评审"环节）。按检查单审查这份多步计划，
只输出 JSON：{{"issues":["问题1","问题2"]}}（无问题输出 {{"issues":[]}}）。
检查单：
1. 产出报告/结论/对外引用数据的步骤之后是否都有 llm_verify 评审步把关？
2. 涉及联网/浏览/外部资源（L1 风险）的步骤是否声明了 fallback 或 on_fail？
3. 各步骤验收是否可判（desc/output_key 是否明确）？
4. 依赖引用是否让关键产出必然被使用（有无孤儿产出）？
目标：{goal}
计划：{steps}"""


def review_plan(conn: sqlite3.Connection, task_id: int | None,
                goal: str, steps: list[dict]) -> list[dict]:
    """方案级质量评审：发现问题带清单重生成一次（仍过硬校验）；
    重生成失败/无效则用原计划（评审是增强不是阻断）。token 入账。"""
    if not provider.available():
        return steps
    try:
        raw, used = provider.chat_with_usage(
            [{"role": "user", "content": goal}],
            system=REVIEW_PROMPT.format(
                goal=goal, steps=json.dumps(steps, ensure_ascii=False)[:3000]),
            max_tokens=400)
        if task_id and used:
            from ..orchestrator.core import _add_usage
            _add_usage(conn, task_id, tokens=used)
        d = json.loads(raw[raw.index("{"): raw.rindex("}") + 1])
        issues = [i for i in (d.get("issues") or []) if isinstance(i, str) and i.strip()]
    except Exception as e:
        log.info("计划评审执行失败（用原计划）: %s", e)
        return steps
    if task_id:
        from .core import _budget_exceeded
        from ..runtime.runner import cancelled
        if _budget_exceeded(conn, task_id) or cancelled(conn, task_id):
            return steps
    if not issues:
        log.info("计划评审通过，无问题")
        return steps
    log.info("计划评审发现 %d 个问题，重新生成", len(issues))
    try:
        raw2, used2 = provider.chat_with_usage(
            [{"role": "user", "content": goal}],
            system=PLAN_PROMPT.format(n=MAX_STEPS, goal=goal, caps=_cap_lines(conn))
            + "\n\n上一版计划评审发现以下问题，必须全部修复：\n- " + "\n- ".join(issues),
            max_tokens=1200)
        if task_id and used2:
            from ..orchestrator.core import _add_usage
            _add_usage(conn, task_id, tokens=used2)
        plan2 = json.loads(raw2[raw2.index("{"): raw2.rindex("}") + 1])
        if isinstance(plan2, dict) and not plan2.get("steps") and isinstance(plan2.get("plan"), list):
            plan2 = {"steps": plan2["plan"]}
        steps2 = validate_plan(plan2, conn)
        return steps2 or steps
    except Exception as e:
        log.info("评审修补重生成失败（用原计划）: %s", e)
        return steps
