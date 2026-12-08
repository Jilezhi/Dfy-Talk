"""谁能跟她说话，以及每个人和她的关系。"""

from __future__ import annotations

import json
from pathlib import Path

BASE = Path(__file__).resolve().parent
DATA = Path(__file__).resolve().parent.parent / "data"
USERS_PATH = DATA / "users.json"

DEFAULT_OWNER = {
    "name": "主人",
    "call": "主人",
    "relation": "家人",
    "note": "她最重要的人",
    "owner": True,
}

# 空白版不内置任何真实 QQ 号；启动时由 bridge 按 .env 的 OWNER_QQ 建立主人记录。
_DEFAULTS: dict[str, dict] = {}


def ensure_owner(qq: int | str, name: str = "", call: str = "", relation: str = "") -> dict | None:
    """第一次运行时，把 .env 里的主人写进 users.json；已有记录不覆盖。"""
    key = str(qq or "").strip()
    if not key or key == "0":
        return None
    users = load_users()
    if key not in users:
        rec = dict(DEFAULT_OWNER)
        if name.strip():
            rec["name"] = name.strip()
        if call.strip():
            rec["call"] = call.strip()
        if relation.strip():
            rec["relation"] = relation.strip()
        users[key] = rec
        save_users(users)
    return users.get(key)


def load_users() -> dict[str, dict]:
    if USERS_PATH.exists():
        try:
            data = json.loads(USERS_PATH.read_text("utf-8"))
            if isinstance(data, dict):
                return data
        except Exception:
            pass
    return {k: dict(v) for k, v in _DEFAULTS.items()}


def save_users(users: dict[str, dict]) -> None:
    USERS_PATH.parent.mkdir(parents=True, exist_ok=True)
    USERS_PATH.write_text(
        json.dumps(users, ensure_ascii=False, indent=2), "utf-8"
    )


def get_user(qq: int | str, users: dict | None = None) -> dict | None:
    users = users if users is not None else load_users()
    return users.get(str(qq))


def upsert(qq: int | str, name: str, call: str = "你",
           relation: str = "朋友", note: str = "",
           whitelist: bool | None = None) -> dict:
    users = load_users()
    key = str(qq)
    old = users.get(key, {})
    rec = dict(old)
    rec.update({
        "name": (name or "").strip() or old.get("name") or "朋友",
        "call": (call or "").strip() or old.get("call") or "你",
        "relation": (relation or "").strip() or old.get("relation") or "朋友",
        "note": (note or "").strip(),
        "owner": bool(old.get("owner", False)),
    })
    if whitelist is None:
        rec.setdefault("whitelist", True)
    else:
        rec["whitelist"] = bool(whitelist)
    users[key] = rec
    save_users(users)
    return rec


def set_flags(qq: int | str, **flags) -> dict | None:
    """改某个人身上的小开关，不认识的键忽略。

    whitelist   能不能跟她聊天
    care        特别关心
    proactive   允许她主动发消息
    auto_draw   允许她主动画图发过来
    auto_voice  允许她主动发语音条
    auto_master 主动总开关：关掉就什么都不主动（上面三项一起失效）
    """
    users = load_users()
    key = str(qq)
    rec = users.get(key)
    if not rec:
        return None
    for k in ("whitelist", "care", "proactive", "auto_draw", "auto_voice",
              "auto_master"):
        if k in flags:
            rec[k] = bool(flags[k])
    users[key] = rec
    save_users(users)
    return rec


def set_call(qq: int | str, call: str) -> dict | None:
    """设置她对这个人的固定称谓，可用 / 或逗号分隔多个，每次随机挑一个。"""
    users = load_users()
    key = str(qq)
    rec = users.get(key)
    if not rec:
        return None
    rec["call"] = (call or "").strip()[:120]
    users[key] = rec
    save_users(users)
    return rec


def allowed(profile: dict | None) -> bool:
    return bool(profile) and profile.get("whitelist", True) is not False


def remove(qq: int | str) -> bool:
    users = load_users()
    key = str(qq)
    if users.get(key, {}).get("owner"):
        return False
    if key in users:
        del users[key]
        save_users(users)
        return True
    return False
