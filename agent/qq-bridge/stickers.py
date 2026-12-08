"""表情包分类。

固定的八类只是起点。碰到归不进去的表情，她自己会新建一类，
分类名和说明都存在 stickers/categories.json，面板和 bridge 共用。
"""

from __future__ import annotations

import hashlib
import json
import os
import random
import re
import shutil
import time
from pathlib import Path

BASE = Path(__file__).resolve().parent
DATA = Path(__file__).resolve().parent.parent / "data"
STICKER_DIR = DATA / "stickers"
RECEIVED_DIR = STICKER_DIR / "received"
CATEGORIES_PATH = STICKER_DIR / "categories.json"
PENDING_DELETE_PATH = STICKER_DIR / "pending_delete.json"
# 每张表情包一句话说明（画面 + 图上文字 + 适合什么场景）。
# 键是 "<分类>/<文件名>"；发之前靠它挑图，靠分类只能猜个大概。
META_PATH = STICKER_DIR / "meta.json"
MAX_CATEGORIES = 30
IMG_EXTS = (".png", ".jpg", ".jpeg", ".gif", ".webp")

# 系统兜底分类：定时分发时认不出来的图都放这儿。
# 它不是“能发的分类”——不会出现在她的分类清单里，也不能从这里发表情。
UNSORTED_ID = "unknown"
UNSORTED_LABEL = "未识别"

DEFAULTS: dict[str, dict] = {
    "happy": {
        "label": "开心",
        "desc": "笑、开心、得意、庆祝、起哄；接好消息、互相逗的时候用",
        "keywords": ["开心", "高兴", "快乐", "笑", "得意", "兴奋", "庆祝", "好耶"],
    },
    "sad": {
        "label": "难过",
        "desc": "委屈、伤心、低落、想哭；撒娇求安慰或表达失落时用",
        "keywords": ["难过", "伤心", "委屈", "低落", "想哭", "失落", "哭"],
    },
    "angry": {
        "label": "生气",
        "desc": "生气、凶、拍桌、不满；假装生气、抗议、催人时用",
        "keywords": ["生气", "愤怒", "凶", "不满", "拍桌", "哼", "抗议"],
    },
    "shy": {
        "label": "害羞",
        "desc": "脸红、不好意思、被夸、嘴硬；被撩或撒娇时用",
        "keywords": ["害羞", "脸红", "不好意思", "被夸", "嘴硬", "羞"],
    },
    "cute": {
        "label": "可爱",
        "desc": "卖萌、乖巧、软乎乎；装乖、讨好、日常卖萌时用",
        "keywords": ["可爱", "萌", "乖巧", "软", "乖", "撒娇"],
    },
    "surprised": {
        "label": "惊讶",
        "desc": "震惊、吃惊、瞪眼、意外；听到离谱消息时用",
        "keywords": ["惊讶", "震惊", "吃惊", "意外", "瞪眼", "不敢信"],
    },
    "speechless": {
        "label": "无语",
        "desc": "无语、无奈、沉默、翻白眼、敷衍；吐槽离谱或不想接话时用",
        "keywords": ["无语", "无奈", "沉默", "翻白眼", "敷衍", "服了", "汗"],
    },
    "love": {
        "label": "爱你",
        "desc": "比心、亲亲、心动、喜欢；表达亲近、想他、道晚安时用",
        "keywords": ["爱", "喜欢", "比心", "亲亲", "心动", "想你", "抱抱"],
    },
}


def _now() -> str:
    return time.strftime("%Y-%m-%d %H:%M")


def _norm(text: str) -> str:
    return re.sub(r"[\s\W_]+", "", str(text or "").lower())


def _bigrams(text: str) -> set[str]:
    t = _norm(text)
    if len(t) < 2:
        return {t} if t else set()
    return {t[i:i + 2] for i in range(len(t) - 1)}


def _similar(a: str, b: str) -> float:
    ga, gb = _bigrams(a), _bigrams(b)
    if not ga or not gb:
        return 0.0
    return len(ga & gb) / len(ga | gb)


def _read_doc() -> dict:
    if not CATEGORIES_PATH.exists():
        return {}
    try:
        data = json.loads(CATEGORIES_PATH.read_text("utf-8"))
        return data if isinstance(data, dict) else {}
    except Exception:
        return {}


