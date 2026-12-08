"""她的“状态”：心情、关系、没聊完的事、偏好、小纸条、时间胶囊、相册。

全部是本地小 JSON，坏了也不影响聊天。
"""

from __future__ import annotations

import hashlib
import json
import re
import shutil
import time
from datetime import date, datetime, timedelta
from pathlib import Path

BASE = Path(__file__).resolve().parent
DATA = Path(__file__).resolve().parent.parent / "data"
STATE = DATA / "state"
ALBUM = DATA / "album"

MOOD_HALF_LIFE_MIN = 90      # 心情强度的半衰期：90 分钟掉一半，不是到点清零
MOOD_FLOOR = 0.25            # 低于这个强度就算回到基线
MOODS = ["开心", "得意", "平静", "低落", "烦躁", "委屈", "害羞", "想你"]
POSITIVE = {"开心", "得意", "害羞", "平静"}
NEGATIVE = {"低落", "烦躁", "委屈"}
TIMELINE_KEEP = 20


def _load(name: str, default):
    p = STATE / name
    try:
        data = json.loads(p.read_text("utf-8"))
        return data if isinstance(data, type(default)) else default
    except Exception:  # noqa: BLE001
        return default


def _save(name: str, data) -> None:
    STATE.mkdir(parents=True, exist_ok=True)
    p = STATE / name
    tmp = p.with_suffix(".tmp")
    tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2), "utf-8")
    tmp.replace(p)


def _iso(dt: datetime) -> str:
    return dt.astimezone().isoformat(timespec="seconds")


def _parse(ts: str) -> datetime | None:
    try:
        return datetime.fromisoformat(ts)
    except Exception:  # noqa: BLE001
        return None


# ------------------------------------------------------------------ 相伴的天数

def install_date() -> datetime:
    """程序第一天跑起来的日期。

    「相伴第几天」要按这个算，而不是按某条记录算 —— 记录被删过、换过 QQ 号，
    都会让天数突然掉回 1。第一次调用时从现有痕迹里推断最早的那天，之后记在
    state/install.json 里不再变。
    """
    rec = _load("install.json", {})
    at = _parse(rec.get("at", ""))
    if at:
        return at

    cands: list[datetime] = []
    rel = _load("relation.json", {})
    for v in rel.values():
        d = _parse((v or {}).get("first_seen", "") or "")
        if d:
            cands.append(d)
    hist = DATA / "chat_history.jsonl"
    if hist.exists():
        try:
            first = hist.read_text("utf-8").strip().splitlines()[0]
            d = _parse(json.loads(first).get("ts", "") or "")
            if d:
                cands.append(d if d.tzinfo else d.astimezone())
        except Exception:  # noqa: BLE001
            pass
    for sub in ("diary", "album"):
        folder = DATA / sub
        if folder.is_dir():
            try:
                oldest = min(f.stat().st_mtime for f in folder.iterdir())
                cands.append(datetime.fromtimestamp(oldest).astimezone())
            except Exception:  # noqa: BLE001
                pass

    at = min(cands) if cands else datetime.now().astimezone()
    _save("install.json", {"at": _iso(at)})
    return at


# ------------------------------------------------------------------ 心情

def _hours_since_last_chat() -> float | None:
    """距上一次和主人说话过了多久（小时）；没记录返回 None。"""
    p = DATA / "chat_history.jsonl"
    if not p.exists():
        return None
    try:
        lines = p.read_text("utf-8").strip().splitlines()
    except Exception:  # noqa: BLE001
        return None
    for ln in reversed(lines[-60:]):
        try:
            d = _parse(json.loads(ln).get("ts", "") or "")
        except Exception:  # noqa: BLE001
            continue
        if d:
            if d.tzinfo is None:
                d = d.astimezone()
            return max(0.0, (datetime.now().astimezone() - d).total_seconds() / 3600)
    return None


def _decay(rec: dict) -> tuple[str, float]:
    """把一个心情记录按半衰期衰减到「现在」的强度。"""
    mood = rec.get("mood") or "平静"
    base = float(rec.get("intensity") or 0.0)
    since = _parse(rec.get("since") or "")
    if not since:
        return mood, base
    mins = max(0.0, (datetime.now().astimezone() - since).total_seconds() / 60)
    return mood, base * (0.5 ** (mins / MOOD_HALF_LIFE_MIN))


