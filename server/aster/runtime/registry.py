# 能力注册表：统一 descriptor（PRD §6.4 精简版）+ candidate/active 状态隔离
import json
import sqlite3
import time

from ..db import tx
from ..providers import router as provider
from . import sandbox

# 内置能力描述同时用作规划器的输入契约
BUILTIN = [
    {
        "name": "repo_compare", "kind": "tool", "risk_level": "L0", "entry": "repo_compare/run.py",
        "descriptor": {"name": "多仓证据对比", "purpose": "比较 2 至 5 个公开仓库的静态证据",
                       "input": "repositories 数组，元素含 url 和 report（完整 repo_analysis 结果）",
                       "output": "Markdown summary、repositories、missing 与 sources",
                       "cost": "纯本地", "limits": "不运行候选代码，不判断许可适用性"},
    },
    {
        "name": "hot_news_digest", "kind": "tool", "risk_level": "L0", "entry": "hot_news_digest/run.py",
        "descriptor": {"name": "热点日报", "purpose": "按规范化标题或相同链接去重，热度按时间衰减",
                       "input": "items（含 title 的对象数组），可选 topic、top_n",
                       "output": "digest_markdown、top_items", "cost": "纯本地",
                       "limits": "最多 200 条，不合并仅语义相似的标题"},
    },
    {
        "name": "repo_analysis",
        "kind": "task",
        "risk_level": "L0",  # 浅克隆只读分析（spec §8：L0 自动放行）
        "entry": "repo_analysis/run.py",
        "descriptor": {
            "name": "仓库初步分析",
            "purpose": "对公开 GitHub 仓库做定位/结构/测试/许可/活跃度/风险的初步分析，输出证据分级报告",
            "not_for": "私有仓库、深度代码审查（属后续阶段的评估能力）",
            "input": "repo_url（https://github.com/... 链接）",
            "output": "JSON 报告（verified 事实与 inferred 推测严格分开）",
            "cost": "网络浅克隆，约 5-60 秒；仓库超过 200MB 拒绝",
            "limits": "不做代码执行、不改任何文件；克隆仅落在系统沙箱目录",
        },
    },
    {
        "name": "text_stats",
        "kind": "tool",
        "risk_level": "L0",
        "entry": "text_stats/run.py",
        "descriptor": {
            "name": "文本统计",
            "purpose": "字符/行数/分词统计等确定性文本处理，无网络无模型",
            "not_for": "语义类任务",
            "input": "text（任意文本）",
            "output": "统计 JSON",
            "cost": "毫秒级，零成本",
            "limits": "纯本地计算",
        },
    },
    {
        "name": "replay_grade",
        "kind": "meta",  # 元能力：服务于主板进化的评估环节（PRD §8.2）
        "risk_level": "L0",  # 本地文件 + GLM 评分调用
        "entry": "replay_grade/run.py",
        "descriptor": {
            "name": "回放质量评分（promptfoo）",
            "purpose": "按验收标准给回放任务输出打分（llm-rubric），补齐回放实验的质量维度",
            "not_for": "执行任务本身；需要精确断言的场景（应写死规则而非 LLM 评分）",
            "input": "{\"items\": [{\"name\", \"output\", \"criteria\"}]}",
            "output": "逐项 pass/fail + 理由 + 质量通过率",
            "cost": "每项一次 GLM 评分调用",
            "limits": "promptfoo 本地安装（tools/pf）；输出截断 800 字",
        },
    },
    {
        "name": "browser_browse",
        "kind": "task",
        "risk_level": "L1",  # 可交互（点击/输入），默认需确认；指令固定附加只读约束
        "entry": "browser_browse/run.py",
        "descriptor": {
            "name": "浏览器浏览（browser-use）",
            "purpose": "读取 JS 渲染的动态页面、需要滚动/点击后才可见的内容，返回结果文本",
            "not_for": "静态页面（用 web_fetch 更快）、需要登录的操作、批量抓取",
            "input": "{\"url\": \"...\", \"instruction\": \"要获取什么\", \"max_steps\": 8}",
            "output": "结果文本（≤4000字）",
            "cost": "每步一次 LLM 调用 + 无头浏览器，约 10-60 秒/任务",
            "limits": "步数上限 15；指令固定附加禁止提交表单/登录的只读约束",
        },
    },
    {
        "name": "mem0_memory",
        "kind": "task",
        "risk_level": "L0",  # 本地存储 + 与对话同源的 GLM 调用
        "entry": "mem0_memory/run.py",
        "descriptor": {
            "name": "语义记忆（mem0）",
            "purpose": "自然语言读写长期语义记忆：自动提取事实入库、按语义相似度检索（替代关键词 LIKE）",
            "not_for": "需要精确匹配/结构化过滤的记忆操作（走内置 memories 表）",
            "input": "{\"action\": \"add|search\", \"text\"|\"query\": \"...\"}",
            "output": "add 确认 / search 命中记忆列表（含相似度）",
            "cost": "add 一次 LLM 提取；search 本地向量查询秒级",
            "limits": "chroma 本地库（data/mem0_store）；嵌入为本地 bge-small-zh",
        },
    },
    {
        "name": "repo_quality",
        "kind": "tool",
        "risk_level": "L0",
        "entry": "repo_quality/run.py",
        "descriptor": {
            "name": "仓库质量评分（OpenSSF Scorecard）",
            "purpose": "查询仓库的客观健康度：维护状态/CI 测试/代码评审/安全策略等，0-10 聚合分",
            "not_for": "主观实用性判断（归 LLM 评估）；未被 Scorecard 收录的小众仓库",
            "input": "{\"repo_url\": \"https://github.com/...\"}",
            "output": "score + 关键检查项明细",
            "cost": "一次只读 API 调用，秒级，免密钥",
            "limits": "仅白名单主机；数据来自 OpenSSF 定期扫描",
        },
    },
    {
        "name": "web_fetch",
        "kind": "tool",
        "risk_level": "L0",  # 只读 GET；SSRF 防护在 worker 内强制（内网段拒绝+逐跳校验）
        "entry": "web_fetch/run.py",
        "descriptor": {
            "name": "网页抓取",
            "purpose": "抓取网页正文（≤3000字）供摘要富化等下游使用",
            "not_for": "需要 JS 渲染的页面、下载二进制",
            "input": "{\"urls\": [\"https://...\"]}（≤5 条）",
            "output": "{\"pages\": [{url, ok, title, text}]}",
            "cost": "每页一次只读请求，秒级",
            "limits": "仅 text/html 与 text/plain；512KB 上限；内网/保留地址一律拒绝",
        },
    },
    {
        "name": "llm_task",
        "kind": "task",
        "risk_level": "L0",  # 进程内模型调用（同 chat），无子进程无副作用
        "entry": "(in-process)",
        "descriptor": {
            "name": "通用文本加工（LLM）",
            "purpose": "摘要/翻译/改写/整理等任意文本加工，作为协作链的通用加工步骤",
            "not_for": "确定性计算、需要精确计数的任务",
            "input": "{\"prompt\": \"加工指令\", \"text\": \"待加工内容（可 $N.key 引用上游）\"}",
            "output": "{\"text\": \"加工结果\"}",
            "cost": "一次模型调用",
            "limits": "不访问网络不读写文件；输出为生成内容需评审步把关",
        },
    },
    {
        "name": "deep_research",
        "kind": "task",
        "risk_level": "L1",  # 联网检索 + 付费 token 消耗，默认需确认
        "entry": "deep_research/run.py",
        "descriptor": {
            "name": "深度调研（gpt-researcher）",
            "purpose": "对任意主题自主联网调研：生成研究问题→检索→抓取→去重→综合，产出带引用来源的中文报告",
            "not_for": "基于已有任务素材的汇总（用 report）；单页抓取（用 web_fetch）；仓库分析（用 repo_analysis）",
            "input": "{\"topic\": \"调研主题\", \"max_words\": 1500}",
            "output": "report_path（markdown 报告）+ sources 引用来源列表",
            "cost": "约 2-5 分钟；每次调研多轮 LLM 调用 + 检索请求",
            "limits": "duckduckgo 免费检索；GLM（anthropic 路由）+ 本地 bge 嵌入；15 分钟超时",
        },
    },
    {
        "name": "news_fetch",        "kind": "tool",
        "risk_level": "L0",
        "entry": "news_fetch/run.py",
        "descriptor": {
            "name": "热点抓取（Hacker News）",
            "purpose": "从 HN 公开 API 拉取条目作为热点日报的原料；支持按关键词检索",
            "not_for": "中文站内热点（数据源后续扩展）",
            "input": "query（可选关键词）、limit（默认30）",
            "output": "条目数组 JSON",
            "cost": "一次只读 HTTP 请求，秒级",
            "limits": "仅白名单主机 hn.algolia.com；只读",
        },
    },
]


