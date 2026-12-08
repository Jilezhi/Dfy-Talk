"""她的公开资料：姓名、年龄、生日。

这几项会同时出现在首页、底层身份提示词和日记提示词里，
设置页改了以后，下一次对话就生效，不用重启。
"""

from __future__ import annotations

import json
import os
from datetime import date, datetime
from pathlib import Path

BASE = Path(__file__).resolve().parent
DATA = Path(__file__).resolve().parent.parent / "data"
PATH = DATA / "state" / "agent_profile.json"

DEFAULTS = {
    "name": "大肥鱼 Talk",
    "age": "",
    "birthday": "",
}


def _normalize(data: dict) -> dict:
    out = dict(DEFAULTS)
    if isinstance(data, dict):
        for key in out:
            val = data.get(key)
            if isinstance(val, str):
                out[key] = val.strip()
    out["name"] = (out["name"] or DEFAULTS["name"])[:20]
    out["age"] = out["age"][:20]
    out["birthday"] = out["birthday"][:10]
    return out


def load() -> dict:
    if not PATH.exists():
        return dict(DEFAULTS)
    try:
        data = json.loads(PATH.read_text("utf-8"))
    except Exception:  # noqa: BLE001
        return dict(DEFAULTS)
    return _normalize(data)


def save(name: str, age: str = "", birthday: str = "") -> dict:
    name = (name or "").strip()
    if not name:
        raise ValueError("姓名不能为空")
    if len(name) > 20:
        raise ValueError("姓名最多 20 个字")
    age = (age or "").strip()
    if len(age) > 20:
        raise ValueError("年龄最多 20 个字")
    birthday = (birthday or "").strip()
    if not birthday:
        raise ValueError("生日不能为空")
    try:
        datetime.strptime(birthday, "%Y-%m-%d")
    except ValueError as exc:
        raise ValueError("生日格式应为 YYYY-MM-DD") from exc
    data = _normalize({"name": name, "age": age, "birthday": birthday})
    PATH.parent.mkdir(parents=True, exist_ok=True)
    tmp = PATH.with_suffix(".tmp")
    tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2), "utf-8")
    os.replace(tmp, PATH)
    return data


def birthday_label(profile: dict | None = None) -> str:
    raw = (profile or load()).get("birthday") or ""
    try:
        d = datetime.strptime(raw, "%Y-%m-%d")
        return f"{d.year}年{d.month}月{d.day}日"
    except ValueError:
        return raw or "未填写"


def age_text(profile: dict | None = None) -> str:
    profile = profile or load()
    manual = (profile.get("age") or "").strip()
    if manual:
        return manual
    raw = profile.get("birthday") or ""
    try:
        born = datetime.strptime(raw, "%Y-%m-%d").date()
    except ValueError:
        return "未填写"
    today = date.today()
    years = today.year - born.year
    if (today.month, today.day) < (born.month, born.day):
        years -= 1
    return f"{max(years, 0)} 岁"


def prompt_line(profile: dict | None = None) -> str:
    profile = profile or load()
    name = profile.get("name") or DEFAULTS["name"]
    return (f"你的名字是{name}，生日是{birthday_label(profile)}，"
            f"现在年龄 {age_text(profile)}。这是你自己的资料；"
            "设定文件里如果出现旧名字，以这里的名字为准。")


def public(profile: dict | None = None) -> dict:
    profile = profile or load()
    return {
        "name": profile.get("name") or DEFAULTS["name"],
        "age": profile.get("age") or "",
        "birthday": profile.get("birthday") or "",
        "age_display": age_text(profile),
    }
