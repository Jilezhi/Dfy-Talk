"""她自己能改的那点设置。

只开放「习惯类」的旋钮：多久主动找他一次、表情包间隔、写日记的时间、补消息条数。
API key、模型、路径、代码一律不在里面——那些只能由主人在面板上动。

改动落在 state/settings.json，并在 state/settings_changes.jsonl 留一行，随时能翻回去。
"""

from __future__ import annotations

import json
import time
from datetime import datetime
from pathlib import Path

BASE = Path(__file__).resolve().parent
DATA = Path(__file__).resolve().parent.parent / "data"
STATE = DATA / "state"
PATH = STATE / "settings.json"
LOG = STATE / "settings_changes.jsonl"

# 每个档位对应（每天最多几条，最短间隔分钟，最长间隔分钟）
LEVELS = {
    "关": (0, 600, 900),
    "很少": (2, 240, 420),
    "少": (4, 120, 260),
    "正常": (6, 70, 200),
    "多": (10, 40, 120),
    "很多": (16, 20, 60),
}

ALIASES = {
    "off": "关", "none": "关", "0": "关",
    "little": "很少",
    "low": "少",
    "normal": "正常",
    "more": "多",
    "much": "很多", "high": "很多",
}

SPEC: dict[str, dict] = {
    "proactive_level": {
        "label": "主动找他的频率",
        "kind": "level",
        "levels": list(LEVELS.keys()),
        "hint": "一次改一整套：每天几条 + 隔多久",
    },
    "proactive_max_per_day": {
        "label": "每天最多主动几条",
        "kind": "int", "min": 0, "max": 30, "default": 6, "unit": "条",
    },
    "proactive_gap_min": {
        "label": "两次主动最短隔多久",
        "kind": "int", "min": 5, "max": 600, "default": 70, "unit": "分钟",
    },
    "proactive_gap_max": {
        "label": "两次主动最长隔多久",
        "kind": "int", "min": 10, "max": 900, "default": 200, "unit": "分钟",
    },
    "proactive_idle_min": {
        "label": "他刚说完话多久内不打扰",
        "kind": "int", "min": 0, "max": 240, "default": 20, "unit": "分钟",
    },
    "proactive_start_hour": {
        "label": "几点开始主动",
        "kind": "int", "min": 0, "max": 23, "default": 8, "unit": "点",
    },
    "proactive_end_hour": {
        "label": "几点以后不主动",
        "kind": "int", "min": 1, "max": 24, "default": 23, "unit": "点",
    },
    "sticker_gap_min": {
        "label": "两张表情包至少隔多久（0=不限制）",
        "kind": "int", "min": 0, "max": 600, "default": 0, "unit": "分钟",
    },
    "monologue_max_per_day": {
        "label": "每天最多写几条心里话（0=不限制）",
        "kind": "int", "min": 0, "max": 100, "default": 0, "unit": "条",
    },
    "monologue_gap_min": {
        "label": "两条心里话至少隔多久（0=不限制）",
        "kind": "int", "min": 0, "max": 600, "default": 0, "unit": "分钟",
    },
    "diary_hour": {
        "label": "几点写日记",
        "kind": "int", "min": 0, "max": 23, "default": 22, "unit": "点",
    },
    "catchup_max": {
        "label": "掉线后最多看多少条历史（0=自动 100 条）",
        "kind": "int", "min": 0, "max": 200, "default": 40, "unit": "条",
    },
    "douyin_max_per_day": {
        "label": "每天刷几次抖音热榜",
        "kind": "int", "min": 0, "max": 6, "default": 2, "unit": "次",
    },
    "auto_draw_max_per_day": {
        "label": "每天最多主动画几张（0=不主动画）",
        "kind": "int", "min": 0, "max": 10, "default": 8, "unit": "张",
    },
    "auto_draw_gap_min": {
        "label": "两次主动画至少隔多久",
        "kind": "int", "min": 10, "max": 600, "default": 30, "unit": "分钟",
    },
}

INT_KEYS = [k for k, v in SPEC.items() if v["kind"] == "int"]

