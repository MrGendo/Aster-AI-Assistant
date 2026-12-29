"""只读比较已采集的仓库事实，缺失的样本单列，不用模型补全。"""
import json
import re
import sys

REPO = re.compile(r"https://github\.com/[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+")


def compare(rows: list) -> dict:
    if not isinstance(rows, list) or not 2 <= len(rows) <= 5:
        raise ValueError("请提供 2 至 5 个不同的公开仓库")
    evidence, missing = [], []
    for row in rows:
        url = row["url"]
        if not REPO.fullmatch(url):
            raise ValueError("仓库来源无效")
        report = row.get("report") or {}
        facts = report.get("verified")
        if not facts or report.get("repo_url") != url:
            missing.append(url)
            continue
        evidence.append({"url": url, "verified": facts, "risks": report.get("risks", [])})
    if not evidence:
        raise ValueError("没有可核验的仓库样本，请检查仓库地址和网络")
    lines = [f"## 仓库对比（采集到 {len(evidence)}/{len(rows)} 个）", "",
             "| 仓库 | 主要语言 | 测试相关文件 | 许可文件 | 最近提交 |",
             "| --- | --- | ---: | --- | --- |"]
    for item in evidence:
        url, v = item["url"], item["verified"]
        commit = v.get("commit", "")
        link = f"{url}/tree/{commit}" if re.fullmatch("[a-f0-9]{40}", commit) else url
        lines.append(f"| [{url.split('github.com/')[-1]}]({link}) | {v['languages']} | "
                     f"{v['test_files']} | {'有' if v['license_files'] else '未检出'} | "
                     f"{v['last_commit'][:10]} |")
    lines.extend(["", "### 接入前建议"])
    for item in evidence:
        v = item["verified"]
        reasons = []
        if not v["license_files"]:
            reasons.append("先确认许可")
        if not v["test_files"]:
            reasons.append("先补充冒烟测试")
        if not v["manifests"]:
            reasons.append("核对运行环境和安装方式")
        action = "、".join(reasons) or "已发现许可文件、测试和依赖清单，可优先做隔离验证"
        manifests = "、".join(v["manifests"][:5]) or "未检出"
        lines.append(f"- {item['url'].rsplit('/', 1)[1]}（两层内清单 {manifests}）{action}。")
    if missing:
        lines.append("\n以下仓库未能采集，已排除在建议之外。\n" + "\n".join(f"- {u}" for u in missing))
    lines.append("\n基于默认分支快照，仅统计文件与最近提交。未执行仓库代码，测试通过率、许可适用性和业务匹配度仍需人工核实。")
    return {"summary": "\n".join(lines), "repositories": evidence, "missing": missing,
            "sources": [r["url"] for r in evidence]}


if __name__ == "__main__":
    try:
        print(json.dumps(compare(json.load(sys.stdin)["repositories"]), ensure_ascii=False))
    except (ValueError, KeyError, TypeError, AttributeError):
        print(json.dumps({"error": "无法形成对比，请检查仓库地址、采集结果和网络"}))
        sys.exit(4)
