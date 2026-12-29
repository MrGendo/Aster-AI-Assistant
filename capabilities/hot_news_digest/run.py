"""对已有素材做确定性去重和排序，缺少热度时保留输入顺序。"""
import json
import math
import re
import sys
import unicodedata
from urllib.parse import urlsplit


def number(value, default=0):
    try:
        n = float(value)
        return max(0, n) if math.isfinite(n) else default
    except (TypeError, ValueError):
        return default


def digest(payload):
    items = payload.get("items")
    if not isinstance(items, list) or not 1 <= len(items) <= 100:
        raise ValueError("需要 1 至 100 条素材")
    topic = str(payload.get("topic") or "热点")[:80]
    limit = min(20, max(1, int(number(payload.get("top_n"), 5))))
    ranked = []
    for item in items:
        if not isinstance(item, dict) or not isinstance(item.get("title"), str):
            raise ValueError("每条素材都需要标题")
        title = item["title"].strip()[:500]
        if not title:
            raise ValueError("标题不能为空")
        url = str(item.get("url") or "").strip()
        parts = urlsplit(url)
        if parts.scheme not in ("http", "https") or not parts.hostname or parts.username:
            url = ""
        score = min(100, number(item.get("score"))) / (1 + number(item.get("age_hours")) / 24)
        ranked.append({"title": title, "url": url, "source": str(item.get("source") or "用户素材")[:80],
                       "weighted_score": round(score, 2)})

    titles, urls, unique = set(), set(), []
    for item in sorted(ranked, key=lambda x: -x["weighted_score"]):
        title = unicodedata.normalize("NFKC", item["title"]).casefold()
        key = re.sub(r"\s+", " ", title)
        url = item["url"].split("#")[0]
        if key in titles or (url and url in urls):
            continue
        titles.add(key)
        urls.add(url)
        unique.append(item)

    top = unique[:limit]
    lines = [f"# {topic} 日报"] + [f"{i}. {it['title']}（{it['source']}）"
                                    for i, it in enumerate(top, 1)]
    return {"topic": topic, "total_input": len(items), "removed_duplicates": len(items) - len(unique),
            "top_items": top, "digest_markdown": "\n".join(lines)}


if __name__ == "__main__":
    try:
        print(json.dumps(digest(json.load(sys.stdin)), ensure_ascii=False))
    except (ValueError, TypeError, AttributeError) as exc:
        print(json.dumps({"error": str(exc)}, ensure_ascii=False))
        sys.exit(4)