def _silence_mood(uid: int) -> dict | None:
    """他很久没来 → 想你。只有这一种情况按时间算，其他都看「发生了什么」。"""
    h = _hours_since_last_chat()
    if h is None or h < 12:
        return None
    if h >= 48:
        inten, why = 0.75, "好久没见到他了"
    elif h >= 24:
        inten, why = 0.6, "一整天没说话"
    else:
        inten, why = 0.4, "今天还没见到他"
    return {"mood": "想你", "intensity": inten, "since": "", "reason": why, "auto": True}


def _push_timeline(rec: dict) -> None:
    tl = _load("mood_timeline.json", [])
    tl.append({"at": rec.get("at") or _iso(datetime.now().astimezone()),
               "mood": rec.get("mood", ""), "intensity": rec.get("intensity", 0),
               "reason": rec.get("reason", "")})
    _save("mood_timeline.json", tl[-TIMELINE_KEEP:])


def apply_event(uid: int, mood: str, intensity: float = 0.6, reason: str = "") -> dict:
    """发生了一件让他心动/难受/害羞的事 → 记成一次心绪。

    这里的「强度」是这次事件的力度，落库时会和上一次的**衰减后**强度做叠加：
    - 同向的（开心叠开心）会更强，但有上限
    - 反向的（正开心被凶了）直接压过去
    """
    mood = (mood or "").strip()
    if mood not in MOODS:
        return get_mood(uid)
    now = datetime.now().astimezone()
    data = _load("mood.json", {})
    key = str(int(uid))
    old = data.get(key) or {}
    old_mood, old_inten = _decay(old) if old else ("", 0.0)

    inten = max(0.1, min(0.9, float(intensity or 0.6)))
    if old_mood == mood:
        inten = min(0.95, old_inten * 0.7 + inten * 0.6)
        since = old.get("since") or _iso(now)
    elif old_inten >= 0.5 and (
        (old_mood in POSITIVE and mood in NEGATIVE)
        or (old_mood in NEGATIVE and mood in POSITIVE)
    ):
        inten = max(inten, 0.7)          # 情绪被反过来的那一下会更明显
        since = _iso(now)
    else:
        since = _iso(now)

    rec = {
        "mood": mood,
        "intensity": round(inten, 2),
        "since": since,
        "reason": (reason or "").strip()[:40],
        "at": _iso(now),
        "auto": False,
    }
    data[key] = rec
    _save("mood.json", data)
    _push_timeline(rec)
    return rec


def get_mood(uid: int) -> dict:
    """现在的心情：先看最近发生的事（按半衰期衰减），事件的劲儿过了才轮到沉默。"""
    data = _load("mood.json", {})
    m = data.get(str(int(uid))) or {}
    if m:
        mood, cur = _decay(m)
        if cur >= MOOD_FLOOR:
            out = dict(m)
            out["mood"] = mood
            out["intensity"] = round(cur, 2)
            return out
    sil = _silence_mood(uid)
    if sil:
        return sil
    return {"mood": "平静", "intensity": 0.3, "since": m.get("since", ""), "reason": ""}


def set_mood(uid: int, mood: str, intensity: float = 0.6, reason: str = "") -> dict:
    return apply_event(uid, mood, intensity, reason)


def mood_line(uid: int) -> str:
    m = get_mood(uid)
    if m.get("mood") == "平静" and m.get("intensity", 0) < 0.4:
        return ""
    since = _parse(m.get("since") or "")
    span = ""
    if since:
        mins = (datetime.now().astimezone() - since).total_seconds() / 60
        span = "刚刚开始的" if mins < 30 else ("今天早些时候开始的" if mins < 300 else "从更早开始的")
    bits = [span or "刚刚", f"强度 {m['intensity']}"]
    if m.get("reason"):
        bits.append(f"起因：{m['reason']}")
    return (f"你现在心情是「{m['mood']}」（" + "，".join(bits) + "）。"
            "语气要跟着这个心情走，但一个字都别提心情本身——"
            "他只能从你的语气、用词、回话长短里感觉出来。")