# 只有“钟点”这几项还保留范围 —— 那不是人为限制，是 0~23 点本身的含义。
# 其余数量/分钟/次数一律不设上下限：她想调多少就调多少（只要求非负）。
# 凡是以 _hour 结尾的都是钟点（写日记时间也算），否则存个 25 点就永远不会触发。
CLOCK_KEYS = {k for k in SPEC if k.endswith("_hour")}


def _defaults() -> dict:
    return {k: SPEC[k]["default"] for k in INT_KEYS}


def _load() -> dict:
    try:
        data = json.loads(PATH.read_text("utf-8"))
        return data if isinstance(data, dict) else {}
    except Exception:  # noqa: BLE001
        return {}


def _save(values: dict) -> None:
    STATE.mkdir(parents=True, exist_ok=True)
    payload = {"values": values, "updated": datetime.now().astimezone().isoformat(timespec="seconds")}
    tmp = PATH.with_suffix(".tmp")
    tmp.write_text(json.dumps(payload, ensure_ascii=False, indent=2), "utf-8")
    tmp.replace(PATH)


def _norm(values: dict) -> dict:
    """读回来的值只做最低限度的纠正：钟点落回 0~23 / 1~24，其它不许是负数。

    不设上下限 —— 数量、分钟、次数她想填多少就是多少。
    """
    out = _defaults()
    for k in INT_KEYS:
        try:
            v = int(values.get(k))
        except Exception:  # noqa: BLE001
            continue
        meta = SPEC[k]
        if k in CLOCK_KEYS:
            v = max(meta["min"], min(meta["max"], v))
        else:
            v = max(0, v)
        out[k] = v
    return out


def values() -> dict:
    return _norm(_load().get("values") or {})


def num(key: str) -> int:
    try:
        return int(values().get(key) or SPEC[key]["default"])
    except Exception:  # noqa: BLE001
        return int(SPEC.get(key, {}).get("default") or 0)


def level_name(vals: dict | None = None) -> str:
    vals = vals or values()
    best, diff = "正常", 10 ** 9
    for name, (cap, lo, hi) in LEVELS.items():
        d = abs(cap - vals["proactive_max_per_day"]) + abs(lo - vals["proactive_gap_min"]) / 10
        if d < diff:
            best, diff = name, d
    return best


def _log(key: str, old, new, by: str, reason: str = "") -> None:
    try:
        STATE.mkdir(parents=True, exist_ok=True)
        rec = {
            "ts": datetime.now().astimezone().isoformat(timespec="seconds"),
            "epoch": round(time.time(), 1),
            "key": key,
            "old": old,
            "new": new,
            "by": by or "",
            "reason": (reason or "")[:200],
        }
        with LOG.open("a", encoding="utf-8") as f:
            f.write(json.dumps(rec, ensure_ascii=False) + "\n")
    except Exception:  # noqa: BLE001
        pass


def _resolve(name: str) -> str | None:
    n = (name or "").strip().lower().replace(" ", "_")
    if not n:
        return None
    if n in SPEC:
        return n
    if n in ("proactive_level", "proactive", "frequency"):
        return "proactive_level"
    # 中文别名 / 近义说法
    for k, meta in SPEC.items():
        if n == meta["label"] or n in meta["label"]:
            return k
    hints = {
        "proactive": "proactive_level", "主动": "proactive_level", "频率": "proactive_level",
        "主动频率": "proactive_level", "多发": "proactive_level", "消息频率": "proactive_level",
        "表情": "sticker_gap_min", "表情包": "sticker_gap_min", "贴图": "sticker_gap_min",
        "日记": "diary_hour", "写日记": "diary_hour",
        "补消息": "catchup_max", "掉线": "catchup_max",
        "主动画图": "auto_draw_max_per_day", "画图间隔": "auto_draw_gap_min",
        "画画间隔": "auto_draw_gap_min", "画画的间隔": "auto_draw_gap_min",
        "画之间": "auto_draw_gap_min", "画图隔": "auto_draw_gap_min",
        "隔多久画": "auto_draw_gap_min", "多久画一": "auto_draw_gap_min",
        "画几张": "auto_draw_max_per_day", "画图": "auto_draw_max_per_day",
        "画画": "auto_draw_max_per_day", "画多少": "auto_draw_max_per_day",
        "打扰": "proactive_idle_min",
        "开始": "proactive_start_hour", "结束": "proactive_end_hour",
    }
    # 长词优先："画画间隔" 必须先于 "画画" 命中，否则会解析成「每天画几张」
    for word, key in sorted(hints.items(), key=lambda kv: -len(kv[0])):
        if word in n:
            return key

    # 英文名自己拼错（少 auto_ 前缀、把 gap 写成 interval、多带 _min）也认。
    # 她按中文名直译成 draw_gap_min / draw_interval_min，就是这么挂的。
    eng = n.replace("interval", "gap").replace("perday", "per_day")

    def _bare(k: str) -> str:
        if k.startswith("auto_"):
            k = k[5:]
        return k.replace("_max_per_day", "_per_day").replace("_min", "").replace("_max", "")

    want = _bare(eng)
    cands = [k for k in SPEC if _bare(k) == want]
    if len(cands) == 1:
        return cands[0]
    return None


