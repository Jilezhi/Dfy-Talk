"""大肥鱼 Talk · 记忆库可视化面板

只监听 127.0.0.1，不对外网开放。
启动：<memory/vector/.venv/Scripts/python.exe> -m uvicorn app:app --host 127.0.0.1 --port 8765
"""

from __future__ import annotations

import asyncio
import base64
import ctypes
import hashlib
import hmac
import random
import json
import os
import re
import secrets
import socket
import subprocess

from fastapi import File, Form, UploadFile
import mimetypes
import sqlite3
import sys
import threading
import time
from datetime import datetime, timedelta
from pathlib import Path

try:                     # 只有 Windows 有这个模块，开机自启靠它写 HKCU 的 Run 键
    import winreg
except ImportError:      # pragma: no cover
    winreg = None

import httpx

from fastapi import Body, FastAPI, Header, HTTPException
from fastapi.responses import FileResponse, Response
from pydantic import BaseModel

# app.py 在 <本体>/memory/ui/ 下，往上三层就是本体目录。
# 打包后由 desktop.py 先写入 AGENT_DIR，不依赖任何固定盘符或用户名。
DEFAULT_AGENT = Path(__file__).resolve().parents[2]
AGENT = Path(os.environ.get("AGENT_DIR") or DEFAULT_AGENT)
DATA = Path(os.environ.get("AGENT_DATA_DIR") or (AGENT / "data"))
MEM = AGENT / "memory"
VEC = MEM / "vector"
STATIC = Path(__file__).resolve().parent / "static"
NOTES = MEM / "notes"
CTX_FILE = DATA / "state" / "model_ctx.json"

sys.path.insert(0, str(VEC))
sys.path.insert(0, str(AGENT / "qq-bridge"))
sys.path.insert(0, str(Path(__file__).resolve().parent))
import server as mem  # noqa: E402
import agent_profile  # noqa: E402
import ctxprof  # noqa: E402
import public_profile  # noqa: E402
import users as user_mod  # noqa: E402
import backup as backup_mod  # noqa: E402
import mind  # noqa: E402
import selfconf  # noqa: E402
import fileread  # noqa: E402
import stickers as sticker_mod  # noqa: E402
import tools as web_tools  # noqa: E402
import updater  # noqa: E402  在线更新（qq-bridge/updater.py，纯标准库）

PERSONA_FILES = {
    "soul": AGENT / "SOUL.md",
    "user": AGENT / "USER.md",
    "fact": MEM / "FACT.md",
    "chat": MEM / "chat-facts.md",
}

# 人格页的「防误触锁」：不是安全边界，只是避免手滑改掉人格。
# 密码只在本机存加盐哈希；解锁 token 放内存，进程重启就失效。
BRIDGE = AGENT / "qq-bridge"
EDIT_LOCK_PATH = DATA / "state" / "edit_lock.json"
EDIT_TOKEN_TTL = 30 * 60
_EDIT_TOKENS: dict[str, float] = {}


def _hash_edit_password(password: str, salt_hex: str) -> str:
    return hashlib.pbkdf2_hmac(
        "sha256", password.encode("utf-8"), bytes.fromhex(salt_hex), 120_000
    ).hex()


def _read_edit_lock() -> dict | None:
    try:
        data = json.loads(EDIT_LOCK_PATH.read_text("utf-8"))
        salt = str(data.get("salt") or "")
        digest = str(data.get("hash") or "")
        if len(salt) >= 16 and len(digest) == 64:
            bytes.fromhex(salt)
            return {"salt": salt, "hash": digest}
    except Exception:  # noqa: BLE001
        pass
    return None


def _write_edit_lock(password: str) -> None:
    salt = secrets.token_hex(16)
    payload = {
        "version": 1,
        "salt": salt,
        "hash": _hash_edit_password(password, salt),
        "updated": datetime.now().astimezone().isoformat(timespec="seconds"),
    }
    EDIT_LOCK_PATH.parent.mkdir(parents=True, exist_ok=True)
    tmp = EDIT_LOCK_PATH.with_suffix(".tmp")
    tmp.write_text(json.dumps(payload, ensure_ascii=False, indent=2), "utf-8")
    tmp.replace(EDIT_LOCK_PATH)


def _verify_edit_password(password: str) -> bool:
    data = _read_edit_lock()
    if not data:
        # 空白版第一次打开必须先由用户设置密码；绝不再自动生成默认密码。
        return False
    return hmac.compare_digest(_hash_edit_password(password, data["salt"]), data["hash"])


def _new_edit_token() -> str:
    now = time.time()
    for key, exp in list(_EDIT_TOKENS.items()):
        if exp <= now:
            _EDIT_TOKENS.pop(key, None)
    token = secrets.token_urlsafe(24)
    _EDIT_TOKENS[token] = now + EDIT_TOKEN_TTL
    return token


def _require_edit_token(token: str | None) -> None:
    now = time.time()
    exp = _EDIT_TOKENS.get(token or "")
    if not exp or exp <= now:
        if token:
            _EDIT_TOKENS.pop(token, None)
        raise HTTPException(403, "编辑已锁定，请点「更改」重新输入密码")
    _EDIT_TOKENS[token] = now + EDIT_TOKEN_TTL


app = FastAPI(title="大肥鱼 Talk记忆库")
START_TS = time.time()
ASSETS = STATIC / "assets"
ASSETS.mkdir(parents=True, exist_ok=True)


# ---------------------------------------------------------------- 模型

class MemoryIn(BaseModel):
    text: str
    tags: str = ""
    source: str = ""
    password: str = ""      # 手写记忆每次都带一遍密码，不留长期通行证


class MemoryPatch(BaseModel):
    text: str | None = None
    tags: str | None = None
    source: str | None = None


class AgentProfileIn(BaseModel):
    name: str
    age: str = ""
    birthday: str = ""


class PublicProfileIn(BaseModel):
    enabled: bool = False
    owner_name: str = ""
    relation: str = "家人"
    name_visible: bool = True
    public_statements: list[str] = []
    deny_topics: list[str] = []


class TextIn(BaseModel):
    content: str


class EditPasswordIn(BaseModel):
    password: str


class EditPasswordChangeIn(BaseModel):
    old_password: str = ""
    new_password: str = ""


class ProposalIn(BaseModel):
    action: str = "get"
    index: int = -1
    decision: str = ""


class FriendFlagIn(BaseModel):
    enabled: bool = True
    name: str = ""
    call: str = ""
    relation: str = "朋友"


class FriendCallIn(BaseModel):
    call: str = ""


class NoteCreate(BaseModel):
    name: str
    content: str = ""
    cat: str = ""          # 空 = 用默认分类（随手记）


class NoteSave(BaseModel):
    content: str
    cat: str | None = None  # None = 不改分类


class CatIn(BaseModel):
    name: str


# ---------------------------------------------------------------- 页面

@app.get("/")
def index():
    return FileResponse(STATIC / "index.html")


@app.get("/icon.png")
def icon():
    p = STATIC / "icon.png"
    if p.exists():
        return FileResponse(p)
    raise HTTPException(404)


# ---------------------------------------------------------------- 首页立绘（可替换）
PORTRAIT_CUSTOM = DATA / "state" / "portrait.png"


def _portrait_url() -> str:
    """有自定义立绘 → 返回带修改时间的地址；没有 → 空串（前端回退包内默认图）。"""
    p = PORTRAIT_CUSTOM
    if p.is_file():
        try:
            return f"/portrait?v={int(p.stat().st_mtime)}"
        except OSError:
            return "/portrait"
    return ""


@app.get("/portrait")
def portrait_get():
    if PORTRAIT_CUSTOM.is_file():
        return FileResponse(PORTRAIT_CUSTOM, headers={"Cache-Control": "no-cache"})
    raise HTTPException(404)


@app.post("/api/portrait/upload")
async def portrait_upload(file: UploadFile = File(...)):
    import io as _io

    data = await file.read()
    if not data:
        raise HTTPException(400, "空文件")
    if len(data) > 20 * 1024 * 1024:
        raise HTTPException(400, "图片别超过 20 MB")

    try:
        from PIL import Image, ImageOps           # noqa: PLC0415
        im = ImageOps.exif_transpose(Image.open(_io.BytesIO(data)))
        im.load()
    except Exception as exc:                      # noqa: BLE001
        raise HTTPException(400, f"读不了这张图：{exc}")

    if im.mode not in ("RGB", "RGBA"):
        im = im.convert("RGBA")
    w, h = im.size
    if min(w, h) < 200:
        raise HTTPException(400, "图片太小，最短边至少 200 像素")
    if w > h:
        raise HTTPException(400, "这台面板是竖版位，请选高大于宽的图")

    # 固定成 9:16 —— 首页立绘位实际比例约 0.55～0.56（左栏 32% 宽 × 右侧内容高度），
    # 9:16 = 0.5625 是最贴合的一档。比例对齐后图片 contain 正好填满：
    # 不裁图、上下不留带。以前按 2:3 裁会把竖版全身图上下各切掉一截（脚被切掉）。
    RATIO = 9 / 16
    if abs(w / h - RATIO) > 0.01:
        if w / h > RATIO:                     # 偏宽 → 居中裁左右
            nw = max(1, round(h * RATIO))
            left = (w - nw) // 2
            im = im.crop((left, 0, left + nw, h))
        else:                                 # 偏长 → 居中裁上下
            nh = max(1, round(w / RATIO))
            top = (h - nh) // 2
            im = im.crop((0, top, w, top + nh))
        w, h = im.size

    maxs = 1400
    if max(w, h) > maxs:
        r = maxs / max(w, h)
        im = im.resize((max(1, round(w * r)), max(1, round(h * r))), Image.LANCZOS)

    try:
        PORTRAIT_CUSTOM.parent.mkdir(parents=True, exist_ok=True)
        im.save(PORTRAIT_CUSTOM, "PNG", optimize=True)
    except Exception as exc:                      # noqa: BLE001
        raise HTTPException(500, f"保存失败：{exc}")

    return {"ok": True, "w": im.size[0], "h": im.size[1],
            "bytes": PORTRAIT_CUSTOM.stat().st_size}


@app.delete("/api/portrait")
def portrait_reset():
    try:
        if PORTRAIT_CUSTOM.is_file():
            PORTRAIT_CUSTOM.unlink()
    except OSError as exc:
        raise HTTPException(500, f"删除失败：{exc}")
    return {"ok": True}


@app.get("/assets/{name}")
def asset(name: str):
    # 只允许静态目录下的单层文件名，避免 ../ 路径穿越
    p = ASSETS / Path(name).name
    if p.is_file():
        return FileResponse(p)
    raise HTTPException(404)


def _app_version() -> str:
    """版本号只有一个来源：程序目录下的 VERSION 文件（第一行）。"""
    for base in (AGENT.parent, AGENT):
        try:
            p = base / "VERSION"
            if p.is_file():
                lines = p.read_text("utf-8").strip().splitlines()
                if lines and lines[0].strip():
                    return lines[0].strip()
        except OSError:
            pass
    return "0.0.0"


@app.get("/api/version")
def version_info():
    """面板上显示「当前版本」，也留给以后「在线更新」判断新旧用。"""
    build = ""
    for base in (AGENT.parent, AGENT):
        try:
            p = base / "VERSION"
            if p.is_file():
                lines = p.read_text("utf-8").strip().splitlines()
                if len(lines) > 1:
                    build = lines[1].strip()
                break
        except OSError:
            pass
    return {"ok": True, "version": _app_version(), "build": build}


# ---------------------------------------------------------------- 在线更新
# 只做「查 → 下 → 覆盖 → 重启」；判断和校验都在 qq-bridge/updater.py 里，
# 面板这层只负责缓存清单、起线程、把进度喂给前端。

_UPDATE = {"at": 0.0, "data": None, "manifest": None, "base": "", "error": ""}
_UPDATE_TTL = 600          # 10 分钟内不重复查，手动点「检查」可以绕过


def _update_quit() -> None:
    """走 main.py 的控制口退出，让它自己收尾（停 NapCat、释放显存）。"""
    try:
        import urllib.request
        urllib.request.urlopen("http://127.0.0.1:8768/quit", timeout=3).read()
    except Exception:  # noqa: BLE001
        pass


def _update_probe(force: bool = False) -> dict:
    now = time.time()
    if not force and _UPDATE["data"] and now - _UPDATE["at"] < _UPDATE_TTL:
        return _UPDATE["data"]
    try:
        r = updater.check()
    except Exception as exc:  # noqa: BLE001
        r = {"ok": False, "error": f"{type(exc).__name__}: {exc}"[:300]}
    man = r.pop("_manifest", None)
    _UPDATE["manifest"] = man
    _UPDATE["base"] = r.get("base") or ""
    _UPDATE["at"] = now
    _UPDATE["data"] = r
    return r


@app.get("/api/update/check")
def update_check(force: int = 0):
    r = _update_probe(force=bool(force))
    return {**r, "progress": updater.progress(), "sources": updater.sources(),
            "source_items": updater.catalog(), "preferred": updater.load_pref()}


@app.get("/api/update/sources")
def update_sources():
    return {"ok": True, "items": updater.catalog(), "preferred": updater.load_pref()}


@app.post("/api/update/sources")
def update_sources_set(body: dict = Body(default={})):
    sid = (body or {}).get("id") or "auto"
    ok = updater.save_pref(sid)
    _UPDATE["at"] = 0
    _UPDATE["data"] = None
    return {"ok": ok, "preferred": updater.load_pref(), "items": updater.catalog()}


@app.post("/api/update/start")
def update_start(body: dict = Body(default={})):
    cur = updater.progress()
    if cur.get("phase") in ("download", "extract", "apply"):
        return {"ok": False, "error": "正在更新，别点两次"}
    if not _UPDATE["manifest"]:
        _update_probe(force=True)
    man, base = _UPDATE["manifest"], _UPDATE["base"]
    if not man or not base:
        return {"ok": False, "error": "没拿到可用的更新清单，先点一次检查"}
    auto = bool((body or {}).get("restart"))
    threading.Thread(target=updater.run_update, args=(man, base, auto),
                     name="update", daemon=True).start()
    return {"ok": True}


@app.get("/api/update/progress")
def update_progress():
    return {"ok": True, "progress": updater.progress(), "installed": updater.load_installed()}


@app.post("/api/update/import")
async def update_import(file: UploadFile = File(...)):
    """拖进来的补丁包：认整包也认单个 core 包，验签/比对哈希通过才装。

    这条路是给「R2 和 GitHub 都下不动」的人用的 —— 从网盘、QQ 群、U 盘拿到的
    文件都能装，安全性靠清单签名和逐文件 sha256，不靠来源。
    """
    cur = updater.progress()
    if cur.get("phase") in ("download", "extract", "apply"):
        return {"ok": False, "error": "正在更新，等这一轮跑完再拖"}
    if not _UPDATE["manifest"]:
        _update_probe(force=True)
    raw = await file.read()
    if not raw:
        return {"ok": False, "error": "文件是空的"}
    if len(raw) > 120 * 1024 * 1024:
        return {"ok": False, "error": "文件太大（超过 120MB），这不像补丁包"}
    name = Path(file.filename or "patch.zip").name
    dest = updater.UPDATE_DIR / "import" / f"{int(time.time())}-{name}"
    dest.parent.mkdir(parents=True, exist_ok=True)
    dest.write_bytes(raw)

    man, local, err = updater.prepare_import(dest, _UPDATE["manifest"])
    if err:
        return {"ok": False, "error": err}
    _UPDATE["manifest"] = man
    threading.Thread(target=updater.run_update,
                     args=(man, _UPDATE["base"], False, local),
                     name="update-import", daemon=True).start()
    return {"ok": True, "version": man.get("version", "")}


@app.post("/api/update/restart")
def update_restart():
    updater.restart_later(3)
    threading.Timer(0.8, _update_quit).start()
    return {"ok": True}


@app.post("/api/update/rollback")
def update_rollback(body: dict = Body(default={})):
    r = updater.rollback((body or {}).get("label") or "")
    return r


@app.get("/api/update/backups")
def update_backups():
    return {"ok": True, "items": updater.backups()}


def _update_boot() -> None:
    """启动时收拾上次留下的垃圾，再静默查一次（不打扰，只把结果放缓存里）。"""
    try:
        updater.cleanup()
        updater.discard_backups()
    except Exception:  # noqa: BLE001
        pass

    def later() -> None:
        time.sleep(60)
        try:
            _update_probe(force=True)
        except Exception:  # noqa: BLE001
            pass

    threading.Thread(target=later, name="update-boot", daemon=True).start()


_update_boot()


def _owner_uid() -> int:
    try:
        for k, v in user_mod.load_users().items():
            if v.get("owner") and str(k).isdigit():
                return int(k)
    except Exception:  # noqa: BLE001
        pass
    return 0


@app.get("/api/reminders")
def reminders_list():
    uid = _owner_uid()
    if not uid:
        return {"items": []}
    return {"items": mind.upcoming_reminders(uid, 20)}


@app.delete("/api/reminders/{rid}")
def reminders_delete(rid: int):
    return {"ok": mind.cancel_reminder(rid)}


# ---------------------------------------------------------------- 她自己能调的设置
# 只读：这些旋钮是她自己的权限（她用 set_my_setting 改），面板不提供写入口。

@app.get("/api/self/settings")
def self_settings():
    try:
        state = DATA / "proactive.state"
        proactive = json.loads(state.read_text("utf-8")) if state.exists() else {}
    except Exception:  # noqa: BLE001
        proactive = {}
    return {
        "items": selfconf.public_spec(),
        "values": selfconf.values(),
        "summary": selfconf.describe(),
        "history": selfconf.history(12),
        "today": {
            "count": proactive.get("count", 0),
            "day": proactive.get("day", ""),
        },
    }


@app.get("/api/agent/profile")
def get_agent_profile():
    return agent_profile.public()


@app.put("/api/agent/profile")
def put_agent_profile(item: AgentProfileIn):
    try:
        data = agent_profile.save(item.name, item.age, item.birthday)
    except ValueError as exc:
        raise HTTPException(400, str(exc)) from None
    return {"ok": True, **agent_profile.public(data)}


@app.get("/api/public-profile")
def get_public_profile():
    env = _read_env()
    return public_profile.load(env.get("OWNER_NAME", ""))


@app.put("/api/public-profile")
def put_public_profile(item: PublicProfileIn):
    data = public_profile.save({
        "enabled": bool(item.enabled),
        "owner_name": (item.owner_name or "").strip()[:40],
        "relation": (item.relation or "家人").strip()[:40],
        "name_visible": bool(item.name_visible),
        "public_statements": [x.strip()[:120] for x in item.public_statements if x.strip()][:6],
        "deny_topics": [x.strip()[:40] for x in item.deny_topics if x.strip()][:20],
        "updated": datetime.now().astimezone().isoformat(timespec="seconds"),
    })
    return {"ok": True, **data}


@app.get("/api/home")
def home():
    env = _read_env()
    agent = agent_profile.public()
    login = None
    if _port_open(3000) and env.get("BOT_QQ", "").strip():
        try:
            r = httpx.get("http://127.0.0.1:3000/get_login_info", timeout=2)
            login = r.json().get("data")
        except Exception:
            pass

    hist = DATA / "chat_history.jsonl"
    today = datetime.now().strftime("%Y-%m-%d")
    today_count = 0
    recent = []
    if hist.exists():
        lines = hist.read_text("utf-8").splitlines()
        for ln in lines:
            try:
                d = json.loads(ln)
            except Exception:
                continue
            if (d.get("ts") or "").startswith(today):
                today_count += 1
        for ln in lines[-6:]:
            try:
                recent.append(json.loads(ln))
            except Exception:
                pass
        recent.reverse()

    mem_ok = True
    try:
        entries = mem.memory_stats().get("entries", 0)
    except Exception:  # noqa: BLE001
        entries = 0
        mem_ok = False

    diary_dir = DATA / "diary"
    diaries = sorted(diary_dir.glob("*.md"), reverse=True) if diary_dir.exists() else []
    latest_diary_excerpt = ""
    if diaries:
        try:
            raw_diary = diaries[0].read_text("utf-8")
            body = "\n".join(
                ln.strip() for ln in raw_diary.splitlines()
                if ln.strip() and not ln.lstrip().startswith("#")
            )
            latest_diary_excerpt = body[:180]
        except Exception:  # noqa: BLE001
            pass

    recent_album = []
    try:
        album_dir = DATA / "album"
        if album_dir.is_dir():
            files = [p for p in album_dir.glob("*.*")
                     if p.suffix.lower() in (".png", ".jpg", ".jpeg", ".gif", ".webp")]
            files.sort(key=lambda p: p.stat().st_mtime, reverse=True)
            recent_album = [{
                "name": p.name,
                "time": datetime.fromtimestamp(p.stat().st_mtime).strftime("%Y-%m-%d %H:%M"),
                "kb": round(p.stat().st_size / 1024),
            } for p in files[:6]]
    except Exception:  # noqa: BLE001
        recent_album = []

    sig = ""
    qlog = DATA / "logs" / "qzone.md"
    if qlog.exists():
        for ln in qlog.read_text("utf-8").splitlines():
            if "[签名]" in ln:
                sig = ln.split("[签名]", 1)[1].strip()

    hb = DATA / "bridge.heartbeat"
    bridge_age = round(time.time() - hb.stat().st_mtime, 1) if hb.exists() else None
    bridge_alive = bridge_age is not None and bridge_age < 30
    uid = (login or {}).get("user_id", "")

    try:
        pstate = json.loads((DATA / "proactive.state").read_text("utf-8"))
    except Exception:  # noqa: BLE001
        pstate = {}
    proactive_today = {
        "count": pstate.get("count", 0) if pstate.get("day") == today else 0,
        "cap": selfconf.num("proactive_max_per_day"),
        "level": selfconf.level_name(),
    }

    owner = 0
    try:
        for k, v in user_mod.load_users().items():
            if v.get("owner") and str(k).isdigit():
                owner = int(k)
                break
        if not owner:
            # users.json 里没人被标成 owner（早期数据里 "owner": false 就是这样）时，
            # 回退到 .env 的 OWNER_QQ —— 否则「相伴 / 相册 / 心绪」会一起退化成
            # 第 1 天 / 0 张 / 平稳，看起来像整块功能坏了。
            owner = int(_read_env().get("OWNER_QQ") or 0)
    except Exception:  # noqa: BLE001
        owner = 0
    mood, days, album, note = {}, 0, 0, ""
    together_sec, together_since = 0, ""
    if owner:
        try:
            mood = mind.get_mood(owner)
            rel = mind.relation(owner)
            days = rel["days"]
            together_since = rel.get("first_seen") or ""
            if together_since:
                first = datetime.fromisoformat(together_since.replace("Z", "+00:00"))
                if first.tzinfo is None:
                    first = first.astimezone()
                together_sec = max(0, int((datetime.now().astimezone() - first).total_seconds()))
            album = mind.album_count()
            memos = mind.memos(owner, 1)
            note = memos[0]["text"] if memos else ""
        except Exception:  # noqa: BLE001
            pass

    # 装完第一次打开时，桥接是按「还没配置」待机的。这里翻译成人话，
    # 前端据此显示「待配置」+ 三步引导，而不是三颗红点写「没启动 / 没填 Key」。
    missing = _setup_missing(env)
    idle_reason = ""
    try:
        p = DATA / "bridge.idle"
        if p.exists():
            idle_reason = p.read_text("utf-8").strip()
    except Exception:  # noqa: BLE001
        idle_reason = ""

    return {
        "login": login,
        "agent": agent,
        "avatar": f"https://q1.qlogo.cn/g?b=qq&nk={uid}&s=640" if uid else "",
        "today_messages": today_count,
        "memories": entries,
        "diaries": len(diaries),
        "latest_diary": diaries[0].stem if diaries else "",
        "latest_diary_excerpt": latest_diary_excerpt,
        "recent_album": recent_album,
        "signature": sig,
        "recent": recent,
        "uptime_sec": int(time.time() - START_TS),
        # 首页「语言核心」这条：和模型页用同一套判断，别只认主槽 ——
        # key 可能被归档到 CLOUD_API_KEY / CLOUD_LXX_WTW 里（切过魔搭就有），
        # 只看主槽会出现「模型页能测通、首页说没填 Key」的自相矛盾。
        "key": _key_ready(env),
        "model": env.get("DEEPSEEK_MODEL", ""),
        "model_info": _model_state(),
        "napcat": _port_open(3000),
        "napcat_ws": _port_open(3001),
        "bridge": bridge_alive,
        "bridge_age": bridge_age,
        "mem_ok": mem_ok,
        "asr_ready": (QQ / "models" / "asr").exists(),
        "proactive": proactive_today,
        "mood": mood,
        "days_together": days,
        "together_sec": together_sec,
        "together_since": together_since,
        "album": album,
        "note": note,
        "portrait": _portrait_url(),
        "needs_setup": bool(missing),
        "setup_missing": missing,
        "bridge_idle": idle_reason,
    }


# ---------------------------------------------------------------- 记忆

@app.get("/api/overview")
def overview():
    return {"stats": mem.memory_stats(), "audit": mem.memory_audit()}


@app.get("/api/memory/insights")
def memory_insights(limit: int = 50):
    try:
        data = mem.memory_insights(limit)
    except Exception as exc:  # noqa: BLE001
        raise HTTPException(500, str(exc)) from None
    note = DATA / "logs" / "insights.md"
    return {**data, "note_exists": note.exists()}


@app.get("/api/memory/eval")
def memory_eval_report():
    p = DATA / "logs" / "memory-eval.md"
    if not p.exists():
        return {"text": "", "updated": ""}
    return {"text": p.read_text("utf-8"),
            "updated": datetime.fromtimestamp(p.stat().st_mtime).strftime("%Y-%m-%d %H:%M")}


@app.post("/api/memory/eval/run")
async def memory_eval_run(n: int = 12, rerank: bool = False):
    """跑一次体检：从记忆里抽题，测检索能不能把那条自己找回来。

    不挡事件循环：检索是 CPU 活（向量 + 可选 rerank），丢线程里跑。
    rerank=true 每道题要 7~9 秒，只在想看真实链路（真聊天是带 rerank 的）时开。
    """
    def work() -> str:
        import mem_eval
        return mem_eval.run(n=max(3, min(int(n), 40)), use_rerank=bool(rerank))

    try:
        text = await asyncio.to_thread(work)
    except Exception as exc:  # noqa: BLE001
        raise HTTPException(500, f"体检没跑成：{str(exc)[:200]}") from None
    p = DATA / "logs" / "memory-eval.md"
    stamp = (datetime.fromtimestamp(p.stat().st_mtime).strftime("%Y-%m-%d %H:%M")
             if p.exists() else "")
    return {"ok": True, "text": text, "updated": stamp}


