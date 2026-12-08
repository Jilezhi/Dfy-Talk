"""群成员名片：人多、同名、改群名片时，让她还认得出谁是谁。

QQ 里同一个群可能有好几个「小明」，也可能今天叫小明明天叫老王。
这里给每个人一个稳定标签：群名片/昵称 + QQ 尾号，比如「小明#4606」。
"""

from __future__ import annotations

import json
import re
import time
from pathlib import Path

BASE = Path(__file__).resolve().parent
DATA = Path(__file__).resolve().parent.parent / "data"
PATH = DATA / "state" / "group_members.json"
MAX_PER_GROUP = 300


def _clean(text: str, limit: int = 20) -> str:
    t = re.sub(r"[\r\n\t]+", " ", str(text or "")).strip()
    t = re.sub(r"\s{2,}", " ", t)
    return t[:limit]


def _load() -> dict:
    if not PATH.exists():
        return {}
    try:
        data = json.loads(PATH.read_text("utf-8"))
        return data if isinstance(data, dict) else {}
    except Exception:  # noqa: BLE001
        return {}


def _save(data: dict) -> None:
    PATH.parent.mkdir(parents=True, exist_ok=True)
    tmp = PATH.with_suffix(".tmp")
    tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2), "utf-8")
    tmp.replace(PATH)


def _tail(qq: str) -> str:
    qq = str(qq or "")
    return qq[-4:] if len(qq) >= 4 else qq


def record(gid: int | str, qq: int | str, sender: dict | None = None) -> str:
    """记下这个人的名片，返回稳定标签；每来一条消息更新一次。"""
    data = _load()
    g, q = str(gid), str(qq)
    sender = sender or {}
    card = _clean(sender.get("card") or "")
    nick = _clean(sender.get("nickname") or "")
    name = card or nick or f"群友{_tail(q) or q}"
    group = data.setdefault(g, {})
    old = group.get(q) or {}
    group[q] = {
        "name": name,
        "card": card,
        "nickname": nick,
        "last_seen": int(time.time()),
        "first_seen": old.get("first_seen") or int(time.time()),
    }
    if len(group) > MAX_PER_GROUP:
        keep = sorted(group.items(), key=lambda kv: kv[1].get("last_seen", 0),
                      reverse=True)[:MAX_PER_GROUP]
        data[g] = dict(keep)
    _save(data)
    return label(gid, qq, data)


def label(gid: int | str, qq: int | str, data: dict | None = None) -> str:
    """稳定标签：名字#QQ尾号。同名也能分开。"""
    data = data if data is not None else _load()
    rec = (data.get(str(gid)) or {}).get(str(qq)) or {}
    name = _clean(rec.get("name") or "") or "群友"
    tail = _tail(qq)
    return f"{name}#{tail}" if tail else name


def roster(gid: int | str, limit: int = 8) -> list[str]:
    """最近说过话的人，给模型一个当前人物表。"""
    group = _load().get(str(gid)) or {}
    recs = sorted(group.items(), key=lambda kv: kv[1].get("last_seen", 0), reverse=True)
    out = []
    for q, rec in recs[:limit]:
        name = _clean(rec.get("name") or "")
        tail = _tail(q)
        out.append(f"{name}#{tail}" if name and tail else (name or f"群友{tail}"))
    return out


def known(gid: int | str, qq: int | str) -> bool:
    return str(qq) in (_load().get(str(gid)) or {})