def _save(cats: dict[str, dict], hidden: list[str] | None = None) -> None:
    STICKER_DIR.mkdir(parents=True, exist_ok=True)
    if hidden is None:
        hidden = [str(x) for x in (_read_doc().get("hidden") or [])]
    doc = {"version": 1, "categories": cats, "hidden": hidden}
    tmp = CATEGORIES_PATH.with_suffix(".tmp")
    tmp.write_text(json.dumps(doc, ensure_ascii=False, indent=2), "utf-8")
    os.replace(tmp, CATEGORIES_PATH)


def _pending() -> list[str]:
    if not PENDING_DELETE_PATH.exists():
        return []
    try:
        data = json.loads(PENDING_DELETE_PATH.read_text("utf-8"))
        return [str(x) for x in data] if isinstance(data, list) else []
    except Exception:
        return []


def _save_pending(items: list[str]) -> None:
    tmp = PENDING_DELETE_PATH.with_suffix(".tmp")
    tmp.write_text(json.dumps(items, ensure_ascii=False, indent=2), "utf-8")
    os.replace(tmp, PENDING_DELETE_PATH)


def _add_pending(path: Path) -> None:
    items = _pending()
    key = str(path)
    if key not in items:
        items.append(key)
        _save_pending(items)


def mark_for_delete(path: str | Path) -> None:
    p = Path(path)
    if p.exists() and str(p) not in _pending():
        _add_pending(p)


def _cleanup_pending() -> None:
    """QQ 会把收下的表情文件攥着不放；等它松手了再真删。"""
    items = _pending()
    if not items:
        return
    keep = []
    for raw in items:
        p = Path(raw)
        try:
            if p.exists():
                p.unlink()
        except OSError:
            keep.append(raw)
    if keep != items:
        _save_pending(keep)


def _default_record(cid: str, item: dict) -> dict:
    return {
        "label": item["label"],
        "desc": item["desc"],
        "keywords": list(item.get("keywords") or []),
        "when": item.get("when") or "any",     # any=随时 / night=夜里和聊睡觉时
        "source": "default",
        "created_at": "",
    }


def load() -> dict[str, dict]:
    """读分类；第一次运行时把默认八类和已有文件夹补进去。"""
    STICKER_DIR.mkdir(parents=True, exist_ok=True)
    _cleanup_pending()
    doc = _read_doc()
    raw: dict = doc.get("categories") or {}
    hidden = {str(x) for x in (doc.get("hidden") or [])}

    needs_save = not CATEGORIES_PATH.exists()
    cats: dict[str, dict] = {}
    for cid, item in DEFAULTS.items():
        if cid in hidden:
            continue
        rec = _default_record(cid, item)
        old = raw.get(cid)
        if isinstance(old, dict):
            rec["label"] = str(old.get("label") or rec["label"])[:12]
            rec["desc"] = str(old.get("desc") or rec["desc"])[:80]
            kw = old.get("keywords")
            if isinstance(kw, list):
                rec["keywords"] = [str(k)[:12] for k in kw if str(k).strip()][:12]
            rec["source"] = "default"
            rec["created_at"] = str(old.get("created_at") or "")
            rec["when"] = str(old.get("when") or rec.get("when") or "any")
        cats[cid] = rec
        if cid not in raw:
            needs_save = True

    for cid, item in raw.items():
        if cid in cats or not isinstance(item, dict):
            continue
        if not re.fullmatch(r"[a-zA-Z0-9_-]{1,32}", str(cid)):
            continue
        cats[str(cid)] = {
            "label": str(item.get("label") or cid)[:12],
            "desc": str(item.get("desc") or "")[:80],
            "keywords": [str(k)[:12] for k in (item.get("keywords") or [])
                         if str(k).strip()][:12],
            "when": str(item.get("when") or "any"),
            "source": str(item.get("source") or "auto"),
            "created_at": str(item.get("created_at") or ""),
        }

    # 兼容以前手工建的中文/英文文件夹：当成自定义分类接手
    for d in sorted(STICKER_DIR.iterdir()) if STICKER_DIR.exists() else []:
        if (not d.is_dir() or d.name in cats or d.name in hidden
                or d.name == "received"):
            continue
        if not re.fullmatch(r"[a-zA-Z0-9_-]{1,32}", d.name):
            continue
        if len(cats) >= MAX_CATEGORIES:
            break
        cats[d.name] = {
            "label": d.name[:12],
            "desc": "以前手工放进去的，说明还没写",
            "keywords": [],
            "when": "any",
            "source": "legacy",
            "created_at": "",
        }
        needs_save = True

    # 系统的「未识别」兜底分类：认不出来的图先放这儿，随时可以手动挪走
    if UNSORTED_ID in cats:
        cats[UNSORTED_ID]["when"] = "never"      # 系统桶永远不发
    if UNSORTED_ID not in cats:
        cats[UNSORTED_ID] = {
            "label": UNSORTED_LABEL,
            "desc": "认不出来的表情/图片先放这儿，你随时可以挪到别的分类",
            "keywords": [],
            "when": "never",          # 系统桶，任何时候都不发
            "source": "system",
            "created_at": "",
        }
        needs_save = True

    if needs_save:
        _save(cats)
    for cid in cats:
        (STICKER_DIR / cid).mkdir(parents=True, exist_ok=True)
    return cats


