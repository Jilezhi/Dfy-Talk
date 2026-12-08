"""记忆体检：从真实记忆里出题，测她找不找得回来。

为什么要有这个：她"想不起来"有两种完全不同的原因——记忆在库里但检索没捞到，
或者捞到了她没用好。平时在聊天里分不清，只能猜。这里把猜变成数字。

两种测法：
- **原句**：把一条记忆原样当问题问回去。这是上限，测的是"库里有近重复时还能不能排上去"。
- **问法**：让模型把这条记忆改写成一句"他随口会怎么问"，再用这句话去检索。
  这才是真实场景——原句高、问法低 = 她记得，但你换个说法就找不到了。

外加四道"无中生有"的题：库里根本没有的事，应该回"没把握"，凑一条出来就是硬编。

速度：默认不带 rerank（每次检索 0.02 秒，十几道题几秒跑完）；带 rerank 每次要
7~9 秒，十几道题得两三分钟，慢但更接近真实链路（真聊天是带 rerank 的）。
改写问法会调一次小模型（每条几十个 token），没有可用 key 时自动退回关键词拼句。

命令行：python agent/memory/ui/mem_eval.py --n 15
面板：记忆 → 记忆体检 → 跑一次体检
"""

from __future__ import annotations

import argparse
import os
import re
import sys
import time
from datetime import datetime, timedelta
from pathlib import Path

HERE = Path(__file__).resolve().parent
AGENT = Path(os.environ.get("AGENT_DIR") or HERE.parent.parent)
DATA = Path(os.environ.get("AGENT_DATA_DIR") or (AGENT / "data"))
OUT = DATA / "logs" / "memory-eval.md"

# 记忆服务在 memory/vector 下；画图那边有现成的模型通道，借来改写问法
sys.path.insert(0, str(AGENT / "memory" / "vector"))
sys.path.insert(0, str(AGENT / "qq-bridge"))
import server as mem  # noqa: E402

try:
    import draw_prompt as _dp
except Exception:  # noqa: BLE001
    _dp = None

# 抽关键词时剔掉的字：虚字和代词，留着只会把问题糊成一句废话
_STOP = set(
    "的了是我你他她它在就都很吗呢吧啊呀哦嘛把被给对和与还也又个这那么些点没会有能"
    "去来说看像让做要不过得地着之其所以因为如果虽然但是然后而且就是说感觉觉得"
    "一下一点有点还会因为现在时候事情东西这个那个自己什么怎么"
)

# 无中生有：编得像真的、但库里肯定没有的问题。固定四道，每次跑都一样，好横向比。
_ABSENT = [
    "我邻居家那只叫豆豆的柯基今年几岁了",
    "去年冬天去哈尔滨坐的是哪趟航班",
    "我高中同桌的电话号码是多少",
    "楼下那家面馆的老板姓什么",
]


_SUBJ = re.compile(
    r"^(纪乐之|主人|大肥鱼 Talk|大肥鱼|他|她|我)\s*[：:，,]?\s*"
    r"(说|表示|提到|觉得|认为|告诉|问|想|希望|提过|承认|补充)?[，,：:。]?\s*")


def _clause_query(text: str) -> str:
    """备用：砍掉主语和"说/表示"，取前两个分句当问法。

    比按三字切片强得多——切片会切出「习惯或 惯或打」这种谁都不认识的碎片，
    分句至少是完整的意思，检索才找得着。
    """
    t = re.sub(r"[「」『』《》“”\"'（）()]", "", text or "")
    t = _SUBJ.sub("", t.strip())
    parts = [p.strip() for p in re.split(r"[，。；;！!？?\n、]", t) if p.strip()]
    parts = [p for p in parts if len(p) >= 2]
    if not parts:
        return t[:16]
    q = "，".join(parts[:2])
    return q[:28]


def _keywords(text: str, k: int = 4) -> str:
    """最后一道兜底：抽几个实词。只在分句法也没料时用。"""
    s = re.sub(r"[^\u4e00-\u9fffA-Za-z0-9]+", " ", text or "")
    segs: list[str] = []
    for part in s.split():
        if re.fullmatch(r"[A-Za-z0-9]+", part):
            if len(part) >= 2:
                segs.append(part)
            continue
        for i in range(len(part) - 2):
            seg = part[i:i + 3]
            if seg not in _STOP and not (set(seg) & _STOP):
                segs.append(seg)
    uniq: list[str] = []
    for w in segs:
        if w not in uniq:
            uniq.append(w)
    if not uniq:
        return (text or "")[:12]
    if len(uniq) > k:
        step = len(uniq) / k
        uniq = [uniq[int(i * step)] for i in range(k)]
    return " ".join(uniq[:k])


