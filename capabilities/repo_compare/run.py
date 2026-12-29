"""汇总并行仓库分析结果。只给出可复核的初筛依据，不把文件存在等同于质量。"""
import json
import sys


def compare(repos: list) -> dict:
    if not isinstance(repos, list) or not 2 <= len(repos) <= 4:
        raise ValueError("一次请提供 2 至 4 个不同的 GitHub 仓库")
    lines = ["# 仓库对比", ""]
    candidates = []
    for repo in repos:
        url, report = repo["url"], repo["report"]
        facts = report["verified"]
        title = url.rstrip("/").split("github.com/")[-1]
        manifests = "、".join(facts.get("manifests", [])) or "未识别常见根目录依赖清单"
        lines.extend([
            f"## [{title}]({url})",
            "项目自述（未核验）：" + report["inferred"]["positioning"],
            f"- 语言与文件数：{facts['languages']}，共 {facts['total_files']} 个文件",
            f"- 接入线索：{manifests}",
            f"- 测试与许可：{facts['tests']}，{facts['license']}",
            f"- 最近提交：{facts['last_commit']}",
            "- 待核对：" + ("、".join(report.get("risks", [])) or "实际运行效果与依赖兼容性"),
            "",
        ])
        if facts.get("test_files") and facts["license"] != "未检出" and facts.get("manifests"):
            candidates.append(title)
    lines += ["## 初筛建议", "可优先验证 " + "、".join(candidates) + "，其测试文件、许可文件和依赖清单齐全。"
              if candidates else "没有仓库同时检出测试文件、许可文件和根目录依赖清单，建议先补齐这些证据。",
              "仅检查浅克隆得到的文件和提交信息，未执行项目、核验许可条款或测量性能。"]
    return {"summary": "\n".join(lines), "sources": [r["url"] for r in repos], "repositories": repos}


if __name__ == "__main__":
    try:
        print(json.dumps(compare(json.load(sys.stdin)["repos"]), ensure_ascii=False))
    except (ValueError, KeyError, TypeError):
        print(json.dumps({"error": "仓库分析材料不完整，无法比较"}, ensure_ascii=False))
        sys.exit(4)