def save(cats: dict[str, dict]) -> None:
    _save(cats)


def _hidden() -> list[str]:
    return [str(x) for x in (_read_doc().get("hidden") or [])]


def list_categories(with_files: bool = False) -> list[dict]:
    cats = load()
    out = []
    for cid, item in cats.items():
        rec = {"id": cid, **item}
        if with_files:
            rec["count"] = len(files(cid))
        out.append(rec)
    return out


def prompt_text(limit: int = MAX_CATEGORIES) -> str:
    """给模型看的分类清单：id=中文名（说明）。未识别是兜底桶，不列给她。"""
    parts = []
    pick = [(cid, it) for cid, it in load().items() if cid != UNSORTED_ID]
    for cid, item in pick[:limit]:
        desc = (item.get("desc") or "").strip()
        desc = desc.split("；")[0][:24]
        night = "·仅夜里/聊睡觉时" if item.get("when") == "night" else ""
        parts.append(f"{cid}={item.get('label') or cid}"
                     + (f"（{desc}{night}）" if (desc or night) else ""))
    return " / ".join(parts)


def prompt_ids() -> str:
    pick = [(cid, it) for cid, it in load().items()
            if cid != UNSORTED_ID and it.get("when") != "never"]
    return " / ".join(f"{cid}={it.get('label') or cid}"
                     + ("[夜]" if it.get("when") == "night" else "")
                     for cid, it in pick)


def describe() -> str:
    cats = list_categories(with_files=True)
    if not cats:
        return "现在还没有表情包分类。"
    lines = ["现在的表情包分类："]
    meta = load_meta()
    for c in cats:
        if c.get("when") == "never" and not c.get("count"):
            continue
        night = "　[只在夜里/聊睡觉时用]" if c.get("when") == "night" else ""
        lines.append(
            f"- {c['id']} {c['label']}（{c['count']} 张）：{c['desc'] or '没写说明'}{night}")
        # 附两张样例：免得「猫猫打招呼」里其实躺着「达咩」这种看不出来的事
        samples = []
        for n in files(c["id"])[:8]:
            it = meta.get(f"{c['id']}/{n}") or {}
            d = str(it.get("desc") or "")
            t = str(it.get("text") or "")
            if d or t:
                one = (d[:22] + ("…" if len(d) > 22 else "")) if d else "只有字"
                samples.append(one + (f"〔图上写「{t}」〕" if t else ""))
            if len(samples) >= 2:
                break
        if samples:
            lines.append("    · 里面大概有：" + "；".join(samples))
    return "\n".join(lines)


def resolve(name: str) -> str:
    """把 id、中文名或关键词换成分类 id；找不到返回空。"""
    raw = str(name or "").strip()
    if not raw:
        return ""
    cats = load()
    low = raw.lower()
    if low in cats:
        return low
    for cid, item in cats.items():
        if raw == str(item.get("label") or ""):
            return cid
    norm = _norm(raw)
    for cid, item in cats.items():
        if norm and norm == _norm(str(item.get("label") or "")):
            return cid
    for cid, item in cats.items():
        for kw in item.get("keywords") or []:
            if norm and norm == _norm(kw):
                return cid
    # 最后才做包含匹配，避免「不开心」被 happy 抢走
    hits = [(cid, kw) for cid, item in cats.items()
            for kw in ([item.get("label")] + list(item.get("keywords") or []))
            if kw and len(_norm(kw)) >= 2 and norm
            and (_norm(kw) in norm or norm in _norm(kw))]
    if len(hits) == 1:
        return hits[0][0]
    return ""