@app.get("/api/memory/timeline")
def memory_timeline(limit: int = 300):
    try:
        data = mem.memory_timeline(limit)
    except Exception as exc:  # noqa: BLE001
        raise HTTPException(500, str(exc)) from None
    groups: dict[str, list] = {}
    for row in data.get("results", []):
        day = (row.get("ts") or "")[:10]
        groups.setdefault(day, []).append(row)
    return {"ok": True, "groups": [{"date": d, "items": items} for d, items in groups.items()]}


@app.get("/api/memory/graph")
def memory_graph(limit: int = 0):
    """给面板的记忆星图：节点 + 稀疏关联边，不改数据库。

    limit=0 返回全部正常记忆；传正数时只取最近的 N 条。
    星图不再为了好看硬截断，点会随记忆数量一直长。
    """
    import numpy as np

    try:
        limit = max(0, int(limit))
    except Exception:  # noqa: BLE001
        limit = 0
    conn = sqlite3.connect(mem.DB_PATH)
    conn.row_factory = sqlite3.Row
    try:
        sql = (
            "SELECT m.id, m.ts, m.text, m.importance, m.last_seen, m.kind,"
            " m.scope, m.scope_id, m.person_id, m.embedding, COALESCE(p.name,'') AS person"
            " FROM memories m LEFT JOIN people p ON p.id=m.person_id"
            " WHERE COALESCE(m.status,'active')='active'"
            " ORDER BY m.id DESC"
        )
        params: tuple = ()
        if limit:
            sql += " LIMIT ?"
            params = (limit,)
        rows = conn.execute(sql, params).fetchall()
        ent_rows = conn.execute(
            "SELECT memory_id, entity FROM memory_entities"
        ).fetchall()
    finally:
        conn.close()

    nodes = []
    ids = []
    vecs = []
    for r in rows:
        try:
            ret = float(mem._retention(r["last_seen"], float(r["importance"] or 0.5),
                                       r["kind"] or "fact"))
        except Exception:  # noqa: BLE001
            ret = 1.0
        nid = int(r["id"])
        ids.append(nid)
        nodes.append({
            "id": nid, "ts": r["ts"], "text": r["text"],
            "importance": round(float(r["importance"] or 0.5), 3),
            "retention": round(max(0.0, min(ret, 1.0)), 3),
            "kind": r["kind"] or "fact", "scope": r["scope"] or "legacy",
            "scope_id": r["scope_id"] or "", "person_id": r["person_id"] or 0,
            "person": r["person"] or "",
        })
        try:
            vecs.append(np.frombuffer(r["embedding"], dtype=np.float32))
        except Exception:  # noqa: BLE001
            vecs.append(None)

    id_set = set(ids)
    edges: dict[tuple[int, int], dict] = {}

    def add_edge(a: int, b: int, kind: str, weight: float) -> None:
        if a == b or a not in id_set or b not in id_set:
            return
        key = (min(a, b), max(a, b))
        old = edges.get(key)
        if old is None or weight > old["weight"]:
            edges[key] = {"source": key[0], "target": key[1],
                          "kind": kind, "weight": round(weight, 3)}

    # 同一个人：每个节点连到该人的一个高重要度节点，避免整张图变成毛线球
    by_person: dict[int, list[int]] = {}
    for n in nodes:
        if n["person_id"]:
            by_person.setdefault(n["person_id"], []).append(n["id"])
    for pids in by_person.values():
        pids.sort(key=lambda x: next((n["importance"] for n in nodes if n["id"] == x), 0),
                  reverse=True)
        for x in pids[1:]:
            add_edge(pids[0], x, "person", 0.35)

    # 共同实体
    by_ent: dict[str, list[int]] = {}
    for mid, ent in ent_rows:
        if int(mid) in id_set and ent:
            by_ent.setdefault(str(ent), []).append(int(mid))
    for mids in by_ent.values():
        mids.sort()
        for x in mids[1:]:
            add_edge(mids[0], x, "entity", 0.55)

    # 语义近邻：同一条记忆最多接 2 条，边不刷满屏幕。
    # 记忆特别多时只保留人物/实体边，避免 N×N 相似度矩阵拖慢面板。
    if 2 <= len(vecs) <= 1500:
        dim = next((v.shape[0] for v in vecs if v is not None), 0)
        if dim:
            mat = np.zeros((len(vecs), dim), dtype=np.float32)
            for i, v in enumerate(vecs):
                if v is not None and v.shape[0] == dim:
                    mat[i] = v
            norms = np.linalg.norm(mat, axis=1, keepdims=True)
            norms[norms == 0] = 1.0
            mat = mat / norms
            sims = mat @ mat.T
            for i in range(len(ids)):
                order = np.argsort(sims[i])[::-1]
                picked = 0
                for j in order:
                    if int(j) <= i:
                        continue
                    score = float(sims[i, j])
                    if score < 0.72:
                        break
                    add_edge(ids[i], ids[int(j)], "semantic", score)
                    picked += 1
                    if picked >= 2:
                        break

    return {"ok": True, "nodes": nodes, "edges": list(edges.values()),
            "total_nodes": len(nodes), "total_edges": len(edges)}


@app.get("/api/messages")
def list_messages(scope: str = "", scope_id: str = "", limit: int = 200,
                  before_id: int = 0):
    try:
        return mem.message_list(scope, scope_id, limit, before_id)
    except Exception as exc:  # noqa: BLE001
        raise HTTPException(500, str(exc)) from None


@app.get("/api/memories")
def list_memories(q: str = "", semantic: bool = False, limit: int = 100,
                  scope: str = "", person_id: int = 0):
    limit = max(1, min(limit, 500))
    if q.strip() and semantic:
        data = mem.memory_search(q, min(limit, 30))
        if scope in ("private", "group", "owner", "friend", "self", "legacy"):
            def want(x):
                s = x.get("scope") or "legacy"
                if scope == "private":
                    return s in ("owner", "friend")
                return s == scope
            data = {**data, "results": [x for x in data.get("results", []) if want(x)]}
        return data

    where, params = ["1=1"], []
    if scope == "private":
        where.append("m.scope IN ('owner', 'friend')")
    elif scope == "group":
        where.append("m.scope = 'group'")
    elif scope in ("owner", "friend", "self", "legacy"):
        where.append("m.scope = ?")
        params.append(scope)
    if person_id:
        where.append("m.person_id = ?")
        params.append(int(person_id))
    if q.strip():
        where.append("(m.text LIKE ? OR m.tags LIKE ?)")
        params += [f"%{q}%", f"%{q}%"]

    conn = sqlite3.connect(mem.DB_PATH)
    try:
        rows = conn.execute(
            "SELECT m.id, m.ts, m.text, m.tags, m.source, m.scope, m.scope_id,"
            " m.person_id, COALESCE(p.name, '') "
            "FROM memories m LEFT JOIN people p ON p.id = m.person_id "
            f"WHERE {' AND '.join(where)} ORDER BY m.id DESC LIMIT ?",
            (*params, limit),
        ).fetchall()
    finally:
        conn.close()
    return {
        "ok": True,
        "confident": True,
        "results": [
            {"id": r[0], "ts": r[1], "text": r[2], "tags": r[3], "source": r[4],
             "scope": r[5] or "legacy", "scope_id": r[6] or "",
             "person_id": r[7] or 0, "person": r[8] or "", "score": None}
            for r in rows
        ],
    }


@app.post("/api/memories")
def add_memory(item: MemoryIn, x_edit_token: str | None = Header(None)):
    # 手动加的记忆默认当重要的事，不进遗忘归档；算在主人的作用域里。
    # 跟改人设共用一个密码：写了就是长期记忆，手滑或被人点两下都不该改得动。
    # 面板这条线一条一验（带 password），不认长期的 token —— 免得解锁一次就随便写。
    if _read_edit_lock() is not None:
        if not _verify_edit_password((item.password or "").strip()):
            _require_edit_token(x_edit_token)
    env = _read_env()
    owner = str(env.get("OWNER_QQ") or "")
    return mem.memory_add(item.text, item.tags, item.source, importance=0.75,
                          scope="owner", scope_id=owner)


@app.put("/api/memories/{mid}")
def update_memory(mid: int, item: MemoryPatch):
    return mem.memory_update(
        mid,
        item.text or "",
        item.tags or "",
        item.source or "",
    )


@app.delete("/api/memories/{mid}")
def delete_memory(mid: int):
    return mem.memory_delete(mid)


@app.get("/api/audit")
def audit():
    return mem.memory_audit()


# ---------------------------------------------------------------- 人格

@app.get("/api/edit/state")
def edit_state():
    """空白版第一次启动时，前端据此弹出「设置密码」窗口。"""
    return {"initialized": _read_edit_lock() is not None}


@app.post("/api/edit/init")
def edit_init(body: EditPasswordIn):
    """只在还没有密码时可用；已有密码必须走 /api/edit/password。"""
    if _read_edit_lock() is not None:
        raise HTTPException(409, "编辑密码已经设置过了")
    new = (body.password or "").strip()
    if len(new) < 4 or len(new) > 32:
        raise HTTPException(400, "密码要 4~32 位")
    _write_edit_lock(new)
    _EDIT_TOKENS.clear()
    return {"ok": True, "note": "密码设好了；以后改人格要先输它"}


@app.post("/api/edit/unlock")
def edit_unlock(body: EditPasswordIn):
    if not _verify_edit_password(body.password or ""):
        raise HTTPException(403, "密码不对，再试一次")
    token = _new_edit_token()
    return {"ok": True, "token": token, "expires_in": EDIT_TOKEN_TTL}


@app.post("/api/edit/verify")
def edit_verify(body: EditPasswordIn):
    """只验密码、不发通行证。手写记忆的入口用它 —— 那一处要一条一验。"""
    if _read_edit_lock() is not None and not _verify_edit_password(body.password or ""):
        raise HTTPException(403, "密码不对，再试一次")
    return {"ok": True}


@app.post("/api/edit/lock")
def edit_lock(x_edit_token: str | None = Header(None)):
    if x_edit_token:
        _EDIT_TOKENS.pop(x_edit_token, None)
    return {"ok": True}


@app.post("/api/edit/password")
def edit_password(body: EditPasswordChangeIn):
    if not _verify_edit_password(body.old_password or ""):
        raise HTTPException(403, "当前密码不对")
    new = (body.new_password or "").strip()
    if len(new) < 4 or len(new) > 32:
        raise HTTPException(400, "新密码要 4~32 位")
    _write_edit_lock(new)
    _EDIT_TOKENS.clear()
    return {"ok": True, "note": "密码改了，所有已解锁的页面会重新锁定"}


@app.get("/api/persona/{key}")
def get_persona(key: str):
    path = PERSONA_FILES.get(key)
    if not path:
        raise HTTPException(404, "unknown persona file")
    return {
        "key": key,
        "path": str(path),
        "content": path.read_text("utf-8") if path.exists() else "",
    }


@app.put("/api/persona/{key}")
def put_persona(key: str, body: TextIn, x_edit_token: str | None = Header(None)):
    path = PERSONA_FILES.get(key)
    if not path:
        raise HTTPException(404, "unknown persona file")
    _require_edit_token(x_edit_token)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(body.content, "utf-8")
    return {"ok": True, "key": key, "chars": len(body.content)}


def _persona_state_path() -> Path:
    return DATA / "state" / "persona.json"


def _load_persona_state() -> dict:
    p = _persona_state_path()
    try:
        d = json.loads(p.read_text("utf-8"))
        return d if isinstance(d, dict) else {}
    except Exception:  # noqa: BLE001
        return {}


def _save_persona_state(state: dict) -> None:
    p = _persona_state_path()
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(json.dumps(state, ensure_ascii=False, indent=2), "utf-8")


def _proposal_items(pending: dict) -> list[dict]:
    out = []
    for x in (pending.get("items") or []):
        if isinstance(x, dict):
            out.append({"text": str(x.get("text") or "").strip(),
                        "status": str(x.get("status") or "pending"),
                        "reason": str(x.get("reason") or "")})
        else:
            out.append({"text": str(x).strip(), "status": "pending", "reason": ""})
    return [x for x in out if x["text"]]


def _write_evolution_section(items: list[str], month: str) -> None:
    soul = AGENT / "SOUL.md"
    text = soul.read_text("utf-8") if soul.exists() else ""
    marker = "## 我最近的变化"
    idx = text.find(marker)
    if idx != -1:
        text = text[:idx].rstrip() + "\n"
    if items:
        bullets = "\n".join(f"- {x}" for x in items)
        text = text.rstrip() + f"\n\n## 我最近的变化（{month}）\n{bullets}\n"
    soul.write_text(text, "utf-8")


@app.get("/api/proposal")
def get_persona_proposal():
    state = _load_persona_state()
    pending = state.get("pending") or {}
    if pending:
        pending["items"] = _proposal_items(pending)
    return {"pending": pending or None, "last_proposal": state.get("last_proposal", "")}


@app.post("/api/proposal")
async def persona_proposal_action(body: ProposalIn):
    action = (body.action or "").strip()
    if action == "generate":
        sys.path.insert(0, str(AGENT / "qq-bridge"))
        import bridge  # noqa: PLC0415
        try:
            proposal = await bridge.make_persona_proposal(force=True)
        except Exception as exc:  # noqa: BLE001
            raise HTTPException(500, f"生成失败：{exc}") from None
        if not proposal:
            raise HTTPException(502, "现有的日记和反思还不够，过几天再让她想")
        return {"ok": True, "pending": proposal, "note": "想好了，看看要不要采纳"}

    state = _load_persona_state()
    pending = state.get("pending") or {}
    items = _proposal_items(pending)
    if pending.get("status") != "pending" or not items:
        raise HTTPException(400, "现在没有待处理的提案")
    pending["items"] = items
    month = pending.get("month", "")

    def _log_approved(texts: list[str]) -> None:
        if not texts:
            return
        try:
            logp = DATA / "logs" / "persona-changes.md"
            with logp.open("a", encoding="utf-8") as f:
                f.write(f"\n## {month} 采纳\n" + "\n".join(f"- {x}" for x in texts) + "\n")
        except Exception:  # noqa: BLE001
            pass

    if action == "refine":
        sys.path.insert(0, str(AGENT / "qq-bridge"))
        import bridge  # noqa: PLC0415
        try:
            refined = await bridge.refine_persona_proposal()
        except Exception as exc:  # noqa: BLE001
            raise HTTPException(500, f"重新研究失败：{exc}") from None
        if not refined:
            return {"ok": True, "pending": pending, "note": "她看了一遍，觉得暂时不用改"}
        refined["items"] = _proposal_items(refined)
        return {"ok": True, "pending": refined, "note": "她重新研究了一遍"}

    if action == "ignore":
        pending["status"] = "ignored"
        state["pending"] = pending
        _save_persona_state(state)
        return {"ok": True, "note": "这版先放着，下个月再想"}

    if action == "item":
        idx = int(body.index)
        decision = (body.decision or "").strip()
        if idx < 0 or idx >= len(items) or decision not in ("approve", "ignore"):
            raise HTTPException(400, "这条提案不对")
        items[idx]["status"] = "approved" if decision == "approve" else "ignored"
        pending["items"] = items
        approved = [x["text"] for x in items if x["status"] == "approved"]
        if decision == "approve":
            _write_evolution_section(approved, month)
            _log_approved([items[idx]["text"]])
        if all(x["status"] != "pending" for x in items):
            pending["status"] = "done"
        state["pending"] = pending
        _save_persona_state(state)
        note = "这条写进人格了" if decision == "approve" else "这条不要了"
        return {"ok": True, "pending": pending if pending["status"] == "pending" else None,
                "note": note}

    if action == "approve":
        approved = [x["text"] for x in items]
        _write_evolution_section(approved, month)
        _log_approved(approved)
        pending["status"] = "approved"
        pending["items"] = [dict(x, status="approved") for x in items]
        state["pending"] = pending
        _save_persona_state(state)
        return {"ok": True, "note": "全部写进人格了"}

    raise HTTPException(400, "不认识的操作")


# ---------------------------------------------------------------- 笔记

# 分类写在正文最前面的一行 HTML 注释里（<!-- 分类：想做 -->），渲染和预览时都看不见。
# 没写这行 = 未分类；老笔记不用迁移，打开时会显示「未分类」。
NOTE_CATS = ["想做", "学到", "草稿", "句子", "随手记"]       # 出厂分类
NOTE_CAT_DEFAULT = "随手记"
NOTE_CAT_MAX = 12                                            # 出厂 + 自定义 的上限
NOTE_CATS_FILE = DATA / "state" / "note_cats.json"            # 用户自己加的
TRASH_DIR_NAME = "_trash"                                     # 删掉的挪这儿，她自己看不到
_CAT_LINE = re.compile(r"^<!--\s*分类[:：]\s*([^\s>]+)\s*-->\s*\n?", re.M)
_DEL_LINE = re.compile(r"^<!--\s*已删除[:：]\s*([^>]+?)\s*-->\s*\n?", re.M)


def _cats_state() -> dict:
    """{'custom': [...], 'hidden': [...]}：自己加的 / 被删掉的出厂分类。"""
    try:
        d = json.loads(NOTE_CATS_FILE.read_text("utf-8"))
        if isinstance(d, dict):
            custom = [str(x).strip() for x in (d.get("custom") or []) if str(x).strip()]
            hidden = [str(x).strip() for x in (d.get("hidden") or []) if str(x).strip()]
            return {"custom": custom, "hidden": hidden}
    except Exception:  # noqa: BLE001
        pass
    return {"custom": [], "hidden": []}


def _cats_save(st: dict) -> None:
    NOTE_CATS_FILE.parent.mkdir(parents=True, exist_ok=True)
    NOTE_CATS_FILE.write_text(json.dumps(st, ensure_ascii=False), "utf-8")


def note_cats() -> list[str]:
    """出厂分类（去掉被删的）+ 自己加的（去重、限量）。"""
    st = _cats_state()
    out = [c for c in NOTE_CATS if c not in st["hidden"]]
    for c in st["custom"]:
        if c not in out:
            out.append(c)
    return out[:NOTE_CAT_MAX]


def add_note_cat(name: str) -> tuple[bool, str]:
    """加一个分类，返回 (是否新增, 分类名或失败原因)。"""
    c = (name or "").strip().strip("#<>")
    if not c:
        return False, "分类名不能为空"
    if len(c) > 8:
        return False, "分类名短一点，8 个字以内"
    if any(ch in c for ch in "/\\\n\r"):
        return False, "分类名里别带斜杠或换行"
    cats = note_cats()
    if c in cats:
        return False, "已经有这个分类了"
    if len(cats) >= NOTE_CAT_MAX:
        return False, f"分类最多 {NOTE_CAT_MAX} 个"
    st = _cats_state()
    if c in st["hidden"]:                 # 删过的出厂分类，重新加回来
        st["hidden"].remove(c)
    else:
        st["custom"].append(c)
    _cats_save(st)
    return True, c


def remove_note_cat(name: str) -> tuple[bool, str, int]:
    """删一个分类：分类下的笔记转成「未分类」，笔记本身不动。"""
    c = (name or "").strip()
    if not c:
        return False, "分类名不能为空", 0
    if c == NOTE_CAT_DEFAULT:
        return False, f"「{NOTE_CAT_DEFAULT}」是新笔记的默认去处，不能删", 0
    if c not in note_cats():
        return False, "没有这个分类", 0
    # 先按文件里写的原始分类挑出要处理的笔记（分类一旦删掉，_split_note 就不认它了）
    targets: list[tuple[Path, str]] = []
    for p in NOTES.glob("*.md"):
        try:
            raw = p.read_text("utf-8", errors="ignore").lstrip("\ufeff")
            m = _CAT_LINE.match(raw)
            if m and m.group(1).strip() == c:
                targets.append((p, raw[m.end():].lstrip("\r\n")))
        except Exception:  # noqa: BLE001
            continue
    st = _cats_state()
    if c in st["custom"]:
        st["custom"].remove(c)
    if c in NOTE_CATS and c not in st["hidden"]:
        st["hidden"].append(c)
    _cats_save(st)
    for p, body in targets:
        try:
            p.write_text(_join_note("", body), "utf-8")
        except Exception:  # noqa: BLE001
            continue
    return True, c, len(targets)


def _cat_ok(cat: str) -> str:
    c = (cat or "").strip()
    return c if c in note_cats() else ""


def _split_note(raw: str) -> tuple[str, str, str]:
    """拆出（分类, 删除时间, 正文）。两行 meta 都在最前面，顺序变了也认。"""
    text = (raw or "").lstrip("\ufeff")
    cat = deleted = ""
    for _ in range(2):
        m = _CAT_LINE.match(text)
        if m and not cat:
            cat = _cat_ok(m.group(1))
            text = text[m.end():]
            continue
        m = _DEL_LINE.match(text)
        if m and not deleted:
            deleted = m.group(1).strip()
            text = text[m.end():]
            continue
        break
    return cat, deleted, text.lstrip("\r\n")


def _join_note(cat: str, body: str, deleted: str = "") -> str:
    """拼回（分类, 删除标记, 正文）。"""
    body = (body or "").lstrip("\r\n")
    c = _cat_ok(cat)
    head = ""
    if c:
        head += f"<!-- 分类：{c} -->\n"
    if deleted:
        head += f"<!-- 已删除：{deleted} -->\n"
    return f"{head}\n{body}" if head else body


def _note_title(body: str, stem: str) -> str:
    for line in (body or "").splitlines():
        if line.lstrip().startswith("#"):
            t = line.lstrip("# ").strip()
            if not re.fullmatch(r"\d{4}[-年]\d{1,2}(?:[-月]\d{1,2}日?)?", t):
                return t
            break
    return stem


def _safe_note(name: str) -> Path:
    name = (name or "").strip()
    if not name.endswith(".md"):
        name += ".md"
    if "/" in name or "\\" in name or name.startswith("."):
        raise HTTPException(400, "非法文件名")
    return NOTES / name


def _trash_dir() -> Path:
    d = NOTES / TRASH_DIR_NAME
    d.mkdir(parents=True, exist_ok=True)
    return d


def _trash_items() -> list[dict]:
    out = []
    for p in sorted(_trash_dir().glob("*.md"),
                    key=lambda x: x.stat().st_mtime, reverse=True):
        st = p.stat()
        cat, deleted, body = _split_note(p.read_text("utf-8", errors="ignore"))
        orig = p.stem.split("__", 1)[1] if "__" in p.stem else p.stem
        out.append({
            "id": p.name,
            "name": orig + ".md",
            "title": _note_title(body, orig),
            "cat": cat,
            "deleted_at": deleted,
            "size": st.st_size,
            "mtime": datetime.fromtimestamp(st.st_mtime).isoformat(timespec="seconds"),
        })
    return out


@app.get("/api/notes")
def list_notes():
    NOTES.mkdir(parents=True, exist_ok=True)
    cats = note_cats()
    items = []
    counts = {c: 0 for c in cats}
    counts[""] = 0
    for p in sorted(NOTES.glob("*.md")):
        st = p.stat()
        cat, _, body = ("", "", "")
        if st.st_size:
            cat, _, body = _split_note(p.read_text("utf-8", errors="ignore"))
        counts[cat] = counts.get(cat, 0) + 1
        items.append({
            "name": p.name,
            "size": st.st_size,
            "mtime": datetime.fromtimestamp(st.st_mtime).isoformat(timespec="seconds"),
            "title": _note_title(body, p.stem),
            "cat": cat,
        })
    return {"notes": items, "cats": cats, "counts": counts,
            "trash": len(_trash_items()) if (NOTES / TRASH_DIR_NAME).exists() else 0}


@app.post("/api/notes/cats")
def create_note_cat(body: CatIn):
    ok, msg = add_note_cat(body.name)
    if not ok:
        raise HTTPException(400, msg)
    return {"ok": True, "cat": msg, "cats": note_cats()}


@app.delete("/api/notes/cats/{name}")
def delete_note_cat(name: str):
    ok, msg, moved = remove_note_cat(name)
    if not ok:
        raise HTTPException(400, msg)
    return {"ok": True, "cat": msg, "moved": moved, "cats": note_cats()}


# 回收站：只给主人的面板看，她那边（read_notes 之类）看不到这一层
@app.get("/api/notes/trash")
def list_note_trash():
    return {"items": _trash_items()}


@app.post("/api/notes/trash/{tid}/restore")
def restore_note(tid: str):
    if "/" in tid or "\\" in tid or tid.startswith("."):
        raise HTTPException(400, "非法文件名")
    p = _trash_dir() / tid
    if not p.exists():
        raise HTTPException(404, "回收站里没有这条")
    cat, _, body = _split_note(p.read_text("utf-8", errors="ignore"))
    orig = p.stem.split("__", 1)[1] if "__" in p.stem else p.stem
    target = _safe_note(orig)
    n = 2
    while target.exists():                 # 同名还在，就别覆盖
        target = _safe_note(f"{orig}-{n}")
        n += 1
    target.write_text(_join_note(cat, body), "utf-8")
    p.unlink()
    return {"ok": True, "name": target.name}


@app.delete("/api/notes/trash/{tid}")
def purge_note(tid: str):
    if "/" in tid or "\\" in tid or tid.startswith("."):
        raise HTTPException(400, "非法文件名")
    p = _trash_dir() / tid
    if p.exists():
        p.unlink()
    return {"ok": True}


@app.get("/api/notes/{name}")
def get_note(name: str):
    p = _safe_note(name)
    if p.is_dir() or not p.exists():
        raise HTTPException(404, "笔记不存在")
    cat, _, body = _split_note(p.read_text("utf-8", errors="ignore"))
    return {"name": p.name, "content": body, "cat": cat}


@app.put("/api/notes/{name}")
def put_note(name: str, body: NoteSave):
    p = _safe_note(name)
    if body.cat is None:                 # 没传分类 = 保持原来那个
        cat = _split_note(p.read_text("utf-8", errors="ignore"))[0] if p.exists() else ""
    else:
        cat = _cat_ok(body.cat)
    p.write_text(_join_note(cat, body.content), "utf-8")
    return {"ok": True, "name": p.name, "chars": len(body.content), "cat": cat}


@app.post("/api/notes")
def create_note(body: NoteCreate):
    p = _safe_note(body.name)
    if p.exists():
        raise HTTPException(409, "同名笔记已存在")
    cat = _cat_ok(body.cat) or NOTE_CAT_DEFAULT
    text = body.content or f"# {p.stem}\n\n- 状态：草稿\n- 最后更新：{datetime.now():%Y-%m-%d}\n\n"
    p.write_text(_join_note(cat, text), "utf-8")
    return {"ok": True, "name": p.name, "cat": cat}


@app.delete("/api/notes/{name}")
def delete_note(name: str):
    """软删：挪进 _trash，面板的「已删除」里还能找回。"""
    p = _safe_note(name)
    if p.exists():
        cat, _, body = _split_note(p.read_text("utf-8", errors="ignore"))
        ts = datetime.now()
        dst = _trash_dir() / f"{ts:%Y%m%d-%H%M%S}__{p.name}"
        n = 2
        while dst.exists():
            dst = _trash_dir() / f"{ts:%Y%m%d-%H%M%S}-{n}__{p.name}"
            n += 1
        dst.write_text(_join_note(cat, body, deleted=f"{ts:%Y-%m-%d %H:%M}"), "utf-8")
        p.unlink()
    return {"ok": True, "trash": True}