UP_WORDS = ("哈哈", "好耶", "开心", "太好了", "喜欢", "想你", "抱抱", "亲亲", "嘿嘿", "爱你")
DOWN_WORDS = ("累", "难过", "烦", "哭", "压力", "失眠", "委屈", "不想动", "撑不住", "好丧")
ANGRY_WORDS = ("生气", "讨厌", "烦死", "滚", "无语", "气死")
SHY_WORDS = ("害羞", "不好意思", "别说了", "讨厌啦")


def sense_mood(uid: int, user_text: str) -> dict:
    """从他的语气猜她现在的心情，简单但够用。"""
    t = user_text or ""
    if any(w in t for w in SHY_WORDS):
        return set_mood(uid, "害羞", 0.6)
    if any(w in t for w in ANGRY_WORDS):
        return set_mood(uid, "烦躁", 0.65, "他说话有点冲")
    if any(w in t for w in DOWN_WORDS):
        return set_mood(uid, "低落", 0.6, "他状态不太好")
    if any(w in t for w in UP_WORDS):
        return set_mood(uid, "开心", 0.7, "他心情不错")
    return get_mood(uid)


# ------------------------------------------------------------------ 关系

def relation(uid: int) -> dict:
    data = _load("relation.json", {})
    key = str(int(uid))
    rec = data.get(key) or {}
    now = datetime.now().astimezone()
    if not rec.get("first_seen"):
        rec["first_seen"] = _iso(now)
        rec["msgs"] = int(rec.get("msgs", 0))
        data[key] = rec
        _save("relation.json", data)
    first = _parse(rec["first_seen"]) or now
    # 相伴天数从「程序第一天跑起来」算，别从某条记录算：
    # relation.json 被删过、换过 QQ 号，都不该让天数突然掉回第 1 天。
    inst = install_date()
    if inst < first:
        first = inst
    days = max((now.date() - first.date()).days + 1, 1)
    msgs = int(rec.get("msgs", 0))
    if days < 2 or msgs < 10:
        stage, name = 1, "刚熟"
    elif days < 30:
        stage, name = 2, "熟了"
    else:
        stage, name = 3, "很亲"
    return {"days": days, "msgs": msgs, "stage": stage, "stage_name": name,
            "first_seen": rec["first_seen"]}


def touch_relation(uid: int) -> dict:
    data = _load("relation.json", {})
    key = str(int(uid))
    rec = data.get(key) or {"first_seen": _iso(datetime.now().astimezone()), "msgs": 0}
    rec["msgs"] = int(rec.get("msgs", 0)) + 1
    data[key] = rec
    _save("relation.json", data)
    return relation(uid)


def relation_line(uid: int) -> str:
    r = relation(uid)
    return (f"你们认识第 {r['days']} 天，一起说过 {r['msgs']} 句，现在是「{r['stage_name']}」阶段。"
            "亲近程度要跟这个阶段对得上。")


def stage_hint(uid: int) -> str:
    """关系阶段对应的说话分寸，别一上来就太黏，也别熟了还端着。"""
    stage = relation(uid)["stage"]
    if stage <= 1:
        return ("刚熟：温和、有礼貌，话可以短，但别冷；先接住对方的话，"
                "别追问私事，别一上来就撒娇。")
    if stage == 2:
        return ("熟了：可以放松一点，关心对方、偶尔开玩笑；"
                "但别暧昧、别越界，也别把贫嘴当常态。")
    return ("很亲了：可以亲近一点，偶尔撒娇、直接说想对方；"
            "但保持边界，别缠人、别替人做承诺。")


def reply_budget(uid: int) -> tuple[int, int]:
    """不再限制回复长度和气泡数：想回多少回多少，想写小作文也可以。"""
    return 0, 0


# ------------------------------------------------------------------ 没聊完的事

THREAD_CUES = ("明天", "后天", "下次", "回头", "等我", "考完", "到时候", "过几天",
               "周末", "寒假", "暑假", "下周", "下个月", "一会儿", "晚点")
THREAD_VERBS = ("说", "聊", "给", "告诉", "带你", "发", "看", "讲", "约", "一起")


def add_thread(uid: int, text: str, days: int = 1) -> dict | None:
    text = (text or "").strip()
    if not text:
        return None
    data = _load("threads.json", [])
    now = datetime.now().astimezone()
    rec = {
        "id": int(time.time() * 1000),
        "uid": int(uid),
        "text": text[:160],
        "created": _iso(now),
        "due": _iso(now + timedelta(days=days)),
        "status": "open",
    }
    data.append(rec)
    data = data[-200:]
    _save("threads.json", data)
    return rec