# 测试模式只开放已核查的内置工具。新适配器和自行连接模型的扩展不能继承本机登录。
_CODEX_TOOLS = {"text_stats", "hot_news_digest", "repo_analysis", "repo_compare",
                "repo_quality", "web_fetch", "news_fetch", "llm_task", "llm_verify"}


def unavailable_in_test(name: str) -> bool:
    if sandbox.enabled() and name not in sandbox.ALLOWED and name not in ("llm_task", "llm_verify"):
        return True
    return provider.codex_test() and name not in _CODEX_TOOLS


def ensure_builtin(conn: sqlite3.Connection) -> None:
    """启动时登记/刷新内置能力；内置能力默认 active（自研、白名单内、已随代码评审）"""
    now = int(time.time())
    for cap in BUILTIN:
        row = conn.execute("SELECT id,source FROM capabilities WHERE name=?", (cap["name"],)).fetchone()
        with tx(conn):
            if row:
                if row["source"] != "builtin":
                    continue
                conn.execute(
                    "UPDATE capabilities SET descriptor_json=?, entry=?, updated_at=? WHERE id=?",
                    (json.dumps(cap["descriptor"], ensure_ascii=False), cap["entry"], now, row["id"]),
                )
            else:
                conn.execute(
                    "INSERT INTO capabilities(name, kind, descriptor_json, status, source, "
                    "version, risk_level, entry, created_at, updated_at) VALUES(?,?,?,?,?,?,?,?,?,?)",
                    (
                        cap["name"], cap["kind"],
                        json.dumps(cap["descriptor"], ensure_ascii=False),
                        "active", "builtin", "0.1.0", cap["risk_level"],
                        cap["entry"], now, now,
                    ),
                )


def get_active(conn: sqlite3.Connection, name: str) -> sqlite3.Row | None:
    """取用能力必须限定 active 状态——candidate 与正式能力在调用侧严格隔离（PRD §5.8）"""
    return conn.execute(
        "SELECT * FROM capabilities WHERE name=? AND status='active'", (name,)
    ).fetchone()