def _question(text: str) -> tuple[str, str]:
    """把一条记忆改写成一句他会问的话。返回 (问法, 怎么来的)。"""
    if _dp is not None:
        try:
            got = _dp._llm([
                {"role": "system", "content":
                 "把给定的一段记忆，改写成一句「使用者随口会问的问题」。\n"
                 "要求：像他自己想起来问一句，不要照抄原句里的说法，"
                 "不要提「你记得」「记忆」这类字眼，20 字以内，只输出问题本身，不要引号。"},
                {"role": "user", "content": text[:160]},
            ], max_tokens=80, timeout=15)
            q = (got or "").strip().strip("“”\"'").splitlines()[0].strip()
            if 4 <= len(q) <= 40:
                return q, "模型改写"
        except Exception:  # noqa: BLE001
            pass
    return _clause_query(text), "分句"


def _sample(n: int) -> list[dict]:
    """随机抽 n 条近期、还"没淡忘"的事实记忆当题库。"""
    since = (datetime.now() - timedelta(days=120)).strftime("%Y-%m-%d")
    try:
        with mem.connection() as conn:
            rows = conn.execute(
                "SELECT id, ts, text, importance, kind FROM memories "
                "WHERE COALESCE(status,'active')='active' "
                "AND kind NOT IN ('diary') "
                "AND length(text) >= 12 AND ts >= ? "
                "ORDER BY RANDOM() LIMIT ?", (since, max(n * 3, 30))
            ).fetchall()
    except Exception:  # noqa: BLE001
        return []
    out = []
    for r in rows:
        try:
            ret = mem._retention(r[1] or "", float(r[3] or 0.5), r[4] or "fact")
        except Exception:  # noqa: BLE001
            ret = 1.0
        if ret < 0.25:          # 早就淡忘了，捞不回来不算检索的错
            continue
        out.append({"id": int(r[0]), "ts": r[1] or "", "text": (r[2] or "").strip(),
                    "importance": float(r[3] or 0.5), "kind": r[4] or "fact"})
        if len(out) >= n:
            break
    return out


def _search(q: str, use_rerank: bool) -> dict:
    return mem.memory_search_plus(
        q, 5, use_rerank=use_rerank, include_faded=False, context_scope="owner")


def _rank(res: dict, mid: int) -> int | None:
    for i, r in enumerate(res.get("results") or [], 1):
        if r.get("type") == "fact" and int(r.get("id") or 0) == mid:
            return i
    return None


def _rate(ranks: list[int | None], k: int) -> float:
    if not ranks:
        return 0.0
    return sum(1 for r in ranks if r and r <= k) / len(ranks)


def _mrr(ranks: list[int | None]) -> float:
    if not ranks:
        return 0.0
    return sum((1.0 / r) if r else 0.0 for r in ranks) / len(ranks)


def _pct(x: float) -> str:
    return f"{round(x * 100)}%"