def maybe_new_thread(uid: int, user_text: str) -> dict | None:
    t = (user_text or "").strip()
    if not t or len(t) > 120:
        return None
    if not any(c in t for c in THREAD_CUES):
        return None
    if not any(v in t for v in THREAD_VERBS):
        return None
    days = 1 if any(c in t for c in ("明天", "一会儿", "晚点", "回头")) else 2
    if any(c in t for c in ("下周", "周末", "过几天")):
        days = 4
    if any(c in t for c in ("寒假", "暑假", "下个月")):
        days = 7
    return add_thread(uid, t, days)


def due_threads(now: datetime | None = None) -> list[dict]:
    now = now or datetime.now().astimezone()
    data = _load("threads.json", [])
    out = []
    for rec in data:
        if rec.get("status") != "open":
            continue
        due = _parse(rec.get("due", ""))
        if due and due <= now:
            out.append(rec)
    return out


def close_thread(tid: int) -> None:
    data = _load("threads.json", [])
    for rec in data:
        if rec.get("id") == tid:
            rec["status"] = "done"
    _save("threads.json", data)


def open_threads(uid: int) -> list[dict]:
    return [r for r in _load("threads.json", [])
            if r.get("uid") == int(uid) and r.get("status") == "open"]


# ------------------------------------------------------------------ 偏好

PREF_CUES = ("别叫", "不要叫", "别老是", "以后别", "我不喜欢", "我不爱", "别这样",
             "说话别", "别用", "能不能别", "以后要", "记得别")


def maybe_preference(uid: int, user_text: str) -> str:
    t = (user_text or "").strip()
    if not t or len(t) > 80:
        return ""
    if not any(c in t for c in PREF_CUES):
        return ""
    data = _load("prefs.json", {})
    key = str(int(uid))
    items = data.get(key) or []
    if t in items:
        return ""
    items.append(t)
    data[key] = items[-50:]
    _save("prefs.json", data)
    return t


def prefs(uid: int) -> list[str]:
    return _load("prefs.json", {}).get(str(int(uid))) or []


# ------------------------------------------------------------------ 小纸条

def add_memo(uid: int, text: str) -> dict:
    data = _load("memos.json", [])
    rec = {"id": int(time.time() * 1000), "uid": int(uid),
           "text": (text or "").strip()[:120],
           "at": _iso(datetime.now().astimezone())}
    data.append(rec)
    _save("memos.json", data[-100:])
    return rec


def memos(uid: int, limit: int = 3) -> list[dict]:
    items = [m for m in _load("memos.json", []) if m.get("uid") == int(uid)]
    return items[-limit:][::-1]


# ------------------------------------------------------------------ 时间胶囊

def add_capsule(uid: int, text: str, days: int = 30) -> dict:
    data = _load("capsules.json", [])
    now = datetime.now().astimezone()
    rec = {"id": int(time.time() * 1000), "uid": int(uid),
           "text": (text or "").strip()[:600],
           "created": _iso(now),
           "deliver_at": _iso(now + timedelta(days=max(1, days))),
           "sent": False}
    data.append(rec)
    _save("capsules.json", data[-50:])
    return rec


def due_capsules() -> list[dict]:
    now = datetime.now().astimezone()
    out = []
    for rec in _load("capsules.json", []):
        if rec.get("sent"):
            continue
        at = _parse(rec.get("deliver_at", ""))
        if at and at <= now:
            out.append(rec)
    return out


def mark_capsule_sent(cid: int) -> None:
    data = _load("capsules.json", [])
    for rec in data:
        if rec.get("id") == cid:
            rec["sent"] = True
    _save("capsules.json", data)


# ------------------------------------------------------------------ 日程本

SCHEDULE_KEEP = 2000          # 够写好几年的，真超了先丢最旧的


def _schedule_load() -> list[dict]:
    data = _load("schedule.json", {})
    items = data.get("items") if isinstance(data, dict) else None
    return items if isinstance(items, list) else []


def _schedule_save(items: list[dict]) -> None:
    items = sorted(items, key=lambda r: (str(r.get("date") or ""),
                                         str(r.get("time") or "00:00"),
                                         int(r.get("id") or 0)))
    _save("schedule.json", {"items": items[-SCHEDULE_KEEP:]})