def _fmt(key: str, val: int) -> str:
    meta = SPEC[key]
    return f"{val}{meta.get('unit', '')}"


def _level_text(level: str) -> str:
    cap, lo, hi = LEVELS[level]
    if cap == 0:
        return "不主动找你"
    return f"每天最多 {cap} 条，间隔 {lo}~{hi} 分钟"


def set_value(name: str, value, by: str = "", reason: str = "") -> dict:
    key = _resolve(str(name))
    if not key:
        # 别只说"没这个设置" —— 一次把全部正确名字摊开，她下次就不用瞎猜了
        pairs = "，".join(f"{k}={SPEC[k]['label']}" for k in SPEC)
        return {"ok": False,
                "text": (f"没有「{name}」这个设置。能调的 key 只有这些：{pairs}；"
                         "调主动频率用 proactive_level（关/很少/少/正常/多/很多）。"
                         "拿不准就先调 show_my_settings 看一眼。")}

    meta = SPEC[key]
    raw = str(value).strip()
    vals = values()

    if meta["kind"] == "level":
        level = raw or ""
        level = ALIASES.get(level.lower(), level)
        if level not in LEVELS:
            return {"ok": False, "text": f"频率只有这几个档：{' / '.join(LEVELS)}"}
        cap, lo, hi = LEVELS[level]
        old = level_name(vals)          # 记档位名（正常/多），面板上才看得懂
        vals.update(proactive_max_per_day=cap, proactive_gap_min=lo, proactive_gap_max=hi)
        _save(vals)
        _log("proactive_level", old, level, by, reason)
        return {
            "ok": True, "key": key, "old": old, "new": level,
            "text": (f"主动找他的频率「{old}→{level}」：{_level_text(level)}，"
                     f"已经生效。改完记得跟他说一声，就写「{old}→{level}」。"),
        }

    try:
        new = int(float(raw))
    except Exception:  # noqa: BLE001
        return {"ok": False, "text": f"「{meta['label']}」要给个数字，别带单位"}
    if key in CLOCK_KEYS:                      # 钟点只有 0~23 / 1~24
        new = max(meta["min"], min(meta["max"], new))
    else:
        new = max(0, new)                      # 只要不是负数，不封顶
    old = vals[key]
    hints = []
    if key.startswith("proactive_gap") and vals["proactive_gap_max"] <= vals["proactive_gap_min"]:
        other = "proactive_gap_max" if key == "proactive_gap_min" else "proactive_gap_min"
        vals[other] = new + (10 if other.endswith("max") else -10)
        vals[other] = max(0, vals[other])
        hints.append(f"{SPEC[other]['label']}顺手调成 {_fmt(other, vals[other])}")
    if key == "proactive_start_hour" and new >= vals["proactive_end_hour"]:
        vals["proactive_end_hour"] = min(24, new + 1)
        hints.append(f"结束时间顺手调到 {vals['proactive_end_hour']} 点")
    if key == "proactive_end_hour" and new <= vals["proactive_start_hour"]:
        vals["proactive_start_hour"] = max(0, new - 1)
        hints.append(f"开始时间顺手调到 {vals['proactive_start_hour']} 点")

    vals[key] = new
    _save(vals)
    _log(key, old, new, by, reason)
    text = (f"「{meta['label']}」{old}→{new}"
            + ("（" + "，".join(hints) + "）" if hints else "")
            + f"，已经生效。改完记得跟他说一声，就写「{old}→{new}」。")
    return {"ok": True, "key": key, "old": old, "new": new, "text": text}


