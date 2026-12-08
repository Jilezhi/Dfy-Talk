"""抖音热榜：让她"刷"一眼大家在聊什么。

只读公开热榜，不需要登录，也不碰任何人的抖音账号。
敏感/灾难/政治类话题直接跳过，不让她去评论。
"""

from __future__ import annotations

import httpx

URL = ("https://www.douyin.com/aweme/v1/web/hot/search/list/"
       "?device_platform=webapp&aid=6383&channel=channel_pc_web&detail_list=1")
HEADERS = {
    "User-Agent": ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
                   "AppleWebKit/537.36 (KHTML, like Gecko) "
                   "Chrome/124.0 Safari/537.36"),
    "Referer": "https://www.douyin.com/",
}
# 这些话题不让她碰：容易被举报，也不该由一个"女儿"去评论
SKIP_WORDS = (
    "主席", "总统", "总理", "政府", "大会", "全会", "两会", "中共中央",
    "纪委", "官员", "领导", "选举", "外交", "军事",
    "导弹", "战争", "空袭", "制裁", "政策", "法院", "判刑", "公安", "警方",
    "事故", "坠", "爆炸", "火灾", "地震", "洪水", "台风", "疫情", "病毒",
    "去世", "死亡", "遇难", "失联", "自杀", "家暴", "强奸", "凶杀",
)


async def hot(limit: int = 12) -> list[dict]:
    limit = max(3, min(int(limit or 12), 30))
    try:
        async with httpx.AsyncClient(timeout=15, headers=HEADERS, follow_redirects=True) as client:
            r = await client.get(URL)
            r.raise_for_status()
            data = r.json()
    except Exception:  # noqa: BLE001
        return []
    raw = (data.get("data") or {}).get("word_list") or []
    out: list[dict] = []
    seen: set[str] = set()
    for item in raw:
        word = (item.get("word") or "").strip()
        if not word or word in seen:
            continue
        if any(w in word for w in SKIP_WORDS):
            continue
        seen.add(word)
        out.append({"word": word, "hot": int(item.get("hot_value") or 0)})
        if len(out) >= limit:
            break
    return out


def format_hot(items: list[dict]) -> str:
    if not items:
        return "抖音热榜这会儿打不开。"
    lines = []
    for i, x in enumerate(items, 1):
        hot = x.get("hot") or 0
        if hot >= 10000000:
            heat = f"{hot / 10000000:.1f}千万"
        elif hot >= 10000:
            heat = f"{hot / 10000:.0f}万"
        else:
            heat = str(hot)
        lines.append(f"{i}. {x['word']}（{heat}）")
    return "抖音热榜：\n" + "\n".join(lines)