def _norm_date(raw: str) -> str:
    """「今天」「明天」「11-25」「11月25日」「2026-11-25」都收，统一成 YYYY-MM-DD。"""
    s = (raw or "").strip()
    today = datetime.now().astimezone().date()
    alias = {"今天": 0, "今日": 0, "现在": 0, "明天": 1, "明日": 1,
             "后天": 2, "大后天": 3, "昨天": -1}
    if s in alias:
        return (today + timedelta(days=alias[s])).isoformat()
    m = re.search(r"(\d{4})\s*[-/.年]\s*(\d{1,2})\s*[-/.月]\s*(\d{1,2})", s)
    if m:
        y, mo, d = (int(x) for x in m.groups())
        try:
            return date(y, mo, d).isoformat()
        except ValueError:
            return ""
    m = re.search(r"(\d{1,2})\s*[-/.月]\s*(\d{1,2})", s)      # 11-25 / 11月25日
    if m:
        mo, d = int(m.group(1)), int(m.group(2))
        try:
            return date(today.year, mo, d).isoformat()
        except ValueError:
            return ""
    if s.isdigit() and len(s) == 8:                            # 20261125
        try:
            return date(int(s[:4]), int(s[4:6]), int(s[6:])).isoformat()
        except ValueError:
            return ""
    return ""


def _cn_digits(s: str) -> str:
    """把「三点半」「十一点」里的中文数字换成阿拉伯数字，模型和人都爱这么写。"""
    dmap = {"零": "0", "一": "1", "二": "2", "两": "2", "三": "3", "四": "4",
            "五": "5", "六": "6", "七": "7", "八": "8", "九": "9"}

    def repl(m):
        t = m.group(0)
        mm = re.match(r"([一二两三四五六七八九])?十([一二三四五六七八九])?$", t)
        if mm:
            tens = dmap.get(mm.group(1) or "一", "1")
            ones = dmap.get(mm.group(2) or "零", "0")
            return str(int(tens) * 10 + int(ones))
        return "".join(dmap.get(c, c) for c in t)

    return re.sub(r"[一二两三四五六七八九十]{1,3}", repl, s)