def reset(name: str | None = None) -> dict:
    vals = values()
    key = _resolve(name) if name else None
    if name and not key:
        return {"ok": False, "text": f"没有「{name}」这个设置"}
    if key:
        old = vals[key]
        vals[key] = SPEC[key]["default"]
        _save(vals)
        _log(key, old, SPEC[key]["default"], "面板", "恢复默认")
        return {"ok": True, "text": f"「{SPEC[key]['label']}」已恢复默认"}
    _save(_defaults())
    _log("all", "…", "默认", "面板", "全部恢复默认")
    return {"ok": True, "text": "所有设置已恢复默认"}


def describe() -> str:
    v = values()
    lvl = level_name(v)
    gap = v["sticker_gap_min"]
    gap_text = "不限制间隔" if not gap else f"两张至少隔 {gap} 分钟"
    lines = [
        f"现在你能自己调这些（改完立刻生效）：",
        f"- 主动找他：{_level_text(lvl)}（档位：{lvl}），只在 {v['proactive_start_hour']}~{v['proactive_end_hour']} 点，"
        f"他说话后 {v['proactive_idle_min']} 分钟内不打扰",
        f"- 表情包：{gap_text}",
        "- 心里话："
        + ("不限制条数" if not v["monologue_max_per_day"] else f"每天最多 {v['monologue_max_per_day']} 条")
        + ("，间隔也不限制" if not v["monologue_gap_min"] else f"，两条至少隔 {v['monologue_gap_min']} 分钟"),
        f"- 写日记：{v['diary_hour']} 点以后",
        f"- 掉线补消息：一次看 {v['catchup_max'] or 100} 条历史",
        f"- 刷抖音热榜：每天 {v['douyin_max_per_day']} 次",
        "- 主动画图："
        + ("不主动画" if not v["auto_draw_max_per_day"]
           else f"每天最多 {v['auto_draw_max_per_day']} 张，"
                + (f"两张之间至少隔 {v['auto_draw_gap_min']} 分钟"
                   if v["auto_draw_gap_min"] else "不限制间隔")),
        "调法：set_my_setting(setting=\"proactive_level\", value=\"多\")；档位有 关/很少/少/正常/多/很多。"
        "细调可以直接改 proactive_max_per_day、proactive_gap_min、"
        "auto_draw_max_per_day（每天画几张）、auto_draw_gap_min（两张画隔多久）这些。"
        "所有数值都没有上下限，想填多少填多少（只有几点这种钟点限 0~23）。",
    ]
    return "\n".join(lines)


def history(limit: int = 10) -> list[dict]:
    if not LOG.exists():
        return []
    out: list[dict] = []
    try:
        for ln in LOG.read_text("utf-8").splitlines()[-limit * 2:]:
            try:
                out.append(json.loads(ln))
            except Exception:  # noqa: BLE001
                continue
    except Exception:  # noqa: BLE001
        return []
    out = out[-limit:][::-1]
    for d in out:
        k = str(d.get("key") or "")
        meta = SPEC.get(k) or {}
        # proactive_level 是「一次改一整套」的虚拟键，不在 SPEC 里，单独给个中文名
        d["label"] = meta.get("label") or {"proactive_level": "主动找他的频率"}.get(k) or k
        d["change"] = f'{d.get("old")}→{d.get("new")}'   # 面板按这个原样显示
    return out


def public_spec() -> list[dict]:
    v = values()
    items = []
    for key in INT_KEYS:
        meta = SPEC[key]
        items.append({
            "key": key,
            "label": meta["label"],
            "value": v[key],
            "unit": meta.get("unit", ""),
            "min": meta["min"],
            "max": meta["max"],
        })
    items.insert(0, {
        "key": "proactive_level", "label": "主动找他的频率", "value": level_name(v),
        "unit": "", "levels": list(LEVELS.keys()), "kind": "level",
    })
    return items