def _next_id(cats: dict[str, dict]) -> str:
    n = 1
    while f"c{n}" in cats:
        n += 1
    return f"c{n}"


def _clean_keywords(keywords) -> list[str]:
    if isinstance(keywords, str):
        keywords = re.split(r"[,，、/\s]+", keywords)
    out = []
    for k in keywords or []:
        k = str(k).strip()[:12]
        if k and k not in out:
            out.append(k)
    return out[:12]


def create(label: str, desc: str = "", keywords=None,
           source: str = "auto", when: str = "any") -> str:
    """新建一个分类；如果和已有的太像，就并回已有的。返回分类 id。"""
    label = (label or "").strip()[:12]
    desc = (desc or "").strip()[:80]
    if not label:
        return ""
    cats = load()
    hit = resolve(label)
    if hit:
        return hit
    # 以前删掉的默认分类，重新建同名时直接恢复
    hidden = _hidden()
    for did, item in DEFAULTS.items():
        if did in hidden and (_norm(label) == _norm(item["label"])
                              or _norm(label) in {_norm(k) for k in item["keywords"]}):
            hidden = [x for x in hidden if x != did]
            cats[did] = {
                "label": label,
                "desc": desc or item["desc"],
                "keywords": _clean_keywords(keywords) or list(item["keywords"]),
                "when": when or "any",
                "source": "manual",
                "created_at": _now(),
            }
            _save(cats, hidden)
            return did
    key = _norm(label) + _norm(desc)
    for cid, item in cats.items():
        other = _norm(str(item.get("label") or "")) + _norm(str(item.get("desc") or ""))
        if _similar(key, other) >= 0.72:
            return cid
    kws = _clean_keywords(keywords)
    for cid, item in cats.items():
        shared = set(kws) & set(item.get("keywords") or [])
        if len(shared) >= 2:
            return cid
    if len(cats) >= MAX_CATEGORIES:
        return ""
    cid = _next_id(cats)
    cats[cid] = {
        "label": label,
        "desc": desc,
        "keywords": kws,
        "when": when or "any",
        "source": source,
        "created_at": _now(),
    }
    save(cats)
    (STICKER_DIR / cid).mkdir(parents=True, exist_ok=True)
    return cid


def update(cid: str, label: str | None = None, desc: str | None = None,
           keywords=None) -> bool:
    cats = load()
    if cid not in cats:
        return False
    item = cats[cid]
    if label is not None and str(label).strip():
        item["label"] = str(label).strip()[:12]
    if desc is not None:
        item["desc"] = str(desc).strip()[:80]
    if keywords is not None:
        item["keywords"] = _clean_keywords(keywords)
    save(cats)
    return True


def delete(cid: str, move_to: str = "") -> tuple[bool, str]:
    """删分类。里面有图时必须先指定搬到哪一类。"""
    if cid == UNSORTED_ID:
        return False, "「未识别」是系统兜底分类，不能删"
    cats = load()
    if cid not in cats:
        return False, "没有这个分类"
    files_ = files(cid)
    target = resolve(move_to) if move_to else ""
    if files_ and not target:
        return False, f"「{cats[cid]['label']}」里还有 {len(files_)} 张，先移走再删"
    if target == cid:
        return False, "不能移到自己这里"
    if target and target not in cats:
        return False, "要移去的分类不存在"
    moved = 0
    for name in files_:
        if target and move_file(cid, name, target):
            moved += 1
    if files(cid):
        return False, "还有图片没移走，先处理一下"
    cats = load()
    hidden = _hidden()
    if cid in DEFAULTS:
        # 默认分类不真删，记成隐藏，免得下次启动又长出来
        cats.pop(cid, None)
        if cid not in hidden:
            hidden.append(cid)
        _save(cats, hidden)
    else:
        cats.pop(cid, None)
        save(cats)
    try:
        (STICKER_DIR / cid).rmdir()
    except OSError:
        pass
    return True, f"删掉了，移走了 {moved} 张" if moved else "删掉了"


# ---------------------------------------------------------------- 每张图的说明
# 只靠分类挑图，等于在一堆图里闭眼摸一张：分类是「可爱」，里面可能有张写着
# 「我要睡觉了」。所以入库时给每张图记一句话，发之前按这句话挑。