def _norm_one(s: str, pm: bool = False) -> str:
    """单个时间点：「14:30」「1930」「下午三点半」「15点」→ HH:MM；认不出返回空串。

    pm=True 表示整句已经带「下午/晚上」的语境，段内没重复写也按下午算。
    """
    s = _cn_digits((s or "").strip())
    if not s:
        return ""
    am = any(k in s for k in ("上午", "早上", "凌晨"))
    if re.fullmatch(r"\d{4}", s):
        h, mi = int(s[:2]), int(s[2:])
    elif re.fullmatch(r"\d{3}", s):
        # 930 一眼就是 9:30；193 按 19:30 读
        n = int(s)
        h, mi = (n // 100, n % 100) if n > 240 else (int(s[:2]), int(s[2]) * 10)
    elif re.fullmatch(r"\d{1,2}", s):
        h, mi = int(s), 0
    else:
        m = re.search(r"(\d{1,2})\s*[:：点时]\s*(半|\d{1,2})", s)
        if m:
            h = int(m.group(1))
            mi = 30 if m.group(2) == "半" else int(m.group(2))
        else:
            m = re.search(r"(\d{1,2})", s)
            if not m:
                return ""
            h, mi = int(m.group(1)), 0
    if h < 12 and not am and (pm or any(k in s for k in ("下午", "晚上", "傍晚"))):
        h += 12
    if 0 <= h <= 23 and 0 <= mi <= 59:
        return f"{h:02d}:{mi:02d}"
    return ""


def _norm_time(raw: str) -> str:
    """「14:30」「下午三点半」「15点」都收；也收「19:30-21:00」这样的时间段。

    没时间 / 全天返回空串。时间段两端都认得出就返回 `开始-结束`，
    只认出一端就退化成一个时间点，两端相同也退回一个时间点。
    """
    s = (raw or "").strip()
    if not s or s in {"全天", "一整天", "all", "-", "无"}:
        return ""
    s = _cn_digits(s)
    if re.fullmatch(r"\d{4}\s*-\s*\d{1,2}\s*-\s*\d{1,2}", s):
        return ""                      # 整串是个日期，不是时间
    pm = any(k in s for k in ("下午", "晚上", "傍晚"))
    parts = re.split(r"\s*(?:-|—|–|~|～|至|到)\s*", s, maxsplit=1)
    if len(parts) == 2 and parts[0].strip() and parts[1].strip():
        a, b = _norm_one(parts[0], pm), _norm_one(parts[1], pm)
        if a and b:
            return a if a == b else f"{a}-{b}"
        return a or b
    return _norm_one(s, pm)


def add_schedule(date_raw: str, text: str, time_raw: str = "", by: str = "owner") -> dict:
    day = _norm_date(date_raw)
    body = (text or "").strip()[:200]
    if not day or not body:
        return {}
    items = _schedule_load()
    used = {int(r.get("id") or 0) for r in items}
    sid = int(time.time() * 1000)
    while sid in used:
        sid += 1
    rec = {"id": sid, "date": day, "time": _norm_time(time_raw), "text": body,
           "by": "her" if str(by) == "her" else "owner",
           "done": False, "created": _iso(datetime.now().astimezone())}
    items.append(rec)
    _schedule_save(items)
    return rec


def list_schedule(start: str = "", end: str = "") -> list[dict]:
    """start / end 是 YYYY-MM-DD，闭区间；都为空就全给。"""
    s = _norm_date(start) if start else ""
    e = _norm_date(end) if end else ""
    items = _schedule_load()
    if s:
        items = [r for r in items if str(r.get("date") or "") >= s]
    if e:
        items = [r for r in items if str(r.get("date") or "") <= e]
    return sorted(items, key=lambda r: (str(r.get("date") or ""),
                                        str(r.get("time") or "00:00"),
                                        int(r.get("id") or 0)))


def find_schedule(sid: int) -> dict:
    for rec in _schedule_load():
        if int(rec.get("id") or 0) == int(sid):
            return rec
    return {}


def update_schedule(sid: int, date_raw: str = "", text: str = "", time_raw: str | None = None,
                    done=None) -> dict:
    """time_raw 传 None 表示不动时间，传空串表示改成「全天」。"""
    items = _schedule_load()
    for rec in items:
        if int(rec.get("id") or 0) != int(sid):
            continue
        if date_raw:
            day = _norm_date(date_raw)
            if not day:
                return {}
            rec["date"] = day
        if time_raw is not None:
            rec["time"] = _norm_time(time_raw)
        if text:
            rec["text"] = text.strip()[:200]
        if done is not None:
            rec["done"] = bool(done)
        _schedule_save(items)
        return rec
    return {}


def delete_schedule(sid: int) -> bool:
    items = _schedule_load()
    keep = [r for r in items if int(r.get("id") or 0) != int(sid)]
    if len(keep) == len(items):
        return False
    _schedule_save(keep)
    return True


def schedule_days(start: str = "", end: str = "") -> dict[str, int]:
    """按日期数条数，面板画小圆点用。"""
    out: dict[str, int] = {}
    for rec in list_schedule(start, end):
        d = str(rec.get("date") or "")
        if d:
            out[d] = out.get(d, 0) + 1
    return out


# ------------------------------------------------------------------ 待办 / 提醒

REPEAT_STEP = {"daily": timedelta(days=1), "weekly": timedelta(days=7),
               "monthly": timedelta(days=30)}


def add_reminder(uid: int, text: str, at_iso: str, repeat: str = "") -> dict:
    """存一件事，到点她自己发消息。repeat: '' / daily / weekly / monthly"""
    at = _parse(at_iso)
    if not at:
        raise ValueError("时间格式看不懂")
    data = _load("reminders.json", [])
    rec = {
        "id": int(time.time() * 1000),
        "uid": int(uid),
        "text": (text or "").strip()[:200],
        "at": _iso(at),
        "repeat": repeat if repeat in REPEAT_STEP else "",
        "done": False,
        "created": _iso(datetime.now().astimezone()),
    }
    data.append(rec)
    _save("reminders.json", data[-300:])
    return rec


def due_reminders(now: datetime | None = None) -> list[dict]:
    now = now or datetime.now().astimezone()
    if now.tzinfo is None:
        now = now.astimezone()
    out = []
    for rec in _load("reminders.json", []):
        if rec.get("done"):
            continue
        at = _parse(rec.get("at", ""))
        if at and at <= now:
            out.append(rec)
    return out


def finish_reminder(rec: dict) -> None:
    """一次性就标记完成；重复的推到下一次。"""
    data = _load("reminders.json", [])
    step = REPEAT_STEP.get(rec.get("repeat") or "")
    for r in data:
        if r.get("id") != rec.get("id"):
            continue
        if step:
            at = _parse(r.get("at", "")) or datetime.now().astimezone()
            nxt = at + step
            while nxt <= datetime.now().astimezone():
                nxt += step
            r["at"] = _iso(nxt)
            r["done"] = False
        else:
            r["done"] = True
    _save("reminders.json", data)


def upcoming_reminders(uid: int, limit: int = 10) -> list[dict]:
    items = [r for r in _load("reminders.json", [])
             if r.get("uid") == int(uid) and not r.get("done")]
    items.sort(key=lambda r: r.get("at", ""))
    return items[:limit]


CANCEL_STOPWORDS = ("不用提醒", "不用了", "不用", "取消", "别提醒", "提醒", "那个",
                    "这个", "一下", "那件事", "事情", "吧", "啊", "呢", "了", "的")


def cancel_by_text(uid: int, needle: str) -> dict | None:
    """他说“那个不用提醒了”，按内容找最像的一条取消。"""
    raw = (needle or "").strip()
    items = upcoming_reminders(uid, 50)
    if not raw or not items:
        return None
    clean = raw
    for w in CANCEL_STOPWORDS:
        clean = clean.replace(w, "")
    clean = clean.strip() or raw
    for r in items:
        if clean in r["text"] or r["text"] in clean:
            cancel_reminder(r["id"])
            return r
    best, score = None, 0
    for r in items:
        s = len(set(clean) & set(r["text"]))
        if s > score:
            best, score = r, s
    if best and score >= 2:
        cancel_reminder(best["id"])
        return best
    return None


def cancel_reminder(rid: int) -> bool:
    data = _load("reminders.json", [])
    hit = False
    for r in data:
        if r.get("id") == rid and not r.get("done"):
            r["done"] = True
            hit = True
    if hit:
        _save("reminders.json", data)
    return hit


# ------------------------------------------------------------------ 相册

def keep_in_album(src: Path, note: str = "", scope: str = "", uid: int = 0,
                  gid: int = 0, who: str = "", kind: str = "sent") -> Path | None:
    """他发来的图、她画出来的图，都留一张进“我们的相册”。

    scope 记这张图属于哪边：private（用户）/ group（群聊）；
    uid 是私聊对象、gid 是群号，who 是显示用的名字，kind 是 sent（别人发的）
    还是 bot（她画的/她存的）。面板相册靠这些分类。
    """
    src = Path(src)
    if not src.is_file():
        return None
    ALBUM.mkdir(parents=True, exist_ok=True)
    h = hashlib.sha1(src.read_bytes()).hexdigest()[:10]
    day = datetime.now().strftime("%Y-%m-%d")
    dest = ALBUM / f"{day}_{h}{src.suffix.lower()}"
    if dest.exists():
        return dest
    try:
        shutil.copy2(src, dest)
    except Exception:  # noqa: BLE001
        return None
    idx = ALBUM / "index.jsonl"
    rec: dict = {"file": dest.name, "note": note[:80],
                 "at": _iso(datetime.now().astimezone()), "kind": kind or "sent"}
    if scope:
        rec["scope"] = scope
    if uid:
        rec["uid"] = int(uid)
    if gid:
        rec["gid"] = int(gid)
    if who:
        rec["who"] = str(who)[:24]
    try:
        with idx.open("a", encoding="utf-8") as f:
            f.write(json.dumps(rec, ensure_ascii=False) + "\n")
    except Exception:  # noqa: BLE001
        pass
    files = sorted(ALBUM.glob("*.*"), key=lambda p: p.stat().st_mtime)
    for old in files[:-500]:
        try:
            old.unlink()
        except OSError:
            pass
    return dest


def album_count() -> int:
    if not ALBUM.is_dir():
        return 0
    return len([p for p in ALBUM.glob("*.*") if p.suffix.lower() in (".png", ".jpg", ".jpeg", ".gif", ".webp")])