# ---------------------------------------------------------------- 运行状态

QQ = AGENT / "qq-bridge"
ENV_PATH = QQ / ".env"


class CityIn(BaseModel):
    city: str


class UserIn(BaseModel):
    qq: str
    name: str
    call: str = "你"
    relation: str = "朋友"
    note: str = ""


class ChatIn(BaseModel):
    text: str
    kind: str = "owner"
    key: str = ""


def _port_open(port: int) -> bool:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.settimeout(0.4)
        return s.connect_ex(("127.0.0.1", port)) == 0


def _read_env() -> dict:
    d = {}
    if ENV_PATH.exists():
        for line in ENV_PATH.read_text("utf-8").splitlines():
            line = line.strip()
            if line and not line.startswith("#") and "=" in line:
                k, v = line.split("=", 1)
                d[k.strip()] = v.strip().strip('"').strip("'")
    return d


# ---------------------------------------------------------------- 本地模型开关
# 只在 .env 指向本机 Ollama（127.0.0.1 / localhost）时才有意义；
# 用云端模型时这些接口一律拒绝，首页那个按钮也不显示。

def _model_name() -> str:
    return (_read_env().get("DEEPSEEK_MODEL") or "").strip()


def _ollama_port() -> int:
    base = (_read_env().get("DEEPSEEK_BASE_URL") or "").strip()
    m = re.search(r":(\d+)", base)
    return int(m.group(1)) if m else 11434


def _model_local() -> bool:
    base = (_read_env().get("DEEPSEEK_BASE_URL") or "").strip().lower()
    return bool(base) and ("127.0.0.1" in base or "localhost" in base)


_WARM_AT = 0.0        # 上一次点「启动模型」的时刻；加载期间用来在面板上显示"正在加载"


def _model_state() -> dict:
    global _WARM_AT
    local = _model_local()
    name = _model_name()
    port = _ollama_port()
    serving = _port_open(port) if local else False
    loaded, vram = False, 0.0
    if serving:
        try:
            ps = httpx.get(f"http://127.0.0.1:{port}/api/ps", timeout=1.2,
                           trust_env=False).json()
        except Exception:  # noqa: BLE001
            ps = {}
        for m in (ps.get("models") or []):
            if name and name in (m.get("name"), m.get("model")):
                loaded = True
                vram = round((m.get("size_vram") or 0) / (1024 ** 3), 2)
                break
    if loaded and _WARM_AT:            # 加载完成，收起"正在加载"状态
        _WARM_AT = 0.0
    env = _read_env()
    base = (env.get("DEEPSEEK_BASE_URL") or "").strip()
    low = base.lower()
    auto = (env.get("MODEL_AUTO") or "").strip().lower() in ("1", "true", "yes", "on")
    provider = ("auto" if auto else
                "local" if local else
                "modelscope" if "modelscope" in low else "deepseek")
    return {"local": local, "serving": serving, "loaded": loaded,
            "auto": auto,
            "auto_order": _auto_order(env),
            # 真正会参与的几家（没 key / 没选本地模型的自动跳过），下拉标签用这个
            "auto_lanes": ([t for t in _auto_order(env) if _lane_ready(env, t)]
                           or _auto_order(env)),
            "ms_min": _ms_min(env),
            "model": name, "vram_gb": vram, "port": port,
            "provider": provider, "base": base,
            "prov": _prov_label(base),        # 官方 / 七牛云 / 某个中转的域名
            "loading": bool(_WARM_AT and not loaded and time.time() - _WARM_AT < 180),
            "loading_sec": int(time.time() - _WARM_AT)
            if (_WARM_AT and not loaded and time.time() - _WARM_AT < 180) else 0}


def _ollama_paths() -> tuple[Path, Path]:
    """(ollama app.exe, ollama.exe)。桌面版带托盘 app，绿色版只有 serve。"""
    roots: list[Path] = []
    if os.environ.get("LOCALAPPDATA"):
        roots.append(Path(os.environ["LOCALAPPDATA"]) / "Programs" / "Ollama")
    if os.environ.get("ProgramFiles"):
        roots.append(Path(os.environ["ProgramFiles"]) / "Ollama")
    for root in roots:
        if (root / "ollama.exe").exists():
            return root / "ollama app.exe", root / "ollama.exe"
    return Path(), Path()


def _ollama_env() -> dict:
    """起 Ollama 用的环境：上下文窗口按设置页选的档位来。

    Ollama 的 /v1/chat/completions 不认 num_ctx，窗口只能在服务启动时用
    OLLAMA_CONTEXT_LENGTH 定死 —— 所以换档必须重启它，没有别的办法。
    """
    env = dict(os.environ)
    env["OLLAMA_CONTEXT_LENGTH"] = str(ctxprof.load(CTX_FILE))
    # 别设成 -1（永不卸载）：那样任何一次请求（标题、识图、面板检测）都会把 5.4G
    # 永久钉在显存里，看起来就像"一开面板就加载模型"。
    # 这里给 10 分钟：比桥接调度器的空闲卸载（5 分钟）长，正常由调度器先收；
    # 漏网的请求最迟 10 分钟后 Ollama 自己放掉。
    env["OLLAMA_KEEP_ALIVE"] = "600"
    return env


def _spawn_ollama() -> bool:
    """后台起 ollama serve（无窗口）。已经在跑时不要调用。"""
    _app, exe = _ollama_paths()
    if not exe.exists():
        return False
    try:
        subprocess.Popen([str(exe), "serve"], env=_ollama_env(),
                         stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                         creationflags=0x08000000 if os.name == "nt" else 0)
        return True
    except Exception:  # noqa: BLE001
        return False


def _pids_by_image(name: str) -> list[int]:
    """按 exe 文件名找进程号，纯 Win32 API，不喊 tasklist。"""
    if os.name != "nt":
        return []
    try:
        from ctypes import wintypes as wt
        psapi = ctypes.WinDLL("psapi")
        k32 = ctypes.WinDLL("kernel32", use_last_error=True)
        k32.OpenProcess.restype = wt.HANDLE
        k32.OpenProcess.argtypes = [wt.DWORD, wt.BOOL, wt.DWORD]
        k32.QueryFullProcessImageNameW.restype = wt.BOOL
        k32.QueryFullProcessImageNameW.argtypes = [
            wt.HANDLE, wt.DWORD, wt.LPWSTR, ctypes.POINTER(wt.DWORD)]
        k32.CloseHandle.argtypes = [wt.HANDLE]
        arr = (wt.DWORD * 4096)()
        need = wt.DWORD()
        if not psapi.EnumProcesses(ctypes.byref(arr), ctypes.sizeof(arr), ctypes.byref(need)):
            return []
        out: list[int] = []
        target = name.lower()
        for pid in list(arr)[: need.value // 4]:
            h = k32.OpenProcess(0x1000, False, pid)      # QUERY_LIMITED_INFORMATION
            if not h:
                continue
            try:
                buf = ctypes.create_unicode_buffer(1024)
                size = wt.DWORD(1024)
                if k32.QueryFullProcessImageNameW(h, 0, buf, ctypes.byref(size)):
                    if Path(buf.value).name.lower() == target:
                        out.append(int(pid))
            finally:
                k32.CloseHandle(h)
        return out
    except Exception:  # noqa: BLE001
        return []


def _terminate(pid: int) -> None:
    if os.name != "nt":
        return
    try:
        h = ctypes.windll.kernel32.OpenProcess(0x0001, False, pid)   # PROCESS_TERMINATE
        if h:
            ctypes.windll.kernel32.TerminateProcess(h, 0)
            ctypes.windll.kernel32.CloseHandle(h)
    except Exception:  # noqa: BLE001
        pass


def _sync_ollama_app_ctx(ctx: int) -> None:
    """把档位同步进 Ollama 桌面版的设置库。

    桌面版（0.40.x）把「上下文长度」存在 %LOCALAPPDATA%\\Ollama\\db.sqlite 的
    settings.context_length 里，启动时**优先级高于** OLLAMA_CONTEXT_LENGTH。
    只设环境变量会被它盖掉，实测改完还是老值 —— 所以这条必须一起改。
    改之前要先停掉 app，否则它退出时会把自己的内存状态写回去。
    """
    db = Path(os.environ.get("LOCALAPPDATA") or "") / "Ollama" / "db.sqlite"
    if not db.exists():
        return                      # 绿色版 / 命令行版没有这个库，跳过
    try:
        import sqlite3
        con = sqlite3.connect(str(db), timeout=5)
        try:
            con.execute("UPDATE settings SET context_length=? WHERE id=1", (int(ctx),))
            con.commit()
        finally:
            con.close()
    except Exception:  # noqa: BLE001
        pass


def _restart_ollama() -> bool:
    """换档后重启 Ollama —— 它只在启动那一刻读上下文设置。"""
    port = _ollama_port()
    for name in ("ollama app.exe", "ollama.exe"):
        for pid in _pids_by_image(name):
            _terminate(pid)
    for _ in range(20):                        # 等端口放开，最多 6 秒
        if not _port_open(port):
            break
        time.sleep(0.3)
    _sync_ollama_app_ctx(ctxprof.load(CTX_FILE))   # 停了才改库，改完再起
    app, exe = _ollama_paths()
    try:
        if app.exists():                       # 桌面版：连托盘一起带回来
            subprocess.Popen([str(app)], env=_ollama_env(), close_fds=True,
                             creationflags=0x00000008 | 0x00000200)
        elif exe.exists():
            subprocess.Popen([str(exe), "serve"], env=_ollama_env(),
                             stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                             creationflags=0x08000000)
        else:
            return False
    except Exception:  # noqa: BLE001
        return False
    for _ in range(160):                       # 最多等 40 秒
        if _port_open(port):
            return True
        time.sleep(0.25)
    return False


def _ollama_loaded(port: int) -> list[str]:
    """显存里现在加载着哪些模型。"""
    try:
        r = httpx.get(f"http://127.0.0.1:{port}/api/ps", timeout=4.0, trust_env=False)
        out: list[str] = []
        for m in (r.json().get("models") or []):
            name = str(m.get("name") or m.get("model") or "").strip()
            if name:
                out.append(name)
        return out
    except Exception:  # noqa: BLE001
        return []


def _unload_one(port: int, name: str) -> bool:
    """keep_alive=0 让 Ollama 立刻把这个模型从显存里放掉（实测十几毫秒）。"""
    try:
        httpx.post(f"http://127.0.0.1:{port}/api/generate",
                   json={"model": name, "prompt": "", "keep_alive": 0},
                   timeout=20, trust_env=False)
        return True
    except Exception:  # noqa: BLE001
        return False


def _unload_ollama(port: int | None = None, keep: str = "") -> list[str]:
    """把显存里的模型卸掉（keep 指定的那个留着），返回真正卸掉的名单。

    为什么必须主动卸：启动脚本设了 OLLAMA_KEEP_ALIVE=-1（常驻），
    Ollama 自己永远不会回收，切走模型后旧的会一直占着显存。

    结果用「卸完之后 ps 里少了谁」来判定：Ollama 卸载时会主动断开连接，
    客户端读响应可能报错，但卸载其实已经生效，不能因此当成失败。
    """
    port = port or _ollama_port()
    if not _port_open(port):
        return []
    keep = (keep or "").strip()
    keep_base = keep.split(":")[0]
    before = _ollama_loaded(port)
    targets = [n for n in before
               if not (keep and (n == keep or n.split(":")[0] == keep_base))]
    if not targets:
        return []
    for name in targets:
        _unload_one(port, name)
    after = set(_ollama_loaded(port))
    return [n for n in targets if n not in after]


def _warm_model(name: str) -> None:
    """把模型加载进显存（首次约 10~20 秒），失败就算了。"""
    if not name:
        return
    try:
        httpx.post(f"http://127.0.0.1:{_ollama_port()}/api/chat",
                   json={"model": name,
                         "messages": [{"role": "user", "content": "hi"}],
                         "stream": False, "options": {"num_predict": 1}},
                   timeout=300, trust_env=False)
    except Exception:  # noqa: BLE001
        pass


@app.get("/api/model/status")
def model_status():
    return _model_state()


# ---------------------------------------------------------------- 上下文窗口
class CtxIn(BaseModel):
    ctx: int = 0


def _ctx_payload(ctx: int) -> dict:
    return {"ctx": ctx, "label": ctxprof.label(ctx),
            "options": list(ctxprof.CTX_OPTIONS),
            "labels": {str(k): v for k, v in ctxprof.CTX_LABELS.items()},
            "tier": ctxprof.tier(ctx)}


@app.get("/api/model/ctx")
def model_ctx_get():
    """设置页那根滑杆的当前档位。档位表在 qq-bridge/ctxprof.py，桥接读同一份。"""
    return _ctx_payload(ctxprof.load(CTX_FILE))


@app.post("/api/model/ctx")
def model_ctx_set(body: CtxIn):
    """换上下文窗口。只能选档位表里的值，换完要重启 Ollama 才真生效。"""
    if body.ctx not in ctxprof.CTX_OPTIONS:
        raise HTTPException(400, "只能选这几档：8k / 12k / 16k / 32k / 64k / 256k / 512k / 1M")
    before = ctxprof.load(CTX_FILE)
    ctx = ctxprof.save(CTX_FILE, body.ctx)
    # 从开始菜单 / 托盘直接开 Ollama 时也按这个值，不然会退回默认 4k
    try:
        import winreg
        with winreg.CreateKey(winreg.HKEY_CURRENT_USER, r"Environment") as key:
            winreg.SetValueEx(key, "OLLAMA_CONTEXT_LENGTH", 0, winreg.REG_SZ, str(ctx))
    except Exception:  # noqa: BLE001
        pass
    restarted = _restart_ollama() if _port_open(_ollama_port()) else False
    if not restarted:
        _sync_ollama_app_ctx(ctx)              # 没在跑，也先把库改好，下次启动就是新值
    return {**_ctx_payload(ctx), "ok": True, "before": before, "restarted": restarted}



CHAT_VRAM_MB = 5600          # 本地聊天模型实测量级，判断"装不装得下"用


def _free_room_for_chat(need_mb: int = CHAT_VRAM_MB) -> tuple[bool, str]:
    """装本地聊天模型之前看一眼显存够不够。

    本地语音和本地出图都下线了，没有别的服务可以让，只能照实说腾不出来。
    """
    free = _gpu_mem().get("free_mb") or 0
    if free >= need_mb - 400:
        return True, ""
    return False, (f"显卡只剩 {free}MB，本地模型要 {need_mb}MB"
                   "（可能是有游戏/剪辑软件占着）")


@app.post("/api/model/start")
def model_start():
    st = _model_state()
    if not st["local"]:
        raise HTTPException(400, "现在用的是云端模型，没有本地模型要启动")
    if st.get("loaded"):
        return {"ok": True, "model": st["model"], "note": "已经在显存里了"}
    # 先腾地方：语音正占着 7.3G 时硬装只会 OOM，不如先把它卸了
    room, note = _free_room_for_chat()
    if not room:
        raise HTTPException(409, note)
    if not st["serving"]:
        if not _spawn_ollama():
            raise HTTPException(500, "没找到 ollama.exe，启动失败")
        for _ in range(60):
            if _port_open(st["port"]):
                break
            time.sleep(0.3)
    if not _port_open(st["port"]):
        raise HTTPException(500, "ollama 服务没起来，看看是不是被杀软拦了")
    # 预热放后台，接口立刻返回，前端自己轮询 /api/model/status 看什么时候真加载好
    global _WARM_AT
    _WARM_AT = time.time()
    threading.Thread(target=_warm_model, args=(st["model"],), daemon=True).start()
    return {"ok": True, "model": st["model"], "note": note}


@app.post("/api/model/stop")
def model_stop():
    st = _model_state()
    if not st["local"]:
        raise HTTPException(400, "现在用的是云端模型")
    if not st["serving"]:
        return {"ok": True, "note": "服务本来就没开"}
    gone = _unload_ollama(st["port"])
    if not gone:
        return {"ok": True, "note": "显存里本来就没有模型", "unloaded": []}
    return {"ok": True, "note": "显存已释放：" + "、".join(gone), "unloaded": gone}


# ---------------------------------------------------------------- 开机自启
# 写在 HKCU\...\Run 下：不需要管理员，删掉这个值就等于关闭。

AUTOSTART_KEY = r"Software\Microsoft\Windows\CurrentVersion\Run"
# 发行版用独立的值名，避免和同机上的原版互相覆盖（谁后启动就把对方抢走）
AUTOSTART_NAME = "大肥鱼 Talk·发行版"


def _autostart_target() -> str:
    """开机时运行什么。

    新版桌面外壳（main.py 打包出来的 exe）会通过 DFY_EXE 告诉我们自己的路径，
    这时直接开机启动它并带 --tray（只留托盘，不弹面板）。
    老版本没有 DFY_EXE，就退回原来的 VBS / bat 启动器。
    """
    exe = os.environ.get("DFY_EXE")
    if exe:
        try:
            if Path(exe).is_file():
                return f'"{exe}" --tray'
        except OSError:
            pass
    # 开发期跑的是新外壳（python main.py）：它用 DFY_HOME 告诉我们外壳目录，
    # 自启就指向那里的 后台启动.vbs（pythonw main.py --tray，无黑框）。
    home = os.environ.get("DFY_HOME")
    if home:
        vbs_new = Path(home) / "后台启动.vbs"
        if vbs_new.exists():
            return f'wscript.exe //nologo //B "{vbs_new}"'
    root = AGENT.parent
    vbs = root / "后台启动.vbs"
    if vbs.exists():
        return f'wscript.exe //nologo //B "{vbs}"'
    bat = root / "启动大肥鱼 Talk.bat"
    if bat.exists():
        return f'"{bat}" bg'
    return f'"{sys.executable}"'


def _autostart_read() -> str:
    if winreg is None:
        return ""
    try:
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, AUTOSTART_KEY) as k:
            val, _ = winreg.QueryValueEx(k, AUTOSTART_NAME)
            return str(val or "")
    except (FileNotFoundError, OSError):
        return ""


class AutostartIn(BaseModel):
    enabled: bool = True


@app.get("/api/autostart")
def autostart_get():
    cur = _autostart_read()
    want = _autostart_target()
    return {"enabled": bool(cur), "current": cur, "target": want,
            "stale": bool(cur) and cur != want}


@app.post("/api/autostart")
def autostart_set(body: AutostartIn):
    if winreg is None:
        raise HTTPException(500, "这个系统不支持写开机自启")
    try:
        # 要读要写，两个权限都得要（只要 SET 的话后面 Delete/读 会 WinError 5）
        with winreg.CreateKeyEx(winreg.HKEY_CURRENT_USER, AUTOSTART_KEY, 0,
                                winreg.KEY_SET_VALUE | winreg.KEY_QUERY_VALUE) as k:
            if body.enabled:
                winreg.SetValueEx(k, AUTOSTART_NAME, 0, winreg.REG_SZ,
                                  _autostart_target())
            else:
                try:
                    winreg.DeleteValue(k, AUTOSTART_NAME)
                except FileNotFoundError:
                    pass
    except OSError as exc:
        raise HTTPException(500, f"写注册表失败：{exc}") from None
    cur = _autostart_read()
    return {"ok": True, "enabled": bool(cur), "target": _autostart_target()}


# ---------------------------------------------------------------- 网页读取（登录）
class WebLoginIn(BaseModel):
    site: str = ""


@app.get("/api/web/sites")
def web_sites():
    """哪些站要登录、现在登没登、本机有没有浏览器。"""
    out = []
    for key, conf in web_tools.LOGIN_SITES.items():
        state = web_tools.profile_login_state(key)
        out.append({
            "id": key,
            "name": conf["name"],
            "tier": conf.get("tier", "limit"),
            "why": conf.get("why", ""),
            "logged_in": state,
            # None = 读不到（库被占着 / 还没建），跟「真没登录」分开显示
            "unknown": state is None,
        })
    return {"sites": out, "browser": web_tools.browser_exe(),
            "profile": str(web_tools.BROWSER_PROFILE),
            "window_open": web_tools.login_window_open()}


@app.post("/api/web/login")
def web_login(body: WebLoginIn):
    """开一个有界面的浏览器窗口去登录，登录态落到程序自己的 profile。"""
    url = web_tools.open_login_window((body.site or "").strip())
    if not url:
        raise HTTPException(400, "不认识这个站，或者本机没装 Edge/Chrome")
    return {"ok": True, "url": url,
            "note": "扫完码把这个浏览器窗口关掉就行；关掉后她才能用无头模式读"}


@app.post("/api/web/login/close")
def web_login_close():
    """关掉占着 profile 的登录窗口，无头模式才拿得到锁。"""
    return {"ok": True, "killed": web_tools.close_login_window()}


@app.get("/api/web/check")
async def web_check(site: str = "zhihu.com"):
    """真抓一次试试登录态通不通，别只看 Cookie 条数。

    有些站未登录也返回 200（知乎首页会重定向到登录页），所以判据是
    「没拿到我们那句要登录的提示，而且正文够长」。
    """
    conf = web_tools.LOGIN_SITES.get(site)
    if not conf:
        raise HTTPException(404, f"没有这个站：{site}")
    url = conf.get("check") or conf.get("login") or ""
    text = await web_tools.fetch_page(url, 400)
    ok = ("需要登录" not in text) and ("被拦了" not in text) and len(text) > 200
    return {"site": site, "name": conf["name"], "ok": ok, "sample": text[:200]}


# ---------------------------------------------------------------- 豆包生图（网页版）
# 用的是独立的浏览器 profile 和独立的调试端口，跟上面「网页读取」完全隔离。

try:
    import doubao as doubao_mod
except Exception:  # noqa: BLE001
    doubao_mod = None


def _doubao():
    if doubao_mod is None:
        raise HTTPException(500, "豆包模块没加载上，这个版本的包可能不完整")
    return doubao_mod


@app.get("/api/doubao/state")
async def doubao_state():
    d = _doubao()
    st = await d.state()
    st["ok"] = bool(st.get("browser"))
    return st


@app.post("/api/doubao/login")
def doubao_login():
    """开一个能看见的窗口让她登录豆包。登录态存在程序自己的浏览器目录里。

    平时窗口是藏在后台的，点这个按钮才叫出来；登完再藏回去。
    """
    d = _doubao()
    if not d.browser_exe():
        raise HTTPException(400, "没找到 Edge 或 Chrome，豆包生图用不了")
    try:
        ok = asyncio.run(d.open_home())
    except Exception as exc:  # noqa: BLE001
        raise HTTPException(500, f"窗口打不开：{exc}") from None
    if not ok:
        raise HTTPException(500, "窗口打不开，先点「关掉窗口」再试一次")
    return {"ok": True, "url": d.HOME,
            "note": "在窗口里点右上角「登录」，扫码或手机号登进去；登完点「检查登录」确认"}


@app.post("/api/doubao/close")
async def doubao_close():
    d = _doubao()
    return {"ok": True, "killed": await d.close_browser()}


@app.post("/api/doubao/hide")
def doubao_hide():
    """把窗口藏回后台：不留桌面窗口，也不留任务栏图标。"""
    d = _doubao()
    return {"ok": True, "hid": d.hide_window()}


@app.get("/api/doubao/check")
async def doubao_check():
    """检查豆包登录态：窗口开着就真看一眼页面上的登录按钮。"""
    d = _doubao()
    st = await d.state()
    if not st.get("browser"):
        raise HTTPException(400, "没找到 Edge 或 Chrome")
    if not st.get("alive"):
        return {"ok": False, "alive": False, "logged_in": None,
                "why": "窗口没开，先点「打开豆包登录」"}
    if st.get("logged_in"):
        return {"ok": True, "alive": True, "logged_in": True, "why": "已登录，可以画图"}
    return {"ok": False, "alive": True, "logged_in": False,
            "why": "窗口开着但还没登录，在窗口里点右上角「登录」扫码"}


# ---------------------------------------------------------------- 模型链（通用接口）
# 面板上那一串模型：自己填地址/键/模型名，按顺序排，不通的自动跳到下一条。
# 存在 data/state/model_chain.json，qq-bridge 那边读同一份文件按它轮换。

import modelchain  # noqa: E402

ACTIVE_MODEL_FILE = DATA / "state" / "model_active.json"


def _active_model() -> dict:
    """bridge 上次真正回上话用的是哪条（它自己写这个文件）。"""
    try:
        d = json.loads(ACTIVE_MODEL_FILE.read_text("utf-8"))
        return d if isinstance(d, dict) else {}
    except Exception:  # noqa: BLE001
        return {}


@app.get("/api/models/chain")
def models_chain():
    cfg = modelchain.load(DATA)
    on = [it for it in cfg["items"] if it.get("on")]
    return {
        "ok": True,
        "items": cfg["items"],
        "count": len(cfg["items"]),
        "on_count": len(on),
        "down": modelchain.down_list(),
        "active": _active_model(),
    }


@app.post("/api/models/chain")
def models_chain_save(body: dict):
    items = body.get("items")
    if not isinstance(items, list):
        raise HTTPException(400, "items 要是数组")
    saved = modelchain.save(DATA, items)
    return {"ok": True, **saved, "count": len(saved["items"])}


@app.post("/api/models/probe")
def models_probe(body: dict):
    """测一条通不通。通了就清掉冷却，不通先记一分钟，别马上又撞。"""
    r = modelchain.probe(body)
    iid = str(body.get("id") or "")
    if iid:
        if r.get("ok"):
            modelchain.mark_up(iid)
        else:
            modelchain.mark_down(iid, 60)
    return {"ok": True, **r}


@app.post("/api/models/probe_all")
def models_probe_all():
    """把链上开着的全测一遍，顺手更新冷却状态。"""
    cfg = modelchain.load(DATA)
    out = []
    for it in cfg["items"]:
        if not it.get("on"):
            out.append({**it, "ok": None, "ms": 0, "msg": "关着，没测"})
            continue
        r = modelchain.probe(it)
        if r.get("ok"):
            modelchain.mark_up(it["id"])
        else:
            modelchain.mark_down(it["id"], 60)
        out.append({**it, "ok": r["ok"], "ms": r["ms"], "msg": r["msg"]})
    return {"ok": True, "items": out}


@app.post("/api/models/fetch")
def models_fetch(body: dict):
    """读接口支持的模型列表，面板上做成下拉。"""
    return {"ok": True, **modelchain.fetch_models(body.get("base", ""),
                                                  body.get("key", ""))}


@app.get("/api/ollama/scan")
def ollama_scan(root: str = ""):
    """扫本机 Ollama 装了哪些模型。"""
    return {"ok": True, **modelchain.scan_ollama(root)}