def load_meta() -> dict:
    try:
        d = json.loads(META_PATH.read_text("utf-8"))
        return d if isinstance(d, dict) else {}
    except Exception:  # noqa: BLE001
        return {}


def _save_meta(meta: dict) -> None:
    STICKER_DIR.mkdir(parents=True, exist_ok=True)
    tmp = META_PATH.with_suffix(".tmp")
    tmp.write_text(json.dumps(meta, ensure_ascii=False, indent=1), "utf-8")
    os.replace(tmp, META_PATH)


def set_meta(cid: str, name: str, desc: str, emotion: str = "",
             text: str = "") -> None:
    """记下这张图是什么：画面描述、情绪、图上的字。

    图上的字单独存一份——它就是这个表情包"能替你说的话"，挑图时最硬的信号。
    """
    desc = (desc or "").strip()[:200]
    text = (text or "").strip("“”\"「」『』 ")[:24]
    if not cid or not name or (not desc and not text):
        return
    meta = load_meta()
    meta[f"{cid}/{name}"] = {"desc": desc, "emotion": (emotion or "").strip()[:20],
                             "text": text,
                             "at": time.strftime("%Y-%m-%d %H:%M")}
    _save_meta(meta)


def get_meta(cid: str, name: str) -> str:
    it = load_meta().get(f"{cid}/{name}") or {}
    return str(it.get("desc") or "")


def get_text(cid: str, name: str) -> str:
    """这张图上写的字（没有就是空）。"""
    it = load_meta().get(f"{cid}/{name}") or {}
    return str(it.get("text") or "")


# 口语里同一件事有太多说法，先归一成几个词根，才好跟说明对上
_SYN = {
    "睡": ("睡", "困", "晚安", "熬夜", "休息", "躺", "歇"),
    "笑": ("笑", "哈哈", "开心", "高兴", "乐", "嘻嘻", "逗"),
    "哭": ("哭", "难过", "委屈", "伤心", "泪", "低落"),
    "气": ("气", "怒", "凶", "哼", "骂", "拍桌", "不满"),
    "羞": ("羞", "脸红", "不好意思", "被夸", "撩"),
    "爱": ("爱", "喜欢", "亲", "抱", "想你", "心动", "比心"),
    "无语": ("无语", "无奈", "翻白眼", "服了", "汗", "沉默", "敷衍"),
    "惊": ("惊", "震", "吃惊", "意外", "瞪", "离谱"),
    "吃": ("吃", "饿", "饭", "外卖", "馋"),
    "累": ("累", "疲", "加班", "忙", "上班", "干活"),
    "加油": ("加油", "努力", "冲", "挺你", "鼓励", "打气", "顶你"),
    "萌": ("萌", "可爱", "乖", "软", "撒娇", "讨好"),
    "求": ("求", "拜托", "答应", "求你", "求求", "求了", "好吗"),
}


# 虚词不进分词结果：不然"这张才对我味儿…"这种长句会跟"你好"撞一堆没意义的字，
# 分数够一点点就被当成"贴切"挑出来（那个"你好"就是这么混进来的）。
_STOP = set("的了是我你他她它在就都很吗呢吧啊呀哦嘛把被给对和与才刚还也又个这那么些点"
            "没是有会能去来说看像让做")


def _tokens(text: str) -> set[str]:
    """粗分词：中文按单字 + 二元；再把常见说法归到词根。够用就行，不引模型。"""
    t = _norm(text)
    if not t:
        return set()
    out = {c for c in t if c not in _STOP}
    out |= {t[i:i + 2] for i in range(len(t) - 1)
            if t[i] not in _STOP and t[i + 1] not in _STOP}
    for root, words in _SYN.items():
        if any(w in t for w in words):
            out.add(root)
    return out


def _score(want: str, desc: str) -> float:
    a, b = _tokens(want), _tokens(desc)
    if not a or not b:
        return 0.0
    inter = a & b
    if not inter:
        return 0.0
    # 词根命中（睡/笑/气…）权重高一点，二元命中说明更像同一句话
    roots = {k for k in inter if k in _SYN}
    bigrams = {k for k in inter if len(k) == 2}
    return len(roots) * 1.0 + len(bigrams) * 0.6 + len(inter - roots - bigrams) * 0.15


MIN_SCORE = 0.6      # 一个实义二元命中就算贴；低于这个当没对上