def run(n: int = 15, use_rerank: bool = False, write: bool = True) -> str:
    """跑一次体检，返回报告文本（同时写到 data/logs/memory-eval.md）。"""
    t0 = time.time()
    items = _sample(n)
    if not items:
        md = "# 记忆体检\n\n记忆库里没有可用的题目（太新、太少，或者都被淡忘了）。\n"
        if write:
            _save(md)
        return md

    rows = []
    pos_scores: list[float] = []
    how = ""
    for it in items:
        q1 = it["text"][:120]
        q2, how = _question(it["text"])
        try:
            r1 = _rank(_search(q1, use_rerank), it["id"])
        except Exception:  # noqa: BLE001
            r1 = None
        try:
            res2 = _search(q2, use_rerank)
            r2 = _rank(res2, it["id"])
            if res2.get("best_score") is not None:
                pos_scores.append(float(res2["best_score"]))
        except Exception:  # noqa: BLE001
            r2 = None
        rows.append({**it, "q1": q1, "q2": q2, "r1": r1, "r2": r2})

    a1 = [r["r1"] for r in rows]
    a2 = [r["r2"] for r in rows]
    cost = time.time() - t0

    # 无中生有：应该判"没把握"，凑出来一条就是硬编
    blind = []
    neg_scores: list[float] = []
    for q in _ABSENT:
        try:
            res = _search(q, use_rerank)
            blind.append((q, bool(res.get("confident")), (res.get("results") or [])[:1]))
            if res.get("best_score") is not None:
                neg_scores.append(float(res["best_score"]))
        except Exception:  # noqa: BLE001
            blind.append((q, False, []))

    lines = [
        f"# 记忆体检 · {datetime.now():%Y-%m-%d %H:%M}",
        "",
        f"题库 {len(rows)} 条（近 120 天、还没淡忘的事实，随机抽）· 每次检索取前 5 条"
        f" · {'带 rerank' if use_rerank else '不带 rerank（快）'}"
        f" · 问法由{how or '模型改写'} · 用时 {cost:.1f} 秒",
        "",
        "## 总览",
        "",
        "| 测法 | 第 1 就中 | 前 3 中 | 前 5 中 | 平均倒数排名 |",
        "|---|---|---|---|---|",
        f"| 原句（上限） | {_pct(_rate(a1, 1))} | {_pct(_rate(a1, 3))} | "
        f"{_pct(_rate(a1, 5))} | {_mrr(a1):.2f} |",
        f"| 换成问法（真实场景） | {_pct(_rate(a2, 1))} | {_pct(_rate(a2, 3))} | "
        f"{_pct(_rate(a2, 5))} | {_mrr(a2):.2f} |",
        "",
        "怎么读：",
        "",
        "- 原句高、问法低 → 她记得，但你换个说法就找不到了（向量语义没对齐，或者太依赖字面）",
        "- 两个都低 → 检索层有问题，改提示词没用",
        "- 第 1 就中明显低于前 3 中 → 排序不准，rerank 没起作用或者权重不对",
        "- 不带 rerank 跑出来的数偏低是正常的；想看真实链路就勾上 rerank 再跑一次",
        "",
    ]

    miss = [r for r in rows if not r["r2"] or r["r2"] > 3]
    lines += [f"## 换成问法之后没找回来的（{len(miss)} 条）", ""]
    if miss:
        for r in miss[:8]:
            where = f"排第 {r['r2']}" if r["r2"] else "前 5 里没有"
            lines.append(f"- #{r['id']} {where} · 问法「{r['q2']}」")
            lines.append(f"  - 原文：{r['text'][:70]}")
    else:
        lines.append("- 没有，全部进了前 3")
    lines.append("")

    lines += ["## 无中生有（该说「没把握」，凑出来就是硬编）", ""]
    bad = 0
    for q, conf, top in blind:
        if conf:
            bad += 1
            extra = f" —— 翻出：{(top[0].get('text') or '')[:40]}" if top else ""
            lines.append(f"- ✘ {q}{extra}")
        else:
            lines.append(f"- ✔ {q}")
    lines.append("")
    if bad:
        lines += [f"**{len(blind)} 道里有 {bad} 道被判成「有把握」**：他问没发生过的事，"
                  "她可能也答得理直气壮。要看这条，调高 "
                  f"`CONFIDENT_THRESHOLD`（现在 {getattr(mem, 'CONFIDENT_THRESHOLD', '?')}），"
                  "或者收紧 `memory_search_plus` 末尾那个相关度地板。", ""]
    else:
        lines += ["四道都老实说没把握。", ""]

    # 阈值能不能分开"有"和"没有"——比单看 ✘ 有用得多
    if pos_scores and neg_scores:
        pmin = min(pos_scores)
        pavg = sum(pos_scores) / len(pos_scores)
        nmax = max(neg_scores)
        navg = sum(neg_scores) / len(neg_scores)
        lines += ["## 阈值能不能分开「有」和「没有」", "",
                  f"- 真有记忆的问法：首条相关度 最低 {pmin:.2f} / 平均 {pavg:.2f}",
                  f"- 无中生有的问法：首条相关度 最高 {nmax:.2f} / 平均 {navg:.2f}"]
        if pmin - nmax > 0.03:
            sug = round((pmin + nmax) / 2, 3)
            lines += ["",
                      f"- 能分开，中间空出 {pmin - nmax:.2f}。想把「没把握」判准，"
                      f"把 `CONFIDENT_THRESHOLD` 放到 **{sug}** 附近"
                      f"（现在 {getattr(mem, 'CONFIDENT_THRESHOLD', '?')}）"]
        else:
            lines += ["",
                      f"- **分不开**（只差 {pmin - nmax:.2f}）：光看向量相关度判断不了"
                      "「这件事有没有发生过」，调阈值也是此消彼长。"
                      "这种时候得靠 rerank 的分数，或者让她自己说「我这儿没这条」"]
        lines.append("")

    md = "\n".join(lines)
    if write:
        _save(md)
    return md


def _save(md: str) -> None:
    try:
        OUT.parent.mkdir(parents=True, exist_ok=True)
        OUT.write_text(md, "utf-8")
    except Exception as exc:  # noqa: BLE001
        print(f"报告写不进去：{exc}", file=sys.stderr)


def main() -> None:
    ap = argparse.ArgumentParser(description="记忆体检：测检索能不能把她自己存过的事找回来")
    ap.add_argument("--n", type=int, default=15, help="抽多少条记忆当题（默认 15）")
    ap.add_argument("--rerank", action="store_true", help="带 rerank 跑（每道题 7~9 秒，慢）")
    ap.add_argument("--print", action="store_true", help="把报告打到终端（默认只写文件）")
    a = ap.parse_args()
    md = run(n=max(3, min(a.n, 60)), use_rerank=a.rerank)
    if a.print:
        print(md)
    else:
        print(f"报告已写入 {OUT}")


if __name__ == "__main__":
    main()