# ---------------------------------------------------------------- 选模型
# 面板里可以直接挑：云端 DeepSeek，或本机 Ollama 上装了的任意一个模型。

VISION_HINTS = ("vl", "llava", "vision", "minicpm-v", "gemma3", "moondream",
                "qwen2-vl", "qwen2.5-vl", "pixtral", "internvl")


def _looks_vision(name: str) -> bool:
    low = (name or "").lower()
    return any(h in low for h in VISION_HINTS)


def _is_vision_model(row: dict) -> bool:
    fams = [str(x).lower() for x in (row.get("families") or [])]
    if "clip" in fams or "mllama" in fams:
        return True
    return _looks_vision(str(row.get("name") or ""))


def _ollama_tags(port: int) -> list[dict]:
    try:
        data = httpx.get(f"http://127.0.0.1:{port}/api/tags", timeout=3.0,
                         trust_env=False).json()
    except Exception as exc:  # noqa: BLE001
        raise HTTPException(500, f"问不到 ollama：{exc}") from None
    out = []
    for m in data.get("models") or []:
        name = (m.get("name") or m.get("model") or "").strip()
        if not name:
            continue
        det = m.get("details") or {}
        item = {
            "name": name,
            "size_gb": round((m.get("size") or 0) / (1024 ** 3), 1),
            "param": str(det.get("parameter_size") or ""),
            "family": str(det.get("family") or ""),
            "families": det.get("families") or [],
            "modified": str(m.get("modified_at") or "")[:10],
        }
        item["vision"] = _is_vision_model(item)
        out.append(item)
    return out


@app.get("/api/model/local")
def model_local_list(q: str = "", start: int = 0):
    """本机 ollama 装了哪些模型；start=1 时服务没起就顺手拉起来。"""
    port = _ollama_port()
    if not _port_open(port) and start:
        if _spawn_ollama():
            for _ in range(40):
                if _port_open(port):
                    break
                time.sleep(0.25)
    serving = _port_open(port)
    rows: list[dict] = []
    if serving:
        rows = _ollama_tags(port)
    kw = (q or "").strip().lower()
    if kw:
        rows = [r for r in rows
                if kw in r["name"].lower() or kw in r["family"].lower()]
    rows.sort(key=lambda r: (not r["vision"], -r["size_gb"]))
    env = _read_env()
    return {
        "serving": serving,
        "port": port,
        "local_mode": _model_local(),
        "models": rows,
        "current": (env.get("DEEPSEEK_MODEL") or "").strip(),
        "vision_model": (env.get("VISION_MODEL") or "").strip(),
        "has_cloud_key": bool((env.get("CLOUD_API_KEY") or "").strip()),
        # 首页那个模型下拉要用：两家 key 各自在不在，别让人选了个没 key 的
        "has_deepseek_key": _has_key(env, "sk"),
        "has_ms_token": _has_key(env, "ms"),
        "auto_mode": _auto_on(env),
        # 设置页那个「自动切换顺序」也要用
        "auto_order": _auto_order(env),
        "auto_items": _auto_items(env),
        "ms_min": _ms_min(env),
        "local_model": (env.get("LOCAL_MODEL") or "").strip(),
    }


def _find_key(env: dict, prefix: str) -> str:
    """按优先级找出某家云的 key：专门的槽 → 归档槽 → 当前 key。"""
    for k in ("CLOUD_LXX_WTW" if prefix == "sk" else "MS_TOKEN",
              "CLOUD_API_KEY", "MS_TOKEN", "CLOUD_LXX_WTW", "DEEPSEEK_API_KEY"):
        v = (env.get(k) or "").strip()
        if v.startswith(prefix + "-"):
            return v
    return ""


def _has_key(env: dict, prefix: str) -> bool:
    """某家云的 key 到底配了没（正常的槽 + 归档槽 + 当前 key 都看一眼）。"""
    return bool(_find_key(env, prefix))


def _key_ready(env: dict) -> bool:
    """有没有一把真能用的模型凭据：主槽 / 归档槽 / 本地 ollama 都算。

    首页「语言核心」、设置页状态、桥接启动三处必须同一套判断，否则会出现
    「模型页能测通、首页说没填 Key、桥接还挂起」这种自相矛盾。
    """
    for k in ("DEEPSEEK_API_KEY", "CLOUD_API_KEY", "CLOUD_LXX_WTW",
              "DEEPSEEK_CLOUD_API_KEY"):
        v = (env.get(k) or "").strip()
        if v.startswith(("sk-", "ms-")) or v == "ollama":
            return True
    base = (env.get("DEEPSEEK_BASE_URL") or "").strip().lower()
    if (env.get("DEEPSEEK_API_KEY") or "").strip() and (
            "127.0.0.1" in base or "localhost" in base):
        return True
    # 发行版常见用法：只在「模型链」里排了接口，压根没往 .env 塞 key。
    # 链里有开着的条目就算配好了，否则首页会一直说「没填 Key」。
    try:
        cfg = modelchain.load(DATA)
        if any(it.get("on") for it in (cfg.get("items") or [])):
            return True
    except Exception:  # noqa: BLE001
        pass
    return False


def _setup_missing(env: dict) -> list:
    """刚装完还差哪几步。装完后桥接按「还没配置」待机是正常的，
    别让人对着一屏红点猜是不是程序坏了。"""
    miss = []
    if not _key_ready(env):
        miss.append("模型 Key")
    if not (env.get("BOT_QQ") or "").strip() or (env.get("BOT_QQ") or "").strip() == "0":
        miss.append("QQ 号")
    elif not (env.get("OWNER_QQ") or "").strip() or (env.get("OWNER_QQ") or "").strip() == "0":
        miss.append("主人 QQ")
    return miss


# ---------------------------------------------------------------- 自动模式
# 「自动」= 按你排的顺序挨个试几家。顺序存在 .env 的 MODEL_AUTO_ORDER 里，
# 例如 modelscope,deepseek 或 local,modelscope,deepseek。本地也算一家。
AUTO_LABEL = {"modelscope": "魔搭", "deepseek": "DeepSeek", "local": "本地"}
AUTO_ORDER_DEFAULT = ["modelscope", "deepseek"]


def _auto_on(env: dict) -> bool:
    return (env.get("MODEL_AUTO") or "").strip().lower() in ("1", "true", "yes", "on")


def _norm_lane(tag: str) -> str:
    t = (tag or "").strip().lower()
    if t in ("modelscope", "ms", "魔搭"):
        return "modelscope"
    if t in ("deepseek", "ds", "sk", "云端"):
        return "deepseek"
    if t in ("local", "ollama", "本地"):
        return "local"
    return ""


def _auto_order(env: dict) -> list[str]:
    """解析 MODEL_AUTO_ORDER；写坏了就回默认顺序，不会整个自动模式罢工。"""
    raw = (env.get("MODEL_AUTO_ORDER") or "").strip()
    out: list[str] = []
    for part in raw.replace("，", ",").split(","):
        tag = _norm_lane(part)
        if tag and tag not in out:
            out.append(tag)
    return out or list(AUTO_ORDER_DEFAULT)


def _ms_min(env: dict) -> int:
    """魔粒下限：低于这个数才算"魔搭真没钱了"，这时才允许自动切 DeepSeek。"""
    try:
        return max(0, int(float((env.get("MS_FALLBACK_MIN") or "50").strip())))
    except Exception:  # noqa: BLE001
        return 50


def _lane_ready(env: dict, tag: str) -> bool:
    if tag == "modelscope":
        return _has_key(env, "ms")
    if tag == "deepseek":
        return _has_key(env, "sk")
    if tag == "local":
        return bool((env.get("LOCAL_MODEL") or "").strip())
    return False


def _auto_items(env: dict) -> list[dict]:
    """设置页那个顺序编辑器要的数据：三家各在不在、配没配好。"""
    return [{"id": t, "label": AUTO_LABEL[t], "ready": _lane_ready(env, t),
             "on": t in _auto_order(env)} for t in ("modelscope", "deepseek", "local")]


def _provider_now(env: dict) -> str:
    """现在这颗球在谁手上（存起来，关掉自动时好还原回去）。"""
    if _auto_on(env):
        return "auto"
    base = (env.get("DEEPSEEK_BASE_URL") or "").lower()
    if "127.0.0.1" in base or "localhost" in base:
        return "local"
    if "modelscope" in base:
        return "modelscope"
    return "deepseek"


class ModelUseIn(BaseModel):
    kind: str = "local"          # local | cloud
    model: str = ""


@app.post("/api/model/use")
def model_use(body: ModelUseIn):
    """换成云端 / 换成某个本地模型。桥接每条消息都重读 .env，换完立刻生效。"""
    env = _read_env()
    kind = (body.kind or "").strip().lower()
    _set_env("MODEL_AUTO", "0")        # 手动切具体模型 = 退出自动

    if kind == "cloud":
        # 切云端前先把显存里的本地模型放掉：KEEP_ALIVE=-1 是常驻设置，
        # Ollama 自己永远不会回收，不主动卸就会一直占着显卡。
        # 不判断当前是不是本地模式 —— 已经在云端、但显存里还有残留时也要能清掉。
        gone = _unload_ollama(_ollama_port())
        # 本地模式时 key 被写成了 ollama，真 key 先存 CLOUD_API_KEY 里
        cur = (env.get("DEEPSEEK_API_KEY") or "").strip()
        saved = (env.get("CLOUD_API_KEY") or "").strip()
        if cur and cur != "ollama":
            saved = cur
            _set_env("CLOUD_API_KEY", saved)
        # 云端走哪家由 .env 的 CLOUD_BASE_URL / CLOUD_MODEL 决定：
        # 不填就是官方 DeepSeek；填了魔搭（https://api-inference.modelscope.cn/v1）
        # 或别的 OpenAI 兼容网关，这里就跟着切过去，不再硬编码。
        base = (env.get("CLOUD_BASE_URL") or "https://api.deepseek.com").strip().rstrip("/")
        cmodel = (env.get("CLOUD_MODEL") or "deepseek-chat").strip()
        vision = (env.get("CLOUD_VISION_MODEL") or "").strip()
        if not vision:
            # deepseek-flash 是官方 DeepSeek 的看图型号；换成别的网关时它不存在
            vision = ("deepseek-flash" if "api.deepseek.com" in base
                      else (env.get("VISION_MODEL") or cmodel))
        _set_env("DEEPSEEK_BASE_URL", base)
        _set_env("DEEPSEEK_MODEL", cmodel)
        _set_env("VISION_MODEL", vision)
        _set_env("DEEPSEEK_API_KEY", saved)
        return {"ok": True, "kind": "cloud", "model": cmodel,
                "need_key": not bool(saved), "unloaded": gone}

    model = (body.model or "").strip()
    if not model:
        raise HTTPException(400, "先选一个本地模型")
    port = _ollama_port()
    if not _port_open(port):
        if not _spawn_ollama():
            raise HTTPException(500, "没找到 ollama.exe，起不来")
        for _ in range(40):
            if _port_open(port):
                break
            time.sleep(0.25)
    if not _port_open(port):
        raise HTTPException(500, "ollama 服务没起来")

    names = {r["name"] for r in _ollama_tags(port)}
    if model not in names:
        raise HTTPException(404, f"本机没有 {model}，先 ollama pull")

    # 真 key 转到 CLOUD_API_KEY，切回云端还能用
    cur_key = (env.get("DEEPSEEK_API_KEY") or "").strip()
    if cur_key and cur_key != "ollama":
        _set_env("CLOUD_API_KEY", cur_key)
    _set_env("DEEPSEEK_API_KEY", "ollama")
    _set_env("DEEPSEEK_BASE_URL", f"http://127.0.0.1:{port}/v1")
    _set_env("DEEPSEEK_MODEL", model)
    _set_env("LOCAL_MODEL", model)       # 自动模式的本地通道要记一份
    _set_env("LOCAL_BASE_URL", f"http://127.0.0.1:{port}/v1")

    # 看图模型：选的就是能看图的就用它；不然留一个本机能看图的
    vision = ""
    if _looks_vision(model):
        vision = model
    else:
        old = (env.get("VISION_MODEL") or "").strip()
        if old and old in names and _looks_vision(old):
            vision = old
        else:
            vision = next((r["name"] for r in _ollama_tags(port)
                           if r["vision"]), model)
    _set_env("VISION_MODEL", vision)

    # 先把显存里除目标模型以外的都卸掉（含上一个本地模型），再后台预热新的。
    # 不等预热结果就返回，面板不会卡十几秒。
    gone = _unload_ollama(port, keep=model)
    threading.Thread(target=_warm_model, args=(model,), daemon=True).start()
    return {"ok": True, "kind": "local", "model": model, "vision_model": vision,
            "warming": True, "unloaded": gone}


class ModelPickIn(BaseModel):
    target: str = ""          # local | deepseek | modelscope
    model: str = ""


MS_BASE = "https://api-inference.modelscope.cn/v1"
MS_MODEL_DEFAULT = "deepseek-ai/DeepSeek-V4.1-Flash-1017"


@app.post("/api/model/pick")
def model_pick(body: ModelPickIn):
    """首页那个「模型」下拉：选谁就用谁。

    · 选本地模型：只把 .env 指过去，**不加载**，她要回话时才进显存
    · 选云端（DeepSeek / 魔搭）：立刻把本地模型从显存卸掉，把显卡让出来
    · 选「自动」：开着的时候再点一次 = 关掉，回到开自动之前那家
    """
    env = _read_env()
    target = (body.target or "").strip().lower()
    cur = (env.get("DEEPSEEK_API_KEY") or "").strip()
    cur_base = (env.get("DEEPSEEK_BASE_URL") or "").strip()
    cur_model = (env.get("DEEPSEEK_MODEL") or "").strip()

    # 两家的 key / 模型名各存一份，来回切不丢（第一次切的时候把手上这套归档）
    if cur.startswith("ms-") and not (env.get("MS_TOKEN") or "").strip():
        _set_env("MS_TOKEN", cur)
    if cur.startswith("sk-") and not (env.get("CLOUD_LXX_WTW") or "").strip():
        _set_env("CLOUD_LXX_WTW", cur)
    if "modelscope" in cur_base.lower() and cur_model \
            and not (env.get("MS_MODEL") or "").strip():
        _set_env("MS_MODEL", cur_model)

    if target == "auto":
        if _auto_on(env):
            target = "off"          # 同一个按钮点第二次 = 关掉，不用再找别的地方
        else:
            order = [t for t in _auto_order(env) if _lane_ready(env, t)]
            if not order:
                raise HTTPException(400, "自动模式至少要有一家能用：魔搭令牌 / DeepSeek Key / 本地模型")
            _set_env("MODEL_AUTO_PREV", _provider_now(env))
            _set_env("MODEL_AUTO", "1")
            return {"ok": True, "kind": "auto", "model": "自动",
                    "lanes": [AUTO_LABEL[t] for t in order],
                    "order": order, "unloaded": []}

    if target == "off":
        # 关掉自动：回到开自动之前那家（记在 MODEL_AUTO_PREV），没记录就挑一家能用的
        _set_env("MODEL_AUTO", "0")
        prev = _norm_lane(env.get("MODEL_AUTO_PREV") or "")
        if not prev or not _lane_ready(env, prev):
            prev = next((t for t in ("modelscope", "deepseek", "local")
                         if _lane_ready(env, t)), "deepseek")
        model = (env.get("LOCAL_MODEL") or "").strip() if prev == "local" else ""
        out = _pick_apply(env, prev, model)
        return {**out, "kind": "off", "restored": prev,
                "restored_label": AUTO_LABEL.get(prev, prev)}

    return _pick_apply(env, target, body.model)


def _pick_apply(env: dict, target: str, model: str = "") -> dict:
    """真正把 .env 切过去。手动切具体模型 = 顺便退出自动。"""
    cur = (env.get("DEEPSEEK_API_KEY") or "").strip()
    _set_env("MODEL_AUTO", "0")

    if target in ("deepseek", "modelscope"):
        gone = _unload_ollama(_ollama_port())
        if target == "modelscope":
            key = _find_key(env, "ms") or (cur if cur.startswith("ms-") else "")
            if not key:
                raise HTTPException(400, "还没填魔搭令牌，去设置 · 模型 · 魔搭里扫一下码")
            model = (env.get("MS_MODEL") or MS_MODEL_DEFAULT).strip()
            _set_env("DEEPSEEK_BASE_URL", MS_BASE)
            _set_env("DEEPSEEK_MODEL", model)
            _set_env("DEEPSEEK_API_KEY", key)
            return {"ok": True, "kind": "modelscope", "model": model, "unloaded": gone}
        key = _find_key(env, "sk") or (cur if cur.startswith("sk-") else "")
        if not key:
            raise HTTPException(400, "还没填 DeepSeek 的 Key")
        # 地址/模型跟着"当前这把 key"走：官方就是 api.deepseek.com，
        # 七牛云之类的中转是它自己的地址，乱填官方地址会 401。
        act = _active_key() or {}
        base = (act.get("base") or "").strip().rstrip("/") or "https://api.deepseek.com"
        model = ((act.get("model") or "").strip()
                 or (env.get("CLOUD_MODEL") or "deepseek-chat").strip())
        _set_env("DEEPSEEK_BASE_URL", base)
        _set_env("DEEPSEEK_MODEL", model)
        _set_env("DEEPSEEK_API_KEY", key)
        _set_env("CLOUD_BASE_URL", base)
        _set_env("CLOUD_MODEL", model)
        _set_env("DEEPSEEK_CLOUD_BASE_URL", base)
        if "api.deepseek.com" in base:
            _set_env("VISION_MODEL", "deepseek-flash")
        return {"ok": True, "kind": "deepseek", "model": model,
                "base": base, "unloaded": gone}

    # ---- 本地：只指过去，不预热 ----
    model = (model or "").strip()
    if not model:
        raise HTTPException(400, "先选一个本地模型")
    port = _ollama_port()
    if not _port_open(port):
        # 只把 ollama 服务拉起来（不占显存），模型等真要用的时候再加载
        threading.Thread(target=_spawn_ollama, daemon=True).start()
        for _ in range(40):
            if _port_open(port):
                break
            time.sleep(0.25)
    names = {r["name"] for r in _ollama_tags(port)} if _port_open(port) else set()
    if names and model not in names:
        raise HTTPException(404, f"本机没有 {model}，先 ollama pull")

    vision = ""
    if _looks_vision(model):
        vision = model
    else:
        old = (env.get("VISION_MODEL") or "").strip()
        if old and (not names or old in names) and _looks_vision(old):
            vision = old
        else:
            vision = next((r["name"] for r in (_ollama_tags(port) if names else [])
                           if r["vision"]), model)
    _set_env("DEEPSEEK_API_KEY", "ollama")
    _set_env("DEEPSEEK_BASE_URL", f"http://127.0.0.1:{port}/v1")
    _set_env("DEEPSEEK_MODEL", model)
    _set_env("VISION_MODEL", vision)
    # 记一份"本地用的是哪个模型"：自动模式里的本地通道要拿它回话
    _set_env("LOCAL_MODEL", model)
    _set_env("LOCAL_BASE_URL", f"http://127.0.0.1:{port}/v1")
    # 切到本地不动显存里的东西：她下一条消息来了，聊天自己会把它装进去
    return {"ok": True, "kind": "local", "model": model,
            "vision_model": vision, "warming": False, "unloaded": []}


class AutoOrderIn(BaseModel):
    order: list[str] | None = None      # ["modelscope","deepseek","local"] 按优先级
    ms_min: int | None = None           # 魔粒下限（低于它才允许自动切 DeepSeek）
    local_model: str | None = None      # 自动模式里"本地"那家用哪个模型


@app.get("/api/model/auto")
def model_auto_get():
    """设置 · 模型页的「自动切换顺序」：现在的顺序、三家配没配好、魔粒下限。"""
    env = _read_env()
    return {"ok": True, "auto": _auto_on(env), "order": _auto_order(env),
            "items": _auto_items(env), "ms_min": _ms_min(env),
            "local_model": (env.get("LOCAL_MODEL") or "").strip(),
            "prev": _provider_now(env)}


@app.post("/api/model/auto")
def model_auto_set(body: AutoOrderIn):
    """存顺序 / 下限 / 自动里用的本地模型。改完下一条消息就按新顺序走。"""
    env = _read_env()
    if body.order is not None:
        clean: list[str] = []
        for tag in body.order:
            t = _norm_lane(tag)
            if t and t not in clean:
                clean.append(t)
        if not clean:
            raise HTTPException(400, "顺序至少要留一家")
        _set_env("MODEL_AUTO_ORDER", ",".join(clean))
    if body.ms_min is not None:
        _set_env("MS_FALLBACK_MIN", str(max(0, min(100000, int(body.ms_min)))))
    if body.local_model is not None:
        lm = body.local_model.strip()
        if lm and not (env.get("LOCAL_BASE_URL") or "").strip():
            _set_env("LOCAL_BASE_URL", f"http://127.0.0.1:{_ollama_port()}/v1")
        _set_env("LOCAL_MODEL", lm)
    env2 = _read_env()
    return {"ok": True, "auto": _auto_on(env2), "order": _auto_order(env2),
            "items": _auto_items(env2), "ms_min": _ms_min(env2),
            "local_model": (env2.get("LOCAL_MODEL") or "").strip()}


def _ensure_ollama_service() -> None:
    """只管把 Ollama 服务拉起来（不加载模型，不占显存）。

    模型什么时候进显存完全由你决定：
      · 首页「模型」下拉里选本地模型 —— 只是指过去，不加载；
      · 或者给她发第一条消息 —— 桥接一请求，Ollama 自己就把模型读进显存（约 8 秒）。

    这里只保证服务在跑，免得你发第一句话时它连不上。
    """
    def _boot() -> None:
        try:
            st = _model_state()
            if not st["local"] or st["serving"]:
                return
            if _spawn_ollama():
                for _ in range(60):
                    if _port_open(st["port"]):
                        break
                    time.sleep(0.3)
        except Exception:  # noqa: BLE001
            pass
    try:
        threading.Thread(target=_boot, daemon=True).start()
    except Exception:  # noqa: BLE001
        pass


try:
    app.add_event_handler("startup", _ensure_ollama_service)
except Exception:  # noqa: BLE001
    pass


@app.get("/api/status")
def status():
    http_up = _port_open(3000)
    ws_up = _port_open(3001)
    webui_up = _port_open(6099)

    login = None
    env = _read_env()
    if http_up and env.get("BOT_QQ", "").strip():
        try:
            r = httpx.get("http://127.0.0.1:3000/get_login_info", timeout=2)
            if r.status_code == 200:
                login = r.json().get("data")
        except Exception:
            pass

    hb = DATA / "bridge.heartbeat"
    bridge_age = None
    if hb.exists():
        bridge_age = round(time.time() - hb.stat().st_mtime, 1)

    env = _read_env()
    return {
        "napcat_http": http_up,
        "napcat_ws": ws_up,
        "webui": webui_up,
        "login": login,
        "bridge": bridge_age is not None and bridge_age < 30,
        "bridge_heartbeat_age": bridge_age,
        "key_configured": _key_ready(env),
        "model": env.get("DEEPSEEK_MODEL", "deepseek-chat"),
        "owner_qq": env.get("OWNER_QQ", ""),
        "bot_qq": env.get("BOT_QQ", ""),
        "city": env.get("WEATHER_CITY", ""),
        "qq_dir": str(QQ),
    }


def _nudge_bridge() -> None:
    """面板刚改完 .env，戳一下桥接让它立刻重读。

    桥接是同一个进程里的线程（main.py 的 start_bridge），所以这里是直接调函数，
    不是发信号。待机轮询本身 5 秒一次，这里只是把「填完能聊」从 5 秒缩到立刻。
    """
    try:
        sys.path.insert(0, str(AGENT / "qq-bridge"))
        import bridge  # noqa: PLC0415
        bridge.refresh_env()
    except Exception:  # noqa: BLE001
        pass


def _set_env(name: str, value: str) -> None:
    lines = ENV_PATH.read_text("utf-8").splitlines() if ENV_PATH.exists() else []
    out, found = [], False
    for ln in lines:
        if ln.strip().startswith(name + "="):
            out.append(f"{name}={value}")
            found = True
        else:
            out.append(ln)
    if not found:
        out.append(f"{name}={value}")
    ENV_PATH.write_text("\n".join(out) + "\n", "utf-8")
    _nudge_bridge()


# ---------------------------------------------------------------- DeepSeek 多 Key
# 一个人可能有好几把 key（官方 / 七牛云 / 别的中转）。每把都记着自己的
# 接口地址和模型名，因为第三方的 key 拿去打 api.deepseek.com 一定 401。
# 存在 data/state/deepseek_keys.json；只有"当前那把"写进 .env，
# 桥接每条消息读 .env，所以切完下一条就生效。
KEYS_PATH = DATA / "state" / "deepseek_keys.json"

DS_OFFICIAL = "https://api.deepseek.com"
QINIU_BASE = "https://api.qnaigc.com/v1"
CSDN_BASE = "https://ai.csdn.net/api/model/v1"     # 星图·按量付费入口
# 面板上的快捷按钮，点一下把地址和模型填好
KEY_PROVIDERS = [
    {"id": "deepseek", "label": "DeepSeek 官方", "base": DS_OFFICIAL, "model": "deepseek-chat"},
    {"id": "qiniu", "label": "七牛云", "base": QINIU_BASE, "model": "deepseek-v3"},
    {"id": "csdn", "label": "CSDN 星图", "base": CSDN_BASE, "model": "deepseek-v4-pro"},
]


def _is_official(base: str) -> bool:
    return "api.deepseek.com" in (base or "").lower()


def _prov_label(base: str) -> str:
    b = (base or "").lower()
    if _is_official(b):
        return "DeepSeek 官方"
    if "qnaigc.com" in b or "qiniu.com" in b:
        return "七牛云"
    if "ai.csdn.net" in b:
        return "CSDN 星图"
    if not b:
        return "默认"
    try:
        return b.split("//", 1)[1].split("/", 1)[0]
    except Exception:  # noqa: BLE001
        return b[:24]


def _mask_key(k: str) -> str:
    """只露开头和结尾几位，够你分辨是哪把就行。"""
    k = (k or "").strip()
    if len(k) <= 12:
        return (k[:4] + "…") if k else ""
    return k[:7] + "…" + k[-4:]


