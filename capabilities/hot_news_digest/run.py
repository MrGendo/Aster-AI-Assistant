"""本地日报整理。原文保留，去重后按热度和时间排序，无分数时保留输入次序。"""
import json
import math
import re
import sys
import unicodedata
from urllib.parse import urlsplit


def digest(payload: dict) -> dict:
    items = payload["items"]
    limit = payload.get("top_n", 5)
    if not isinstance(items, list) or not 1 <= len(items) <= 200 or not 1 <= limit <= 30:
        raise ValueError
    ranked = []
    for item in items:
        title = " ".join(item["title"].split())[:500]
        if not title:
            raise ValueError
        url = item.get("url", "")
        parsed = urlsplit(url)
        if parsed.scheme not in {"http", "https"} or not parsed.hostname or parsed.username:
            url = ""
        score, age = float(item.get("score") or 0), float(item.get("age_hours") or 0)
        if not math.isfinite(score) or not math.isfinite(age):
            raise ValueError
        weighted = round(max(0, min(score, 100)) / (1 + max(age, 0) / 24), 2)
        ranked.append({"title": title, "source": str(item.get("source") or "用户素材")[:80],
                       "category": str(item.get("category") or "")[:80], "url": url,
                       "weighted_score": weighted})
    titles, urls, unique = set(), set(), []
    for item in sorted(ranked, key=lambda x: -x["weighted_score"]):
        key = re.sub(r"\W+", "", unicodedata.normalize("NFKC", item["title"]).casefold())
        url = item["url"].split("#")[0]
        if (key or item["title"]) in titles or (url and url in urls):
            continue
        titles.add(key or item["title"])
        urls.add(url)
        unique.append(item)
    top = unique[:limit]
    topic = str(payload.get("topic") or "热点")[:100]
    lines = [f"## {topic}日报"] + [
        f"{i}. {item['title']}（{item['source']}）" for i, item in enumerate(top, 1)]
    return {"topic": topic, "top_items": top, "total_input": len(items),
            "removed_duplicates": len(items) - len(unique), "digest_markdown": "\n".join(lines)}


if __name__ == "__main__":
    try:
        print(json.dumps(digest(json.load(sys.stdin)), ensure_ascii=False))
    except (ValueError, TypeError, KeyError, AttributeError, OverflowError):
        print(json.dumps({"error": "日报需要 1 至 200 条带标题的有效素材"}))
        sys.exit(4)