def pick(cid: str, want: str = "", avoid: list[str] | None = None) -> str:
    """在这一类里挑一张最贴「want（她想表达的意思）」的。

    有说明的按说明打分，取前 3 张里随机（别老发同一张）；
    一张都没说明的时候才退回随机 —— 那是最后的兜底。
    """
    names = files(cid)
    if not names:
        return ""
    avoid = set(avoid or [])
    pool = [n for n in names if n not in avoid] or names
    if not (want or "").strip():
        return random.choice(pool)
    meta = load_meta()
    scored: list[tuple[float, str]] = []
    for n in pool:
        it = meta.get(f"{cid}/{n}") or {}
        desc = str(it.get("desc") or "")
        txt = str(it.get("text") or "")
        if not desc and not txt:
            continue
        sc = _score(want, desc)
        if txt:
            # 图上写的字就是这句话本身，比画面描述硬得多，额外加权
            sc += _score(want, txt) * 1.8
        scored.append((sc, n))
    if not scored:
        return random.choice(pool)
    scored.sort(key=lambda x: -x[0])
    # 至少得有一个实义词对上（一个二元 0.6 分）。都够不着就是"这张不贴"，
    # 返回空字符串让调用方别发 —— 宁可不发，也别闭眼摸一张。
    good = [(sc, n) for sc, n in scored[:4] if sc >= MIN_SCORE]
    if not good:
        return ""
    best = good[0][0]
    # 只跟最高分咬得紧的才参与随机（保留"不老是同一张"）；
    # 差一截的说明贴切程度不在一个量级，不该被抽中
    top = [n for sc, n in good if sc >= best * 0.85]
    return random.choice(top)


def count_described(cid: str) -> int:
    meta = load_meta()
    return sum(1 for n in files(cid)
               if (meta.get(f"{cid}/{n}") or {}).get("desc")
               or (meta.get(f"{cid}/{n}") or {}).get("text"))


def files(cid: str) -> list[str]:
    d = STICKER_DIR / cid
    if not d.is_dir():
        return []
    hidden = set(_pending())
    return sorted(p.name for p in d.iterdir()
                  if p.is_file() and p.suffix.lower() in IMG_EXTS
                  and str(p) not in hidden)


def unfiled_files() -> list[str]:
    if not RECEIVED_DIR.is_dir():
        return []
    hidden = set(_pending())
    return sorted(p.name for p in RECEIVED_DIR.iterdir()
                  if p.is_file() and p.suffix.lower() in IMG_EXTS
                  and str(p) not in hidden)


def _safe_name(name: str) -> str:
    name = Path(str(name or "")).name
    if not name or name.startswith("."):
        return ""
    return name


def _digest(p: Path) -> str:
    h = hashlib.sha1()
    with p.open("rb") as f:
        for chunk in iter(lambda: f.read(262144), b""):
            h.update(chunk)
    return h.hexdigest()


def _same_file(a: Path, b: Path) -> bool:
    try:
        return a.stat().st_size == b.stat().st_size and _digest(a) == _digest(b)
    except OSError:
        return False


def _hide_source(src: Path) -> None:
    """QQ 可能还攥着原件；删不掉就先记下来，列表里藏起来，等它松手再删。"""
    try:
        src.unlink()
    except OSError:
        _add_pending(src)


def move_file(cid: str, name: str, to_cid: str) -> bool:
    name = _safe_name(name)
    cats = load()
    if not name or to_cid not in cats or cid == to_cid:
        return False
    if cid not in cats and cid != "received":
        return False
    src = STICKER_DIR / cid / name
    if not src.is_file():
        return False
    target_dir = STICKER_DIR / to_cid
    # 别的分类里已经有同一张图了，就别再复制一份
    for other in target_dir.iterdir() if target_dir.is_dir() else []:
        if other.is_file() and other.suffix.lower() in IMG_EXTS and _same_file(src, other):
            _hide_source(src)
            return True
    dst = target_dir / name
    if dst.exists():
        dst = target_dir / f"{dst.stem}_{int(time.time())}{dst.suffix}"
    try:
        shutil.copy2(src, dst)
    except Exception:
        return False
    _hide_source(src)
    return True


def delete_file(cid: str, name: str) -> bool:
    name = _safe_name(name)
    if not name:
        return False
    p = STICKER_DIR / cid / name
    if not p.is_file():
        return False
    try:
        p.unlink()
    except OSError:
        _add_pending(p)
    return True