def _keys_load() -> dict:
    d: dict = {}
    try:
        d = json.loads(KEYS_PATH.read_text("utf-8"))
    except Exception:  # noqa: BLE001
        d = {}
    raw = json.loads(json.dumps(d)) if d else {}
    if not isinstance(d.get("items"), list):
        d = {"items": [], "active": ""}
    d["items"] = [it for it in d["items"] if isinstance(it, dict) and it.get("key")]
    for it in d["items"]:                       # 老记录没有 base/model，按官方补
        it.setdefault("base", DS_OFFICIAL)
        it.setdefault("model", "deepseek-chat")
    # 第一次用：把 .env 里已有的那把收进来，别让面板看着像"没配过"
    env = _read_env()
    have = {it["key"] for it in d["items"]}
    for name in ("DEEPSEEK_API_KEY", "CLOUD_API_KEY", "CLOUD_LXX_WTW", "DEEPSEEK_CLOUD_API_KEY"):
        v = (env.get(name) or "").strip()
        if v.startswith("sk-") and v not in have:
            d["items"].append({"id": secrets.token_hex(4), "key": v,
                               "base": (env.get("DEEPSEEK_BASE_URL") or DS_OFFICIAL),
                               "model": (env.get("DEEPSEEK_MODEL") or "deepseek-chat"),
                               "added": datetime.now().strftime("%Y-%m-%d")})
            have.add(v)
    if not d.get("active") and d["items"]:
        cur = (env.get("DEEPSEEK_API_KEY") or "").strip()
        d["active"] = next((it["id"] for it in d["items"] if it["key"] == cur),
                           d["items"][0]["id"])
    if d != raw:                 # 有新收进来的（或第一次建文件），马上存，id 才不会每次都变
        try:
            _keys_save(d)
        except Exception:  # noqa: BLE001
            pass
    return d


def _keys_save(d: dict) -> None:
    KEYS_PATH.parent.mkdir(parents=True, exist_ok=True)
    tmp = KEYS_PATH.with_suffix(".tmp")
    tmp.write_text(json.dumps(d, ensure_ascii=False, indent=2), "utf-8")
    tmp.replace(KEYS_PATH)


def _keys_public(d: dict) -> dict:
    items = []
    for it in d["items"]:
        base = (it.get("base") or DS_OFFICIAL).rstrip("/")
        items.append({"id": it["id"], "mask": _mask_key(it["key"]),
                      "tail": (it["key"] or "")[-4:],
                      "base": base, "model": (it.get("model") or ""),
                      "prov": _prov_label(base),
                      "active": it["id"] == d.get("active"),
                      "added": it.get("added", "")})
    return {"ok": True, "items": items, "active": d.get("active", ""),
            "count": len(items), "providers": KEY_PROVIDERS}


def _active_key(d: dict | None = None) -> dict | None:
    d = d if d is not None else _keys_load()
    return next((it for it in d["items"] if it["id"] == d.get("active")), None)


def _apply_key(item: dict) -> dict:
    """把某把 key 连同它的接口地址/模型一起落到 .env。

    主模型、云端兜底（自动模式的 DeepSeek 通道也读这两槽）、看图三处一起换，
    不然切了之后聊天用新 key、看图还在用旧的，会莫名其妙 401。
    当前如果开着本地 Ollama 或魔搭（主槽里放的是 ollama / ms- 令牌），
    主槽就不动，只更新云端那两槽 —— 等切回 DeepSeek 时自然用这把。
    """
    key = (item.get("key") or "").strip()
    base = (item.get("base") or DS_OFFICIAL).strip().rstrip("/")
    model = (item.get("model") or "deepseek-chat").strip()
    env = _read_env()
    cur_base = (env.get("DEEPSEEK_BASE_URL") or "").strip().lower()
    local = any(k in cur_base for k in ("127.0.0.1", "localhost", "0.0.0.0", ":11434"))
    ms = "modelscope" in cur_base
    applied = not (local or ms)

    if applied:
        _set_env("DEEPSEEK_API_KEY", key)
        _set_env("DEEPSEEK_BASE_URL", base)
        _set_env("DEEPSEEK_MODEL", model)
    # 云端兜底 / 自动模式的 DeepSeek 通道
    _set_env("CLOUD_API_KEY", key)
    _set_env("CLOUD_BASE_URL", base)
    _set_env("CLOUD_MODEL", model)
    _set_env("DEEPSEEK_CLOUD_BASE_URL", base)
    # 看图：只有官方那家认 VISION_MODEL=deepseek-flash；第三方别乱改
    if _is_official(base):
        _set_env("VISION_BASE_URL", base)
        _set_env("VISION_API_KEY", key)
        _set_env("VISION_MODEL", "deepseek-flash")
    else:
        vis = (env.get("VISION_API_KEY") or "").strip()
        if not vis or not vis.startswith("sk-"):
            _set_env("VISION_API_KEY", key)
    _BAL_CACHE.update({"at": 0.0, "data": None})     # 余额得按新 key 重查
    return {"ok": True, "mask": _mask_key(key), "applied": applied,
            "base": base, "model": model, "prov": _prov_label(base)}


class KeyIn(BaseModel):
    key: str = ""
    base: str = ""
    model: str = ""


class KeyIn2(BaseModel):
    key: str = ""
    base: str = ""
    model: str = ""


class KeyIdIn(BaseModel):
    id: str = ""


def _key_upsert(d: dict, body) -> dict:
    key = (body.key or "").strip()
    if len(key) < 12:
        raise HTTPException(400, "这不像一把 key（太短了）")
    base = (getattr(body, "base", "") or "").strip().rstrip("/") or DS_OFFICIAL
    model = (getattr(body, "model", "") or "").strip() or "deepseek-chat"
    hit = next((it for it in d["items"] if it["key"] == key), None)
    if hit is None:
        hit = {"id": secrets.token_hex(4), "key": key,
               "added": datetime.now().strftime("%Y-%m-%d")}
        d["items"].append(hit)
    hit["base"], hit["model"] = base, model      # 同一把 key 换地址也认
    d["active"] = hit["id"]
    _keys_save(d)
    return hit


@app.post("/api/settings/key")
def set_key(body: KeyIn):
    """旧的保存入口：存了就算一把，并切过去。"""
    if not (body.key or "").strip():
        return {"ok": True, "configured": False}
    d = _keys_load()
    hit = _key_upsert(d, body)
    info = _apply_key(hit)
    return {"ok": True, "configured": True, "applied": info["applied"],
            "prov": info["prov"], **_keys_public(d)}


@app.get("/api/keys/models")
def keys_models(base: str = "", key: str = ""):
    """按这个接口地址问一遍有哪些模型（OpenAI 兼容的 /models）。

    七牛云这类中转的模型名跟官方不一样，手填容易 404，这里直接列出来让你选。
    """
    base = (base or "").strip().rstrip("/") or DS_OFFICIAL
    key = (key or "").strip()
    if not key:
        act = _active_key() or {}
        key = (act.get("key") or _find_key(_read_env(), "sk") or "").strip()
    if not key:
        raise HTTPException(400, "先填一把 Key（还没存也行，填在输入框里就能拉）")
    try:
        r = httpx.get(base + "/models",
                      headers={"Authorization": f"Bearer {key}"},
                      timeout=15, trust_env=False)
        if r.status_code >= 400:
            raise HTTPException(400, f"对方回了 {r.status_code}：{r.text[:120]}")
        j = r.json()
        ids = sorted({m.get("id") for m in (j.get("data") or []) if m.get("id")})
        if not ids:
            raise HTTPException(400, "这个地址没回模型列表")
        return {"ok": True, "base": base, "models": ids[:400], "count": len(ids)}
    except HTTPException:
        raise
    except Exception as exc:  # noqa: BLE001
        raise HTTPException(400, f"拉不到模型列表：{str(exc)[:120]}") from exc


@app.get("/api/keys")
def keys_list():
    """DeepSeek 的几把 key：只回打码后的样子，顺带把快捷服务商给前端。"""
    return _keys_public(_keys_load())


@app.post("/api/keys")
def keys_add(body: KeyIn2):
    d = _keys_load()
    hit = _key_upsert(d, body)
    info = _apply_key(hit)
    return {**_keys_public(d), "applied": info["applied"], "prov": info["prov"]}


@app.post("/api/keys/use")
def keys_use(body: KeyIdIn):
    d = _keys_load()
    hit = next((it for it in d["items"] if it["id"] == body.id), None)
    if hit is None:
        raise HTTPException(404, "没有这把 Key")
    d["active"] = hit["id"]
    _keys_save(d)
    info = _apply_key(hit)
    return {**_keys_public(d), "applied": info["applied"], "prov": info["prov"]}


@app.post("/api/keys/delete")
def keys_delete(body: KeyIdIn):
    d = _keys_load()
    hit = next((it for it in d["items"] if it["id"] == body.id), None)
    if hit is None:
        raise HTTPException(404, "没有这把 Key")
    if len(d["items"]) <= 1:
        raise HTTPException(400, "只剩这一把了，删掉就没 Key 用了")
    d["items"] = [it for it in d["items"] if it["id"] != body.id]
    if d.get("active") == body.id:
        d["active"] = d["items"][0]["id"]
        _apply_key(d["items"][0])
    _keys_save(d)
    return _keys_public(d)


@app.post("/api/settings/city")
def set_city(body: CityIn):
    city = (body.city or "").strip()
    _set_env("WEATHER_CITY", city)
    return {"ok": True, "city": city}


# ---------------------------------------------------------------- 引擎开关（绘图 / 发声）
# 跟聊天的「云端 / 本地」一个思路：每项能力选一个后端，配置写进 .env，
# 桥接下一条消息就按新后端走。

class EngineIn(BaseModel):
    backend: str = ""
    enabled: bool | None = None
    voice: str = ""
    edge_fallback: bool | None = None   # 语音：本地/千问不成时是否改用 Edge
    auto_cloud: bool | None = None      # 聊天：显存不够时是否改用云端
    # 千问 TTS
    qwen_base: str = ""
    qwen_key: str = ""
    qwen_model: str = ""
    qwen_voice: str = ""
    # 通用语音（OpenAI 兼容 /v1/audio/speech）
    gen_base: str = ""
    gen_key: str = ""
    gen_model: str = ""
    gen_voice: str = ""
    gen_format: str = ""


DRAW_OPTIONS = [
    {"id": "doubao", "name": "豆包网页版", "desc": "登录一次就能画，不占显卡"},
]
VOICE_OPTIONS = [
    {"id": "edge", "name": "Edge 云端语音", "desc": "免费、立刻能用；音色是微软的"},
    {"id": "qwen", "name": "千问 TTS", "desc": "阿里云百炼 qwen3-tts-flash，按字数计费"},
    {"id": "generic", "name": "通用接口", "desc": "自己的 OpenAI 兼容 TTS（/v1/audio/speech）"},
]


def _gpu_mem() -> dict:
    try:
        out = subprocess.run(
            ["nvidia-smi", "--query-gpu=name,memory.total,memory.used,memory.free",
             "--format=csv,noheader,nounits"],
            capture_output=True, text=True, timeout=8,
            creationflags=0x08000000 if os.name == "nt" else 0).stdout.strip()
        p = [x.strip() for x in out.split(",")]
        return {"gpu": p[0], "total_mb": int(p[1]),
                "used_mb": int(p[2]), "free_mb": int(p[3])}
    except Exception:  # noqa: BLE001
        return {"gpu": "", "total_mb": 0, "used_mb": 0, "free_mb": 0}


def _qwen_model(env: dict | None = None) -> str:
    """当前千问模型：.env 里那个，认不出来就退回默认。"""
    e = env if env is not None else _read_env()
    m = (e.get("QWEN_TTS_MODEL") or "").strip()
    known = {x[0] for x in (getattr(tts_mod, "QWEN_MODELS", []) or [])}
    if m and (not known or m in known):
        return m
    return getattr(tts_mod, "QWEN_DEFAULT_MODEL", "qwen-audio-3.0-tts-flash")


def _engine_state() -> dict:
    env = _read_env()
    draw = (env.get("DRAW_BACKEND") or "doubao").strip().lower()
    voice = (env.get("VOICE_BACKEND") or "edge").strip().lower()
    if draw not in {x["id"] for x in DRAW_OPTIONS}:
        draw = "doubao"
    if voice not in {x["id"] for x in VOICE_OPTIONS}:
        voice = "edge"
    chat_auto = (env.get("AUTO_CLOUD_CHAT") or "1").strip() not in ("0", "false", "no")
    return {
        "chat": {"auto_cloud": chat_auto},
        "draw": {
            "backend": draw,
            "options": DRAW_OPTIONS,
        },
        "voice": {
            "backend": voice,
            "enabled": (env.get("VOICE_ENABLED") or "1").strip() not in ("0", "false", ""),
            "voice": (env.get("VOICE_NAME") or "zh-CN-XiaoxiaoNeural").strip(),
            "rate": (env.get("VOICE_RATE") or "+0%").strip(),
            "edge_fallback": (env.get("VOICE_EDGE_FALLBACK") or "1").strip()
                             not in ("0", "false", "no"),
            "options": VOICE_OPTIONS,
            # Edge 的音色表 —— 前端那个下拉要的是它，不是 options（后端列表）
            "voices": list(getattr(tts_mod, "EDGE_VOICES", []) or []),
            # 千问 TTS：模型可切，系统音色跟着模型走，复刻音色单独一组
            "qwen_key_set": bool((env.get("QWEN_TTS_KEY") or "").strip()),
            "qwen_base": (env.get("QWEN_TTS_BASE") or "").strip(),
            "qwen_model": _qwen_model(env),
            "qwen_voice": (env.get("QWEN_TTS_VOICE") or "").strip(),
            "qwen_models": list(getattr(tts_mod, "QWEN_MODELS", []) or []),
            "qwen_voices": list(tts_mod.model_voices(_qwen_model(env)))
                            if tts_mod is not None else [],
            "qwen_clones": list(tts_mod.clone_voices())
                           if tts_mod is not None else [],
            # 通用语音接口
            "gen_base": (env.get("VOICE_GEN_BASE") or "").strip(),
            "gen_key_set": bool((env.get("VOICE_GEN_KEY") or "").strip()),
            "gen_model": (env.get("VOICE_GEN_MODEL") or "tts-1").strip(),
            "gen_voice": (env.get("VOICE_GEN_VOICE") or "alloy").strip(),
            "gen_format": (env.get("VOICE_GEN_FORMAT") or "mp3").strip(),
        },
    }


@app.get("/api/models/status")
def models_status():
    """首页那排小卡片：聊天 / 语音 / 生图 三个模型现在是什么状态。

    统一成 {id,label,name,state,meta}：state 决定颜色，
    ready=在显存里、loading=正在装、idle=没装、cloud=云端不占显存、off=关掉了、down=服务没起来。
    """
    items: list[dict] = []
    chat = _model_state()

    # ---- 聊天 ----
    if not chat["local"]:
        items.append({"id": "chat", "label": "聊天", "name": chat["model"] or "云端模型",
                      "state": "cloud", "meta": "云端 · 不占显存"})
    elif chat["loaded"]:
        items.append({"id": "chat", "label": "聊天", "name": chat["model"],
                      "state": "ready", "meta": f"{chat['vram_gb']:.1f}G 显存 · 在用"})
    elif chat["loading"]:
        items.append({"id": "chat", "label": "聊天", "name": chat["model"],
                      "state": "loading", "meta": f"正在加载 {chat['loading_sec']}s"})
    elif chat["serving"]:
        items.append({"id": "chat", "label": "聊天", "name": chat["model"],
                      "state": "idle", "meta": "未加载"})
    else:
        items.append({"id": "chat", "label": "聊天", "name": chat["model"],
                      "state": "down", "meta": "服务没起来"})

    # ---- 语音 ----
    eng = _engine_state()
    v = eng["voice"]
    if not v["enabled"]:
        items.append({"id": "tts", "label": "语音", "name": "已关闭",
                      "state": "off", "meta": "发声关着"})
    elif v["backend"] == "edge":
        items.append({"id": "tts", "label": "语音", "name": "Edge 云端",
                      "state": "cloud", "meta": "云端 · 不占显存"})
    elif v["backend"] == "qwen":
        # 千问：卡片上直接写清楚用的哪个模型和音色
        model = (v.get("qwen_model") or "qwen-audio").replace(
            "qwen-audio-", "").replace("-tts-", "-")
        cn = ""
        vid = (v.get("qwen_voice") or "").strip()
        for c in (v.get("qwen_clones") or []):
            if c.get("id") == vid:
                cn = c.get("name") or ""
                break
        if not cn:
            for pid, nm in (v.get("qwen_voices") or []):
                if pid == vid:
                    cn = (nm or "").split("·")[0].strip()
                    break
        meta = " · ".join([x for x in (model, cn, "云端") if x])
        items.append({"id": "tts", "label": "语音", "name": "千问 TTS",
                      "state": "cloud", "meta": meta})
    else:
        items.append({"id": "tts", "label": "语音", "name": "Edge 云端",
                      "state": "cloud", "meta": "云端 · 不占显存"})

    # ---- 生图 ----
    items.append({"id": "draw", "label": "生图", "name": "豆包",
                  "state": "cloud", "meta": "云端 · 不占显存"})

    return {"ok": True, "items": items, "chat": chat, "mem": _gpu_mem()}


# ---------------------------------------------------------------- 魔搭（ModelScope）
try:
    import msquota  # noqa: E402  在 qq-bridge 目录里
except Exception as _exc:  # noqa: BLE001
    msquota = None
    print(f"[modelscope] 没加载上：{_exc}")


# ---- 魔粒：每小时刷新一次（整点 ±10 分钟内随机） ----
# 规则：每个整点前后 10 分钟里随机挑一个时刻，无头开一次 Edge 把魔粒读回来。
# 面板启动、点「刷新」照样会读；这个后台线程只是补上"每小时一次"。
_MS_HOURLY: dict = {"offsets": {}, "next": ""}


def _ms_hour_offset(hour_dt: datetime) -> int:
    """同一个整点只挑一次偏移（-600~600 秒），免得一小时里反复改主意。"""
    key = hour_dt.strftime("%Y%m%d%H")
    cache = _MS_HOURLY["offsets"]
    if key not in cache:
        if len(cache) > 8:
            cache.clear()
        cache[key] = random.randint(-600, 600)
    return cache[key]


def _ms_next_target(now: datetime | None = None) -> datetime:
    """下一次该读的时刻：在下一个整点的 ±10 分钟里随机。"""
    now = now or datetime.now()
    base = now.replace(minute=0, second=0, microsecond=0)
    for k in (0, 1, 2):
        h = base + timedelta(hours=k)
        target = h + timedelta(seconds=_ms_hour_offset(h))
        if target > now + timedelta(seconds=5):
            return target
    return now + timedelta(hours=1)


def _ms_hourly_loop() -> None:
    time.sleep(90)                      # 启动时前端已经读过一次，别重复开 Edge
    while True:
        try:
            target = _ms_next_target()
            _MS_HOURLY["next"] = target.isoformat(timespec="minutes")
            end = time.time() + max(30.0, (target - datetime.now()).total_seconds())
            while time.time() < end:    # 分段睡：休眠/改系统时间也能醒过来重算
                time.sleep(min(60.0, max(1.0, end - time.time())))
            if msquota is None:
                time.sleep(60)
                continue
            msquota.check(notify=False)
            _MS_HOURLY["next"] = _ms_next_target().isoformat(timespec="minutes")
        except Exception as exc:  # noqa: BLE001
            print(f"[modelscope] 每小时刷新出错：{exc}")
            _MS_HOURLY["next"] = ""
            time.sleep(300)


def _ms_payload(st: dict) -> dict:
    """魔搭状态 + 自动相关的两项，几个接口返回的东西保持一致。"""
    env = _read_env()
    return {"ok": True, **st,
            "ms_min": _ms_min(env),          # 低于这个数才允许自动切 DeepSeek
            "auto": _auto_on(env),
            "refreshed_at": st.get("last_check") or "",
            "next_refresh": _MS_HOURLY.get("next") or ""}


@app.get("/api/modelscope")
def modelscope_status():
    """魔搭板块：登录态、魔粒余量、今天调了多少次、魔粒下限。

    魔粒：面板启动时读一次、点「刷新」读一次、另外每小时（整点 ±10 分钟）自动读一次。
    """
    if msquota is None:
        return {"ok": False, "error": "msquota 没加载上"}
    if not _MS_HOURLY.get("next"):
        try:
            _MS_HOURLY["next"] = _ms_next_target().isoformat(timespec="minutes")
        except Exception:  # noqa: BLE001
            pass
    return _ms_payload(msquota.status())


_BAL_CACHE: dict = {"at": 0.0, "data": None}


@app.get("/api/cloud/balance")
def cloud_balance(force: int = 0):
    """DeepSeek 账户余额，首页模型下拉里显示。

    默认只查一次缓存 60 秒：这个接口是给下拉看的，没必要每次点开都打一遍官方 API。
    面板启动 / 手动点「刷新」时传 force=1，直接打真的。
    """
    now = time.time()
    if not force and _BAL_CACHE["data"] is not None and now - _BAL_CACHE["at"] < 60:
        return {"ok": True, **_BAL_CACHE["data"]}
    env = _read_env()
    key = _find_key(env, "sk")
    out = {"deepseek": {"ok": False, "why": "没填 Key"}}
    act = _active_key() or {}
    act_base = (act.get("base") or "https://api.deepseek.com").lower()
    if key and "api.deepseek.com" not in act_base:
        out["deepseek"] = {"ok": False, "third": True,
                           "why": "第三方接口查不了余额",
                           "prov": _prov_label(act_base)}
        _BAL_CACHE.update({"at": now, "data": out})
        return {"ok": True, **out}
    if key:
        try:
            r = httpx.get("https://api.deepseek.com/user/balance",
                          headers={"Authorization": f"Bearer {key}"},
                          timeout=8, trust_env=False)
            r.raise_for_status()
            j = r.json()
            info = (j.get("balance_infos") or [{}])[0]
            out["deepseek"] = {"ok": True,
                               "available": bool(j.get("is_available")),
                               "balance": info.get("total_balance"),
                               "currency": (info.get("currency") or "CNY").upper()}
        except Exception as exc:  # noqa: BLE001
            out["deepseek"] = {"ok": False, "why": str(exc)[:80]}
    _BAL_CACHE.update({"at": now, "data": out})
    return {"ok": True, **out}


@app.post("/api/modelscope/check")
def modelscope_check():
    """立刻检查一次（会开一次无头 Edge，大概 10 秒）。"""
    if msquota is None:
        raise HTTPException(500, "msquota 没加载上")
    return _ms_payload(msquota.check(notify=False))


@app.post("/api/modelscope/refresh")
def modelscope_refresh(min_gap: int = 60):
    """面板启动 / 点「刷新」时用：距上次检查超过 min_gap 秒就真去抓一次，否则给缓存。

    跟 check 的区别是它不弹通知、也不会连点几次就连开好几个 Edge。
    """
    if msquota is None:
        raise HTTPException(500, "msquota 没加载上")
    st = msquota.status()
    if min_gap > 0 and st.get("last_check"):
        try:
            age = (datetime.now() - datetime.fromisoformat(st["last_check"])).total_seconds()
        except Exception:  # noqa: BLE001
            age = 1e9
        if age < min_gap:
            return {**_ms_payload(st), "skipped": True}
    got = msquota.check(notify=False)
    # 用 check() 的返回，别用 status()：不然 busy / borrowed 这两个标记会丢，
    # 前端就只能把旧数字当成新数字显示
    return {**_ms_payload(got), "skipped": False}


@app.post("/api/modelscope/login")
def modelscope_login():
    """开一个窗口让你扫码登录，登完回来点「检查」就行。"""
    if msquota is None:
        raise HTTPException(500, "msquota 没加载上")
    try:
        return {**msquota.open_login_window(), "ok": True}
    except Exception as exc:  # noqa: BLE001
        raise HTTPException(500, str(exc)[:200]) from exc


# 每小时刷一次魔粒（整点 ±10 分钟内随机）。设 DFY_MS_HOURLY=0 可以关掉。
if msquota is not None and os.environ.get("DFY_MS_HOURLY", "1") != "0":
    threading.Thread(target=_ms_hourly_loop, name="ms-hourly", daemon=True).start()


@app.get("/api/gpu/status")
def gpu_status():
    """显存现在还剩多少、本地聊天模型排队几个人。

    调度器活在 bridge 进程里，没法直接问，它每 30 秒写一份快照到 state/。
    """
    snap: dict = {}
    try:
        snap = json.loads((DATA / "state" / "gpu_status.json").read_text("utf-8"))
    except Exception:  # noqa: BLE001
        snap = {}
    return {
        "ok": True,
        "mem": _gpu_mem(),
        "scheduler": snap,
    }


@app.post("/api/gpu/release")
def gpu_release():
    """让本地聊天模型把显存吐出来（云端模型不占显存，没什么可放的）。"""
    return {"ok": True, "freed": [], "mem": _gpu_mem()}


@app.get("/api/engine")
def engine_get():
    return _engine_state()


@app.post("/api/engine/draw")
def engine_draw(body: EngineIn):
    backend = (body.backend or "").strip().lower()
    if backend not in {x["id"] for x in DRAW_OPTIONS}:
        raise HTTPException(400, "不认识这个绘图后端")
    _set_env("DRAW_BACKEND", backend)
    return {"ok": True, **_engine_state()["draw"]}


@app.post("/api/engine/voice")
def engine_voice(body: EngineIn):
    if body.backend:
        backend = body.backend.strip().lower()
        if backend not in {x["id"] for x in VOICE_OPTIONS}:
            raise HTTPException(400, "不认识这个语音后端")
        _set_env("VOICE_BACKEND", backend)
    if body.enabled is not None:
        _set_env("VOICE_ENABLED", "1" if body.enabled else "0")
    if (body.voice or "").strip():
        _set_env("VOICE_NAME", body.voice.strip())
    if body.edge_fallback is not None:
        _set_env("VOICE_EDGE_FALLBACK", "1" if body.edge_fallback else "0")
    # 千问 TTS：地址 / key / 模型 / 音色；留空的不动，免得切后端把已填的清掉
    if (body.qwen_base or "").strip():
        _set_env("QWEN_TTS_BASE", body.qwen_base.strip())
    if (body.qwen_key or "").strip():
        _set_env("QWEN_TTS_KEY", body.qwen_key.strip())
    model_new = (body.qwen_model or "").strip()
    if model_new:
        _set_env("QWEN_TTS_MODEL", model_new)
    if (body.qwen_voice or "").strip():
        _set_env("QWEN_TTS_VOICE", body.qwen_voice.strip())
    elif model_new and tts_mod is not None:
        # 换了模型，原来那个系统音色就跨模型了（会 InvalidParameter），
        # 自动落到新模型的第一个系统音色上；复刻音色自带模型，不用动。
        cur = (_read_env().get("QWEN_TTS_VOICE") or "").strip()
        names = {x[0] for x in tts_mod.model_voices(model_new)}
        if cur and not cur.startswith("qwen-audio-") and cur not in names:
            first = (tts_mod.model_voices(model_new) or [("", "")])[0][0]
            if first:
                _set_env("QWEN_TTS_VOICE", first)
    # 通用语音：地址 / key / 模型 / 音色 / 格式
    for _f, _key in ((body.gen_base, "VOICE_GEN_BASE"),
                     (body.gen_key, "VOICE_GEN_KEY"),
                     (body.gen_model, "VOICE_GEN_MODEL"),
                     (body.gen_voice, "VOICE_GEN_VOICE"),
                     (body.gen_format, "VOICE_GEN_FORMAT")):
        if (_f or "").strip():
            _set_env(_key, _f.strip())
    # _set_env 只写文件，面板这边马上要试听，同步进 os.environ
    for _k in ("QWEN_TTS_BASE", "QWEN_TTS_KEY", "QWEN_TTS_MODEL", "QWEN_TTS_VOICE",
               "VOICE_GEN_BASE", "VOICE_GEN_KEY", "VOICE_GEN_MODEL",
               "VOICE_GEN_VOICE", "VOICE_GEN_FORMAT"):
        _v = (_read_env().get(_k) or "").strip()
        if _v:
            os.environ[_k] = _v
    return {"ok": True, **_engine_state()["voice"]}


@app.post("/api/engine/chat")
def engine_chat(body: EngineIn):
    """本地聊天模型显存不够时，要不要自动改用云端回话。"""
    if body.auto_cloud is not None:
        _set_env("AUTO_CLOUD_CHAT", "1" if body.auto_cloud else "0")
    env = _read_env()
    return {"ok": True,
            "auto_cloud": (env.get("AUTO_CLOUD_CHAT") or "1").strip()
                          not in ("0", "false", "no")}


try:
    import tts as tts_mod          # noqa: E402
except Exception:                  # noqa: BLE001
    tts_mod = None

@app.get("/api/voice/voices")
def voice_voices():
    """云端能选的音色（本地音色由参考音频决定，不在这里）。"""
    if tts_mod is None:
        return {"voices": [], "backend": "edge"}
    return {"backend": tts_mod.backend(),
            "voices": [{"id": i, "name": n} for i, n in tts_mod.EDGE_VOICES]}


# ---------------------------------------------------------------- 音色复刻
# 面板只管收文件、存样本、把结果塞进音色列表；真正建音色在 tts.qwen_voice_create，
# 桥接那边合成时认的是同一个 voice_id，所以复刻完当场就能用。
CLONE_SRC_DIR = DATA / "state" / "clone_src"


def _qwen_env_sync() -> dict:
    """面板读的是 .env 文件，tts 模块读的是 os.environ —— 用之前对齐一下。"""
    env = _read_env()
    for k, v in env.items():
        if k.startswith(("VOICE_", "TTS_", "QWEN_TTS_")) and v:
            os.environ[k] = v
    return env


@app.post("/api/voice/clone")
async def voice_clone(file: UploadFile = File(...), name: str = Form(""),
                      model: str = Form("")):
    """上传一段 10~20 秒录音，复刻成她的新音色，自动进音色列表。"""
    if tts_mod is None:
        raise HTTPException(500, "语音模块没加载上")
    env = _qwen_env_sync()
    raw = await file.read()
    if len(raw) < 16 * 1024:
        raise HTTPException(400, "音频太短，至少要有 5 秒连续说话")
    if len(raw) > 10 * 1024 * 1024:
        raise HTTPException(400, "音频超过 10MB，剪一段 10~20 秒的再传")
    stem = Path(file.filename or "voice").stem
    ext = Path(file.filename or "").suffix.lower()
    if ext not in (".wav", ".mp3", ".m4a", ".ogg", ".flac"):
        ext = ".wav"
    CLONE_SRC_DIR.mkdir(parents=True, exist_ok=True)
    dst = CLONE_SRC_DIR / f"clone_{int(time.time())}{ext}"
    try:
        dst.write_bytes(raw)
    except OSError as exc:
        raise HTTPException(500, f"存不下这个音频：{exc}") from None
    rec, err = await tts_mod.qwen_voice_create(
        (name or "").strip() or stem, str(dst), (model or "").strip() or _qwen_model(env))
    if err:
        raise HTTPException(400, err)
    # 别叫 voice：_engine_state()["voice"] 里也有个 voice（Edge 的名字），会把它盖掉
    return {"ok": True, "clone": rec, **_engine_state()["voice"]}


class CloneDelIn(BaseModel):
    id: str = ""


@app.post("/api/voice/clone/delete")
async def voice_clone_delete(body: CloneDelIn):
    if tts_mod is None:
        raise HTTPException(500, "语音模块没加载上")
    env = _qwen_env_sync()
    vid = (body.id or "").strip()
    ok, err = await tts_mod.qwen_voice_delete(vid)
    if not ok:
        raise HTTPException(400, err or "删不了这个音色")
    if (env.get("QWEN_TTS_VOICE") or "").strip() == vid:
        _set_env("QWEN_TTS_VOICE", "")      # 删的就是当前音色，顺手清掉
        os.environ.pop("QWEN_TTS_VOICE", None)
    return {"ok": True, "note": err, **_engine_state()["voice"]}


# 试听缓存：同一段话 + 同一套音色只合成一次，落盘留着（重启也还在）。
# 签名里带上后端/模型/音色/语速，任何一个改了自然换一份，不会放错声音。
VOICE_PREVIEW_DIR = DATA / "state" / "voice_preview"


def _preview_sig(env: dict) -> str:
    be = (env.get("VOICE_BACKEND") or "edge").strip().lower()
    if be == "qwen":
        parts = [be, env.get("QWEN_TTS_MODEL", ""), env.get("QWEN_TTS_VOICE", ""),
                 env.get("VOICE_RATE", "")]
    elif be == "generic":
        parts = [be, env.get("VOICE_GEN_BASE", ""), env.get("VOICE_GEN_MODEL", ""),
                 env.get("VOICE_GEN_VOICE", ""), env.get("VOICE_GEN_FORMAT", "")]
    else:
        parts = ["edge", env.get("VOICE_NAME", ""), env.get("VOICE_RATE", "")]
    return "|".join(parts)


def _preview_key(text: str, env: dict) -> str:
    return hashlib.sha1(
        (_preview_sig(env) + "¦" + text).encode("utf-8")).hexdigest()[:16]


def _preview_cached(text: str, env: dict) -> Path | None:
    if not VOICE_PREVIEW_DIR.is_dir():
        return None
    key = _preview_key(text, env)
    for ext in (".wav", ".mp3"):
        p = VOICE_PREVIEW_DIR / f"{key}{ext}"
        if p.is_file() and p.stat().st_size > 500:
            return p
    return None


def _preview_save(data: bytes, mime: str, text: str, env: dict) -> None:
    try:
        VOICE_PREVIEW_DIR.mkdir(parents=True, exist_ok=True)
        key = _preview_key(text, env)
        ext = ".mp3" if mime == "audio/mpeg" else ".wav"
        (VOICE_PREVIEW_DIR / f"{key}{ext}").write_bytes(data)
        (VOICE_PREVIEW_DIR / f"{key}.json").write_text(
            json.dumps({"text": text, "sig": _preview_sig(env),
                        "at": time.strftime("%Y-%m-%d %H:%M")},
                       ensure_ascii=False), "utf-8")
        # 只留最近 40 段（wav/mp3 各占一个文件，json 跟着走）
        files = sorted(VOICE_PREVIEW_DIR.glob("*.*"),
                       key=lambda x: x.stat().st_mtime)
        for old in files[:-120]:
            try:
                old.unlink()
            except OSError:
                pass
    except OSError:
        pass


def _preview_count() -> int:
    if not VOICE_PREVIEW_DIR.is_dir():
        return 0
    n = len(list(VOICE_PREVIEW_DIR.glob("*.wav")))
    n += len(list(VOICE_PREVIEW_DIR.glob("*.mp3")))
    return n


@app.get("/api/voice/preview")
async def voice_preview(text: str = "", force: int = 0):
    """试听：合成一小段，面板直接播，不发 QQ。走千问或 Edge，都按当前设置来。"""
    if tts_mod is None:
        raise HTTPException(500, "语音模块没加载上")
    env = _qwen_env_sync()
    text = (text or "").strip()[:120] or "老大，我在呢。听得出来是我吗？"

    # 同一句话 + 同一套音色只合成一次：命中缓存直接把文件丢回去，不再烧钱、也不再等
    if not force:
        hit = _preview_cached(text, env)
        if hit is not None:
            mt = "audio/mpeg" if hit.suffix == ".mp3" else "audio/wav"
            return Response(content=hit.read_bytes(), media_type=mt,
                            headers={"Cache-Control": "no-store",
                                     "X-Preview-Hit": "1"})

    if tts_mod.backend() == "generic":
        data, err = await tts_mod.generic_speak(text)
        if not data:
            raise HTTPException(500, err or "没出声")
        mime = tts_mod.audio_mime(data)
        _preview_save(data, mime, text, env)
        return Response(content=data, media_type=mime,
                        headers={"Cache-Control": "no-store"})

    if tts_mod.backend() == "qwen":
        data, err = await tts_mod.qwen_speak(text)
        if not data:
            raise HTTPException(500, err or "没出声")
        mime = tts_mod.audio_mime(data)
        _preview_save(data, mime, text, env)
        return Response(content=data, media_type=mime,
                        headers={"Cache-Control": "no-store"})

    data, err = await tts_mod.edge_speak(text)
    if not data:
        raise HTTPException(500, err or "没出声")
    _preview_save(data, "audio/mpeg", text, env)
    return Response(content=data, media_type="audio/mpeg",
                    headers={"Cache-Control": "no-store"})


@app.post("/api/voice/preview/clear")
def voice_preview_clear():
    """手动清掉试听缓存（全部）。"""
    before = _preview_count()
    if VOICE_PREVIEW_DIR.is_dir():
        for f in list(VOICE_PREVIEW_DIR.glob("*")):
            try:
                f.unlink()
            except OSError:
                pass
    return {"ok": True, "removed": before}


# NapCat 的实际安装位置（新版 Shell 布局）与开机任务名。
# 目录名带版本号（NapCat.52230.Shell）。发行包不自带 QQ，用户是用 NapCat 官方
# 安装器自己装的，将来装出来的版本名可能不同 —— 固定路径找不到就扫 NapCat*.Shell。
NAPCAT_INSTALLER = QQ / "napcat" / "_installer"
NAPCAT_TASK = "大肥鱼TalkNapCat"


def napcat_root() -> Path:
    fixed = NAPCAT_INSTALLER / "NapCat.52230.Shell"
    if (fixed / "NapCatWinBootMain.exe").is_file():
        return fixed
    try:
        for d in sorted(NAPCAT_INSTALLER.glob("NapCat*.Shell"), reverse=True):
            if (d / "NapCatWinBootMain.exe").is_file():
                return d
    except OSError:
        pass
    return fixed


def napcat_boot() -> Path:
    return napcat_root() / "NapCatWinBootMain.exe"


def _napcat_qr_path() -> Path | None:
    """二维码在 versions/<版本>/resources/app/napcat/cache/qrcode.png 下。"""
    root = napcat_root() / "versions"
    if not root.is_dir():
        return None
    for v in sorted(root.iterdir(), reverse=True):
        p = v / "resources" / "app" / "napcat" / "cache" / "qrcode.png"
        if p.exists():
            return p
    return None


def _napcat_task_cmd() -> str:
    """把计划任务的详情抓出来（拿不到就返回空串）。"""
    try:
        r = subprocess.run(
            ["schtasks", "/query", "/tn", NAPCAT_TASK, "/fo", "LIST", "/v"],
            capture_output=True, timeout=10,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
        if r.returncode != 0:
            return ""
        return (r.stdout or b"").decode("gbk", "replace")
    except Exception:  # noqa: BLE001
        return ""


def _napcat_task_vbs() -> Path | None:
    """计划任务里它真正在跑的那个 vbs（抠不到返回 None）。

    不跟「我们希望它在哪」比：目录整理、换盘、老机器升级上来时，
    任务里存的是老路径。文件在就能跑，文件不在才叫坏。
    """
    out = _napcat_task_cmd()
    if not out:
        return None
    m = (re.search(r'"([^"\r\n]+?\.vbs)"', out, re.I)
         or re.search(r'([A-Za-z]:\\[^"\r\n]*?\.vbs)', out, re.I))
    if not m:
        return None
    try:
        return Path(m.group(1).strip().strip('"'))
    except Exception:  # noqa: BLE001
        return None


def _napcat_task_ok() -> bool:
    """任务在，而且它指的脚本真存在 —— 存在就一定能跑起来。"""
    vbs = _napcat_task_vbs()
    return bool(vbs and vbs.is_file())


def _napcat_task_heal() -> bool:
    """任务指着老路径、那份 vbs 没了：在它指的位置补一个转发脚本。

    改计划任务要管理员（= 弹 UAC），往任务指的位置写个几行的转发脚本
    只要普通权限，开机链路当场接回来，用户什么都不用点。
    """
    vbs = _napcat_task_vbs()
    if not vbs or vbs.is_file():
        return False
    home = Path(os.environ.get("DFY_HOME") or ".")
    real = home / "系统" / "隐藏启动NapCat.vbs"
    if not real.is_file():
        real = home / "隐藏启动NapCat.vbs"
    if not real.is_file():
        return False
    lines = [
        "' 大肥鱼 Talk · 计划任务兼容脚本（自动生成，别删）",
        "'",
        f"' 开机任务里登记的路径是这一份，真正的逻辑在：{real}",
        "' 目录整理后任务还指着老位置；为了不弹 UAC 重新登记，就在这里转一手。",
        "Option Explicit",
        "Dim fso, sh, target, i, cmd",
        'target = "%s"' % real,
        'Set fso = CreateObject("Scripting.FileSystemObject")',
        "If Not fso.FileExists(target) Then WScript.Quit 2",
        'cmd = ""',
        "For i = 0 To WScript.Arguments.Count - 1",
        '    cmd = cmd & " " & WScript.Arguments(i)',
        "Next",
        'Set sh = CreateObject("WScript.Shell")',
        'sh.Run "wscript.exe //nologo //B """ & target & """ " & cmd, 0, False',
    ]
    try:
        vbs.parent.mkdir(parents=True, exist_ok=True)
        vbs.write_text("\r\n".join(lines) + "\r\n", encoding="gbk", errors="replace")
        return True
    except Exception:  # noqa: BLE001
        return False


@app.post("/api/napcat/start")
def napcat_start():
    if _port_open(3000):
        return {"ok": True, "note": "NapCat 已经在跑了"}
    # 已经在起的过程中又点了一次「重新登录」：直接回去等，别叠第二个实例。
    waiting = _napcat_boot_alive()
    if waiting:
        return {"ok": True, "note": f"NapCat 正在启动（{waiting} 个引导进程），十几秒后再看"}
    boot = napcat_boot()
    if not boot.exists():
        raise HTTPException(404, "还没装 NapCat：先按「装 QQ」教程跑一遍 agent\\qq-bridge\\napcat\\_installer\\NapCatInstaller.exe")

    # 拉起之前补 OneBot 的 3000 / 3001。包里没带这份配置，NapCat 初次跑给的是
    # 空数组：端口永远不监听，桥接就一直 WinError 1225，面板一直显示离线。
    # 装完 QQ 那次是安装器拉的 NapCat，我们插不进去，所以这里补是最后一道。
    cfg_note = ""
    try:
        import napcat_cfg  # noqa: PLC0415
        _bot = (_read_env().get("BOT_QQ") or "").strip()
        cfg_note = napcat_cfg.ensure(AGENT, int(_bot) if _bot.isdigit() else 0)
    except Exception:  # noqa: BLE001
        pass

    def _done(note: str) -> dict:
        return {"ok": True, "note": note + ("；" + cfg_note if cfg_note else "")}

    # 首选计划任务：RunLevel=Highest，不用 UAC、不留黑框。
    # 任务指的老脚本不在了就先补一个转发，别去改任务（改它要提权）。
    _napcat_task_heal()
    if _napcat_task_ok():
        try:
            r = subprocess.run(
                ["schtasks", "/run", "/tn", NAPCAT_TASK],
                capture_output=True, timeout=15,
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
            )
            if r.returncode == 0:
                return _done("正在启动 NapCat（计划任务，最高权限）")
        except Exception:  # noqa: BLE001
            pass

    # 兜底：不提权，直接静默跑一次启动脚本 —— 绝不弹 UAC。
    bot = (_read_env().get("BOT_QQ") or "").strip()
    home = Path(os.environ.get("DFY_HOME") or ".")
    vbs = home / "系统" / "隐藏启动NapCat.vbs"
    if not vbs.is_file():
        vbs = home / "隐藏启动NapCat.vbs"
    if vbs.is_file() and bot:
        try:
            subprocess.Popen(
                ["wscript.exe", "//nologo", "//B", str(vbs), bot],
                cwd=str(vbs.parent),
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
                stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            return _done("已直接启动（不提权）；十几秒后看首页是否在线")
        except Exception as exc:  # noqa: BLE001
            raise HTTPException(500, f"启动 NapCat 失败：{exc}") from None
    raise HTTPException(500, "没有可用的计划任务，也找不到静默启动脚本")


@app.get("/api/napcat/qr")
def napcat_qr():
    p = _napcat_qr_path()
    if p is None or not p.exists():
        raise HTTPException(404, "还没有二维码，先点「重新登录」")
    return FileResponse(p, media_type="image/png",
                        headers={"Cache-Control": "no-store, max-age=0"})


# ---------------------------------------------------------------- QQ 登录
class QQIn(BaseModel):
    uin: str = ""
    owner: str = ""


def _qq_login_now() -> dict | None:
    """问 NapCat 现在登的是谁；没登录返回 None。"""
    try:
        r = httpx.get("http://127.0.0.1:3000/get_login_info", timeout=2)
        d = (r.json() or {}).get("data") or {}
        if d.get("user_id"):
            return d
    except Exception:  # noqa: BLE001
        pass
    return None


@app.get("/api/qq/login")
def qq_login():
    """QQ 登录总状态：填的号、NapCat 在不在、登没登、二维码好没好。"""
    uin = (_read_env().get("BOT_QQ") or "").strip()
    info = _qq_login_now()
    qr = _napcat_qr_path()
    has_qr = bool(qr and qr.exists())
    return {
        "uin": uin or str((info or {}).get("user_id") or ""),
        "napcat": _port_open(3000),
        "boot": _napcat_boot_alive(),
        "logged_in": bool(info),
        "nickname": (info or {}).get("nickname", ""),
        "login_uin": (info or {}).get("user_id", ""),
        "qr_ready": has_qr,
        "qr_at": (qr.stat().st_mtime if has_qr else 0),
        "owner": (_read_env().get("OWNER_QQ") or "").strip(),
        # 发行包不带 QQ，用户要用 NapCatInstaller 自己装；没装时前端给提示
        "installed": napcat_boot().is_file(),
    }


@app.post("/api/qq/uin")
def qq_uin(body: QQIn):
    """把 QQ 号写进 .env 的 BOT_QQ —— 桥接和启动脚本都读这一个值。"""
    uin = "".join(ch for ch in (body.uin or "") if ch.isdigit())
    if not (5 <= len(uin) <= 12):
        raise HTTPException(400, "QQ 号要是 5~12 位数字")
    _set_env("BOT_QQ", uin)
    owner = "".join(ch for ch in (body.owner or "") if ch.isdigit())
    if owner:
        if not (5 <= len(owner) <= 12):
            raise HTTPException(400, "主人 QQ 号也要是 5~12 位数字")
        _set_env("OWNER_QQ", owner)
    info = _qq_login_now()
    switched = bool(info) and str(info.get("user_id")) != uin
    return {"ok": True, "uin": uin, "switched": switched,
            "note": "已保存，换过号要重启一次程序才生效" if switched else "已保存"}

# ---------------------------------------------------------------- 安装选项
INSTALL_JSON = DATA / "state" / "install.json"


def _install_features() -> dict:
    """安装时勾的附加能力（install.json）。缺文件按「全开」算 —— 老目录
    升级上来不该突然少功能。"""
    try:
        got = json.loads(INSTALL_JSON.read_text("utf-8"))
        if isinstance(got, dict):
            return got
    except Exception:  # noqa: BLE001
        pass
    return {}


@app.get("/api/features")
def features():
    f = _install_features()
    return {"doubao_draw": bool(f.get("doubao_draw", True))}


def _napcat_boot_alive() -> int:
    """还有几个 NapCat 引导进程活着（不看端口）。

    计划任务是最高权限跑的，普通权限读不到它的路径，但进程名看得见。
    """
    try:
        r = subprocess.run(
            ["tasklist", "/FI", "IMAGENAME eq NapCatWinBootMain.exe", "/NH", "/FO", "CSV"],
            capture_output=True, timeout=15,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
        out = r.stdout.decode("gbk", "replace")
    except Exception:  # noqa: BLE001
        return 0
    return sum(1 for line in out.splitlines() if "NapCatWinBootMain.exe" in line)


def _napcat_watchdog() -> None:
    """NapCat 掉了就自己拉起来 —— 面板上的「离线」不该让人手动救。

    只在 3000 端口连续 40 秒不通时动手（避免刚启动那几秒的抖动），
    两次重试之间至少隔 3 分钟，免得和用户在手动操作打架。

    两个前提：主程序不是在退出中（否则会留下孤儿进程）；
    也没有引导进程在起 —— 它从拉起走到监听端口要十几二十秒，
    这期间端口不通是正常的，再拉一个只会让两个 QQ 抢同一个数据目录、双双卡死。
    """
    misses = 0
    last_try = 0.0
    while True:
        time.sleep(20)
        try:
            if os.environ.get("DFY_QUITTING"):
                return
            if _port_open(3000):
                misses = 0
                continue
            if _napcat_boot_alive():
                misses = 0
                continue
            misses += 1
            if misses < 2 or time.time() - last_try < 180:
                continue
            last_try = time.time()
            subprocess.run(
                ["schtasks", "/run", "/tn", NAPCAT_TASK],
                capture_output=True, timeout=20,
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
            )
        except Exception:  # noqa: BLE001
            pass


if os.environ.get("DFY_NAPCAT_WATCHDOG", "1") != "0":
    threading.Thread(target=_napcat_watchdog, name="napcat-watchdog", daemon=True).start()

# 魔搭的魔粒：不再挂"每天 9 点半定时开一次 Edge"的后台线程了。
# 现在只有两个时机去读——面板启动时一次、你点「刷新」时一次（前端 refreshQuotas）。
# 这样既不白白开浏览器，也不会在你不看的时候偷偷跑。


@app.get("/api/chat/history")
def chat_history(limit: int = 40):
    p = DATA / "chat_history.jsonl"
    items = []
    if p.exists():
        for ln in p.read_text("utf-8").splitlines()[-max(1, min(limit, 200)):]:
            try:
                items.append(json.loads(ln))
            except Exception:
                pass
    return {"items": items}


@app.post("/api/chat/send")
def chat_send(body: ChatIn):
    text = (body.text or "").strip()
    if not text:
        raise HTTPException(400, "消息不能为空")
    env = _read_env()
    owner = int(env.get("OWNER_QQ") or 0)
    kind = (body.kind or "owner").strip()
    key = (body.key or "").strip()
    if kind not in ("owner", "private", "group"):
        raise HTTPException(400, "对话类型不对")
    if kind == "owner":
        key = str(owner)
    elif not key.isdigit() or len(key) < 5:
        raise HTTPException(400, "QQ 号或群号不对")

    if kind == "private":
        if key not in user_mod.load_users():
            raise HTTPException(400, "这个人还不在好友名单里")
        url = "http://127.0.0.1:3000/send_private_msg"
        payload = {"user_id": int(key), "message": text}
        hist = DATA / "chat_history.jsonl" if int(key) == owner else DATA / "history" / f"{key}.jsonl"
        scope, scope_id = ("owner" if int(key) == owner else "friend"), key
    elif kind == "group":
        if key not in _load_groups():
            raise HTTPException(400, "这个群还没在名单里")
        url = "http://127.0.0.1:3000/send_group_msg"
        payload = {"group_id": int(key), "message": text}
        hist = DATA / "history" / f"-{key}.jsonl"
        scope, scope_id = "group", key
    else:
        url = "http://127.0.0.1:3000/send_private_msg"
        payload = {"user_id": owner, "message": text}
        hist = DATA / "chat_history.jsonl"
        scope, scope_id = "owner", str(owner)

    try:
        r = httpx.post(url, json=payload, timeout=15)
        data = r.json()
    except Exception as exc:  # noqa: BLE001
        raise HTTPException(502, str(exc))
    if isinstance(data, dict) and data.get("retcode") not in (0, None):
        raise HTTPException(502, data.get("message") or data.get("wording") or "发送失败")

    ts = datetime.now().isoformat(timespec="seconds")
    try:
        hist.parent.mkdir(parents=True, exist_ok=True)
        with hist.open("a", encoding="utf-8") as f:
            f.write(json.dumps({"ts": ts, "user": "", "bot": text},
                               ensure_ascii=False) + "\n")
    except Exception:  # noqa: BLE001
        pass
    try:
        if hasattr(mem, "message_add"):
            pid = 0
            if kind != "group":
                p = mem.person_for_qq(int(key) if key.isdigit() else owner)
                pid = int((p or {}).get("id") or 0)
            mem.message_add(
                text, scope=scope, scope_id=scope_id,
                conv_uid=int(key) if kind != "group" else -int(key),
                person_id=pid or None, speaker="大肥鱼 Talk", direction="out",
                source="面板手动", ts=ts,
            )
    except Exception:  # noqa: BLE001
        pass
    return data


# ---------------------------------------------------------------- 看屏幕
# 主人说「看看我屏幕」时抓一张主屏，直接丢给她自己的多模态模型看。
# 发行版从桌面版分叉时，这三个函数的**定义**被漏了、调用还在，
# 表现为 /api/chat/her 一进来就 NameError → 面板里跟她说话恒 500。
# 补的时候按「只在明确说了才抓」写，别每句话都截屏。

LOOK_HINTS = (
    "看屏幕", "看下屏幕", "看看屏幕", "看我屏幕", "看我的屏幕", "看看我的屏幕",
    "看下我屏幕", "看电脑", "看我电脑", "看下电脑", "看看我在干", "看我在干",
    "看我桌面", "看下桌面", "看看桌面", "屏幕上", "你看到什么", "你看到啥",
    "截图看", "截个屏", "看看这个界面",
)


def look_intent(text: str) -> bool:
    """她是不是该看一眼屏幕。只认明确说法，顺带挡掉粘贴进来的大段文本。"""
    t = (text or "").strip()
    if not t or len(t) > 80:
        return False
    return any(k in t for k in LOOK_HINTS)


def _foreground_title() -> str:
    """前台窗口标题。纯 ctypes，取不到就返回空串，不抛。"""
    try:
        user32 = ctypes.WinDLL("user32", use_last_error=True)
        hwnd = user32.GetForegroundWindow()
        if not hwnd:
            return ""
        n = int(user32.GetWindowTextLengthW(hwnd))
        if n <= 0:
            return ""
        buf = ctypes.create_unicode_buffer(n + 1)
        user32.GetWindowTextW(hwnd, buf, n + 1)
        return (buf.value or "").strip()
    except Exception:  # noqa: BLE001
        return ""


def _grab_screen_shot(prefix: str = "dfy_look_") -> tuple[str, str]:
    """抓主屏 → 长边缩到 1568 → 存 data\\state\\<prefix><时间>.png。

    返回 (图片路径, 前台窗口标题)；抓不到就抛，让调用方兜底。
    缩到 1568 是因为再大对模型没增益，光 base64 就够呛。
    """
    from PIL import ImageGrab  # noqa: PLC0415

    img = ImageGrab.grab()                      # 主屏，多屏时只抓主屏
    w, h = img.size
    long_edge = max(w, h)
    if long_edge > 1568:
        k = 1568.0 / long_edge
        img = img.resize((max(1, int(w * k)), max(1, int(h * k))))
    d = DATA / "state"
    d.mkdir(parents=True, exist_ok=True)
    p = d / f"{prefix}{datetime.now().strftime('%Y%m%d-%H%M%S-%f')[:-3]}.png"
    img.save(p, "PNG", optimize=True)
    return str(p), _foreground_title()


def _screen_desc(force: bool = False, describe: bool = False, **_) -> tuple[bool, str]:
    """她这一轮选择了沉默时的兜底：不调模型，只用本机能拿到的东西说一句人话。

    主人明明让她看屏幕，她闷着不吭声是最差的体验，所以宁可说一句
    「我看了，你屏幕上开着 XXX」，也别返回空。
    force / describe 留着跟别的版本对齐：这里每次都现抓，没有缓存。
    """
    try:
        from PIL import ImageGrab  # noqa: PLC0415
        w, h = ImageGrab.grab().size
        if w <= 0 or h <= 0:
            return False, ""
    except Exception:  # noqa: BLE001
        return False, ""
    title = _foreground_title()
    if title:
        return True, f"我看了，你屏幕上这会儿开着「{title}」。"
    return True, "我看了，屏幕抓到了，不过这会儿桌面上没开什么窗口。"


# ---------------------------------------------------------------- 面板里跟她说话

class ChatHerIn(BaseModel):
    text: str = ""
    files: list[str] = []


# 面板里传给她看的东西先落这儿，发送时把路径带回去
CHAT_UP_DIR = DATA / "state" / "chat_uploads"


@app.post("/api/chat/upload")
async def chat_upload(file: UploadFile = File(...)):
    """面板里传文件给她。返回本地路径，发消息时带回去。"""
    raw = await file.read()
    if not raw:
        raise HTTPException(400, "空文件")
    if len(raw) > 20 * 1024 * 1024:
        raise HTTPException(400, "文件超过 20MB")
    name = Path(file.filename or "file").name
    ext = Path(name).suffix.lower()
    CHAT_UP_DIR.mkdir(parents=True, exist_ok=True)
    dst = CHAT_UP_DIR / f"{int(time.time() * 1000)}{ext}"
    try:
        dst.write_bytes(raw)
    except OSError as exc:
        raise HTTPException(500, f"存不下这个文件：{exc}") from None
    kind = fileread.kind_of(dst)
    return {"ok": True, "path": str(dst), "name": name, "kind": kind,
            "size": len(raw)}


@app.post("/api/chat/her")
def chat_her(body: ChatHerIn):
    """面板里跟她说一句：走她自己那条完整管线，回复只回面板、不进 QQ。

    她分不清这条是从 QQ 来的还是从面板来的——对她是同一个人的两条线，
    所以记忆、语气、工具全都不用另做一套。
    带的文件：图直接给她看（走视觉），文本读内容拼进消息，其它只报名字。
    """
    raw_text = (body.text or "").strip()
    paths: list[Path] = []
    for f in (body.files or [])[:6]:
        try:
            p = Path(str(f))
            if p.is_file():
                paths.append(p)
        except OSError:
            pass
    if not raw_text and not paths:
        raise HTTPException(400, "消息不能为空")

    text = raw_text[:2000]
    shots = [str(p) for p in paths if fileread.kind_of(p) == "image"]
    for p in paths:
        kind = fileread.kind_of(p)
        if kind == "image":
            continue
        got, body_txt = fileread.read_file(p, limit=6000)
        if body_txt:
            text += f"\n\n（他发来一个文件「{p.name}」，内容如下：\n{body_txt}\n）"
        else:
            text += (f"\n\n（他发来一个文件「{p.name}」，{fileread.describe(p)}，"
                     "这个文件里我没读出文字，只能看到文件名）")

    sys.path.insert(0, str(AGENT / "qq-bridge"))
    import bridge                                   # noqa: PLC0415
    from concurrent.futures import TimeoutError as FutTimeout  # noqa: PLC0415

    loop = getattr(bridge, "LOOP", None)
    if loop is None or loop.is_closed():
        raise HTTPException(503, "她还没上线（桥接没起来），过几秒再试")
    # 主人喊她看屏幕 → 当场抓一张，直接把图丢给她自己的模型看（不再先转文字）
    look_note = ""
    look_shot = None
    if look_intent(raw_text):
        try:
            look_shot, look_title = _grab_screen_shot("dfy_chat_look_")
            if look_title:
                look_note = f"\n\n（前台窗口标题：「{look_title}」）"
        except Exception as exc:  # noqa: BLE001
            look_shot = None
            look_note = ("\n\n（你想看他的屏幕，但没抓成：" + str(exc)
                         + "。照实说一句就行，别编。）")

    imgs = shots + ([look_shot] if look_shot else [])
    fut = asyncio.run_coroutine_threadsafe(
        bridge.panel_turn(text + look_note, images=imgs or None), loop)
    try:
        out = fut.result(timeout=180)
        # 看屏幕这一轮她偶尔会选择"沉默"（模型的性格允许不接话）。
        # 主人明明让她看，闷着不说话就是坏体验：先要一次，再不行就兜底说一句。
        if look_shot and isinstance(out, dict) and not out.get("bubbles"):
            try:
                fut2 = asyncio.run_coroutine_threadsafe(
                    bridge.panel_turn(
                        text + look_note + "\n\n（他就在等你说话，这一轮必须开口，不许沉默。）",
                        images=imgs),
                    loop)
                out2 = fut2.result(timeout=120)
                if isinstance(out2, dict) and out2.get("bubbles"):
                    out = out2
            except Exception:  # noqa: BLE001
                pass
        if look_shot and isinstance(out, dict) and not out.get("bubbles"):
            ok_fb, line_fb = _screen_desc(force=True, describe=False)
            if ok_fb and line_fb:
                out["bubbles"] = [{"kind": "text", "text": line_fb}]
        # 告诉她（其实是告诉面板）QQ 那条线通不通：不通也照样聊，只是发不出去
        if isinstance(out, dict):
            out["qq_online"] = bool(bridge.qq_online())
        return out
    except FutTimeout:
        raise HTTPException(504, "她这次想太久了（超过 3 分钟），先等一会儿再说") from None
    except Exception as exc:  # noqa: BLE001
        raise HTTPException(500, f"这一轮没跑通：{exc}") from None
    finally:
        if look_shot:
            try:
                os.unlink(look_shot)
            except Exception:  # noqa: BLE001
                pass


# ---------------------------------------------------------------- 其他人的对话

class OtherDeleteIn(BaseModel):
    kind: str
    key: str
    index: int


def _thread_path(kind: str, key: str) -> Path:
    key = (key or "").strip()
    if not re.fullmatch(r"\d{5,12}", key):
        raise HTTPException(400, "对话标识不对")
    if kind == "owner":
        return DATA / "chat_history.jsonl"
    name = f"-{key}.jsonl" if kind == "group" else f"{key}.jsonl"
    return DATA / "history" / name


def _read_thread(p: Path) -> list[dict]:
    if not p.exists():
        return []
    out = []
    for ln in p.read_text("utf-8").splitlines():
        try:
            out.append(json.loads(ln))
        except Exception:  # noqa: BLE001
            pass
    return out


@app.get("/api/other/threads")
def other_threads():
    env = _read_env()
    owner = str(env.get("OWNER_QQ") or "")
    bot = str(env.get("BOT_QQ") or "")
    users = user_mod.load_users()
    groups = _load_groups()
    hist = DATA / "history"
    found: dict[tuple[str, str], dict] = {}

    def add(kind: str, key: str, name: str) -> None:
        if not key:
            return
        if kind == "group":
            avatar = f"https://p.qlogo.cn/gh/{key}/{key}/100"
        else:
            avatar = f"https://q1.qlogo.cn/g?b=qq&nk={key}&s=100"
        recs = _read_thread(_thread_path(kind, key))
        last = recs[-1] if recs else {}
        preview = (last.get("bot") or last.get("user") or "").replace("\n", " ")[:48]
        found[(kind, key)] = {
            "kind": kind, "key": key,
            "name": name or (f"群 {key}" if kind == "group" else key),
            "avatar": avatar, "count": len(recs),
            "ts": (last.get("ts") or ""),
            "preview": preview,
        }

    add("owner", owner, (users.get(owner) or {}).get("name") or "主人")
    for qq, u in users.items():
        if qq in (bot, owner):
            continue
        add("private", qq, u.get("name") or qq)
    for gid, conf in groups.items():
        # 关闭且没有历史记录的群不进聊天列表，避免留一个空壳
        if conf.get("enabled") or (DATA / "history" / f"-{gid}.jsonl").exists():
            add("group", str(gid), conf.get("name") or f"群 {gid}")
    if hist.is_dir():
        for p in hist.glob("*.jsonl"):
            stem = p.stem
            if stem.startswith("-"):
                gid = stem[1:]
                add("group", gid, (groups.get(gid) or {}).get("name") or f"群 {gid}")
            elif stem != owner:
                add("private", stem, (users.get(stem) or {}).get("name") or stem)

    items = list(found.values())
    items.sort(key=lambda x: x.get("ts") or "", reverse=True)
    own = next((x for x in items if x["kind"] == "owner"), None)
    if own:
        items.remove(own)
        items.insert(0, own)
    return {"items": items, "owner": owner, "bot": bot,
            "bot_avatar": f"https://q1.qlogo.cn/g?b=qq&nk={bot}&s=100"}


@app.get("/api/img")
def chat_media(p: str):
    """聊天记录里的图片 / 语音：路径相对 agent/data，不许跑出这个目录。"""
    rel = (p or "").replace("\\", "/").strip().lstrip("/")
    if not rel or any(part in ("..", "") for part in rel.split("/")):
        raise HTTPException(400, "路径不对")
    root = DATA.resolve()
    full = (root / rel).resolve()
    try:
        full.relative_to(root)
    except ValueError:
        raise HTTPException(400, "路径不对")
    if not full.is_file():
        raise HTTPException(404, "没有这个文件")
    return FileResponse(full)


@app.get("/api/other/messages")
def other_messages(kind: str, key: str, limit: int = 300):
    p = _thread_path(kind, key)
    recs = _read_thread(p)
    start = max(0, len(recs) - max(1, min(limit, 800)))
    items = [
        {"index": i, "ts": recs[i].get("ts", ""),
         "user": recs[i].get("user", ""), "bot": recs[i].get("bot", ""),
         # 图片和语音：老记录没有这几个字段，给空就行
         "uimg": recs[i].get("uimg") or [],
         "bimg": recs[i].get("bimg") or [],
         "voice": recs[i].get("voice") or ""}
        for i in range(start, len(recs))
    ]
    env = _read_env()
    bot = str(env.get("BOT_QQ") or "")
    avatar = (f"https://p.qlogo.cn/gh/{key}/{key}/100" if kind == "group"
              else f"https://q1.qlogo.cn/g?b=qq&nk={key}&s=100")
    return {"items": items, "total": len(recs), "thread_avatar": avatar,
            "bot_avatar": f"https://q1.qlogo.cn/g?b=qq&nk={bot}&s=100"}


@app.post("/api/other/delete")
def other_delete(body: OtherDeleteIn):
    p = _thread_path(body.kind, body.key)
    lines = p.read_text("utf-8").splitlines() if p.exists() else []
    if body.index < 0 or body.index >= len(lines):
        raise HTTPException(404, "这条已经不在了")
    rec = json.loads(lines[body.index])

    # 原文件先留个档，万一删错还能翻
    arc = DATA / "history" / "archive"
    arc.mkdir(parents=True, exist_ok=True)
    (arc / f"{p.stem}.{datetime.now():%Y%m%d-%H%M%S}.jsonl").write_text(
        "\n".join(lines) + "\n", "utf-8")

    rest = lines[:body.index] + lines[body.index + 1:]
    if rest:
        p.write_text("\n".join(rest) + "\n", "utf-8")
    else:
        p.unlink(missing_ok=True)

    if body.kind == "group":
        raw = rec.get("user", "")
        if "：" in raw:
            who, text = raw.split("：", 1)
        else:
            who, text = raw, raw
    else:
        prof = user_mod.get_user(body.key) or {}
        who = prof.get("name") or body.key
        text = rec.get("user", "")
    ep = f"{who}：{text}\n大肥鱼 Talk：{rec.get('bot', '')}"

    deleted = 0
    msg_deleted = 0
    try:
        con = sqlite3.connect(DATA / "memory.db", timeout=10)
        deleted = con.execute("DELETE FROM episodes WHERE text = ?", (ep,)).rowcount
        scope = "owner" if body.kind == "owner" else (
            "group" if body.kind == "group" else "friend")
        ts = rec.get("ts", "")
        if text:
            msg_deleted += con.execute(
                "DELETE FROM messages WHERE scope=? AND scope_id=? AND ts=? AND text=?"
                " AND direction='in'", (scope, body.key, ts, text)).rowcount
        if rec.get("bot"):
            msg_deleted += con.execute(
                "DELETE FROM messages WHERE scope=? AND scope_id=? AND ts=? AND text=?"
                " AND direction='out'", (scope, body.key, ts, rec.get("bot"))).rowcount
        con.commit()
        con.close()
        if deleted:
            mem.fts_rebuild()
    except Exception:  # noqa: BLE001
        pass
    return {"ok": True, "episode_deleted": deleted, "message_deleted": msg_deleted}


# ---------------------------------------------------------------- 用户

@app.get("/api/users")
def list_users():
    return {"users": user_mod.load_users()}


@app.post("/api/users")
def add_user(body: UserIn):
    qq = (body.qq or "").strip()
    if not qq.isdigit() or len(qq) < 5:
        raise HTTPException(400, "QQ 号必须是数字")
    profile = user_mod.upsert(qq, body.name, body.call, body.relation, body.note)
    return {"ok": True, "user": profile}


@app.delete("/api/users/{qq}")
def del_user(qq: str):
    if not user_mod.remove(qq):
        raise HTTPException(400, "不能删除主人，或这个人不在名单里")
    return {"ok": True}


@app.get("/api/friends")
def friends_list():
    users = user_mod.load_users()
    env = _read_env()
    owner = str(env.get("OWNER_QQ") or "")
    bot = str(env.get("BOT_QQ") or "")
    qq_friends: dict[str, dict] = {}
    online = _port_open(3000)
    if online:
        try:
            r = httpx.get("http://127.0.0.1:3000/get_friend_list", timeout=6)
            if r.status_code == 200:
                for f in (r.json().get("data") or []):
                    q = str(f.get("user_id") or "")
                    if q and q != bot:
                        qq_friends[q] = {
                            "nickname": (f.get("nickname") or "").strip(),
                            "remark": (f.get("remark") or "").strip(),
                        }
        except Exception:  # noqa: BLE001
            pass

    items = []
    for qq, u in users.items():
        if qq == bot:
            continue
        f = qq_friends.pop(qq, {})
        items.append({
            "qq": qq,
            "name": u.get("name") or f.get("remark") or f.get("nickname") or qq,
            "nickname": f.get("nickname") or "",
            "avatar": f"https://q1.qlogo.cn/g?b=qq&nk={qq}&s=100",
            "owner": bool(u.get("owner")),
            "whitelist": u.get("whitelist", True) is not False,
            "care": bool(u.get("care")),
            "proactive": bool(u.get("proactive")
                              if "proactive" in u else u.get("owner")),
            "auto_master": u.get("auto_master", True) is not False,
            "auto_draw": bool(u.get("owner") and u.get("auto_draw", True) is not False)
                         or bool(u.get("auto_draw")),
            "auto_voice": bool(u.get("owner") and u.get("auto_voice", True) is not False)
                          or bool(u.get("auto_voice")),
            "call": u.get("call") or "",
            "relation": u.get("relation") or "",
            "note": u.get("note") or "",
            "in_qq": bool(f),
        })
    for qq, f in qq_friends.items():
        items.append({
            "qq": qq,
            "name": f.get("remark") or f.get("nickname") or qq,
            "nickname": f.get("nickname") or "",
            "avatar": f"https://q1.qlogo.cn/g?b=qq&nk={qq}&s=100",
            "owner": qq == owner,
            "whitelist": False,
            "care": False,
            "proactive": qq == owner,
            "auto_master": True,
            "auto_draw": qq == owner,
            "auto_voice": qq == owner,
            "call": "",
            "relation": "",
            "note": "",
            "in_qq": True,
        })
    items.sort(key=lambda x: (not x["owner"], not x["whitelist"], x["name"]))
    return {"items": items, "online": online, "synced_at": datetime.now().strftime("%H:%M:%S")}


@app.post("/api/friends/{qq}/whitelist")
def friend_whitelist(qq: str, body: FriendFlagIn):
    users = user_mod.load_users()
    if qq not in users and not body.enabled:
        raise HTTPException(404, "这个人还不在名单里")
    if users.get(qq, {}).get("owner"):
        raise HTTPException(400, "主人不用改白名单")
    if body.enabled:
        if qq in users:
            user_mod.set_flags(qq, whitelist=True)
        else:
            user_mod.upsert(qq, body.name or qq, body.call or "你",
                            body.relation or "朋友", "")
    else:
        # 移出白名单 = 主动权限一起归零，别留着"人不能聊了、主动还挂着"
        user_mod.set_flags(qq, whitelist=False, proactive=False,
                           auto_draw=False, auto_voice=False)
    return {"ok": True}


@app.post("/api/friends/{qq}/care")
def friend_care(qq: str, body: FriendFlagIn):
    users = user_mod.load_users()
    if qq not in users:
        raise HTTPException(400, "先加入白名单，再设特别关心")
    user_mod.set_flags(qq, care=body.enabled)
    return {"ok": True}


class FriendAutoIn(BaseModel):
    proactive: bool | None = None
    auto_draw: bool | None = None
    auto_voice: bool | None = None
    auto_master: bool | None = None


@app.post("/api/friends/{qq}/auto")
def friend_auto(qq: str, body: FriendAutoIn):
    """一个人的「主动」四项一起改。

    总开关 = 三项全选 / 全不选：只传 auto_master 时，三项一起跟着变。
    auto_master 自己不单独存在，永远按三项推导，所以"总开关关着、某项还亮着"
    这种不一致不会再出现。
    """
    users = user_mod.load_users()
    rec = users.get(qq)
    if not rec:
        raise HTTPException(400, "先加入白名单，再开这个")
    if rec.get("whitelist", True) is False:
        raise HTTPException(400, "先开放聊天，再开这个")

    subs = ("proactive", "auto_draw", "auto_voice")
    patch: dict = {}
    only_master = body.auto_master is not None and all(
        getattr(body, k) is None for k in subs)
    if only_master:
        on = bool(body.auto_master)
        for k in subs:
            patch[k] = on
    else:
        for k in subs:
            v = getattr(body, k)
            if v is not None:
                patch[k] = bool(v)
    if patch:
        user_mod.set_flags(qq, **patch)

    final = user_mod.load_users().get(qq, {})
    flags = {
        "proactive": bool(final.get("proactive")
                          if "proactive" in final else final.get("owner")),
        "auto_draw": bool(final.get("auto_draw")),
        "auto_voice": bool(final.get("auto_voice")),
    }
    master = any(flags.values())
    if final.get("auto_master", True) is not master:
        user_mod.set_flags(qq, auto_master=master)
    return {"ok": True, "state": {**flags, "auto_master": master}}


@app.post("/api/friends/{qq}/autodraw")
def friend_autodraw(qq: str, body: FriendFlagIn):
    return _set_friend_auto(qq, "auto_draw", body.enabled)


@app.post("/api/friends/{qq}/autovoice")
def friend_autovoice(qq: str, body: FriendFlagIn):
    return _set_friend_auto(qq, "auto_voice", body.enabled)


def _set_friend_auto(qq: str, key: str, enabled: bool):
    """给某个人开/关主动画图、主动语音。

    跟主动消息一样，得先能聊天才有这一层；主人自己也可以关
    （他不想被自己的电脑主动递东西，那是他的事）。
    """
    users = user_mod.load_users()
    rec = users.get(qq)
    if not rec:
        raise HTTPException(400, "先加入白名单，再开这个")
    if rec.get("whitelist", True) is False:
        raise HTTPException(400, "先开放聊天，再开这个")
    user_mod.set_flags(qq, **{key: bool(enabled)})
    return {"ok": True}


@app.post("/api/friends/{qq}/call")
def friend_call(qq: str, body: FriendCallIn):
    users = user_mod.load_users()
    if qq not in users:
        raise HTTPException(404, "这个人还不在名单里")
    call = (body.call or "").strip()
    if len(call) > 120:
        raise HTTPException(400, "称谓太长了，最多 120 个字")
    user_mod.set_call(qq, call)
    return {"ok": True, "call": call}


@app.post("/api/friends/{qq}/proactive")
def friend_proactive(qq: str, body: FriendFlagIn):
    users = user_mod.load_users()
    rec = users.get(qq)
    if not rec:
        raise HTTPException(400, "先加入白名单，再设主动消息")
    if rec.get("owner"):
        raise HTTPException(400, "主人始终可以主动，不用单独开")
    if rec.get("whitelist", True) is False:
        raise HTTPException(400, "先开放聊天，再设主动消息")
    user_mod.set_flags(qq, proactive=body.enabled)
    return {"ok": True}


# ---------------------------------------------------------------- 群聊

class GroupIn(BaseModel):
    enabled: bool = True
    name: str = ""
    mode: str = "at"
    proactive: bool = False
    auto_draw: bool = False
    auto_voice: bool = False
    auto_master: bool = True


def _load_groups() -> dict:
    p = DATA / "groups.json"
    try:
        d = json.loads(p.read_text("utf-8"))
        return d if isinstance(d, dict) else {}
    except Exception:  # noqa: BLE001
        return {}


@app.get("/api/groups")
def list_groups():
    conf = _load_groups()
    available: list[dict] = []
    if _port_open(3000):
        try:
            r = httpx.get("http://127.0.0.1:3000/get_group_list",
                          params={"no_cache": True}, timeout=4)
            if r.status_code == 200:
                for g in (r.json().get("data") or []):
                    gid = str(g.get("group_id"))
                    available.append({
                        "group_id": gid,
                        "name": g.get("group_name") or "",
                        "member_count": g.get("member_count") or 0,
                        "max_member_count": g.get("max_member_count") or 0,
                        "avatar": f"https://p.qlogo.cn/gh/{gid}/{gid}/100",
                    })
        except Exception:  # noqa: BLE001
            pass
    return {"configured": conf, "available": available}


@app.post("/api/groups/{gid}")
def set_group(gid: str, body: GroupIn):
    gid = (gid or "").strip()
    if not gid.isdigit():
        raise HTTPException(400, "群号必须是数字")
    conf = _load_groups()
    old = conf.get(gid, {})
    conf[gid] = {
        "enabled": bool(body.enabled),
        "name": (body.name or old.get("name") or "").strip(),
        "mode": body.mode if body.mode in ("at", "all") else (old.get("mode") or "at"),
        "proactive": bool(body.proactive),
        "auto_draw": bool(body.auto_draw),
        "auto_voice": bool(body.auto_voice),
        # 总开关跟三项保持一致：有一个开着就是开
        "auto_master": bool(body.proactive or body.auto_draw or body.auto_voice),
    }
    (DATA / "groups.json").write_text(
        json.dumps(conf, ensure_ascii=False, indent=2), "utf-8")
    return {"ok": True, "groups": conf}


# ---------------------------------------------------------------- 主动行为的门槛

class AutoGateIn(BaseModel):
    idle_sec: int | None = None
    voice_vram_mb: int | None = None


def _auto_gate_state() -> dict:
    """主动画图/主动语音共用的那一道门槛。

    画图走本地 ComfyUI 时才等键鼠空闲；
    语音不看键鼠了，只看显卡已占多少（超过阈值就先不装本地语音模型）。
    """
    env = _read_env()
    try:
        idle = int(env.get("AUTO_DRAW_IDLE_SEC") or 180)
    except Exception:  # noqa: BLE001
        idle = 180
    try:
        vram = int(float(env.get("AUTO_VOICE_VRAM_MB") or 2000))
    except Exception:  # noqa: BLE001
        vram = 2000
    return {"idle_sec": idle, "voice_vram_mb": vram}


@app.get("/api/auto")
def get_auto_gate():
    return {"ok": True, **_auto_gate_state()}


@app.post("/api/auto")
def set_auto_gate(body: AutoGateIn):
    if body.idle_sec is not None:
        v = str(max(30, min(3600, int(body.idle_sec))))
        _set_env("AUTO_DRAW_IDLE_SEC", v)      # 只影响本地画图；语音不看键鼠
    if body.voice_vram_mb is not None:
        _set_env("AUTO_VOICE_VRAM_MB", str(max(500, min(16384, int(body.voice_vram_mb)))))
    return {"ok": True, **_auto_gate_state()}


# ---------------------------------------------------------------- 主动画图

class AutoDrawIn(BaseModel):
    enabled: bool | None = None
    vram_mb: int | None = None
    idle_sec: int | None = None


def _autodraw_state() -> dict:
    env = _read_env()
    raw = env.get("AUTO_DRAW_ENABLED")
    enabled = True if raw is None else str(raw).strip().lower() not in ("0", "false", "no")
    try:
        vram = int(env.get("AUTO_DRAW_VRAM_MB") or 2500)
    except Exception:  # noqa: BLE001
        vram = 2500
    try:
        idle = int(env.get("AUTO_DRAW_IDLE_SEC") or 180)
    except Exception:  # noqa: BLE001
        idle = 180
    return {"enabled": enabled, "vram_mb": vram, "idle_sec": idle}


@app.get("/api/autodraw")
def get_autodraw():
    return {"ok": True, **_autodraw_state()}


@app.post("/api/autodraw")
def set_autodraw(body: AutoDrawIn):
    if body.enabled is not None:
        _set_env("AUTO_DRAW_ENABLED", "1" if body.enabled else "0")
    if body.vram_mb is not None:
        _set_env("AUTO_DRAW_VRAM_MB", str(max(500, min(7000, int(body.vram_mb)))))
    if body.idle_sec is not None:
        _set_env("AUTO_DRAW_IDLE_SEC", str(max(30, min(1800, int(body.idle_sec)))))
    return {"ok": True, **_autodraw_state()}


# ---------------------------------------------------------------- 主动语音

AUTO_VOICE_FILE = DATA / "state" / "auto_voice.json"


class AutoVoiceIn(BaseModel):
    enabled: bool | None = None
    idle_sec: int | None = None
    vram_mb: int | None = None


def _autovoice_state() -> dict:
    """不 import bridge（那会把整个桥接拉起来），直接读配置和她的账本。

    语音不设每日条数：只记今天发了几条给面板看，门槛是"显卡上还有地方装"。
    """
    env = _read_env()
    try:
        vram = int(float(env.get("AUTO_VOICE_VRAM_MB") or 2000))
    except Exception:  # noqa: BLE001
        vram = 2000
    count = 0
    try:
        d = json.loads(AUTO_VOICE_FILE.read_text("utf-8"))
        if isinstance(d, dict) and d.get("day") == time.strftime("%Y-%m-%d"):
            count = int(d.get("count") or 0)
    except Exception:  # noqa: BLE001
        count = 0
    return {"enabled": (env.get("AUTO_VOICE_ENABLED") or "1").strip().lower()
                       not in ("0", "false", "no"),
            "vram_mb": vram, "count_today": count}


@app.get("/api/autovoice")
def get_autovoice():
    return {"ok": True, **_autovoice_state()}


@app.post("/api/autovoice")
def set_autovoice(body: AutoVoiceIn):
    if body.enabled is not None:
        _set_env("AUTO_VOICE_ENABLED", "1" if body.enabled else "0")
    if body.vram_mb is not None:
        _set_env("AUTO_VOICE_VRAM_MB", str(max(500, min(16384, int(body.vram_mb)))))
    return {"ok": True, **_autovoice_state()}


# ---------------------------------------------------------------- 相册

ALBUM_DIR = DATA / "album"
_IMG_EXTS = (".png", ".jpg", ".jpeg", ".gif", ".webp")


def _album_index() -> dict:
    """index.jsonl → {文件名: 记录}。只有最后一行为准（后来的覆盖前面的）。"""
    idx: dict = {}
    p = ALBUM_DIR / "index.jsonl"
    if not p.is_file():
        return idx
    try:
        for ln in p.read_text("utf-8").splitlines():
            ln = ln.strip()
            if not ln:
                continue
            try:
                r = json.loads(ln)
            except Exception:  # noqa: BLE001
                continue
            name = r.get("file")
            if name:
                idx[name] = r
    except Exception:  # noqa: BLE001
        pass
    return idx


def _album_names() -> tuple[dict, dict, dict]:
    """(名字→QQ, QQ→名字, 群号→群名)，给相册分类里的下拉用。"""
    name2qq: dict[str, int] = {}
    qq2name: dict[int, str] = {}
    try:
        for qq, u in (user_mod.load_users() or {}).items():
            nm = (u.get("name") or "").strip()
            if not nm:
                continue
            try:
                q = int(qq)
            except Exception:  # noqa: BLE001
                continue
            name2qq[nm] = q
            qq2name[q] = nm
    except Exception:  # noqa: BLE001
        pass
    gid2name: dict[int, str] = {}
    try:
        g = json.loads((DATA / "groups.json").read_text("utf-8"))
        for gid, cfg in (g or {}).items():
            gid2name[int(gid)] = (cfg.get("name") or f"群 {gid}")
    except Exception:  # noqa: BLE001
        pass
    return name2qq, qq2name, gid2name


def _album_owner() -> int:
    try:
        return int((_read_env().get("OWNER_QQ") or 0))
    except Exception:  # noqa: BLE001
        return 0


@app.get("/api/album")
def album_list(limit: int = 300, scope: str = "all", uid: int = 0, gid: int = 0):
    """相册：全部 / 用户（可指定某个用户）/ 大肥鱼（她画的）/ 群聊（可指定某个群）。

    分类靠 index.jsonl 里的 scope/uid/gid/kind：
      · kind=bot → 归到「大肥鱼」（她画的图）
      · scope=group → 群聊，靠 gid 细分
      · 其余 private → 用户，靠 uid 细分
    老记录没有这些字段，就按私聊处理，并从备注「X发来的照片」反查成 QQ。
    """
    scope = (scope or "all").strip().lower()
    idx = _album_index()
    name2qq, qq2name, gid2name = _album_names()
    owner = _album_owner()

    files = []
    if ALBUM_DIR.is_dir():
        files = [p for p in ALBUM_DIR.glob("*.*") if p.suffix.lower() in _IMG_EXTS]
        files.sort(key=lambda p: p.stat().st_mtime, reverse=True)

    people: dict[int, dict] = {}
    groups: dict[int, dict] = {}
    total_private = total_bot = total_group = 0
    items = []
    for p in files:
        rec = idx.get(p.name) or {}
        note = (rec.get("note") or "").strip()
        who = (rec.get("who") or "").strip()
        kind = (rec.get("kind") or "").strip().lower()
        sc = (rec.get("scope") or "").strip().lower()
        try:
            u = int(rec.get("uid") or 0)
        except Exception:  # noqa: BLE001
            u = 0
        try:
            g = int(rec.get("gid") or 0)
        except Exception:  # noqa: BLE001
            g = 0
        # 「大肥鱼」：kind=bot（她画的）；老数据里 note 以「她画的」开头也算
        is_bot = kind == "bot" or (not kind and note.startswith("她画的"))
        if not sc:                                  # 老记录：没分类 → 按备注猜
            sc = "private"
            if is_bot:
                pass                              # 保持 private，下面按 bot 分支归
            elif not who and "发来的照片" in note:
                who = note.split("发来的照片")[0].strip()
            if not u and who:
                u = name2qq.get(who, 0)

        if sc == "group" and not is_bot:
            total_group += 1
            key = g or 0
            rec_g = groups.setdefault(key, {"gid": key,
                                            "name": gid2name.get(key, f"群 {key}" if key else "未知群"),
                                            "count": 0})
            rec_g["count"] += 1
        elif is_bot:
            total_bot += 1
        else:
            total_private += 1
            key = u or 0
            rec_p = people.setdefault(key, {"uid": key,
                                            "name": qq2name.get(key) or who or ("未标注" if not key else str(key)),
                                            "count": 0})
            if not rec_p["count"] and who and rec_p["name"] in ("未标注", str(key)):
                rec_p["name"] = who
            rec_p["count"] += 1

        if scope == "user":
            if is_bot or sc != "private" or (uid and u != uid):
                continue
        elif scope == "bot":
            if not is_bot:
                continue
        elif scope == "group":
            if is_bot or sc != "group" or (gid and g != gid):
                continue
        if len(items) >= max(1, min(limit, 500)):
            continue
        items.append({
            "name": p.name,
            "kb": round(p.stat().st_size / 1024),
            "time": datetime.fromtimestamp(p.stat().st_mtime).strftime("%Y-%m-%d %H:%M"),
            "scope": ("bot" if is_bot else sc), "uid": u, "gid": g,
            "who": who or (gid2name.get(g) if sc == "group" else qq2name.get(u, "")),
            "note": note,
            "kind": "bot" if is_bot else "sent",
        })

    # 主人永远排在第一个，相册里一张都没有也让下拉能选到他
    if owner:
        people.setdefault(owner, {"uid": owner,
                                  "name": qq2name.get(owner) or "主人", "count": 0})
    plist = sorted(people.values(), key=lambda x: (0 if x["uid"] == owner else 1,
                                                   -x["count"], x["uid"]))
    glist = sorted(groups.values(), key=lambda x: (-x["count"], x["gid"]))
    return {"items": items, "count": len(items), "dir": str(ALBUM_DIR),
            "scope": scope, "uid": uid, "gid": gid,
            "total": total_private + total_bot + total_group,
            "total_private": total_private, "total_bot": total_bot, "total_group": total_group,
            "people": plist, "groups": glist}


@app.delete("/api/album/{name}")
def album_delete(name: str):
    if "/" in name or "\\" in name or name.startswith("."):
        raise HTTPException(400, "非法文件名")
    p = ALBUM_DIR / name
    if not p.is_file():
        raise HTTPException(404, "没有这张")
    try:
        p.unlink()
    except Exception as exc:  # noqa: BLE001
        raise HTTPException(500, f"删不掉：{exc}") from None
    return {"ok": True}


@app.get("/api/album/{name}")
def album_file(name: str):
    if "/" in name or "\\" in name or name.startswith("."):
        raise HTTPException(400, "非法文件名")
    p = ALBUM_DIR / name
    if not p.is_file():
        raise HTTPException(404, "没有这张")
    return FileResponse(p)


# ---------------------------------------------------------------- 打包 / 恢复

DEFAULT_BACKUP_DIR = DATA / "backups"


class BackupExportReq(BaseModel):
    target_dir: str = ""
    with_models: bool = False
    with_settings: bool = True
    with_keys: bool = True


class BackupImportReq(BaseModel):
    zip_path: str


@app.get("/api/backup/info")
def backup_info(dir: str = ""):
    d = Path(dir.strip()) if dir.strip() else DEFAULT_BACKUP_DIR
    pkgs = []
    try:
        if d.is_dir():
            pkgs = [
                {"name": p.name, "size_mb": round(p.stat().st_size / 1024 / 1024, 2),
                 "time": datetime.fromtimestamp(p.stat().st_mtime).strftime("%Y-%m-%d %H:%M")}
                for p in sorted(backup_mod.find_packages([d]), key=lambda x: x.stat().st_mtime, reverse=True)
            ]
    except OSError:
        pass
    # 设置项：能让面板上说清「带走了几项设置、几把密钥没带」
    pairs = backup_mod.read_env_pairs(backup_mod.env_path_of(AGENT))
    return {
        "default_dir": str(d),
        "packages": pkgs,
        "settings": sum(1 for k, _ in pairs if not backup_mod.is_secret(k)),
        "secrets": sum(1 for k, _ in pairs if backup_mod.is_secret(k)),
        "models_mb": backup_mod.models_size_mb(AGENT),
    }


@app.post("/api/backup/export")
def backup_export(req: BackupExportReq):
    target = Path(req.target_dir.strip()) if req.target_dir.strip() else DEFAULT_BACKUP_DIR
    try:
        info = backup_mod.export_package(AGENT, target, with_models=req.with_models,
                                         with_settings=req.with_settings,
                                         with_keys=req.with_keys)
    except Exception as exc:  # noqa: BLE001
        raise HTTPException(500, f"打包失败：{exc}") from None
    return {"ok": True, **info}


@app.post("/api/backup/import")
def backup_import(req: BackupImportReq):
    p = Path(req.zip_path.strip().strip('"'))
    if not p.is_file():
        raise HTTPException(400, "找不到这个文件")
    try:
        info = backup_mod.restore_package(p, AGENT)
    except Exception as exc:  # noqa: BLE001
        raise HTTPException(500, f"恢复失败：{exc}") from None
    return {"ok": True, "need_restart": True, **info}


@app.post("/api/backup/upload")
async def backup_upload(file: UploadFile = File(...)):
    name = Path(file.filename or "backup.zip").name
    if not name.lower().endswith(".zip"):
        raise HTTPException(400, "只接受 .zip")
    tmp = DATA / "backups"
    tmp.mkdir(parents=True, exist_ok=True)
    dest = tmp / name
    dest.write_bytes(await file.read())
    try:
        info = backup_mod.restore_package(dest, AGENT)
    except Exception as exc:  # noqa: BLE001
        raise HTTPException(500, f"恢复失败：{exc}") from None
    return {"ok": True, "need_restart": True, **info}


@app.post("/api/backup/reveal")
def backup_reveal(req: BackupImportReq):
    p = Path(req.zip_path.strip().strip('"'))
    folder = p if p.is_dir() else p.parent
    if not folder.exists():
        raise HTTPException(400, "这个文件夹不存在")
    try:
        os.startfile(str(folder))  # noqa: S606
    except Exception as exc:  # noqa: BLE001
        raise HTTPException(500, f"打不开：{exc}") from None
    return {"ok": True}


# ---------------------------------------------------------------- 人物

@app.get("/api/people")
def people_list():
    return {"items": mem.person_list()}


@app.get("/api/people/{pid}")
def person_detail(pid: int):
    d = mem.person_detail(pid)
    if not d:
        raise HTTPException(404, "没有这个人")
    return d


@app.get("/api/monologues")
def monologues(limit: int = 200, person_id: int | None = None):
    return {"items": mem.monologue_list(limit, person_id)}


@app.delete("/api/monologues/{mid}")
def monologue_delete(mid: int):
    mem.monologue_delete(mid)
    return {"ok": True}


# ---------------------------------------------------------------- 表情包

STICKERS = sticker_mod.STICKER_DIR


class StickerCatIn(BaseModel):
    label: str
    desc: str = ""
    keywords: str | list[str] | None = None


class StickerCatPatch(BaseModel):
    label: str | None = None
    desc: str | None = None
    keywords: str | list[str] | None = None


class StickerMoveIn(BaseModel):
    name: str
    cid: str
    to: str


def _sticker_cat(cid: str) -> dict:
    cats = sticker_mod.load()
    if cid not in cats:
        raise HTTPException(404, "没有这个分类")
    return cats[cid]


def _sticker_path(cid: str, name: str) -> Path:
    name = Path(name or "").name
    if not name or name.startswith("."):
        raise HTTPException(400, "非法文件名")
    if cid == "received":
        base = sticker_mod.RECEIVED_DIR
    else:
        _sticker_cat(cid)
        base = sticker_mod.STICKER_DIR / cid
    p = base / name
    if not p.is_file():
        raise HTTPException(404, "没有这张")
    return p


@app.get("/api/stickers")
def stickers_list():
    cats = sticker_mod.list_categories(with_files=True)
    for c in cats:
        c["files"] = sticker_mod.files(c["id"])
    return {
        "categories": cats,
        "unfiled": {
            "count": len(sticker_mod.unfiled_files()),
            "files": sticker_mod.unfiled_files(),
        },
    }


@app.post("/api/stickers/categories")
def sticker_category_add(body: StickerCatIn):
    label = (body.label or "").strip()
    if not label:
        raise HTTPException(400, "分类名不能为空")
    before = sticker_mod.load()
    cid = sticker_mod.create(label, body.desc or "", body.keywords, source="manual")
    if not cid:
        raise HTTPException(400, "分类太多或名字不合适，先合并一下旧分类")
    return {"ok": True, "id": cid, "existed": cid in before,
            "label": sticker_mod.load()[cid]["label"]}


@app.patch("/api/stickers/categories/{cid}")
def sticker_category_update(cid: str, body: StickerCatPatch):
    _sticker_cat(cid)
    ok = sticker_mod.update(cid, body.label, body.desc, body.keywords)
    if not ok:
        raise HTTPException(404, "没有这个分类")
    return {"ok": True, "category": sticker_mod.load()[cid]}


@app.delete("/api/stickers/categories/{cid}")
def sticker_category_delete(cid: str, move_to: str = ""):
    _sticker_cat(cid)
    ok, msg = sticker_mod.delete(cid, move_to)
    if not ok:
        raise HTTPException(400, msg)
    return {"ok": True, "message": msg}


@app.post("/api/stickers/upload/{cid}")
async def sticker_upload(cid: str, file: UploadFile = File(...)):
    _sticker_cat(cid)
    ext = Path(file.filename or "").suffix.lower()
    if ext not in (".png", ".jpg", ".jpeg", ".gif", ".webp"):
        raise HTTPException(400, "只支持 png / jpg / gif / webp")
    data = await file.read()
    if not data:
        raise HTTPException(400, "空文件")
    if len(data) > 5 * 1024 * 1024:
        raise HTTPException(400, "图片别超过 5MB")
    d = sticker_mod.STICKER_DIR / cid
    d.mkdir(parents=True, exist_ok=True)
    name = f"custom_{int(time.time() * 1000)}{ext}"
    (d / name).write_bytes(data)
    return {"ok": True, "cid": cid, "name": name}


@app.post("/api/stickers/move")
def sticker_move(body: StickerMoveIn):
    if not sticker_mod.move_file(body.cid, body.name, body.to):
        raise HTTPException(400, "移动失败，检查分类和文件")
    return {"ok": True}


def _bridge_loop():
    sys.path.insert(0, str(AGENT / "qq-bridge"))
    import bridge                                   # noqa: PLC0415
    loop = getattr(bridge, "LOOP", None)
    if loop is None or loop.is_closed():
        raise HTTPException(503, "她还没上线（桥接没起来），过几秒再试")
    return bridge, loop


@app.post("/api/stickers/distribute")
async def sticker_distribute():
    """手动把「未归类」分一遍（不等空闲）。"""
    bridge, loop = _bridge_loop()
    before = len(sticker_mod.unfiled_files())
    if not before:
        return {"ok": True, "moved": 0, "left": 0, "before": 0}
    fut = asyncio.run_coroutine_threadsafe(bridge.distribute_unfiled(force=True), loop)
    try:
        moved = await asyncio.wait_for(asyncio.wrap_future(fut), timeout=300)
    except asyncio.TimeoutError:
        raise HTTPException(504, "分到一半超时了，剩下的还在后台慢慢分")
    return {"ok": True, "moved": int(moved or 0),
            "left": len(sticker_mod.unfiled_files()), "before": before}


@app.post("/api/stickers/keywords")
async def sticker_keywords():
    """手动给关键词没配全的分类补一轮。"""
    bridge, loop = _bridge_loop()
    fut = asyncio.run_coroutine_threadsafe(bridge.backfill_keywords(8, force=True), loop)
    try:
        done = await asyncio.wait_for(asyncio.wrap_future(fut), timeout=300)
    except asyncio.TimeoutError:
        raise HTTPException(504, "补到一半超时了，剩下的后台继续")
    return {"ok": True, "filled": int(done or 0)}


@app.get("/api/stickers/file/{cid}/{name}")
def sticker_file(cid: str, name: str):
    p = _sticker_path(cid, name)
    try:
        data = p.read_bytes()
    except OSError as exc:
        raise HTTPException(500, f"读图失败：{exc}") from None
    mime = mimetypes.guess_type(p.name)[0] or "application/octet-stream"
    # 直接回字节：不让浏览器攥着本地文件句柄，否则移动/删除会报「另一个程序正在使用」
    return Response(content=data, media_type=mime,
                    headers={"Cache-Control": "no-store"})


@app.delete("/api/stickers/file/{cid}/{name}")
def sticker_delete(cid: str, name: str):
    p = _sticker_path(cid, name)
    try:
        p.unlink()
    except OSError as exc:
        raise HTTPException(400, f"删不掉：{exc}") from None
    return {"ok": True}


# ---------------------------------------------------------------- 头像

class AvatarUrlIn(BaseModel):
    url: str


def _apply_avatar(file_value: str) -> dict:
    try:
        r = httpx.post(
            "http://127.0.0.1:3000/set_qq_avatar",
            json={"file": file_value},
            timeout=60,
        )
        d = r.json()
    except Exception as exc:  # noqa: BLE001
        raise HTTPException(502, f"连不上 NapCat：{exc}")
    if d.get("retcode") != 0:
        raise HTTPException(500, d.get("message") or d.get("wording") or "设置失败")
    return {"ok": True}


@app.post("/api/avatar/url")
def avatar_url(body: AvatarUrlIn):
    return _apply_avatar((body.url or "").strip())


@app.post("/api/avatar/upload")
async def avatar_upload(file: UploadFile = File(...)):
    data = await file.read()
    if not data:
        raise HTTPException(400, "空文件")
    if len(data) > 5 * 1024 * 1024:
        raise HTTPException(400, "图片别超过 5MB")
    return _apply_avatar("base64://" + base64.b64encode(data).decode())


# ---------------------------------------------------------------- 好友申请

@app.get("/api/friend-requests")
def friend_requests():
    sys.path.insert(0, str(AGENT / "qq-bridge"))
    import bridge
    reqs = bridge.load_requests()
    items = [{"flag": f, **v} for f, v in reqs.items()]
    items.sort(key=lambda x: x.get("ts", ""), reverse=True)
    return {"requests": items}


@app.post("/api/friend-requests/{flag}/{action}")
async def friend_decide(flag: str, action: str):
    sys.path.insert(0, str(AGENT / "qq-bridge"))
    import bridge
    if action not in ("approve", "reject"):
        raise HTTPException(400, "action 只能是 approve 或 reject")
    msg = await bridge.decide_request_by_flag(flag, action == "approve")
    return {"ok": True, "message": msg}


# ---------------------------------------------------------------- 日记

@app.get("/api/diary")
def diary_list():
    d = DATA / "diary"
    d.mkdir(parents=True, exist_ok=True)
    items = []
    for p in sorted(d.glob("*.md"), reverse=True):
        txt = p.read_text("utf-8", errors="ignore")
        body = [ln for ln in txt.splitlines() if ln.strip() and not ln.startswith("#")]
        items.append({
            "date": p.stem,
            "size": p.stat().st_size,
            "preview": (body[0][:70] if body else ""),
        })
    return {"items": items}


@app.get("/api/diary/{date}")
def diary_get(date: str):
    if not re.fullmatch(r"\d{4}-\d{2}-\d{2}", date or ""):
        raise HTTPException(400, "日期格式不对")
    p = DATA / "diary" / f"{date}.md"
    if not p.exists():
        raise HTTPException(404, "没有这天的日记")
    return {"date": date, "content": p.read_text("utf-8")}


@app.post("/api/diary/write")
async def diary_write():
    try:
        sys.path.insert(0, str(AGENT / "qq-bridge"))
        import bridge
        content = await bridge.write_diary(force=True)
        return {"ok": bool(content), "content": content}
    except Exception as exc:  # noqa: BLE001
        raise HTTPException(500, str(exc))


@app.get("/api/health")
def health():
    return {"ok": True, "mem": str(MEM), "model": mem._model_name or "(lazy)"}


# ---------------------------------------------------------------- 日程本

class ScheduleIn(BaseModel):
    date: str
    time: str = ""
    text: str
    by: str = "owner"


class SchedulePatch(BaseModel):
    date: str | None = None
    time: str | None = None
    text: str | None = None
    done: bool | None = None


def _state_json(path: Path) -> dict:
    try:
        d = json.loads(path.read_text("utf-8"))
        return d if isinstance(d, dict) else {}
    except Exception:  # noqa: BLE001
        return {}


def _her_routines() -> list[dict]:
    """她的日常：写日记、刷热榜这类她每天自己会做的事，直接混进日程本里她的安排。

    以后她多了新的日常行为，往这里 add 一条，日程上就会同步出现 —— 参数全部现读，
    她在面板改了写日记时间/热榜次数，这里马上跟着变。
    `time` 是时间段（19:30-21:00）；没有固定时段的给空串，前端显示「全天」。
    """
    try:
        conf = selfconf.values()
    except Exception:  # noqa: BLE001
        conf = {}

    def num(key: str, dft: int = 0) -> int:
        try:
            return int(conf.get(key, dft))
        except (TypeError, ValueError):
            return dft

    def span(h1: int, h2: int) -> str:
        h1 = max(0, min(23, h1))
        h2 = max(0, min(23, h2))
        return f"{h1:02d}:00" if h1 == h2 else f"{h1:02d}:00-{h2:02d}:00"

    today = datetime.now().date().isoformat()
    out: list[dict] = []

    def add(key: str, label: str, when: str = "", now: str = "", time: str = "") -> None:
        out.append({"key": key, "label": label, "time": time, "when": when,
                    "today": now, "by": "her"})

    dh = max(0, min(23, num("diary_hour", 22)))
    written = (DATA / "diary" / f"{today}.md").exists()
    add("diary", "写日记", "写完随手记", "今天写过了" if written else "", span(dh, dh + 1))
    add("insight", "想明白的事", "0~3 条", "", span(dh, dh + 1))

    dcap = num("douyin_max_per_day", 2)
    if dcap > 0:
        st = _state_json(DATA / "state" / "douyin.state")
        c = int(st.get("count") or 0) if st.get("day") == today else 0
        add("douyin", "刷抖音热榜", f"最多 {dcap} 次",
            f"今天 {min(c, dcap)}/{dcap}" if c else "", span(10, 23))
    else:
        add("douyin", "刷抖音热榜", "关着（她设成了 0 次）")

    st = _state_json(DATA / "state" / "browse.state")
    bc = int(st.get("count") or 0) if st.get("day") == today else 0
    add("browse", "自己上网看看", "每天最多 4 次",
        f"今天 {min(bc, 4)}/4" if bc else "", span(9, 22))

    pcap = num("proactive_max_per_day", 6)
    ps = max(0, min(23, num("proactive_start_hour", 8)))
    pe = max(0, min(23, num("proactive_end_hour", 23)))
    if pcap > 0:
        add("proactive", "主动找你说话", f"每天最多 {pcap} 条", "", span(ps, pe))
    else:
        add("proactive", "主动找你说话", "关着（她设成了 0 条）")

    mcap = num("monologue_max_per_day", 0)
    st = _state_json(DATA / "state" / "monologue.json")
    mc = int(st.get("count") or 0) if st.get("date") == today else 0
    add("monologue", "写心里话", "不限条数" if mcap <= 0 else f"每天最多 {mcap} 条",
        f"今天 {mc} 条" if mc else "")

    acap = num("auto_draw_max_per_day", 8)
    if acap > 0:
        st = _state_json(DATA / "state" / "auto_draw.json")
        dc = int(st.get("count") or 0) if st.get("day") == today else 0
        add("draw", "自己画一张",
            f"每天最多 {acap} 张 · 隔 {num('auto_draw_gap_min', 30)} 分钟",
            f"今天 {min(dc, acap)}/{acap}" if dc else "")
    else:
        add("draw", "自己画一张", "关着（她设成了 0 张）")

    add("social", "换签名 / 发说说", "三天保底一次")
    add("memory", "整理记忆", "每天一次", "", span(9, 10))
    return out


@app.get("/api/schedule")
def schedule_list(start: str = "", end: str = ""):
    items = mind.list_schedule(start, end)
    return {
        "items": items,
        "days": mind.schedule_days(start, end),
        "today": datetime.now().date().isoformat(),
        "count": len(items),
        "routines": _her_routines(),
    }


@app.post("/api/schedule")
def schedule_add(body: ScheduleIn):
    rec = mind.add_schedule(body.date, body.text, body.time, body.by)
    if not rec:
        raise HTTPException(400, "日期或内容没写对")
    return {"ok": True, "item": rec, "days": mind.schedule_days()}


@app.patch("/api/schedule/{sid}")
def schedule_update(sid: int, body: SchedulePatch):
    rec = mind.update_schedule(sid, body.date or "", body.text or "", body.time, body.done)
    if not rec:
        raise HTTPException(404, "没有这条日程")
    return {"ok": True, "item": rec, "days": mind.schedule_days()}


@app.delete("/api/schedule/{sid}")
def schedule_delete(sid: int):
    if not mind.delete_schedule(sid):
        raise HTTPException(404, "没有这条日程")
    return {"ok": True, "days": mind.schedule_days()}

