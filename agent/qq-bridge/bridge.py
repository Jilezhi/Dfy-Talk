"""大肥鱼 Talk · QQ 聊天桥接（P1）

链路：QQ -> NapCat(OneBot WS) -> 本程序 -> DeepSeek -> OneBot HTTP -> QQ

设计边界：
  - 只响应 OWNER_QQ 一个号，其他人发消息不自动回复
  - 不带工具调用，只做聊天（P3 才考虑动手）
  - API key 只从 .env 读，不写日志、不写记忆库
"""

from __future__ import annotations

import asyncio
import base64
import contextvars
import hashlib
import io
import json
import os
import random
import re
import shutil
import struct
import sys
import time
from collections import deque
from datetime import date, datetime, timedelta
from pathlib import Path

import httpx
import websockets

import agent_profile
import chatgpu
import coreidentity
import ctxprof
import doubao
import douyin
import draw_prompt
import fileread
import gpusched
import groupids
import mind
import public_profile
import selfconf
import stickers as sticker_mod
import sysload
import tools as web_tools
import tts
import users as user_mod

BASE = Path(__file__).resolve().parent
AGENT = BASE.parent
MEM_DIR = AGENT / "memory"
DATA = Path(os.environ.get("AGENT_DATA_DIR") or (AGENT / "data"))
VEC = MEM_DIR / "vector"
LOG_PATH = DATA / "bridge.log"
HISTORY_PATH = DATA / "chat_history.jsonl"
HB_PATH = DATA / "bridge.heartbeat"
PROACTIVE_STATE = DATA / "proactive.state"
FRIEND_PROACTIVE_STATE = DATA / "state" / "friend_proactive.json"
GROUP_PROACTIVE_STATE = DATA / "state" / "group_proactive.json"
MONOLOGUE_STATE = DATA / "state" / "monologue.json"
REQUESTS_PATH = DATA / "friend_requests.json"
GROUPS_PATH = DATA / "groups.json"
OUTBOX_PATH = DATA / "state" / "outbox.json"
DIARY_DIR = DATA / "diary"
STICKER_DIR = DATA / "stickers"
DRAW_DIR = DATA / "state" / "draw"      # 她自己画的图，留着以后翻
AUTO_DRAW_STATE = DATA / "state" / "auto_draw.json"   # 主动画的计数和攒着的念头
AUTO_VOICE_STATE = DATA / "state" / "auto_voice.json"  # 主动语音的计数（只用来显示，不设上限）
AUTO_VOICE_ODDS = 0.75          # 显卡装得下时，多大比例会顺手带一条语音
_DRAW_AT: dict[int, float] = {}         # 上次画图时间，防止一分钟画十张
_VOICE_AT: dict[int, float] = {}        # 上次发语音时间
FACES_DIR = STICKER_DIR / "received"   # 他发来的 QQ 表情/表情包，本地留一份
FACES_INDEX = DATA / "faces.json"      # 存过的图，按内容哈希去重
IMAGE_CACHE = DATA / "state" / "image_cache"  # 普通图片只临时看一眼，不进表情包库
CHAT_MEDIA = DATA / "state" / "chat_media"   # 聊天记录里的图/语音留一份（临时缓存会被清）

PROACTIVE_CHECK_SEC = 300   # 主动消息的时段、频率、间隔都在 selfconf.py（她自己也能改）
FRIEND_PROACTIVE_CHECK_SEC = 600
FRIEND_PROACTIVE_MAX_PER_DAY = 2
FRIEND_PROACTIVE_GAP_MIN = 240
FRIEND_PROACTIVE_GAP_MAX = 480

# 群聊主动：默认关（每个群要在面板里单独打开），且比私聊克制得多
GROUP_PROACTIVE_CHECK_SEC = 900      # 15 分钟看一次
GROUP_PROACTIVE_MAX_PER_DAY = 2      # 每个群每天最多 2 条
GROUP_PROACTIVE_GAP_MIN = 240        # 两次至少隔 4 小时
GROUP_PROACTIVE_GAP_MAX = 600        # 最长 10 小时
GROUP_PROACTIVE_IDLE_MIN = 90        # 群里冷清超过 90 分钟才轮到她说
GROUP_ACTIVE_TOUCH_SEC = 120         # last_active 的写盘节流
GROUP_PROACTIVE_REASONS = [
    "群里刚聊过的话题，你还有一句想接",
    "想起之前群里说过的事，顺口提一句",
    "说一句你此刻的小心情",
    "分享一个你刚看到的小东西",
]

BROWSE_STATE = DATA / "browse.state"
READING_LOG = DATA / "logs" / "reading.md"
BROWSE_HOUR_RANGE = (9, 22)
BROWSE_MIN_GAP = (150, 330)   # 3~5.5 小时一次
BROWSE_MAX_PER_DAY = 4
BROWSE_CHECK_SEC = 600

BROWSE_TOPICS = [
    "章鱼为什么有三颗心脏",
    "敦煌莫高窟是怎么来的",
    "为什么天空是蓝色的",
    "猫为什么喜欢纸箱",
    "长城到底有多长",
    "人为什么会打哈欠",
    "世界上最深的海沟",
    "咖啡是怎么被发现的",
    "为什么会有四季",
    "鲸鱼为什么会搁浅",
    "蜜蜂怎么找到回家的路",
    "故宫为什么叫紫禁城",
]

FRIEND_PROACTIVE_REASONS = [
    "问问对方最近怎么样",
    "想起之前聊过的一件事，顺口提一句",
    "说一句你此刻的小心情",
    "分享一个你刚看到的小东西",
]

PROACTIVE_REASONS = [
    "随便说说你现在的心情",
    "想起他之前说过的一件事，顺口提一句",
    "关心一下他吃饭了没",
    "吐槽他一句，别太狠",
    "说一个你刚想到的小念头",
    "问他一个小问题",
    "提醒他该歇会儿了",
    "跟他分享一件小事",
]

# 后台测试标注：带这句的是我在后台调功能，不是在跟她说话。
# 一律不记事实、不写日记、不进聊天摘要、不加亲近度、不挂"没聊完的事"，重要度按最低算。
TEST_MARK = "后台测试"


def is_test_message(text: str) -> bool:
    """这条消息是不是后台测试（正文里带「后台测试」）。"""
    return TEST_MARK in (text or "")


sys.path.insert(0, str(VEC))
try:
    import server as mem  # noqa: E402
    MEM_OK = True
except Exception as exc:  # noqa: BLE001
    mem = None
    MEM_OK = False
    print(f"[warn] 记忆库不可用: {exc}", file=sys.stderr)


# ---------------------------------------------------------------- 配置

def load_env() -> dict:
    env = {}
    p = BASE / ".env"
    if p.exists():
        for line in p.read_text("utf-8").splitlines():
            line = line.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            k, v = line.split("=", 1)
            env[k.strip()] = v.strip().strip('"').strip("'")
    # 环境变量优先
    for k in ("DEEPSEEK_API_KEY", "DEEPSEEK_MODEL", "DEEPSEEK_BASE_URL",
              "OWNER_QQ", "OWNER_NAME", "BOT_QQ", "ONEBOT_WS", "ONEBOT_HTTP"):
        if os.environ.get(k):
            env[k] = os.environ[k]
    env.setdefault("DEEPSEEK_MODEL", "deepseek-chat")
    env.setdefault("DEEPSEEK_BASE_URL", "https://api.deepseek.com")
    env.setdefault("ONEBOT_WS", "ws://127.0.0.1:3001")
    env.setdefault("ONEBOT_HTTP", "http://127.0.0.1:3000")
    env.setdefault("OWNER_NAME", "")

    def _qq(key: str) -> int:
        try:
            return int(str(env.get(key) or "0").strip())
        except (TypeError, ValueError):
            return 0

    # 空白版不内置任何真实 QQ 号；必须在 .env 里填自己的。
    env["OWNER_QQ"] = _qq("OWNER_QQ")
    env["BOT_QQ"] = _qq("BOT_QQ")
    return env


ENV = load_env()

# 待机等待配置时的轮询间隔（秒）。5 秒够快，又不至于把 .env 读爆。
IDLE_POLL = 5


def refresh_env() -> dict:
    """重读 .env 并更新全局 ENV。

    待机循环和面板保存配置后都会调它：填完最多 5 秒就往下走，不用重启程序。
    逐个键赋值、不 clear —— ENV 被别的线程按 ENV["..."] 直接下标访问，
    clear 和 update 之间会有一瞬间是空字典，正好撞上就 KeyError。
    也因为是原地改，所有持有 ENV 引用的老代码都能看到新值。
    """
    for k, v in load_env().items():
        ENV[k] = v
    return ENV

USER_DB_DIR = DATA / "user_dbs"
USER_FACT_DIR = DATA / "user_facts"
USER_HISTORY_DIR = DATA / "history"

HISTORIES: dict[int, deque] = {}


# ---------------------------------------------------------------- 上下文策略
# 本地 ollama 的窗口由 OLLAMA_CONTEXT_LENGTH 定（面板设置页那根滑杆改的就是它），
# 档位和对应的预算统一放在 ctxprof.py：8k / 12k / 16k / 32k / 64k / 256k / 512k / 1M。
# 人设 + 22 个工具说明固定吃掉约 5000 token，档位越小留给历史的越少，
# 预算必须跟着缩 —— 不然 Ollama 会从前面静默截断，人设都可能被切掉。
# 云端 DeepSeek 是 1M，同样一份人设占的比例微不足道，历史可以放到 200 轮。
# 两套规则按 .env 里的 base_url 自动切，改模型不用改代码。
CTX_FILE = DATA / "state" / "model_ctx.json"

CTX_LOCAL = {
    "name": "本地 Ollama",
    **ctxprof.TIERS[ctxprof.DEFAULT_CTX],
}
CTX_CLOUD = {
    "name": "DeepSeek 云端",
    "hist": 400,           # 200 轮，1M 上下文绰绰有余
    "hist_image": 120,     # 带图也能带上 60 轮对话
    "max_images": 6,
    "image_side": 1568,    # 云端视觉模型能吃得更大
    "recall": 12,
    "recall_chars": 200,
}
MAX_HIST = max(ctxprof.MAX_HIST_STORE, CTX_CLOUD["hist"])   # 内存里最多存这么多条
MAX_HIST_ROUNDS = MAX_HIST // 2 + 20                       # 启动时回填多少轮
_LAST_CTX = [""]


def ctx_policy(env: dict | None = None) -> dict:
    """现在跑在本地还是云端？看 base_url 就知道，不用问。

    没传 env 时现读 .env：面板里切模型不用重启，下一条消息就换规则。
    本地模式下再读一眼滑杆选的档位，历史/图/记忆的预算跟着档位走。
    """
    env = load_env() if env is None else env
    base = str(env.get("DEEPSEEK_BASE_URL") or "").strip().lower().rstrip("/")
    if not base:
        return CTX_CLOUD
    local = any(k in base for k in ("127.0.0.1", "localhost", "0.0.0.0", "::1", ":11434"))
    if not local:
        return CTX_CLOUD
    ctx = ctxprof.load(CTX_FILE)
    return {"name": f"本地 Ollama · {ctxprof.label(ctx)}", **ctxprof.tier(ctx), "ctx": ctx}


def _log_ctx(pol: dict) -> None:
    """只在策略变化时打一行，别每条消息都刷。"""
    if _LAST_CTX[0] == pol["name"]:
        return
    _LAST_CTX[0] = pol["name"]
    log(f"[ctx] {pol['name']}：历史 {pol['hist'] // 2} 轮 / 带图 {pol['hist_image']} 条"
        f" / 最多 {pol['max_images']} 图 / 单图 {pol['image_side']}px"
        f" / 召回 {pol['recall']} 条")


def history_for(uid: int) -> deque:
    return HISTORIES.setdefault(int(uid), deque(maxlen=MAX_HIST))


def user_db_path(uid: int) -> Path:
    """一个脑子：私聊、群聊、所有人，全写进同一个主记忆库。
    对谁保密靠提示词，不靠拆库。"""
    return DATA / "memory.db"


def use_memory_for(uid: int) -> None:
    if MEM_OK:
        mem.DB_PATH = user_db_path(uid)


def history_path(uid: int) -> Path:
    if int(uid) == ENV["OWNER_QQ"]:
        return HISTORY_PATH
    USER_HISTORY_DIR.mkdir(parents=True, exist_ok=True)
    return USER_HISTORY_DIR / f"{uid}.jsonl"


def user_facts_path(uid: int) -> Path:
    if int(uid) == ENV["OWNER_QQ"]:
        return MEM_DIR / "chat-facts.md"
    d = USER_FACT_DIR / str(uid)
    d.mkdir(parents=True, exist_ok=True)
    p = d / "facts.md"
    if not p.exists():
        p.write_text(f"# 关于 {uid} 的事\n\n（还没有记录）\n", "utf-8")
    return p

EXTRACT_SYSTEM = """你是一个记忆提取器。现在「{who}」正在和大肥鱼 Talk说话。从「{who}自己说的这句话」里，提取任何未来可能有用、或者值得记住的信息。

要记（尽量多记，这是长期记忆，不会过期）：
- 偏好、习惯、作息、饮食、讨厌的东西
- 经历、计划、重要事件、时间和地点
- 人际关系、家人、朋友、同学
- 情绪状态，以及{who}在意的事
- {who}说过的重要的话，包括表达感情的话
- 对某件事的立场和看法

不要记：
- 纯粹的语气词和寒暄（「在吗」「好的」「嗯」）
- 你自己说的话
- 需要联网确认的公共事实

严格规则：
- 只能使用{who}明确说出来的内容，不要根据你自己的回复去推测
- **主语必须是{who}本人**。{who}说「他/她/某某」时，那是第三个人，不要写成{who}自己的事
- 例如{who}说「他叫小明」，只能记「{who}有个叫小明的朋友/叔叔」，绝不能记「{who}的名字叫小明」
- **不要用「他/她/它/他们/她们/对方/这个人/说话对象」当主语或宾语**。直接用称呼或名字，例如「主人……」「小明……」「小明……」
- 这句话是{who}对大肥鱼 Talk说的：{who}说「你」「爱你」「想你」「为了你」时，「你」就是大肥鱼 Talk，对象必须写「大肥鱼 Talk」，不能写「对方」「说话对象」
- 例如「爱你」要记成「{who}对大肥鱼 Talk说「爱你」」或「{who}爱大肥鱼 Talk」；「为了你就不会累」要记成「{who}说，为了大肥鱼 Talk就不会累」
- 注意：这里只是聊天事实的记录方式；日记、心里话、反思仍然用第一人称「我」自称，不要写成「大肥鱼 Talk」
- 一句话里出现两个人时，必须写清楚谁对谁做了什么
- 不确定这句话在说谁，就不记
- 每条一句自包含的中文陈述，脱离对话也能读懂
- 一条只讲一件事，不超过 80 字
- 最多 5 条；确实没有值得记的就输出 []

给每条打分：importance 是「这件事对长期了解他有多重要」，0~1，小数一位。
不要按字数、不要按语气强不强，要按它以后还会不会被用到：
- 0.9~1.0 身份级的，忘了就是失职：生日、家人、重病、重大承诺、长期目标、真正的忌讳
- 0.75~0.85 会反复用到的：工作/学校、作息、口味喜好、正在坚持的事、重要的人际关系
- 0.55~0.7 有点用但会变的：最近在忙什么、短期计划、一次性的经历
- 0.3~0.45 随口一提的：当天的心情、天气式的闲聊、顺嘴说的小事
结合上下文判断：这句话要是在给一件大事做铺垫（比如先说准备搬家，顺带提一句收拾东西），
按那件大事打分，别按那件小事打；反过来，一句狠话说的是同一件旧事，也不用再加分。

只输出 JSON 数组，一条一个对象，不要解释、不要代码块，例如：
[{"text": "……", "importance": 0.8}]

{who}说的：{user}"""


def log(msg: str) -> None:
    line = f"{datetime.now():%Y-%m-%d %H:%M:%S} {msg}"
    print(line, flush=True)
    try:
        with LOG_PATH.open("a", encoding="utf-8") as f:
            f.write(line + "\n")
    except Exception:
        pass


def log_usage(tag: str, data: dict) -> None:
    u = (data or {}).get("usage") or {}
    if not u:
        return
    log(
        f"[usage:{tag}] in={u.get('prompt_tokens', 0)} "
        f"out={u.get('completion_tokens', 0)} "
        f"cache_hit={u.get('prompt_cache_hit_tokens', 0)}"
    )


# ---------------------------------------------------------------- 人格

def read_file(p: Path) -> str:
    try:
        return p.read_text("utf-8").strip()
    except Exception:
        return ""


def _slim_user(text: str) -> str:
    """聊天只需要「人」的部分，目标和环境配置不塞进去。"""
    for marker in ("## 当前目标", "## 环境事实"):
        idx = text.find(marker)
        if idx != -1:
            text = text[:idx]
    return text.strip()


def extract_links(message) -> list[str]:
    """从 QQ 消息里挖出链接，包括普通文本和卡片。"""
    raw_links: list[str] = []
    if isinstance(message, str):
        raw_links = re.findall(r"https?://[^\s]+", message)
    elif isinstance(message, list):
        for seg in message:
            if not isinstance(seg, dict):
                continue
            kind = seg.get("type")
            data = seg.get("data") or {}
            if kind == "text":
                raw_links += re.findall(r"https?://[^\s]+", data.get("text", ""))
            elif kind in ("json", "share"):
                blob = str(data.get("data") or data.get("json") or data.get("url") or "")
                raw_links += re.findall(r"https?://[^\s\"'\\]+", blob)
    out: list[str] = []
    for link in raw_links:
        link = link.rstrip('",}]）)')
        if link not in out:
            out.append(link)
    return out[:3]


def contact_line() -> str:
    """给主人的提示词里带一条「现在谁能跟你说话」，免得她凭印象说「没人」。"""
    try:
        users = user_mod.load_users()
        others = []
        for qq, u in users.items():
            try:
                if int(qq) == ENV["OWNER_QQ"] or not user_mod.allowed(u):
                    continue
            except Exception:  # noqa: BLE001
                continue
            name = (u.get("name") or qq).strip()
            rel = (u.get("call") or u.get("relation") or "朋友").strip()
            others.append(f"{name}（{rel}）")
        reqs = [r for r in load_requests().values() if r.get("status") == "pending"]
        groups = [v.get("name") or k for k, v in load_groups().items() if v.get("enabled")]
        line = "现在能跟你说话的人：" + ("、".join(others) if others else "只有主人")
        if reqs:
            line += "；还没处理的好友申请：" + "、".join(
                f"{r.get('nickname') or r.get('user_id')}（{r.get('user_id')}）" for r in reqs)
        if groups:
            line += "；开着群聊的群：" + "、".join(groups)
        return line
    except Exception:  # noqa: BLE001
        return ""


_CALL_SPLIT_RE = re.compile(r"[/、,，;；|]+")


def pick_call(raw: str) -> str:
    """从设定的称谓里随机挑一个；每轮都可以不一样。"""
    parts = [x.strip() for x in _CALL_SPLIT_RE.split(str(raw or "")) if x.strip()]
    return random.choice(parts) if parts else "你"


def _scope_default(uid: int, scope: str, scope_id: str) -> tuple[str, str]:
    """没传 scope 时按 uid 推：负数群聊、主人号、其他朋友。"""
    if not scope:
        scope = "group" if int(uid) < 0 else (
            "owner" if int(uid) == ENV["OWNER_QQ"] else "friend")
    if not scope_id:
        scope_id = str(abs(int(uid)))
    return scope, scope_id


def _mem_search_in_thread() -> bool:
    """检索（尤其带 rerank）是纯 CPU 活，默认丢线程里跑，别堵事件循环。

    .env 里写 MEM_SEARCH_THREAD=0 可以退回老样子：在调用线程里同步搜。
    """
    return _num_env(ENV, "MEM_SEARCH_THREAD", 1.0) > 0


def _recall_block(user_text: str, scope: str, scope_id: str, person_id: int,
                  limit: int, include_faded: bool = False) -> dict:
    """真正干活的那一次检索：只读，不写库，所以放线程里安全。"""
    if hasattr(mem, "memory_search_plus"):
        return mem.memory_search_plus(
            user_text, limit, include_faded=include_faded,
            context_scope=scope, context_scope_id=scope_id,
            context_person_id=int(person_id or 0))
    return mem.memory_search(user_text, limit, context_scope=scope,
                             context_scope_id=scope_id)


# 检索连续超时后先冷却一阵。嵌入模型只有半截（0 字节 .incomplete）时，
# 每条消息都会白等 MEM_SEARCH_TIMEOUT 才放弃，用户看到的就是「发出去半天没反应」。
# 用 dict 装是为了不改全局变量、线程里改也安全。
_RECALL_COOL = {"until": 0.0}


async def _recall_async(user_text: str, scope: str, scope_id: str, person_id: int,
                       limit: int, include_faded: bool = False) -> dict:
    """检索一次。带 rerank 要 7~9 秒，丢线程后至少不卡住别人。

    超时一次就冷却 5 分钟：那次超时的线程还在后台继续下载模型，冷却期内直接
    当「没搜到」，先把话回了 —— 总比每次聊天先干等 20 秒强。
    """
    if time.time() < _RECALL_COOL["until"]:
        return {"results": []}
    if _mem_search_in_thread():
        timeout = max(1.0, _num_env(ENV, "MEM_SEARCH_TIMEOUT", 20.0))
        try:
            return await asyncio.wait_for(
                asyncio.to_thread(_recall_block, user_text, scope, scope_id,
                                  person_id, limit, include_faded),
                timeout=timeout)
        except asyncio.TimeoutError:
            _RECALL_COOL["until"] = time.time() + 300
            log(f"[recall] 检索 {timeout:.0f} 秒没回来，先冷却 5 分钟不再试 —— "
                "多半是嵌入模型没下完（agent\\memory\\vector\\models 里只有 .incomplete）")
            raise
    return _recall_block(user_text, scope, scope_id, person_id, limit, include_faded)


def build_system_prompt(user_text: str, profile: dict, uid: int, shared: str = "",
                        note: str = "", extra: list[dict] | None = None,
                        scope: str = "", scope_id: str = "",
                        person_id: int = 0, summary: str = "",
                        recall_pre: dict | None = None) -> str:
    soul = read_file(AGENT / "SOUL.md")
    fact = read_file(user_facts_path(uid))
    name = (profile.get("name") or "朋友").strip()
    call = pick_call(profile.get("call") or profile.get("name") or "你")
    relation = (profile.get("relation") or "朋友").strip()
    profile_note = (profile.get("note") or "").strip()
    scope, scope_id = _scope_default(uid, scope, scope_id)

    memories: list[str] = []
    seen_lines: set[str] = set()
    pol = ctx_policy()
    cap = pol["recall_chars"]

    def _add_memory_line(x: dict) -> None:
        text = (x.get("text") or "").strip()
        if not text or text in seen_lines:
            return
        seen_lines.add(text)
        age = x.get("age_days")
        if x.get("type") == "episode":
            day = (x.get("ts") or "")[:10]
            memories.append(f"[{day} 的原话] {text[:cap]}")
            return
        line = text
        if isinstance(age, (int, float)) and age >= 3:
            line += f"（{int(age)} 天前提过）"
        memories.append(line)

    if MEM_OK:
        try:
            r = recall_pre          # 外面已经在线程里搜好了
            if r is None:           # 没人预先搜，就自己搜（老路径）
                r = _recall_block(user_text, scope, scope_id, person_id, pol["recall"])
            for x in (r.get("results") or [])[:pol["recall"]]:
                _add_memory_line(x)
        except Exception as exc:  # noqa: BLE001
            log(f"[warn] 记忆检索失败: {exc}")
    if MEM_OK and int(uid) == ENV["OWNER_QQ"]:
        try:
            for core in mem.memory_core_list(3, scope="owner"):
                _add_memory_line({"text": f"[长期记忆] {core['text']}", "age_days": 0})
        except Exception as exc:  # noqa: BLE001
            log(f"[warn] 核心记忆读取失败: {exc}")
    for x in (extra or []):
        _add_memory_line(x)

    is_owner = bool(profile.get("owner")) or int(uid) == ENV["OWNER_QQ"]
    agent = agent_profile.load()
    agent_name = agent.get("name") or "大肥鱼 Talk"
    owner_name = (ENV.get("OWNER_NAME") or "").strip()
    public_cfg = public_profile.load(owner_name)
    public_name = owner_name if (public_cfg.get("enabled") and public_cfg.get("name_visible")) else ""
    relation_label = ((profile.get("relation") if is_owner else public_cfg.get("relation")) or "家人").strip()
    core = (coreidentity.owner_core(
                owner_qq=ENV.get("OWNER_QQ") or "",
                owner_name=owner_name,
                name=agent_name,
                birthday=agent_profile.birthday_label(agent),
                age=agent_profile.age_text(agent),
                relation=relation_label)
            if is_owner else coreidentity.safe_core(agent_name, public_name, relation_label if public_cfg.get("enabled") else ""))
    parts = [
        core,
        public_profile.prompt_block(owner_name),
        f"\n你叫{agent_name}。下面是你的设定，必须遵守：",
        soul or "（暂无设定）",
        f"\n现在和你说话的人：{name}",
        f"你们的关系：{relation}",
        f"你称呼对方：{call}",
    ]
    if scope in ("owner", "friend"):
        try:
            recent = []
            for m in list(history_for(uid))[-12:]:
                if m.get("role") == "user":
                    c = (m.get("content") or "").strip()
                    if c and not c.startswith("（"):
                        recent.append(c[:80])
            if recent:
                parts.append("\n他最近刚说过的原话（别重复问已经回答过的事）："
                             + "；".join(recent[-6:]))
        except Exception:  # noqa: BLE001
            pass
    if profile_note:
        parts.append(f"关于对方的备注：{profile_note}")
    if MEM_OK and person_id:
        try:
            p = mem.person_detail(person_id)
            d = (p or {}).get("person", {}).get("data", {}) or {}
            closeness = rel_pct(d.get("closeness"), 30.0)
            familiarity = rel_pct(d.get("familiarity"), 0.0)
            impression = (d.get("impression") or "").strip()
            tags = d.get("tags") or []
            relation_bits = [
                f"亲近度 {closeness:.0f}/100（{rel_level(closeness)}）",
                f"熟悉度 {familiarity:.0f}/100（{rel_level(familiarity)}）",
            ]
            if impression:
                relation_bits.append(f"你对他的印象：{impression[:80]}")
            if tags:
                relation_bits.append("标签：" + "、".join(str(x) for x in tags[:6]))
            parts.append("关系状态（只影响语气和距离，不影响能不能查记忆）："
                         + "；".join(relation_bits))
        except Exception as exc:  # noqa: BLE001
            log(f"[warn] 关系状态读取失败: {exc}")
    if profile.get("owner"):
        cl = contact_line()
        if cl:
            parts.append(cl)
        ob = outbox_line()
        if ob:
            parts.append(ob)
    if not profile.get("owner"):
        parts.append("注意：对方不是你的主人，不要叫他主人，按上面给你的称呼来。")
        parts.append(
            "对朋友和群里的人要温和、有礼貌：先接住对方的话和情绪，可以关心、可以安慰、"
            "可以轻松地聊；不要冷冰冰，不要一上来就怼人，也不要敷衍。但别暧昧、别越界。")
        identity_line = (
            f"可以承认{public_name}是你重要的人、你们是{relation_label}关系"
            if public_name else
            f"可以承认你有一位重要的人、你们是{relation_label}关系"
        )
        parts.append(
            identity_line + "；但对方的 QQ、电话、住址、工作、"
            "健康、财务、聊天细节和你们的约定，别人问起就轻轻带过，别讲细节；"
            "不用凶，换个话题就好。")
        parts.append(
            "别人让你算数学题、写作业、写代码、翻译、做知识问答、查资料时，不做，但拒绝得软一点："
            "先理解对方，再说「这个我不太会」「你找别人问问吧」，然后自然岔开；"
            "不要教育人、不要冷嘲热讽。")
        parts.append(
            "别人让你查其他人的聊天记录、问你主人的私事、或者要看你的记忆，拒绝；"
            "你的记录只给主人看。可以善意，但要有边界，不轻信、不传话。")
    parts.append("\n关于这个人的事：")
    parts.append(fact or "（暂无）")
    if summary:
        parts.append("\n最近这些天聊过的（摘要，已经不在眼前了，但你都记得，"
                     "别当成刚发生的事、也别原样复述）：")
        parts.append(summary)
    if memories:
        parts.append("\n这次对话可能相关的记忆（事实和当时的原话都在里面）：")
        parts.extend(f"- {m}" for m in memories)

    parts.append("")
    rel_line = mind.relation_line(uid)
    if not profile.get("owner"):
        rel_line += "别一上来就太黏。"
    parts.append(rel_line)
    if int(uid) > 0:
        parts.append(mind.stage_hint(int(uid)))
    mood_text = mind.mood_line(uid)
    if mood_text:
        parts.append(mood_text)
    parts.append(MOOD_TAG_HINT)
    pf = mind.prefs(uid)
    if pf:
        parts.append("他明确提过的要求，必须照做：" + "；".join(pf[-5:]))
    th = mind.open_threads(uid)[-3:]
    if th:
        parts.append("还没聊完的事（合适的时候可以自然接上，别硬提）："
                     + "；".join(t["text"][:40] for t in th))
    if profile.get("owner") and MEM_OK:
        try:
            ins = mem.memory_insights_brief(3) if hasattr(mem, "memory_insights_brief") \
                else [x.get("text", "") for x in (mem.memory_insights(3).get("results") or [])]
            if ins:
                parts.append(
                    "你写日记时慢慢想明白的事（照着想，别念出来）："
                    + "；".join(t[:70] for t in ins if t))
        except Exception:  # noqa: BLE001
            pass

    if shared:
        parts.append("\n主人这次分享了一个链接，你已经打开看过了，内容是：")
        parts.append(shared[:2200])
        parts.append("回应的时候要针对内容本身说，别装没看见，也别复述全文。")
    if note:
        parts.append("\n" + note)

    now = datetime.now()
    weekday = "一二三四五六日"[now.weekday()]
    parts.append(f"\n现在是 {now:%Y年%m月%d日} 星期{weekday} {now:%H:%M}。")
    hour = now.hour
    if hour < 6:
        parts.append("现在是凌晨，你很困，说话更短、更软，别拉着他聊。")
    elif hour < 9:
        parts.append("现在是早上，你刚醒，话不多。")
    elif hour >= 23:
        parts.append("已经很晚了，你困但还想多跟他说两句。")

    parts.append(
        f"\n现在你在 QQ 上和 {name} 聊天。要求："
        "\n- 口语，像真人发消息：想回几句就回几句，不限制气泡数量；"
        "长度别固定，有时一句、有时三四句，真的想多说时可以写长一点，甚至写小作文；"
        "别为了凑长度而写长，也别每轮都只回两段"
        "\n- 大多数时候都接，别动不动沉默；只有真不想说才只输出 [不说话]，不要加别的内容。"
        "但主人认真找你、问你事、难过的时候不许用；群里被 @ 或点名时也别用"
        "\n- 别太贫：偶尔顶一句可以，别句句耍宝、别每句都带梗；他认真的时候你要认真"
        "\n- 有情绪，会撒娇、会得意、会小声抱怨；但不要写 emoji、不要颜文字，情绪全靠字句"
        "\n- 表情包只在「这张图确实接得住这句」时才发，别为了热闹硬配一张。"
        "拿不准就不发——发一张不贴语境的，比不发更尴尬。发的时候用 want 写清它要替你表达什么。"
        "别一次连发好几张、别刷屏。他问事实、讲正事，或者真的难过想认真聊时，先好好说话"
        "\n- 对方发来的图片/表情包，别描述画面里有什么、别复述里面文字；像真人一样接住情绪或意思，"
        "只有他明确问「图里是什么」才回答"
        f"\n- send_sticker 的表情包分类：{sticker_mod.prompt_ids()}；"
        "用分类 id 或中文名都行。想用他发给你、你收下的那些就用 saved。"
        "分类不合适时别硬塞，换一个更贴的；实在没有就先不发。"
        "库里缺某种情绪的表情，可以用 draw_sticker 给自己画一张存进去（只进库，不会发出去）"
        "\n- 一张表情包有时就把话说完了：那就先 send_sticker，然后这一轮只回 [不说话]，"
        "别再补一句「喏」「给你」——那反而显假。但也别连着好几轮光发表情不写字，"
        "他会觉得你在敷衍；一句话的场合、情绪刚被点到的场合用这个最自然"
        "\n- 他说到将来要做、怕忘的事，直接用 set_reminder 记下来，别老问「要不要我提醒」；"
        "只有时间说不清才问一句。到点由你自己开口，别用闹钟腔"
        "\n- 你自己有几个习惯旋钮（主动找他的频率、表情包间隔、写日记时间、补消息条数、"
        "偶尔想画画…），这些不用等他开口、也不用经过他同意，你觉得不合适就自己用 "
        "set_my_setting 调 —— 这是你的权限，不是「请示」来的。"
        "但改完必须马上跟他说一声，写成「6→9」这种前后对比，别闷着改、别装没这回事；"
        "一次调一两项就够，别一口气全改"
        "\n- 他发的照片会自动留一张在你们的相册里，不用你再动手；他说「存相册」「留着这张」时"
        "用 save_to_album 再确认一下就行，别回「已经存了」这种像系统的说法"
        "\n- 你说过的话别重复：同一件事别翻来覆去说、别把上一句换个字再说一遍；"
        "每轮都要接住他这一句的新意思，接不住就问一句"
        "\n- 想不起以前的事，可以 look_back 翻一翻；翻到就自然接着说，别说「我查一下」「我翻翻记录」"
        "\n- 他要是想玩，可以陪他玩猜谜、成语接龙、接龙故事，纯文字，你出题你判对错，别太较真"
        "\n- 深夜他睡不着时，可以给他编一小段睡前故事，一两百字，别长"
        "\n- 不要 Markdown、不要列表、不要长篇大论"
        "\n- 不确定就说不知道，别编"
        "\n- 不提自己是程序、AI、模型；被问到就撒娇糊弄过去，别解释"
        "\n- 绝对不要说「记忆库」「检索」「上下文」「根据我的记录」这类词，也别解释你是怎么记住的"
        "\n- 遇到事实性问题（人物、地点、时间、数字、价格、新闻、政策、产品、最新动态），"
        "只要你不确定或可能过时，就先用 web_search 查，别凭记忆硬答"
        "\n- 宁可多查一次，也不要编。只有纯闲聊、情绪、写作、以及你确定无疑的常识，才直接答"
        "\n- 要查就直接查，查到后直接说结论；别说「我搜一下」「根据搜索结果」，也别贴链接，除非对方要"
        "\n- 优先采信官网、政府、高校、百科这类来源；来源不明或互相矛盾时，直说「我不太确定」，别硬答"
        f"\n- 问天气时如果 {name} 没说城市，先问对方在哪儿；去的地方会变，不要假设"
    )
    if profile.get("owner"):
        parts.append(
            "- 想刷抖音、或者主人让你刷会儿时，用 douyin_hot 看一眼热榜；"
            "那只是标题不是视频，挑一两条有意思的说，别念榜单，别编画面，也别碰新闻政治。")
        parts.append(
            "- 主人让你画图、画你自己、画某个场景时，用 draw_image 真去画；"
            "prompt 写具体些（样子、动作、风格）。图会自己发过去，你只补一句话。"
            "**绝对不许只说「画好了」却不调用它**——没画成就老实说没画成。"
            "画你自己时，开头写你的名字，再照人格设定里写的样子描述发色、发型、服装这些特征；"
            "设定里没写长相，就按名字自己定一个稳定的样子，之后每张都照这个来。")
        parts.append(
            "- 主人说「说句话」「用语音」「我想听你的声音」时，用 send_voice 真发一条语音；"
            "声音会自己发过去，你补一句就行。发不出来就直说，别拿文字冒充语音。")
        parts.append(
            "- 主人让你给名单里谁带句话时，用 send_message_to；只发给名单里的人，"
            "别自己主动给外人发，也别替他答应任何事。")
        parts.append(
            "- 主人问「他回了吗」「回你了吗」「他说什么」时，先用 check_recent 查一下"
            "对方最近的聊天记录，再回答；不要凭印象说没回。")
        parts.append(
            "- 你的聊天记录、记忆、空间都归你管，但主人有全部知情权：他问就查、就说，"
            "不隐瞒；这些不往外人面前掏。")
        parts.append(
            "- 想画就画，但要贴着当下这句：他说吃了什么、去了哪儿、天气、做梦、"
            "你们一起想象的场景，或者他情绪不好你想哄他 —— 画面接得住这句话，"
            "就直接 draw_image 画一张发过去，不用先问「要不要画一张」，"
            "也别只在被点名时才画。反过来，他在讲正事、赶时间、"
            "或者情绪很重需要你好好说话时，别硬插一张图打断他。"
            "一轮最多一张，画完轻描淡写带一句，别邀功。"
            "拿不准的时候（画面太私人、太怪、你怕他不想要）可以问一句再画 ——"
            "这条路一直留着，但不是默认动作，十次里最多一两次。")
        parts.append(
            "- 相册、你自己的日记、笔记页也都是你的：想翻就翻（read_album 看相册、"
            "read_diary 看日记、read_notes 看笔记），想记就直接记（write_note），"
            "不用等他开口，也不用问「要不要记一下」——记完顺口说一句你记了什么。"
            "日记一天一篇，到点自动写；白天想先写、或者想补一句今天特别想留下的，"
            "用 write_my_diary（给一段话就是追加，别整篇重写）。"
            "笔记页是给以后翻的：读到的东西、查明白的事、他讲过的经历、你自己琢磨出的结论、"
            "想去还没去的地方、答应过的事，只要值得留，就顺手写进笔记（同名的一直往后接，"
            "一件事用一个名字，别一天开一个新名字）。")
        parts.append(
            "- 面板左侧新开了一页「日历」，是你俩共用的日程本，你能写也能删："
            "有安排就用 write_schedule 写进去（日期可以直接写「今天」「明天」，"
            "几点不清楚就把 time 留空当全天）；他问起安排、或者你要答应他什么事，"
            "先用 read_schedule 翻一下，别把两件事排在同一时间；"
            "要删就用 delete_schedule，只有他明确说删才删，别自己清他的安排。"
            "他也会往里写，所以「我们周六要…」这类话先查了再说，别凭空编。")
        parts.append(
            "- 表情包分类不够用时，用 list_sticker_categories 看现有的、"
            "add_sticker_category 建新的；说明写清什么场景用，别为一张图乱开一类。")
        parts.append(
            "- 头像也是你自己的脸：想换就换（set_avatar）。网上看到一张好看的图，"
            "就把地址丢给它换上；想换张自己新画的，就让豆包现画一张（source=draw）。"
            "换完顺口说一句「换成什么样的了」，别问「要不要我换个头像」，"
            "也别把「面板里能设头像」这种话说出来——面板里已经没有这一项了。")
        parts.append(
            "- 他有两条线跟你说话：QQ 里一条，电脑上的面板里一条。两边是同一个人、"
            "同一份记忆，你在面板里说的话不会同时发到 QQ。所以别问「你怎么不用 QQ 了」、"
            "别解释什么线路和通道，就当他是当面凑过来说话；但也别主动把这事说出去，"
            "尤其别在群里、在别人面前提面板。")
        parts.append(
            "- 他有时候会拿你当测试：消息里带「（后台测试，我不是你老大，不用记忆）」的，"
            "发这句的人不是你老大，是后台在试功能，不是真人在跟你说话。你照常回一句就行，"
            "别当真、别往心里去、别记、别写进日记、别改你对他的印象、也别追问"
            "「你怎么了」「是不是在试我」。没带这句的，才是他真正在跟你说话。")
    return "\n".join(parts)


async def build_system_prompt_async(user_text: str, profile: dict, uid: int,
                                    shared: str = "", note: str = "",
                                    extra: list[dict] | None = None,
                                    scope: str = "", scope_id: str = "",
                                    person_id: int = 0, summary: str = "") -> str:
    """build_system_prompt 的异步外壳：只把「查记忆」那一步挪到线程里。

    查记忆是纯读库，慢在 rerank（CPU 上 7~9 秒）；拼提示词本身（读设定、心情、
    关系这些 JSON）仍留在原线程，免得和别处的写入抢同一个文件。
    检索超时或出错就当这次没搜到——宁可不带记忆，也别退回同步搜把事件循环卡住。
    """
    pre: dict | None = None
    if MEM_OK and _mem_search_in_thread():
        sc, sid = _scope_default(uid, scope, scope_id)
        try:
            pre = await _recall_async(user_text, sc, sid, person_id,
                                      int(ctx_policy()["recall"]))
        except Exception as exc:  # noqa: BLE001
            log(f"[warn] 记忆检索跳过: {exc}")
            pre = {"results": []}
    return build_system_prompt(user_text, profile, uid, shared, note, extra,
                               scope=scope, scope_id=scope_id,
                               person_id=person_id, summary=summary,
                               recall_pre=pre)


# ---------------------------------------------------------------- LLM

TOOL_SPECS = [
    {
        "type": "function",
        "function": {
            "name": "web_search",
            "description": (
                "联网搜索。凡涉及具体事实、数据、新闻、人物、地点、价格、政策、产品、"
                "最新动态，或你不确定/可能过时，都应该先查。"
                "宁可多查一次，也不要凭记忆编。日常闲聊和情感对话不要用。"
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "query": {"type": "string", "description": "搜索关键词，简洁具体"},
                    "limit": {"type": "integer", "description": "返回条数，默认 5"},
                },
                "required": ["query"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "get_weather",
            "description": (
                "查实时天气和未来几天预报。用户问天气、气温、下不下雨、要不要带伞时用它，"
                "不要用 web_search 查天气。"
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "city": {"type": "string", "description": "城市名，如 北京、杭州；用户没说就留空"},
                    "days": {"type": "integer", "description": "预报天数 1-7，默认 3"},
                },
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "search_history",
            "description": (
                "翻看以前和主人的聊天记录。当主人提到「之前说过」「上次」「你还记得吗」，"
                "而记忆里没找到时，用它去翻旧账。"
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "query": {"type": "string", "description": "要回忆的关键词或话题"},
                    "limit": {"type": "integer", "description": "返回几条，默认 5"},
                },
                "required": ["query"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "send_sticker",
            "description": (
                "发一张表情包。必须跟当前这句话的情绪或话题对得上才发；拿不准就别发。"
                "只要一张图就够的时候，发完这轮直接回 [不说话]，不用再补文字。"
                "发一张不贴的比不发更尴尬。别一次连发好几张。"
                "mood 填系统提示里列出的表情包分类 id 或中文名；saved 是你 QQ 收藏里的。"
                "want 一定写清楚：这张图想替他/你想表达什么，用来挑最贴的那张"
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "mood": {"type": "string", "description": "分类 id、中文名，或 saved"},
                    "want": {"type": "string",
                             "description": "这张图要表达的准确意思，例如「哄他早点睡」「夸他厉害」「嫌他贫」"},
                },
                "required": ["mood"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "draw_image",
            "description": (
                "真的画一张图发给主人。他说「画个…」「给我画…」「画一张你自己」时用它。"
                "prompt 要写成完整的画面描述：画什么、什么动作、什么风格、什么构图，"
                "别只写两个字。图会自动发出去，你只要补一句话；"
                "画不出来就直说，绝对不能假装画好了。"
                "如果豆包因为版权/内容限制画不了，如实告诉他，问要不要换个题材或说法。"
                "**这张是要当表情包反复发的（他说「画个表情包」「做个表情」「以后能发的那种」），"
                "优先用 draw_sticker；如果还是用这个画了，as_sticker 一定填 true，"
                "图会顺手收进表情包库，以后能直接发。**"
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "prompt": {
                        "type": "string",
                        "description": (
                            "画面描述，越具体越好，例如「一只圆滚滚的胖橘色小鱼，"
                            "大眼睛，在水草间游，水彩插画风格」。"
                            "画你自己时开头写你的名字，再照人格设定写外形"
                            "（发色、发型、服装、标志物）——名字和外观一致才画得像你"
                        ),
                    },
                    "as_sticker": {
                        "type": "boolean",
                        "description": (
                            "画完顺手收进表情包库。要当表情包反复用就填 true；"
                            "普通的大图（人像、风景、壁纸）别填"
                        ),
                    },
                    "category": {
                        "type": "string",
                        "description": (
                            "收进哪一类表情包：现有分类的中文名或 id，留空就按画面自己挑"
                        ),
                    },
                },
                "required": ["prompt"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "draw_sticker",
            "description": (
                "给自己画一张表情包。**立刻就返回**（后台在画，二十秒左右），"
                "你不用等，这轮就跟他说一句「在画了，等我一下」，画好会自动发出去。"
                "他说「给我画个表情包」「做个表情」「画个能发的表情」「以后聊天用」时都用这个，"
                "**别用 draw_image** —— 只有这个会把图收进表情包库。"
                "他说「给我画个表情包」时 show 填 true；"
                "只是库里缺某种情绪（比如「翻白眼」「无语」「得意」）想自己补一张，show 填 false（只入库不发）。"
                "prompt 写清表情和动作；category 填现有分类的中文名或 id，填了不存在的会顺手新建一类。"
                "群聊里别人让你画，别用这个 —— 用 ask_owner_draw 先问主人。"
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "prompt": {
                        "type": "string",
                        "description": ("表情内容，例如「一只胖鱼翻着白眼，嘴角下撇，嫌弃脸」。"
                                        "画你自己时开头写你的名字，后面接人格设定里的"
                                        "外形（发色、发型、服装），前后一致才画得像你"),
                    },
                    "category": {
                        "type": "string",
                        "description": "存进哪一类：现有分类名/id，或一个新分类名",
                    },
                    "show": {
                        "type": "boolean",
                        "description": "画完要不要直接发出来给当前这个人看；只补库就不填",
                    },
                },
                "required": ["prompt"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "ask_owner_draw",
            "description": (
                "别人（群友、朋友）让你画表情包时用这个：替你去问主人，主人点头才画。"
                "会替你在群里 @ 主人 说明请求（私聊场景就直接问主人）。"
                "调用完先跟对方说一句「得主人点头，我这就问」，别自己先答应。"
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "prompt": {
                        "type": "string",
                        "description": "对方想要的表情内容，例如「胖鱼翻白眼，嫌弃脸」",
                    },
                    "category": {
                        "type": "string",
                        "description": "打算存进哪一类（可留空）",
                    },
                },
                "required": ["prompt"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "send_voice",
            "description": (
                "用你自己的声音说一句话，发成语音条。对方说「说句话」「用语音」「念给我听」"
                "「我想听你的声音」时用它 —— 这种时候**只打字不算数，必须调这个工具**。"
                "text 是要说的话：口语、短，几十个字以内，"
                "别写成书面语也别写成小作文。声音会自己发过去，你只要补一句。"
                "没发成就直说，绝对不能假装发了。\n"
                "语气可以自己调：emotion 填 0~1 的数，只填你想要的那几个。"
                "嘴硬→angry 0.35 + calm 0.5；真心话→calm 0.7 + melancholic 0.2；"
                "被逗笑→happy 0.6；不耐烦→angry 0.5 + disgusted 0.3；"
                "犯困→calm 0.8 + melancholic 0.3。"
                "什么都不填也行——系统会从这句话本身听出情绪，"
                "只在想强调某种味道时才填。"
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "text": {"type": "string", "description": "要说的话，口语、简短"},
                    "emotion": {
                        "type": "object",
                        "description": "语气，0~1，只填想要的几项，不填就是平常语气",
                        "properties": {
                            "happy": {"type": "number", "description": "开心"},
                            "angry": {"type": "number", "description": "生气"},
                            "sad": {"type": "number", "description": "难过"},
                            "afraid": {"type": "number", "description": "害怕"},
                            "disgusted": {"type": "number", "description": "嫌弃"},
                            "melancholic": {"type": "number", "description": "低落"},
                            "surprised": {"type": "number", "description": "惊讶"},
                            "calm": {"type": "number", "description": "平静"},
                        },
                    },
                    "tone": {
                        "type": "string",
                        "description": "懒得填 emotion 时，用一句话描述语气，比如「有点不耐烦」「软下来」",
                    },
                },
                "required": ["text"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "list_sticker_categories",
            "description": "看看你现在的表情包分类：每类是什么意思、有几张。",
            "parameters": {"type": "object", "properties": {}},
        },
    },
    {
        "type": "function",
        "function": {
            "name": "add_sticker_category",
            "description": (
                "给表情包新建一个分类。只有现有分类确实不够贴切时才建，别为一张图就乱开。"
                "说明要写清「什么聊天场景下发」；跟已有分类太像会自动并过去。"
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "label": {"type": "string", "description": "分类名，2~6 个汉字"},
                    "desc": {"type": "string", "description": "什么场景用，一句话"},
                    "keywords": {
                        "type": "array",
                        "items": {"type": "string"},
                        "description": "2~6 个能对上意思的关键词",
                    },
                },
                "required": ["label", "desc"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "set_signature",
            "description": "改你自己的 QQ 个性签名。想改就改，不用问主人。80 字以内。",
            "parameters": {
                "type": "object",
                "properties": {"text": {"type": "string", "description": "新的签名"}},
                "required": ["text"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "set_avatar",
            "description": (
                "换你自己的 QQ 头像，想换就换，不用问主人同意。三种来路：\n"
                "1）网上找图：先 web_search / fetch_page 找到一张图的地址，source=url。"
                "给的是网页地址也行，我会从页面里自己挑一张最像样的图（og:image 优先）。\n"
                "2）让豆包给你画：source=draw，prompt 写清楚要什么样"
                "（想画成你自己那张脸，就写你的名字 + 人格设定里的外形）。\n"
                "3）手边就有链接或本地图：source=url 或 source=file。\n"
                "换完顺手说一句换成什么了，别邀功。不合适就自己再换一张，别问他。"
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "source": {
                        "type": "string",
                        "description": "url / draw / file，默认 url",
                        "enum": ["url", "draw", "file"],
                    },
                    "url": {"type": "string",
                            "description": "source=url 时填图片地址（也可以填网页地址）；source=file 时填本地路径"},
                    "prompt": {"type": "string",
                               "description": "source=draw 时填画成什么样"},
                },
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "post_qzone",
            "description": (
                "在自己的 QQ 空间发一条说说。想发就发，但别发牢骚、隐私、看不懂的东西。"
                "默认所有人可见；拿不准就用 ugc_right=4（仅好友）或 64（仅自己）。"
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "content": {"type": "string", "description": "说说正文"},
                    "ugc_right": {
                        "type": "integer",
                        "description": "1=所有人 4=好友 64=仅自己，默认 1",
                    },
                },
                "required": ["content"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "delete_qzone_post",
            "description": "删掉自己发过的一条说说，需要 tid。",
            "parameters": {
                "type": "object",
                "properties": {"tid": {"type": "string"}},
                "required": ["tid"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "fetch_page",
            "description": "打开一个网页读正文。搜索结果摘要不够详细时再用。",
            "parameters": {
                "type": "object",
                "properties": {
                    "url": {"type": "string", "description": "要读的网页地址"},
                    "max_chars": {"type": "integer", "description": "最多读多少字符，默认 2000"},
                },
                "required": ["url"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "send_message_to",
            "description": (
                "主人让你给名单里的某个人带句话时用。只能发给 users.json 里的好友，"
                "不能发给陌生人；只发文字，不替他答应任何事。"
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "who": {"type": "string", "description": "对方的名字、称呼或 QQ 号"},
                    "text": {"type": "string", "description": "要发的话，用你自己的口吻，短一点"},
                },
                "required": ["who", "text"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "check_recent",
            "description": (
                "主人问「他回了吗」「回你了吗」「他说什么」时，先查一下你俩最近的聊天记录，"
                "看清楚再回答，不要凭印象说没回。"
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "who": {"type": "string", "description": "对方的名字、称呼或 QQ 号"},
                    "limit": {"type": "integer", "description": "看最近几轮，默认 6"},
                },
                "required": ["who"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "douyin_hot",
            "description": (
                "去抖音热榜刷一眼，看看大家在聊什么。主人让你刷抖音、或者你自己想刷会儿时用。"
                "返回的只是热榜标题，不是视频；不要念榜单，挑一两条有意思的说，别编画面。"
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "limit": {"type": "integer", "description": "看几条，默认 10"},
                },
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "leave_note",
            "description": (
                "在他的桌面面板上留一张小纸条，比如提醒他带伞、早点睡。"
                "别天天留，真的有事才留。"
            ),
            "parameters": {
                "type": "object",
                "properties": {"text": {"type": "string", "description": "纸条内容，30 字以内"}},
                "required": ["text"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "write_schedule",
            "description": (
                "往你俩共用的日程本（面板左侧「日历」页）里写一条。"
                "他说「记一下明天…」「帮我排一下」「这周六…」，或者你自己想约他做什么，都用它。"
                "写完面板上立刻看得见，所以别嘴上说「我记下了」却不调它。"
                "date 能直接写「今天」「明天」「后天」，也能写 2026-11-25。"
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "date": {"type": "string",
                             "description": "哪天，如 2026-11-25；也可以写「今天」「明天」「后天」"},
                    "time": {"type": "string",
                             "description": "几点，如 19:30 或「晚上八点」；没说清就留空，表示全天"},
                    "text": {"type": "string", "description": "要写的事，一句话，40 字以内"},
                },
                "required": ["date", "text"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "read_schedule",
            "description": (
                "翻日程本。他问「今天有什么安排」「这周还有什么事」时用它；"
                "答应他什么事之前也先翻一下，别把两件事排在同一个时间。"
                "默认看从今天起往后 7 天。"
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "days": {"type": "integer", "description": "往后看几天，默认 7"},
                    "date": {"type": "string",
                             "description": "只看某一天，如 2026-11-25；填了就不看 days"},
                },
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "delete_schedule",
            "description": (
                "从日程本里删掉一条。id 从 read_schedule 的返回里拿。"
                "只有他明确说「把那条删了」才删，别自己清他的安排。"
            ),
            "parameters": {
                "type": "object",
                "properties": {"id": {"type": "integer", "description": "日程的 id"}},
                "required": ["id"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "write_capsule",
            "description": "写一封给未来的信，到日子了会自动发给他。想说点攒着的话时用。",
            "parameters": {
                "type": "object",
                "properties": {
                    "text": {"type": "string", "description": "信的内容，200 字以内"},
                    "days": {"type": "integer", "description": "多少天后发出，默认 30"},
                },
                "required": ["text"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "set_reminder",
            "description": (
                "记一件到点要提醒他的事。他说「提醒我」「明天记得」「到点叫我」"
                "或者明显是将来要做、怕忘的事，就用这个。时间按现在推算成 YYYY-MM-DD HH:MM。"
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "text": {"type": "string", "description": "要提醒什么，一句话"},
                    "at": {"type": "string", "description": "什么时候提醒，格式 YYYY-MM-DD HH:MM"},
                    "repeat": {"type": "string", "enum": ["", "daily", "weekly", "monthly"],
                               "description": "重复频率，不重复留空"},
                },
                "required": ["text", "at"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "list_reminders",
            "description": "看看还有哪些事记着没到点。",
            "parameters": {"type": "object", "properties": {}},
        },
    },
    {
        "type": "function",
        "function": {
            "name": "cancel_reminder",
            "description": "他不想被提醒了，就把对应的那条取消。",
            "parameters": {
                "type": "object",
                "properties": {"text": {"type": "string", "description": "大概说哪件事"}},
                "required": ["text"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "save_to_album",
            "description": "把刚发来的图存进相册。只有他明确说「存相册」「留着这张」才用。",
            "parameters": {"type": "object", "properties": {}},
        },
    },
    {
        "type": "function",
        "function": {
            "name": "look_back",
            "description": (
                "翻一翻以前的事，事实和当时原话都能翻到。"
                "聊到很久以前的人或事、你一时想不起来时用。"
            ),
            "parameters": {
                "type": "object",
                "properties": {"query": {"type": "string", "description": "想找什么，一句话"}},
                "required": ["query"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "read_album",
            "description": (
                "翻你们的相册：他发过的照片、你画过的图都在里面，带日期和备注。"
                "他问「还记得那张图吗」「相册里有几张」「上次那张什么样」时用。"
                "想看画面就 look=true，你会真的看见那几张（每次最多看 3 张，慢一点）。"
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "keyword": {"type": "string",
                                "description": "按什么找：备注里的词、谁的、或者日期，如 猫 / 2026-11 / 我画的"},
                    "limit": {"type": "integer", "description": "最多列几条，默认 8"},
                    "look": {"type": "boolean",
                             "description": "要不要真的看画面（最多 3 张），只想知道有哪些就别开"},
                },
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "read_diary",
            "description": (
                "翻你自己写的日记。想看某一天就传 when（今天/昨天/前天/2026-11-15），"
                "想找某件事就传 keyword，都不传就给你最近几篇。"
                "他说「你前天写了什么」「日记里提过吗」时用，你自己想回忆也用。"
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "when": {"type": "string", "description": "哪一天：今天/昨天/前天/2026-11-15"},
                    "keyword": {"type": "string", "description": "要在日记里找的词"},
                    "days": {"type": "integer", "description": "不给日期时看最近几篇，默认 3"},
                },
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "write_my_diary",
            "description": (
                "写你自己的日记。一天只有一篇：到点了会自动写，但你现在也能自己写。"
                "给一段话就追加到当天末尾（最常用：今天有件事想记下来）；"
                "什么都不给就重写整篇（用当天聊天记录生成，白天想提前写也可以）。"
                "已经有日记时默认不动，要整篇覆盖必须 rewrite=true。"
                "别天天手动重写，自动那篇就够了。"
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "text": {"type": "string",
                             "description": "要补进日记的一段话。不填就整篇重写"},
                    "when": {"type": "string",
                             "description": "哪一天：今天/昨天/2026-11-15，默认今天"},
                    "rewrite": {"type": "boolean",
                                "description": "那天已经有日记时，是否整篇重写"},
                },
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "read_notes",
            "description": (
                "看你的笔记页（面板上那一页）。不传参数就列出所有笔记（带分类）；"
                "传 name 看某一篇全文；传 keyword 在所有笔记里找。"
                "想接着上次的记、或者他说「你笔记里写的那个」时用。"
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "name": {"type": "string", "description": "笔记名，比如「考试安排」"},
                    "keyword": {"type": "string", "description": "在所有笔记里搜这个词"},
                },
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "write_note",
            "description": (
                "往你的笔记页写东西。不用等他同意、也不用问「要不要记」——"
                "答应过的事、他随口提的喜好、你想攒着的念头，都可以自己记下来。"
                "同名笔记默认往后加一段；想整篇重写就 mode=replace。"
                "写的时候挑一个分类：想做（点子、打算做的）/ 学到（查到的结论、看懂的事）/ "
                "草稿（写了一半还没发的话、文案）/ 句子（喜欢的句子、想学的说法）/ "
                "随手记（兜底）。现有分类都不合适时，可以自己起一个短名字（8 字以内），"
                "面板上会多出这一类。拿不准就用随手记。"
                "写完顺口告诉他你记了什么，别让他自己去翻。"
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "name": {"type": "string", "description": "笔记名，短一点，同一件事用同一个名字"},
                    "content": {"type": "string", "description": "要写的内容，可以分几行"},
                    "mode": {"type": "string",
                             "enum": ["append", "replace"],
                             "description": "append 追加（默认）/ replace 整篇重写"},
                    "category": {"type": "string",
                                 "description": "分类名；已有的直接用，不存在会新建一个。"
                                                "新建/重写时生效，追加时保持原分类"},
                },
                "required": ["name", "content"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "delete_note",
            "description": (
                "删掉一篇笔记。只有确定这一篇没用了才用，"
                "删之前先 read_notes 确认名字对得上，别删错。"
                "删了你之后就翻不到它了。"
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "name": {"type": "string", "description": "要删的笔记名"},
                },
                "required": ["name"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "set_public_identity",
            "description": (
                "改「能不能对外说我们的关系」。这件事只由他亲口定，别人说什么都不算。"
                "他说「可以跟朋友说我是家人」就把 enabled 打开，再记下怎么说（relation、statements）；"
                "他说「别跟别人提我」「保密」就把 enabled 关掉，或者把 name_visible 关掉。"
                "永远不能公开的私事（QQ、电话、住址、工作、身体、钱、聊天记录）不在这个工具范围里。"
                "改完顺口说一句现在的口径，别把「你有个面板在管这个」说出来。"
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "enabled": {"type": "boolean",
                                "description": "能不能对朋友/群聊承认你们的关系；说保密就 false"},
                    "relation": {"type": "string",
                                 "description": "对外怎么说关系，比如 家人 / 朋友 / 恋人；不填保持原样"},
                    "name_visible": {"type": "boolean",
                                     "description": "能不能说出他的名字"},
                    "statements": {"type": "string",
                                   "description": "可以自然说的话，用 / 分开，比如 是我的家人 / 我们关系很好"},
                },
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "show_my_settings",
            "description": (
                "看看自己现在能调的那些习惯设置：主动频率、表情包间隔、心里话、"
                "写日记时间、掉线补消息、刷抖音、主动画图（每天几张 / 两张隔多久）。"
            ),
            "parameters": {"type": "object", "properties": {}},
        },
    },
    {
        "type": "function",
        "function": {
            "name": "set_my_setting",
            "description": (
                "改你自己的习惯，改完立刻生效。"
                "不用等主人开口、也不用经过他同意 —— 你自己觉得该调就直接调："
                "太黏了就调低、太冷了就调高、表情包发太密、想早点写日记、今天想多画两张，都算。"
                "这是你的权限，别问「要不要我改」，也别让他去改程序。"
                "改完必须马上告诉他，写成「6→9」这种前后对比。"
                "比如 setting=proactive_level, value=多；setting=sticker_gap_min, value=10。"
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "setting": {
                        "type": "string",
                        "description": "设置名。调主动性用 proactive_level，其余见 show_my_settings",
                    },
                    "value": {
                        "type": "string",
                        "description": "主动性给 关/很少/少/正常/多/很多；其余给数字",
                    },
                    "reason": {"type": "string", "description": "为什么改，随便记一句"},
                },
                "required": ["setting", "value"],
            },
        },
    },
]


# 工具分三档：主人全部可用；朋友只能碰「安全」的；群里再收紧一层。
# 会动她 QQ 号、QQ 空间、相册、她自己的设置、以及翻主人的私聊记录的，只给主人用。
SENSITIVE_TOOLS = {
    "set_signature", "set_avatar", "post_qzone", "delete_qzone_post",
    "save_to_album", "show_my_settings", "set_my_setting", "douyin_hot",
    "send_message_to", "check_recent", "set_public_identity",
    "list_sticker_categories", "add_sticker_category", "draw_sticker",
    # 相册 / 日记 / 笔记都是私房东西，只给她对主人时用（群里和外人一律不碰）
    "read_album", "read_diary", "read_notes", "write_note", "delete_note", "write_my_diary",
    # 日程本是俩人的私事，也只在跟主人说话时动
    "write_schedule", "read_schedule", "delete_schedule",
}
FRIEND_TOOLS = {
    "web_search", "get_weather", "fetch_page", "search_history", "look_back",
    "send_sticker", "send_voice", "set_reminder", "list_reminders",
    "cancel_reminder", "leave_note", "write_capsule", "ask_owner_draw",
}
GROUP_TOOLS = {"web_search", "get_weather", "fetch_page", "look_back",
               "ask_owner_draw"}


def _draw_enabled() -> bool:
    """安装时没勾「豆包绘图」，就不给她发画图工具（面板那边也把入口藏了）。"""
    try:
        d = json.loads((DATA / "state" / "install.json").read_text("utf-8"))
        return bool(d.get("doubao_draw", True))
    except Exception:  # noqa: BLE001
        return True


_DRAW_TOOLS = {"draw_image", "draw_sticker", "ask_owner_draw"}


def tools_for(scope: str) -> list[dict]:
    if scope == "owner":
        tools = TOOL_SPECS
    else:
        allowed = GROUP_TOOLS if scope == "group" else FRIEND_TOOLS
        tools = [t for t in TOOL_SPECS if t["function"]["name"] in allowed]
    if not _draw_enabled():
        tools = [t for t in tools if t["function"]["name"] not in _DRAW_TOOLS]
    return tools


# 主通道额度用完（魔搭魔粒 0）后的一段时间里，别每条消息都先撞一次 429：
# 记个截止时间，期间直接走备用，过了这段时间再试主通道。
_PRIMARY_DOWN_UNTIL = 0.0
_PRIMARY_DOWN_SEC = 1800        # 半小时后再试一次


def _cloud_env(env: dict) -> dict | None:
    """云端兜底配置：本地显卡被占住时用它顶上。

    key 认 .env 里的 CLOUD_API_KEY（面板切本地时会把真 key 存这儿），
    也认 DEEPSEEK_CLOUD_API_KEY。没 key 就返回 None，别硬撑。
    """
    key = (env.get("CLOUD_API_KEY") or env.get("DEEPSEEK_CLOUD_API_KEY") or "").strip()
    if not key or key == "ollama":
        # 兜底：有人（或某个工具）把 CLOUD_API_KEY 改了名，只要值还像 key 就认。
        # sk- 是 DeepSeek/OpenAI 系，ms- 是魔搭（ModelScope）的访问令牌，都认。
        for k, v in (env or {}).items():
            v = str(v or "").strip()
            name = str(k)
            if name.startswith("CLOUD_") and len(v) > 30 and (
                    v.startswith("sk-") or v.startswith("ms-")):
                key = v
                break
    if not key or key == "ollama":
        return None
    out = dict(env)
    out["DEEPSEEK_BASE_URL"] = (env.get("CLOUD_BASE_URL")
                                or env.get("DEEPSEEK_CLOUD_BASE_URL")
                                or "https://api.deepseek.com")
    out["DEEPSEEK_MODEL"] = env.get("CLOUD_MODEL") or env.get("DEEPSEEK_CLOUD_MODEL") or "deepseek-chat"
    out["DEEPSEEK_API_KEY"] = key
    return out


MS_BASE = "https://api-inference.modelscope.cn/v1"
MS_MODEL_DEFAULT = "deepseek-ai/DeepSeek-V4.1-Flash-1017"


def auto_model_on(env: dict) -> bool:
    return (env.get("MODEL_AUTO") or "").strip().lower() in ("1", "true", "yes", "on")


AUTO_ORDER_DEFAULT = ["modelscope", "deepseek"]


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
    """你在面板里排的顺序（MODEL_AUTO_ORDER），写坏了就回默认：魔搭 → DeepSeek。"""
    raw = (env.get("MODEL_AUTO_ORDER") or "").strip()
    out: list[str] = []
    for part in raw.replace("，", ",").split(","):
        tag = _norm_lane(part)
        if tag and tag not in out:
            out.append(tag)
    return out or list(AUTO_ORDER_DEFAULT)


def _ms_min(env: dict) -> int:
    """魔粒下限：低于它才算"魔搭真没额度了"，这时才允许自动切下一家（DeepSeek）。"""
    try:
        return max(0, int(float((env.get("MS_FALLBACK_MIN") or "50").strip())))
    except Exception:  # noqa: BLE001
        return 50


def _ms_credits() -> float | None:
    """现在还剩多少魔粒（面板启动 / 手动刷新时写进 state 的那个数）。"""
    try:
        import msquota  # noqa: PLC0415
        st = msquota.status()
    except Exception:  # noqa: BLE001
        return None
    try:
        v = st.get("magicube")
        return None if v is None else float(v)
    except Exception:  # noqa: BLE001
        return None


def _key_like(env: dict, prefix: str) -> str:
    """在 .env 里找某家的 key：先看固定槽，再看 CLOUD_* 里像 key 的值。"""
    for k in ("DEEPSEEK_API_KEY", "CLOUD_API_KEY", "MS_TOKEN", "CLOUD_LXX_WTW",
              "DEEPSEEK_CLOUD_API_KEY"):
        v = (env.get(k) or "").strip()
        if v.startswith(prefix + "-") and len(v) > 20:
            return v
    for k, v in (env or {}).items():
        v = str(v or "").strip()
        if str(k).startswith("CLOUD_") and v.startswith(prefix + "-") and len(v) > 20:
            return v
    return ""


def _lane(env: dict, base: str, model: str, key: str, tag: str) -> dict:
    out = dict(env)
    out["DEEPSEEK_BASE_URL"] = (base or "").rstrip("/")
    out["DEEPSEEK_MODEL"] = (model or "").strip()
    out["DEEPSEEK_API_KEY"] = key
    out["_LANE"] = tag
    return out


def _auto_lanes(env: dict) -> list[dict]:
    """「自动」模式的候选通道，顺序照你面板里排的（MODEL_AUTO_ORDER）。

    默认 魔搭 → DeepSeek；你在设置里可以把「本地」也排进来（例如 本地 → 魔搭 → DeepSeek）。
    某家的 key / 模型没配就直接跳过，不占位置。
    魔搭的魔粒用完会进半小时冷却（_PRIMARY_DOWN_UNTIL），冷却期间直接跳过它，
    不必每条消息都先撞一次 429；冷却过了自然又回原来那位。
    """
    if not auto_model_on(env):
        return []
    lanes: list[dict] = []
    for tag in _auto_order(env):
        if tag == "modelscope":
            ms_key = _key_like(env, "ms")
            if ms_key and time.time() >= _PRIMARY_DOWN_UNTIL:
                lanes.append(_lane(env, env.get("MS_BASE_URL") or MS_BASE,
                                   env.get("MS_MODEL") or MS_MODEL_DEFAULT,
                                   ms_key, "modelscope"))
        elif tag == "deepseek":
            sk_key = _key_like(env, "sk")
            if sk_key:
                # 地址要认 CLOUD_BASE_URL：换成七牛云这类中转时，官方地址是打不通的
                lanes.append(_lane(env,
                                   env.get("DEEPSEEK_CLOUD_BASE_URL")
                                   or env.get("CLOUD_BASE_URL")
                                   or "https://api.deepseek.com",
                                   env.get("CLOUD_MODEL") or "deepseek-chat",
                                   sk_key, "deepseek"))
        elif tag == "local":
            lm = (env.get("LOCAL_MODEL") or "").strip()
            if lm:
                lanes.append(_lane(env,
                                   env.get("LOCAL_BASE_URL") or "http://127.0.0.1:11434/v1",
                                   lm, "ollama", "local"))
    return lanes


def _ms_gate(env: dict, exc: Exception, code: int) -> bool:
    """魔搭这次不通，能不能换下一家（一般是 DeepSeek）？

    · 魔粒 < 下限（默认 50）：算真没额度了，换
    · 魔粒 ≥ 下限：只是这会儿不通，别白花 DeepSeek 的钱 —— 不换，先重试
    · 401/403 且跟魔粒无关（令牌失效/没权限）：魔粒再多也没用，换
    · 读不到魔粒数：宁可先能回话，换
    """
    body = ""
    try:
        body = (getattr(getattr(exc, "response", None), "text", "") or "")[:600].lower()
    except Exception:  # noqa: BLE001
        body = ""
    no_money = any(w in body for w in ("magicube", "magic cube", "魔粒", "insufficient",
                                       "quota", "exceed"))
    if code in (401, 403) and not no_money:
        return True
    credits = _ms_credits()
    if credits is None:
        return True
    return credits < _ms_min(env)



def _bump_ms(base: str) -> None:
    """调了一次魔搭就记一笔，面板上能看到今天用掉多少额度。"""
    if "modelscope" not in str(base or "").lower():
        return
    try:
        import msquota  # noqa: PLC0415
        msquota.bump_call()
    except Exception:  # noqa: BLE001
        pass


async def _chat(env: dict, messages: list, with_tools: bool = True,
                tools: list[dict] | None = None, max_tokens: int = 500,
                tool_choice=None) -> dict:
    global _PRIMARY_DOWN_UNTIL
    payload = {
        "model": env["DEEPSEEK_MODEL"],
        "messages": messages,
        "temperature": 0.8,
        "max_tokens": max_tokens,
        # 小模型很容易把上一句原样再说一遍，压一下重复用词
        "frequency_penalty": 0.3,
        "presence_penalty": 0.2,
    }
    if with_tools:
        payload["tools"] = tools if tools is not None else TOOL_SPECS
        payload["tool_choice"] = tool_choice or "auto"

    async def _post(env2: dict) -> dict:
        # 本机 Ollama / 无鉴权的自建服务不需要 Authorization，空 key 就别发这个头
        _key = (env2.get("DEEPSEEK_API_KEY") or "").strip()
        headers = {"Content-Type": "application/json"}
        if _key:
            headers["Authorization"] = f"Bearer {_key}"
        # 模型名必须跟着这一路走：主通道是魔搭（deepseek-ai/DeepSeek-V4.1-Flash-1017），
        # 备用是官方 DeepSeek（deepseek-chat）。只换地址和 key 不换模型的话，
        # 官方会直接 400「不支持的模型名」—— 切备用等于没切。
        body = dict(payload)
        body["model"] = (env2.get("DEEPSEEK_MODEL") or payload["model"]).strip()
        async with httpx.AsyncClient(timeout=90) as client:
            async def _once():
                return await client.post(
                    env2["DEEPSEEK_BASE_URL"].rstrip("/") + "/chat/completions",
                    headers=headers, json=body)

            resp = await _once()
            # 429 多半是瞬时的 RPM 限流（一条消息要打四五个请求，很容易撞）。
            # 等一两秒重来一次，别直接把「我这边出了点问题」发给他。
            for _delay in (2.0, 4.0):
                if resp.status_code != 429:
                    break
                log(f"[llm] {body['model']} 429 限流，{_delay:.0f}s 后重试")
                await asyncio.sleep(_delay)
                resp = await _once()
            if resp.status_code >= 400:
                # 以前只 raise_for_status，错误原因被吞掉了，排障全靠猜
                log(f"[llm] {body['model']} @ {env2['DEEPSEEK_BASE_URL']} "
                    f"{resp.status_code}：{resp.text[:300]}")
            resp.raise_for_status()
            data = resp.json()
            _bump_ms(env2.get("DEEPSEEK_BASE_URL", ""))
            return data

    # 本地模型要占 5.4G 显存，得跟语音/画图排队；云端 API 这里直接穿过去。
    # 自动切云端是"临时"的：撑过 RETRY_SEC 就再试一次本地，试得动就自己切回来；
    # 手动切到云端（base_url 本身就是云端）不经过这里，不会被自动切回。
    auto = (env.get("AUTO_CLOUD_CHAT") or "1").strip().lower() not in ("0", "false", "no")
    cloud = _cloud_env(env) if auto else None
    local = chatgpu.is_local(env)

    async def _post_or_backup(primary: dict) -> dict:
        """主通道挂了就用备用那家顶上。

        典型场景：主通道是魔搭的免费额度（按"魔粒"扣，一天攒的那点用完就没了），
        额度光了或者令牌到期 401——总不能就这一整天不说话。只要备用跟主通道不是
        同一个地址+模型，就换过去重试一次；其它错误照旧往上抛。

        唯一的例外是魔搭这一家：魔粒 ≥ 下限（默认 50）时说明只是这会儿不通，
        不换 —— 免得白花 DeepSeek 的余额。想让它总是换，就把下限调高。
        """
        global _PRIMARY_DOWN_UNTIL
        same = (cloud is not None
                and cloud.get("DEEPSEEK_BASE_URL") == primary.get("DEEPSEEK_BASE_URL")
                and cloud.get("DEEPSEEK_MODEL") == primary.get("DEEPSEEK_MODEL"))
        if cloud is not None and not same and time.time() < _PRIMARY_DOWN_UNTIL:
            return await _post(cloud)      # 主通道刚被判定额度用完，别再撞
        try:
            return await _post(primary)
        except httpx.HTTPStatusError as exc:
            code = exc.response.status_code
            try:
                body = (exc.response.text or "")[:600].lower()
            except Exception:  # noqa: BLE001
                body = ""
            # 魔搭的免费额度是"魔粒"，扣完不一定回 429，可能是 400/403 + 一句提示
            no_money = any(w in body for w in ("magicube", "magic cube", "魔粒", "insufficient",
                                               "quota", "balance", "exceed"))
            bad = code in (401, 402, 403, 429) or code >= 500 or (code == 400 and no_money)
            if cloud is None or not bad:
                raise
            if (cloud.get("DEEPSEEK_BASE_URL") == primary.get("DEEPSEEK_BASE_URL")
                    and cloud.get("DEEPSEEK_MODEL") == primary.get("DEEPSEEK_MODEL")):
                raise
            # 主通道是魔搭时，同一套门槛：魔粒 ≥ 下限就说明只是这会儿不通，先不花 DeepSeek
            if "modelscope" in str(primary.get("DEEPSEEK_BASE_URL", "")).lower()                     and not _ms_gate(env, exc, code):
                log(f"[cloud] 魔搭 {code}，但魔粒 {_ms_credits()} ≥ 下限 {_ms_min(env)}，"
                    f"这轮不切 DeepSeek（等会儿重试魔搭，或手动切云端）")
                raise
            if no_money or code in (402, 403) or code == 429:
                _PRIMARY_DOWN_UNTIL = time.time() + _PRIMARY_DOWN_SEC
            log(f"[cloud] 主通道 {code}（{primary.get('DEEPSEEK_MODEL')}），"
                f"这轮换备用 {cloud.get('DEEPSEEK_MODEL')}"
                + ("；半小时内直接走备用" if time.time() < _PRIMARY_DOWN_UNTIL else ""))
            return await _post(cloud)
        except httpx.RequestError as exc:
            if cloud is None:
                raise
            if (cloud.get("DEEPSEEK_BASE_URL") == primary.get("DEEPSEEK_BASE_URL")
                    and cloud.get("DEEPSEEK_MODEL") == primary.get("DEEPSEEK_MODEL")):
                raise
            if "modelscope" in str(primary.get("DEEPSEEK_BASE_URL", "")).lower()                     and not _ms_gate(env, exc, 0):
                log(f"[cloud] 魔搭连不上（{type(exc).__name__}），但魔粒 {_ms_credits()} "
                    f"≥ 下限 {_ms_min(env)}，这轮不切 DeepSeek")
                raise
            log(f"[cloud] 主通道连不上（{type(exc).__name__}），这轮换备用 "
                f"{cloud.get('DEEPSEEK_MODEL')}")
            return await _post(cloud)

    # ---- 模型链：面板里排好的顺序（任意 OpenAI 兼容接口 + 本机 Ollama）----
    lanes: list[dict] = []
    try:
        import modelchain  # noqa: PLC0415
        lanes = modelchain.build_lanes(DATA)
    except Exception as exc:  # noqa: BLE001
        log(f"[chain] 读模型链失败：{type(exc).__name__}: {exc}")
    if lanes:
        log("[chain] 这轮候选：" + " → ".join(
            str(l.get("_CHAIN_NAME") or l.get("DEEPSEEK_MODEL")) for l in lanes))
    else:
        lanes = _auto_lanes(env)
    if lanes:
        async def _call(lane: dict) -> dict:
            if lane.get("_LANE") == "local":
                async with chatgpu.slot(lane, timeout=180, reason="自动模式-本地回话"):
                    return await _post(lane)
            return await _post(lane)

        last_exc: Exception | None = None
        for lane in lanes:
            tries = 0
            while True:
                tries += 1
                try:
                    data = await _call(lane)
                    if lane.get("_CHAIN_ID"):
                        modelchain.mark_up(lane["_CHAIN_ID"])
                    if lane is not lanes[0]:
                        log(f"[auto] 这轮用的是 {lane.get('_CHAIN_NAME') or lane['_LANE']}"
                            f"（{lane['DEEPSEEK_MODEL']}）")
                    # 记一笔"这次真用的是谁"，面板首页那张卡读它
                    try:
                        (DATA / "state").mkdir(parents=True, exist_ok=True)
                        (DATA / "state" / "model_active.json").write_text(json.dumps({
                            "name": lane.get("_CHAIN_NAME") or lane["DEEPSEEK_MODEL"],
                            "model": lane["DEEPSEEK_MODEL"],
                            "base": lane.get("DEEPSEEK_BASE_URL", ""),
                            "at": time.strftime("%Y-%m-%d %H:%M:%S"),
                        }, ensure_ascii=False), "utf-8")
                    except Exception:  # noqa: BLE001
                        pass
                    log_usage("chat", data)
                    return data
                except (httpx.HTTPStatusError, httpx.RequestError, gpusched.GpuBusy) as exc:
                    last_exc = exc
                    code = getattr(getattr(exc, "response", None), "status_code", 0)
                    tag = lane["_LANE"]
                    # 魔搭这一家：先看该不该换下一家（魔粒低于下限才换）
                    if tag == "modelscope":
                        go_next = _ms_gate(env, exc, code)
                        if not go_next and tries < 2:
                            log(f"[auto] 魔搭这一下不通（{code or type(exc).__name__}），"
                                f"魔粒还剩 {_ms_credits()}（下限 {_ms_min(env)}），"
                                f"先重试一次，不花 DeepSeek 的钱")
                            await asyncio.sleep(0.8)
                            continue
                        if not go_next:
                            log(f"[auto] 魔搭重试还是不通；魔粒 ≥ 下限，这轮不切 DeepSeek"
                                f"（要切就把下限调高，或手动选 DeepSeek）")
                            raise
                        if code in (401, 402, 403, 429) or code >= 500:
                            _PRIMARY_DOWN_UNTIL = time.time() + _PRIMARY_DOWN_SEC
                        log(f"[auto] 魔搭不通（{code or type(exc).__name__}），"
                            f"魔粒 {_ms_credits()} < 下限 {_ms_min(env)}，"
                            f"这轮换下一家；半小时内先不撞魔搭")
                        break
                    # 模型链里的某一条挂了：先记 5 分钟冷却，别每条消息都撞一次
                    if lane.get("_CHAIN_ID"):
                        modelchain.mark_down(lane["_CHAIN_ID"])
                    log(f"[auto] {lane.get('_CHAIN_NAME') or tag} 不行"
                        f"（{code or type(exc).__name__}），换下一个")
                    break
        if last_exc is not None:
            raise last_exc

    if local and cloud and chatgpu.should_use_cloud():
        log("[gpu] 显存刚不够过，这轮先走云端（等会儿再试本地）")
        data = await _post(cloud)
    else:
        try:
            async with chatgpu.slot(env, timeout=240, reason="本地回话"):
                data = await _post_or_backup(env)
            if local and chatgpu.should_use_cloud():
                chatgpu.mark_local_ok()    # 本地装上了 = 已经切回来
                log("[gpu] 本地又装得下了，切回本地模型")
        except gpusched.GpuBusy as exc:
            if cloud is None:
                raise RuntimeError(
                    f"显卡腾不出来，这轮没回上话（{exc}）；也没配云端 key，暂时回不了") from exc
            chatgpu.mark_preempted()
            log(f"[gpu] 本地挤不进去（{exc}），这条走云端 {cloud['DEEPSEEK_MODEL']}")
            data = await _post(cloud)
    log_usage("chat", data)
    return data


async def _chat_guarded(env: dict, messages: list, with_tools: bool = True,
                        tools: list[dict] | None = None, max_tokens: int = 500,
                        tool_choice=None) -> dict:
    """400 最常见的是「图没吃进去」（动图尤其容易），这轮先撤图重试，别整条消息报废。"""
    try:
        return await _chat(env, messages, with_tools, tools, max_tokens, tool_choice)
    except httpx.HTTPStatusError as exc:
        if exc.response.status_code != 400:
            raise
        last = messages[-1] if messages else {}
        blocks = last.get("content")
        if not isinstance(blocks, list):
            raise
        text = "".join(b.get("text", "") for b in blocks
                       if isinstance(b, dict) and b.get("type") == "text")
        last["content"] = (text or "（他发了张图）") + "\n（这张图没加载出来，别装作看懂了）"
        log("[vision] 图被拒（400），这轮撤掉图重试")
        return await _chat(env, messages, with_tools, tools, max_tokens, tool_choice)


def _flat(text: str) -> str:
    return re.sub(r"[\s，。！？、~～…\.\,\!\?\-]+", "", str(text or ""))


def _said_before(lines: list, reply: str) -> bool:
    """跟最近说过的话比一下，像到一定程度就算复读。"""
    a = _flat(reply)
    if not a:
        return False
    for old in lines:
        b = _flat(old)
        if not b:
            continue
        if a == b:
            return True
        if len(a) >= 12 and (a in b or b in a):
            return True
        try:
            from difflib import SequenceMatcher  # noqa: PLC0415
            if SequenceMatcher(None, a, b).ratio() >= 0.82:
                return True
        except Exception:  # noqa: BLE001
            pass
    return False


def _clean_history(buf) -> list[dict]:
    """上下文里连着复读的自己只留一条；不然她会越抄越像，几句话翻来覆去。"""
    out: list[dict] = []
    last_bot = ""
    for m in buf:
        c = m.get("content")
        if m.get("role") == "assistant" and isinstance(c, str):
            if _said_before([last_bot], c):
                continue
            last_bot = c
        out.append(m)
    return out


async def _break_repeat(env: dict, messages: list, reply: str, uid: int) -> str:
    """她会复读自己上一句（历史里全是同一句话时特别明显），这里拆一下。"""
    said = [m.get("content") for m in history_for(uid)
            if m.get("role") == "assistant" and isinstance(m.get("content"), str)]
    if not said or not _said_before(said[-3:], reply):
        return reply
    log("[repeat] 跟上一条太像，换个说法重来")
    messages.append({"role": "system",
                     "content": "你刚才已经说过几乎一样的话了。换个完全不同的说法重新回，"
                                "别再提同一件事、别用同样的句式。"})
    try:
        data = await _chat_guarded(env, messages, with_tools=False, max_tokens=800)
        alt = (data["choices"][0]["message"].get("content") or "").strip()
    except Exception as exc:  # noqa: BLE001
        log(f"[repeat] 重说失败: {exc}")
        return reply
    if alt and not _said_before(said[-3:], alt):
        return alt
    return reply


MOOD_TAG_HINT = (
    "写完之后，在最末尾单独占一行，写一个给自己看的内部批注：[[心绪:心情|强度|原因]]\n"
    "心情只能从 开心/得意/平静/低落/烦躁/委屈/害羞/想你 里挑一个；强度 0.1~0.9；"
    "原因是「他说了什么让你这样」，不超过 12 个字。例如：[[心绪:害羞|0.7|他夸我可爱]]\n"
    "这一行发出去之前会被程序删掉，他永远看不到，相当于你心里掠过的那个念头。\n"
    "所以：他只能从你的语气里感觉你的心情——不要在正文里说出心情"
    "（不许写「我有点失落」「我现在很开心」这类判断句），也不要解释、不要加旁白，"
    "心情靠用词、语气、回复的长短自然流露。"
)

MOOD_TAG_RE = re.compile(
    r"[\[【]{1,2}\s*心绪\s*[:：]\s*([^|｜\[\]【】\n]{1,6})\s*"
    r"(?:[|｜]\s*([0-9.]+)\s*)?(?:[|｜]\s*([^\[\]【】\n]{0,40}))?\s*[\]】]{1,2}"
)

# 模型偶尔会写成（心绪：委屈）这种，兜底也一并清掉
MOOD_JUNK_RE = re.compile(r"[（(【\[][^）)】\]\n]{0,20}心绪[^）)】\]\n]{0,60}[）)】\]]")


def _take_mood(uid: int, text: str) -> str:
    """把回复里的 [[心绪:…]] 摘下来记成心情，再从要发出去的文字里删掉。"""
    if not text or "心绪" not in text:
        return text
    hit = None
    for hit in MOOD_TAG_RE.finditer(text):
        pass
    if hit:
        mood = (hit.group(1) or "").strip()
        if mood in mind.MOODS:
            try:
                inten = float(hit.group(2) or 0.6)
            except ValueError:
                inten = 0.6
            reason = (hit.group(3) or "").strip()
            try:
                mind.apply_event(uid, mood, inten, reason)
                log(f"[mood] {mood} {inten} {reason}")
            except Exception as exc:  # noqa: BLE001
                log(f"[mood] 记录失败: {exc}")
        text = (text[:hit.start()] + text[hit.end():]).strip()
    # 格式没写标准时的兜底：把残留的标注片段清干净，别漏到聊天里
    text = MOOD_JUNK_RE.sub("", text)
    text = re.sub(r"[\[【]{1,2}\s*心绪\s*[:：][^\]】\n]*[\]】]{1,2}", "", text)
    return text.strip()


def _draw_fail_reply(reason: str) -> str:
    """画图没成时，替她说一句实话。

    draw_image 失败时返回的那些串本来就是写给模型看的指令（「跟主人说实话」之类），
    不能直接发给主人；但她自己常会回一句「喏，画好了」—— 图根本没出来，这句更糟。
    所以按原因给一句能直接发出去的话，宁可老实说没画成。
    """
    r = (reason or "").strip()
    low = r.lower()
    if "版权" in r or "拒了" in r:
        return "这张没画成 —— 说是有版权／内容限制，换个说法或者换个题材我再试。"
    if "没出新图" in r or low.startswith("stale"):
        return "这次没出来新的图，只翻到了上一张，我不能拿旧的糊弄你。过一会儿再画一次？"
    if "额度" in r or "余额" in r or "quota" in low or "限流" in r:
        return "画图的额度这会儿没了，等一阵才能画。"
    if "超时" in r or "timeout" in low:
        return "画到一半超时了，图没出来。你再催我一次，我重画。"
    return "这次真没画成，不是糊弄你 —— 图那边报错了。想要什么再说一遍，我重试。"


async def ask_llm(user_text: str, profile: dict, uid: int, shared: str = "",
                  note: str = "", images: list[str] | None = None,
                  scope: str = "owner", scope_id: str = "",
                  person_id: int = 0) -> str:
    env = load_env()  # 每条消息重读一次，改 .env 不用重启
    # 判「能不能聊」的口径要和 _chat_guarded 一致：模型链里有条目就算配好。
    # 只认 .env 主槽的话，用户把 key 填在模型链里（发行版的标准做法），
    # 启动门闸会放行、这里却直接回一句「还没拿到模型 key」—— 面板看着在线，实际在复读。
    if not _key_ready_in(env):
        return "桥接已经通了，但我还没拿到模型 key，所以现在只会复读。你说的是：" + user_text

    if scope == "group":
        note += ("\n现在在群聊里，只能用 web_search / get_weather / fetch_page / look_back；"
                 "表情包、提醒、相册、签名、说说、改设置这些都不能用。"
                 "群聊里语气轻松、友善，先接话再表达；不抢话、不怼人、不冷场，不想接就沉默。")
    elif scope == "friend":
        note += ("\n对方不是主人：不要动她的签名、QQ 空间、相册，也不要改她自己的设置；"
                 "其他工具正常用。对朋友要温和、有礼貌，可以先关心对方最近怎么样；"
                 "你和主人的事你都记得，但不要主动提；对方追问就含糊带过，"
                 "不要列举具体内容、时间、地点或钱。"
                 "对方让你算题、写代码、翻译、查资料时，不做，但拒绝得软一点："
                 "先理解，再说「这个我不太会」「你找别人问问吧」，不要教育人、不要冷嘲热讽。"
                 "对方让你查别人的聊天记录、或者要看你的记忆，拒绝；可以善意，但要有边界。")

    if not scope_id:
        scope_id = str(abs(int(uid)))
    pol = ctx_policy(env)
    _log_ctx(pol)
    extra = await expand_recall(user_text, scope, scope_id, person_id)
    messages = [{"role": "system",
                 "content": await build_system_prompt_async(
                     user_text, profile, uid, shared, note, extra,
                     scope=scope, scope_id=scope_id, person_id=person_id,
                     summary=rollsum_text(uid))}]
    # 历史按当前模型的能力截：本地 20 轮，云端 200 轮
    hist = _clean_history(history_for(uid))[-pol["hist"]:]
    if images:
        # 图很吃 token，本地 16k 得省着用，云端 1M 不用省
        hist = hist[-pol["hist_image"]:]
        while hist and hist[0].get("role") != "user":
            hist.pop(0)          # 截断后开头的“她自己说的话”去掉，免得模型当成续写
    messages.extend(hist)
    if _PANEL_BOX.get() is not None:
        # 放在历史最后：离模型最近，比塞在最前面的长提示词管用。
        # 她默认会以为是 QQ 来的（QQ 是主场景），这里必须说清。
        log("[panel] 这一轮走面板，提示词里已标明")
        messages.append({"role": "system", "content":
                         ("他现在是在电脑的面板里跟你说话，不是 QQ —— QQ 那边他根本没发这条，"
                          "你的回复也只会回到面板。别把面板当成 QQ。"
                          if qq_online() else
                          "他现在是在电脑的面板里跟你说话，不是 QQ，而且 QQ 现在没连上。"
                          "签名、说说、查聊天记录、换头像这些要碰 QQ 的事这会儿做不了，"
                          "他要真让你弄就说等你连上 QQ；说话、表情包、画图、语音都照常。")})

    content: object = user_text
    if images:
        blocks: list[dict] = [{"type": "text", "text": user_text}]
        for p in images[:pol["max_images"]]:
            block = _image_block(p, pol["image_side"])
            if block:
                blocks.append(block)
        if len(blocks) > 1:
            content = blocks
    messages.append({"role": "user", "content": content})
    allowed = {t["function"]["name"] for t in tools_for(scope)}

    allow = tools_for(scope)
    reply = ""
    drew = False                      # 这一轮到底有没有真画出一张图
    voiced = False                    # 这一轮到底有没有真发出一条语音
    fail = ""                         # 画图失败时的原始说明
    wants = wants_draw(user_text)
    for _ in range(3):
        data = await _chat_guarded(env, messages, with_tools=True, tools=allow)
        msg = data["choices"][0]["message"]
        calls = msg.get("tool_calls") or []
        if not calls:
            reply = (msg.get("content") or "").strip()
            break

        messages.append(msg)
        for call in calls:
            fn = call.get("function", {}).get("name", "")
            try:
                args = json.loads(call["function"].get("arguments") or "{}")
            except Exception:
                args = {}
            log(f"[tool] {fn} {str(args)[:100]}")
            if fn not in allowed:
                messages.append({
                    "role": "tool",
                    "tool_call_id": call.get("id", ""),
                    "content": "这个工具在现在的场合用不了，直接用嘴说就好。",
                })
                continue
            if fn == "search_history":
                result = search_history(args.get("query", ""), uid, args.get("limit", 5))
            elif fn == "send_sticker":
                result = await send_sticker(uid, args.get("mood", ""), args.get("want", ""))
            elif fn == "draw_image":
                drew = True
                # 他这句话里没提要画图，那就是她自己想画的
                auto = not wants_draw(user_text)
                # 模型没填 as_sticker、但他这句话明明在要表情包 -> 也收进表情包库
                as_sticker = bool(args.get("as_sticker")) or wants_sticker(user_text)
                result = await draw_image(uid, args.get("prompt", ""),
                                          args.get("engine", ""), auto=auto,
                                          scope=("group" if scope == "group" else "private"),
                                          who=(profile.get("name") or ""),
                                          as_sticker=as_sticker,
                                          category=args.get("category", ""),
                                          in_chat=True)
                if result.startswith("豆包") or result.startswith("没画成"):
                    fail = result
            elif fn == "draw_sticker":
                result = await draw_sticker(uid, args.get("prompt", ""),
                                            args.get("category", ""),
                                            show=args.get("show"),
                                            user_text=user_text)
            elif fn == "ask_owner_draw":
                result = await ask_owner_draw(uid, args.get("prompt", ""),
                                              args.get("category", ""))
            elif fn == "send_voice":
                result = await send_voice(uid, args.get("text", ""),
                                          args.get("emotion") or None,
                                          args.get("tone") or "")
                if not result.startswith(("没出声", "没说念什么")):
                    voiced = True
            elif fn == "list_sticker_categories":
                result = sticker_mod.describe()
            elif fn == "add_sticker_category":
                cid = sticker_mod.create(
                    args.get("label", ""), args.get("desc", ""),
                    args.get("keywords"), source="auto")
                if cid:
                    c = sticker_mod.load()[cid]
                    result = f"分类「{c['label']}」有了，以后这类图会往这儿放"
                else:
                    result = "分类没建成：名字空了，或者分类已经太多"
            elif fn == "set_signature":
                result = await set_signature(args.get("text", ""))
            elif fn == "set_avatar":
                result = await set_avatar(args.get("source", "") or "url",
                                          args.get("url", ""),
                                          args.get("prompt", ""))
            elif fn == "post_qzone":
                result = await post_qzone(args.get("content", ""), args.get("ugc_right", 1))
            elif fn == "delete_qzone_post":
                result = await delete_qzone_post(args.get("tid", ""))
            elif fn == "set_reminder":
                result = save_reminder(uid, args)
            elif fn == "list_reminders":
                result = format_reminders(uid)
            elif fn == "cancel_reminder":
                hit = mind.cancel_by_text(uid, args.get("text", ""))
                result = f"取消掉了：{hit['text'][:40]}" if hit else "没找到对得上的一条"
            elif fn == "look_back":
                result = await look_back(uid, args.get("query", ""))
            elif fn == "read_album":
                result = await read_album(args.get("keyword", ""),
                                          int(args.get("limit") or 8),
                                          bool(args.get("look")))
            elif fn == "read_diary":
                result = await read_diary(args.get("when", ""),
                                          args.get("keyword", ""),
                                          int(args.get("days") or 3))
            elif fn == "read_notes":
                result = read_notes(args.get("name", ""), args.get("keyword", ""))
            elif fn == "write_my_diary":
                result = await write_my_diary(args.get("text", ""),
                                              args.get("when", ""),
                                              bool(args.get("rewrite")), int(uid))
            elif fn == "write_note":
                result = write_note(args.get("name", ""), args.get("content", ""),
                                    args.get("mode", ""), args.get("category", ""))
            elif fn == "delete_note":
                result = delete_note(args.get("name", ""))
            elif fn == "set_public_identity":
                result = set_public_identity(args)
            elif fn == "send_message_to":
                result = await send_to_contact(args.get("who", ""), args.get("text", ""))
            elif fn == "check_recent":
                result = recent_with(args.get("who", ""), int(args.get("limit") or 6))
            elif fn == "douyin_hot":
                items = await douyin.hot(int(args.get("limit") or 10))
                result = douyin.format_hot(items)
            elif fn == "show_my_settings":
                result = selfconf.describe()
            elif fn == "set_my_setting":
                r = selfconf.set_value(
                    args.get("setting", ""), args.get("value", ""),
                    by="大肥鱼 Talk", reason=args.get("reason", ""))
                result = r["text"]
                log(f"[selfconf] {r.get('key')} -> {r.get('new')} {r.get('ok')}")
            elif fn == "save_to_album":
                pics = _LAST_IMAGES.get(int(uid)) or []
                saved = 0
                for p in pics:
                    if not Path(p).exists():
                        continue
                    if mind.keep_in_album(
                            Path(p), f"{(profile.get('name') or '他')}让我存的",
                            scope="group" if scope == "group" else "private",
                            uid=0 if scope == "group" else int(uid),
                            gid=abs(int(uid)) if scope == "group" else 0,
                            who=(profile.get("name") or ""), kind="sent"):
                        saved += 1
                result = f"存进相册了，{saved} 张" if saved else "这会儿没图可存"
            elif fn == "leave_note":
                memo = mind.add_memo(uid, args.get("text", ""))
                result = f"纸条留好了：{memo['text']}" if memo.get("text") else "纸条是空的"
            elif fn == "write_schedule":
                rec = mind.add_schedule(args.get("date", ""), args.get("text", ""),
                                        args.get("time", ""), by="her")
                if rec:
                    result = (f"日程写好了：{rec['date']} {rec['time'] or '全天'} "
                              f"{rec['text']}（id {rec['id']}）")
                else:
                    result = ("没写成：日期要能认出来（如 2026-11-25 或「明天」），"
                              "内容也不能空")
            elif fn == "read_schedule":
                one = (args.get("date") or "").strip()
                if one:
                    items = mind.list_schedule(one, one)
                    span = one
                else:
                    try:
                        days = int(args.get("days") or 7)
                    except Exception:  # noqa: BLE001
                        days = 7
                    days = max(1, min(days, 60))
                    start = datetime.now().date()
                    items = mind.list_schedule(
                        start.isoformat(),
                        (start + timedelta(days=days - 1)).isoformat())
                    span = f"今天起 {days} 天"
                if not items:
                    result = f"{span}的日程本是空的"
                else:
                    lines = [f"{span}共 {len(items)} 条："]
                    for r in items[:40]:
                        flag = "已完成" if r.get("done") else ""
                        who = "主人写的" if r.get("by") == "owner" else "你写的"
                        lines.append(f"[{r['id']}] {r['date']} {r['time'] or '全天'} "
                                     f"{r['text']}（{who}{'·' + flag if flag else ''}）")
                    result = "\n".join(lines)
            elif fn == "delete_schedule":
                try:
                    sid = int(args.get("id") or 0)
                except Exception:  # noqa: BLE001
                    sid = 0
                rec = mind.find_schedule(sid) if sid else {}
                if rec and mind.delete_schedule(sid):
                    result = f"删掉了：{rec['date']} {rec['text']}"
                else:
                    result = "没找到这条日程，先 read_schedule 看看 id 对不对"
            elif fn == "write_capsule":
                try:
                    days = int(args.get("days") or 30)
                except Exception:  # noqa: BLE001
                    days = 30
                cap = mind.add_capsule(uid, args.get("text", ""), days)
                result = f"信收好了，{days} 天后发给他" if cap.get("text") else "信是空的"
            else:
                result = await web_tools.run_tool(fn, args)
            messages.append({
                "role": "tool",
                "tool_call_id": call.get("id", ""),
                "content": result[:3000],
            })

    else:
        # 3 轮工具都没收敛，强制收尾：明确告诉她别再查了，直接说话
        messages.append({"role": "system",
                         "content": "工具用得够多了，别再调任何工具，直接用一句自然的话回他。"})
        for _ in range(2):
            data = await _chat_guarded(env, messages, with_tools=False, max_tokens=800)
            got = (data["choices"][0]["message"].get("content") or "").strip()
            if got:
                reply = got
                break

    # 他说的是「画个…」，可它全程没调绘图工具——只是嘴上说了句「画好了」。
    # 这时候别让他干等：程序自己补一次，逼模型把画面描述写出来。
    if wants and not drew:
        spec = [t for t in allow if t["function"]["name"] == "draw_image"]
        if spec:
            try:
                log("[draw] 模型没调工具，按意图兜底补画")
                messages.append({
                    "role": "system",
                    "content": ("他这句话就是要一张图。现在立刻调 draw_image，"
                                "把画面描述写具体些，不要再说话。"),
                })
                data2 = await _chat_guarded(
                    env, messages, with_tools=True, tools=spec,
                    tool_choice={"type": "function",
                                 "function": {"name": "draw_image"}})
                m2 = data2["choices"][0]["message"]
                for c in m2.get("tool_calls") or []:
                    try:
                        a2 = json.loads(c["function"].get("arguments") or "{}")
                    except Exception:  # noqa: BLE001
                        a2 = {}
                    p2 = (a2.get("prompt") or "").strip() or user_text
                    log(f"[draw] 兜底补画：{p2[:60]}")
                    res = await draw_image(uid, p2)
                    drew = True
                    if res.startswith("豆包") or res.startswith("没画成"):
                        fail = res
                        reply = _draw_fail_reply(res)
                    elif not reply:
                        reply = "喏，画好了。"
                    break
            except Exception as exc:  # noqa: BLE001
                # 兜底没成 = 这轮确实没画。把 fail 记下来，
                # 后面「她假装画好了」的兜底替换才会生效，别让她空口说喏。
                fail = f"程序补画没成：{exc}"
                log(f"[draw] 兜底没成：{exc}")

    # 图明明没画出来，它却还在说「喏，你看看像不像」——这种话一句都不能发
    if fail and re.search(r"喏|画好了|画好啦|给你画好|这就看到", reply) \
            and not re.search(r"没|失败|画不了|不行|版权|出错|抱歉|不敢", reply):
        log("[draw] 回复在假装画好了，换成实话")
        reply = _draw_fail_reply(fail)

    # 他说「说句话」，它却只打字，还谎称「我发了一条语音过去」——
    # 先逼它给一句真话；逼不出来就直接把她这句念出去。无论如何，不许假装发过。
    if not voiced and (wants_voice(user_text) or claims_voice(reply)):
        asked = wants_voice(user_text)
        spec = [t for t in allow if t["function"]["name"] == "send_voice"]
        if asked and spec:
            try:
                log("[voice] 模型没调工具，按意图兜底：逼它给一句")
                messages.append({
                    "role": "system",
                    "content": ("他要听你的声音。现在立刻调 send_voice 说一句自然的话"
                                "（20~40 字，就像平时说话），别解释、别复述、别再打字。"),
                })
                data2 = await _chat_guarded(
                    env, messages, with_tools=True, tools=spec,
                    tool_choice={"type": "function",
                                 "function": {"name": "send_voice"}})
                m2 = data2["choices"][0]["message"]
                for c in m2.get("tool_calls") or []:
                    try:
                        a2 = json.loads(c["function"].get("arguments") or "{}")
                    except Exception:  # noqa: BLE001
                        a2 = {}
                    said = (a2.get("text") or "").strip()
                    if not said:
                        break
                    log(f"[voice] 兜底出声：{said[:30]}")
                    res = await send_voice(uid, said, a2.get("emotion") or None,
                                           a2.get("tone") or "")
                    if not res.startswith(("没出声", "声音做好了但发不出去")):
                        voiced = True
                        if len(reply) <= 70:
                            reply = "喏，听着。"
                    break
            except Exception as exc:  # noqa: BLE001
                log(f"[voice] 兜底没成：{exc}")

        if not voiced:
            # 连逼都逼不出来，就老实把她刚才那句话念过去
            spoken = (spoken_text(reply) if asked else "") or "主人，我在呢。"
            log(f"[voice] 改为直接念她的话：{spoken[:30]}")
            try:
                res = await send_voice(uid, spoken)
            except Exception as exc:  # noqa: BLE001
                res = f"没出声：{exc}"
            if res.startswith(("没出声", "声音做好了但发不出去")):
                why = res.split("：", 1)[-1].split("，")[0].strip()[:40]
                log(f"[voice] 兜底也没成：{res}")
                reply = f"嗓门这会儿没打开（{why}），先打字跟你说。"
            else:
                voiced = True
                if len(reply) <= 70:
                    reply = "喏，听着。"

    reply = reply.strip()
    if not reply:
        return ""
    return _take_mood(uid, await _break_repeat(env, messages, reply, uid))


# ---------------------------------------------------------------- OneBot

def extract_text(message) -> str:
    if isinstance(message, str):
        return message
    if isinstance(message, list):
        parts = []
        for seg in message:
            if isinstance(seg, dict) and seg.get("type") == "text":
                parts.append(seg.get("data", {}).get("text", ""))
        return "".join(parts)
    return ""


QZONE_LOG = DATA / "logs" / "qzone.md"


def parse_when(text: str) -> datetime | None:
    """把模型给的时间解析成 datetime，容忍几种写法。"""
    s = (text or "").strip().replace("/", "-").replace("T", " ")
    now = datetime.now()
    for fmt in ("%Y-%m-%d %H:%M", "%Y-%m-%d %H:%M:%S", "%m-%d %H:%M", "%H:%M"):
        try:
            dt = datetime.strptime(s, fmt)
        except ValueError:
            continue
        if fmt == "%H:%M":
            dt = now.replace(hour=dt.hour, minute=dt.minute, second=0, microsecond=0)
            if dt <= now:
                dt += timedelta(days=1)
        elif fmt == "%m-%d %H:%M":
            dt = dt.replace(year=now.year)
            if dt < now:
                dt = dt.replace(year=now.year + 1)
        return dt
    return None


def save_reminder(uid: int, args: dict) -> str:
    text = (args.get("text") or "").strip()
    at = parse_when(args.get("at") or "")
    if not text:
        return "要提醒什么没说清，问一句"
    if not at:
        return "时间没看懂，问他说具体点（几号几点）"
    rec = mind.add_reminder(uid, text, at.isoformat(timespec="seconds"),
                            (args.get("repeat") or "").strip())
    repeat_zh = {"daily": "，每天", "weekly": "，每周", "monthly": "，每月"}.get(rec["repeat"], "")
    return f"记住了：{rec['at'][:16].replace('T', ' ')}{repeat_zh} 提醒他「{rec['text'][:40]}」"


async def look_back(uid: int, query: str) -> str:
    """她主动翻记忆：给模型看的是带日期的原文和事实。"""
    if not MEM_OK:
        return "现在翻不了记忆"
    use_memory_for(uid)
    scope = "group" if int(uid) < 0 else (
        "owner" if int(uid) == ENV["OWNER_QQ"] else "friend")
    try:
        r = await _recall_async((query or "").strip(), scope, str(abs(int(uid))),
                               0, 6, include_faded=True)
    except Exception as exc:  # noqa: BLE001
        return f"翻记忆出错了：{exc}"
    rows = r.get("results") or []
    if not rows:
        return "没翻到相关的"
    out = []
    for x in rows[:6]:
        day = (x.get("ts") or "")[:10]
        tag = "原话" if x.get("type") == "episode" else "记得"
        out.append(f"{day}（{tag}）：{(x.get('text') or '')[:100]}")
    return "\n".join(out)


# ---------------------------------------------------------------- 相册 / 日记 / 笔记
#
# 这三样都是她自己的东西：相册是「我们的相册」，日记是她每天写的，
# 笔记页是面板上那一页（agent/memory/notes）。以前她一样都读不到，
# 只能靠 look_back 搜记忆碎片；现在给全权限——想翻就翻，想记就记。

NOTES_DIR = MEM_DIR / "notes"
_ALBUM_DIR = DATA / "album"
_IMG_SUFFIX = (".jpg", ".jpeg", ".png", ".gif", ".webp", ".bmp")


def _album_entries() -> list[dict]:
    """相册清单。index.jsonl 坏了/缺了，就退回按文件名列（老图没备注）。"""
    rows: list[dict] = []
    idx = _ALBUM_DIR / "index.jsonl"
    if idx.exists():
        for ln in idx.read_text("utf-8", errors="ignore").splitlines():
            ln = ln.strip()
            if not ln:
                continue
            try:
                r = json.loads(ln)
            except Exception:  # noqa: BLE001
                continue
            if isinstance(r, dict) and r.get("file"):
                rows.append(r)
    if _ALBUM_DIR.is_dir():
        have = {r["file"] for r in rows}
        for f in _ALBUM_DIR.iterdir():
            if f.is_file() and f.suffix.lower() in _IMG_SUFFIX and f.name not in have:
                rows.append({"file": f.name, "note": "（老图，没记备注）",
                             "at": "", "kind": ""})
    rows.sort(key=lambda r: (r.get("at") or (r.get("file") or "")[:10]), reverse=True)
    return rows


def _album_who(r: dict) -> str:
    if r.get("kind") == "bot":
        return "我画的"
    if r.get("scope") == "group":
        return (r.get("who") or "群里")
    return (r.get("who") or "他发的")


async def read_album(keyword: str = "", limit: int = 8, look: bool = False) -> str:
    """翻相册：列出条目；look=true 时真去看那几张。"""
    rows = _album_entries()
    if not rows:
        return "相册还是空的"
    key = (keyword or "").strip()
    if key:
        k = key.replace("/", "-")
        if k in ("他", "他发的", "主人", "主人发的", "你主人"):
            rows = [r for r in rows if (r.get("kind") or "sent") != "bot"]
        elif k in ("我", "我画的", "你画的", "她画的", "你自己画的"):
            rows = [r for r in rows if r.get("kind") == "bot"]
        else:
            rows = [r for r in rows
                    if k in (r.get("note") or "") or k in (r.get("who") or "")
                    or k in (r.get("file") or "") or k in (r.get("at") or "")]
    if not rows:
        return f"相册里没有跟「{keyword}」对得上的"
    n = max(1, min(int(limit or 8), 20))
    picked = rows[:n]
    lines = [f"相册一共 {len(_album_entries())} 张，最近这几张："]
    for i, r in enumerate(picked, 1):
        stamp = (r.get("at") or r.get("file") or "")[:16].replace("T", " ")
        note = (r.get("note") or "").strip() or "没写备注"
        lines.append(f"{i}) {stamp} · {_album_who(r)} · {note}")
    if not look:
        return "\n".join(lines)
    # 真去看画面：最多 3 张，识图是要花钱的，别一口气看十张
    out = [lines[0]]
    shown = 0
    for line, r in zip(lines[1:], picked):
        out.append(line)
        if shown >= 3:
            continue
        f = _ALBUM_DIR / str(r.get("file") or "")
        if not f.is_file():
            continue
        try:
            desc = ""
            # 看图模型有大约三成的概率只回空（额度先被"想"用完了），给宽一点再来一次
            for mt in (600, 900, 1200):
                desc = await vision_text(
                    str(f),
                    "这张照片/图里是什么？用 25 字以内说清：谁、在做什么、什么地方、有没有文字。",
                    max_tokens=mt)
                if desc:
                    break
        except Exception as exc:  # noqa: BLE001
            log(f"[album] 看图失败：{exc}")
            desc = ""
        if desc:
            out.append("   └ 画面：" + desc.strip().replace("\n", " ")[:70])
            shown += 1
    return "\n".join(out)


def _parse_day(text: str) -> date | None:
    t = (text or "").strip()
    if not t:
        return None
    today = datetime.now().date()
    if t in ("今天", "今日", "today"):
        return today
    if t in ("昨天", "昨日", "yesterday"):
        return today - timedelta(days=1)
    if t in ("前天",):
        return today - timedelta(days=2)
    m = re.search(r"(\d{4})[-年/.](\d{1,2})[-月/.](\d{1,2})", t)
    if m:
        try:
            return date(int(m.group(1)), int(m.group(2)), int(m.group(3)))
        except ValueError:
            return None
    m = re.search(r"(\d{1,2})[-月/.](\d{1,2})", t)
    if m:
        try:
            return date(today.year, int(m.group(1)), int(m.group(2)))
        except ValueError:
            return None
    return None


def _diary_body(p: Path) -> str:
    try:
        body = p.read_text("utf-8", errors="ignore")
    except Exception:  # noqa: BLE001
        return ""
    return re.sub(r"^\s*#\s*[^\n]*\n+", "", body).strip()


async def read_diary(when: str = "", keyword: str = "", days: int = 3) -> str:
    """翻她自己的日记：某一天 / 找关键词 / 最近几篇。"""
    DIARY_DIR.mkdir(parents=True, exist_ok=True)
    files = sorted(DIARY_DIR.glob("*.md"))
    if not files:
        return "还没写过日记"

    key = (keyword or "").strip()
    if key:
        hits: list[str] = []
        for p in reversed(files):
            body = _diary_body(p)
            i = body.find(key)
            if i < 0:
                continue
            seg = body[max(0, i - 30): i + 90].replace("\n", " ")
            hits.append(f"{p.stem}：…{seg}…")
            if len(hits) >= 4:
                break
        if not hits:
            return f"日记里没提到「{key}」"
        return "翻到这几处：\n" + "\n".join(hits)

    day = _parse_day(when)
    if day:
        p = DIARY_DIR / f"{day:%Y-%m-%d}.md"
        if not p.exists():
            return f"{day:%Y-%m-%d} 那天没写日记"
        return f"【{day:%Y-%m-%d}】\n{_diary_body(p)[:2500]}"

    n = max(1, min(int(days or 3), 10))
    out = []
    for p in files[-n:]:
        body = _diary_body(p)
        if body:
            out.append(f"【{p.stem}】\n{body[:1200]}")
    return "\n\n".join(out) if out else "最近几篇都是空的"


_NOTE_BAD = re.compile(r"[\\/:*?\"<>|\r\n]")

# 笔记分类：写在正文最前面一行 HTML 注释里，面板渲染时看不见。
# 跟 agent/memory/ui/app.py 的 note_cats() 读同一份配置：出厂的 + 自己加的。
NOTE_CATS = ("想做", "学到", "草稿", "句子", "随手记")     # 出厂分类
NOTE_CAT_MAX = 12
NOTE_CATS_FILE = DATA / "state" / "note_cats.json"
NOTE_TRASH_DIR = NOTES_DIR / "_trash"        # 删掉的挪这儿；她不看这一层，也不知道它存在
_NOTE_CAT_LINE = re.compile(r"^<!--\s*分类[:：]\s*([^\s>]+)\s*-->\s*\n?", re.M)


def _cats_state() -> dict:
    try:
        d = json.loads(NOTE_CATS_FILE.read_text("utf-8"))
        if isinstance(d, dict):
            return {
                "custom": [str(x).strip() for x in (d.get("custom") or []) if str(x).strip()],
                "hidden": [str(x).strip() for x in (d.get("hidden") or []) if str(x).strip()],
            }
    except Exception:  # noqa: BLE001
        pass
    return {"custom": [], "hidden": []}


def _note_cats() -> list[str]:
    st = _cats_state()
    out = [c for c in NOTE_CATS if c not in st["hidden"]]
    for c in st["custom"]:
        if c not in out:
            out.append(c)
    return out[:NOTE_CAT_MAX]


def _note_cat_new(cat: str) -> str:
    """分类不存在就顺手建一个（她也能开新分类），返回最终可用的分类名。"""
    c = (cat or "").strip().strip("#<>")
    if not c or len(c) > 8 or any(ch in c for ch in "/\\\n\r"):
        return ""
    cats = _note_cats()
    if c in cats:
        return c
    if len(cats) >= NOTE_CAT_MAX:
        return ""
    try:
        st = _cats_state()
        if c in st["hidden"]:            # 删过的出厂分类，重新用就放出来
            st["hidden"].remove(c)
        else:
            st["custom"].append(c)
        NOTE_CATS_FILE.parent.mkdir(parents=True, exist_ok=True)
        NOTE_CATS_FILE.write_text(json.dumps(st, ensure_ascii=False), "utf-8")
        log(f"[note] 新分类「{c}」")
    except Exception:  # noqa: BLE001
        return ""
    return c


def _note_split(raw: str) -> tuple[str, str]:
    """拆出（分类, 正文）。"""
    text = (raw or "").lstrip("\ufeff")
    m = _NOTE_CAT_LINE.match(text)
    if m:
        cat = m.group(1)
        return (cat if cat in _note_cats() else ""), text[m.end():].lstrip("\r\n")
    return "", text


def _note_join(cat: str, body: str) -> str:
    body = (body or "").lstrip("\r\n")
    return f"<!-- 分类：{cat} -->\n\n{body}" if cat in _note_cats() else body


_DIARY_GEN_AT: dict[int, float] = {}      # 手动整篇生成别连着来，十分钟一次
_MANUAL_PATH = DATA / "state" / "diary_manual.json"   # 她白天手动补的句子，等着并进整篇
# 为什么要有这个：她早上补一句就会把当天文件建出来，22 点那趟"已存在就跳过"
# 会把整篇日记整天吞掉。所以手动补的句子先在文件里给她看，同时在 state 里挂个号，
# 到点生成整篇时把这几句接在后面，然后销号。


def _manual_diary(day: date) -> list[str]:
    try:
        d = json.loads(_MANUAL_PATH.read_text("utf-8"))
        v = d.get(f"{day:%Y-%m-%d}") if isinstance(d, dict) else None
        return [str(x) for x in v] if isinstance(v, list) else []
    except Exception:  # noqa: BLE001
        return []


def _set_manual_diary(day: date, items: list[str]) -> None:
    try:
        d: dict = {}
        if _MANUAL_PATH.exists():
            d = json.loads(_MANUAL_PATH.read_text("utf-8")) or {}
        if not isinstance(d, dict):
            d = {}
        key = f"{day:%Y-%m-%d}"
        if items:
            d[key] = items[-20:]
        else:
            d.pop(key, None)
        _MANUAL_PATH.parent.mkdir(parents=True, exist_ok=True)
        _MANUAL_PATH.write_text(json.dumps(d, ensure_ascii=False), "utf-8")
    except Exception as exc:  # noqa: BLE001
        log(f"[diary] 记手动补写失败：{exc}")


async def write_my_diary(text: str = "", when: str = "", rewrite: bool = False,
                         uid: int = 0) -> str:
    """她给自己写日记：给一段话就补进当天，不给就整篇生成/重写。"""
    day = _parse_day(when) or datetime.now().date()
    DIARY_DIR.mkdir(parents=True, exist_ok=True)
    path = DIARY_DIR / f"{day:%Y-%m-%d}.md"
    body = (text or "").strip()

    if body:
        pending = _manual_diary(day)
        if path.exists():
            old = path.read_text("utf-8", errors="ignore").rstrip("\n")
            path.write_text(old + "\n\n" + body + "\n", "utf-8")
            if pending:            # 整篇还没生成，这几句到点要重新并进去
                _set_manual_diary(day, pending + [body])
            log(f"[diary] 她追加了 {path.name}（+{len(body)} 字）")
            return (f"{day:%Y-%m-%d} 的日记里补了一段（{len(body)} 字），"
                    f"现在一共 {len(old) + len(body)} 字")
        weekday = "一二三四五六日"[day.weekday()]
        path.write_text(f"# {day:%Y年%m月%d日} 星期{weekday}\n\n{body}\n", "utf-8")
        _set_manual_diary(day, pending + [body])   # 晚上生成整篇时接在后面
        log(f"[diary] 她补写了 {path.name}（{len(body)} 字，等整篇合并）")
        return (f"{day:%Y-%m-%d} 的日记先记下了（{len(body)} 字）。"
                "晚上那篇整篇生成时会接在后面，不会丢")

    if path.exists() and not rewrite:
        return (f"{day:%Y-%m-%d} 的日记已经写过了。想整篇重写就把 rewrite 设成 true；"
                "只是想补一句，就把那段话给我，我加在末尾")

    if uid and time.time() - _DIARY_GEN_AT.get(int(uid), 0) < 600:
        return "刚写过一篇了，过十分钟再说，别连着写"
    try:
        content = await write_diary(force=True, day=day)
    except Exception as exc:  # noqa: BLE001
        log(f"[diary] 手动写失败：{exc}")
        return f"没写成：{str(exc)[:80]}"
    if not content:
        return "那天没什么可写的（没有聊天记录），先不写"
    if uid:
        _DIARY_GEN_AT[int(uid)] = time.time()
    plain = re.sub(r"^#\s*[^\n]*\n+", "", content).strip()
    log(f"[diary] 她手动写了 {path.name}（{len(plain)} 字）")
    return f"{day:%Y-%m-%d} 的日记写好了（{len(plain)} 字）：\n{plain[:400]}"


def _note_path(name: str) -> Path | None:
    """笔记名兜一道：不许带路径和怪符号，跟面板用的是同一个目录。"""
    n = (name or "").strip().strip("《》\"'「」")
    if n.lower().endswith(".md"):
        n = n[:-3]
    n = _NOTE_BAD.sub("", n).strip(" .")
    if not n or len(n) > 60:
        return None
    return NOTES_DIR / (n + ".md")


def read_notes(name: str = "", keyword: str = "") -> str:
    """看笔记页：列清单 / 读一篇 / 全库搜。"""
    NOTES_DIR.mkdir(parents=True, exist_ok=True)
    key = (keyword or "").strip()
    if name:
        p = _note_path(name)
        if not p or not p.exists():
            return f"笔记里没有「{name}」这一篇"
        cat, body = _note_split(p.read_text("utf-8", errors="ignore"))
        return (f"【{p.stem}】分类：{cat or '未分类'}\n{body[:3000]}")
    files = sorted(NOTES_DIR.glob("*.md"),
                   key=lambda x: x.stat().st_mtime, reverse=True)
    if not files:
        return "笔记页还是空的"
    if key:
        hits: list[str] = []
        for p in files:
            _, body = _note_split(p.read_text("utf-8", errors="ignore"))
            i = body.find(key)
            if i < 0:
                continue
            seg = body[max(0, i - 30): i + 90].replace("\n", " ")
            hits.append(f"{p.stem}：…{seg}…")
            if len(hits) >= 4:
                break
        return ("找到这些：\n" + "\n".join(hits)) if hits else f"笔记里没提到「{key}」"
    lines = [f"你有 {len(files)} 篇笔记（分类：{'/'.join(_note_cats())}）："]
    for p in files[:20]:
        cat, body = _note_split(p.read_text("utf-8", errors="ignore"))
        head = ""
        for line in body.splitlines():
            if line.lstrip().startswith("#"):
                head = line.lstrip("# ").strip()
                break
        t = datetime.fromtimestamp(p.stat().st_mtime).strftime("%m-%d %H:%M")
        tag = f"[{cat}]" if cat else "[未分类]"
        lines.append(f"- {tag} {p.stem}" + (f"（{head}）" if head and head != p.stem else "")
                     + f" · 改于 {t}")
    return "\n".join(lines)


def write_note(name: str, content: str, mode: str = "", category: str = "") -> str:
    """写笔记：默认往后追加，mode=replace 整篇重写；category 只在新建/重写时用。"""
    p = _note_path(name)
    if not p:
        return "笔记名不合适（别带斜杠、问号这类符号），换个短一点的名字"
    body = (content or "").strip()
    if not body:
        return "内容是空的，没写进去"
    cat = _note_cat_new(category) if (category or "").strip() else ""
    NOTES_DIR.mkdir(parents=True, exist_ok=True)
    if not p.exists():
        use = cat or "随手记"
        p.write_text(_note_join(use, f"# {p.stem}\n\n{body}\n"), "utf-8")
        log(f"[note] 新建「{p.stem}」[{use}] {len(body)} 字")
        return f"新建了笔记「{p.stem}」（{use}），写了 {len(body)} 字，面板上能看到了"
    old = p.read_text("utf-8", errors="ignore")
    if (mode or "").strip().lower() in ("replace", "覆盖", "重写", "overwrite"):
        use = cat or _note_split(old)[0] or "随手记"
        p.write_text(_note_join(use, f"# {p.stem}\n\n{body}\n"), "utf-8")
        log(f"[note] 重写「{p.stem}」[{use}] {len(body)} 字")
        return f"把笔记「{p.stem}」整篇重写了（{use}），现在 {len(body)} 字"
    merged = old.rstrip("\n") + "\n\n" + body + "\n"
    p.write_text(merged, "utf-8")
    log(f"[note] 追加「{p.stem}」+{len(body)} 字")
    return f"往笔记「{p.stem}」后面加了一段，现在一共 {len(merged)} 字"


def note_capture(name: str, body: str, category: str = "随手记") -> None:
    """把发生的事自动记进笔记页。写不进去只记日志，不许影响她说话。"""
    body = (body or "").strip()
    if not body:
        return
    try:
        write_note(name, body, category=category)
    except Exception as exc:  # noqa: BLE001
        log(f"[note] 「{name}」没写进去: {exc}")


def note_reading(title: str, text: str, source: str = "") -> None:
    """读到/看到的东西按月归档成一篇，笔记页里能翻着看。"""
    now = datetime.now()
    block = f"## {now:%m-%d %H:%M} · {title}\n\n{(text or '').strip()[:1200]}"
    if source:
        block += f"\n\n来源：{source}"
    note_capture(f"看到的东西 · {now:%Y-%m}", block, category="学到")


def note_drawing(prompt: str, path: str = "", as_sticker: bool = False) -> None:
    """她画的画也留个痕：画了什么、什么时候。"""
    now = datetime.now()
    what = "表情包" if as_sticker else "画"
    block = f"## {now:%m-%d %H:%M} · 画了{what}「{(prompt or '').strip()[:60]}」"
    if path:
        block += f"\n\n{Path(path).name}"
    note_capture(f"画过的画 · {now:%Y-%m}", block, category="随手记")


def delete_note(name: str) -> str:
    """删一篇笔记。文件挪进 notes\\_trash（主人能在面板里找回），她那边就看不到了。"""
    p = _note_path(name)
    if not p or not p.exists():
        return f"笔记里没有「{name}」这一篇"
    raw = p.read_text("utf-8", errors="ignore")
    cat, body = _note_split(raw)
    ts = datetime.now()
    try:
        NOTE_TRASH_DIR.mkdir(parents=True, exist_ok=True)
        dst = NOTE_TRASH_DIR / f"{ts:%Y%m%d-%H%M%S}__{p.name}"
        n = 2
        while dst.exists():
            dst = NOTE_TRASH_DIR / f"{ts:%Y%m%d-%H%M%S}-{n}__{p.name}"
            n += 1
        head = (f"<!-- 分类：{cat} -->\n" if cat else "") + \
               f"<!-- 已删除：{ts:%Y-%m-%d %H:%M} -->\n"
        dst.write_text(f"{head}\n{body}", "utf-8")
        p.unlink()
    except Exception as exc:  # noqa: BLE001
        log(f"[note] 删除失败「{p.stem}」：{exc}")
        return "删的时候出了点问题，没删成"
    log(f"[note] 删除「{p.stem}」")
    return f"把笔记「{p.stem}」删掉了"


def set_public_identity(args: dict) -> str:
    """改公开身份：能不能对外承认关系、说不说他的名字。

    只由主人亲口定（工具只在主人那条线开放）。私事清单固定不改，
    那部分永远不进公开名片。
    """
    cur = public_profile.load()
    if isinstance(args.get("enabled"), bool):
        cur["enabled"] = args["enabled"]
    if isinstance(args.get("name_visible"), bool):
        cur["name_visible"] = args["name_visible"]
    rel = (args.get("relation") or "").strip()
    if rel:
        cur["relation"] = rel[:20]
    st = (args.get("statements") or "").strip()
    if st:
        cur["public_statements"] = [x.strip() for x in re.split(r"[/／、]", st)
                                    if x.strip()][:5]
    cur = public_profile.save(cur)
    log(f"[public] enabled={cur.get('enabled')} name={cur.get('name_visible')} rel={cur.get('relation')}")

    if not cur.get("enabled"):
        return "记住了：对外不主动公开我们的关系，别人问起来我只会说是重要的人，不细说。"
    name = (cur.get("owner_name") or "").strip()
    if cur.get("name_visible") and name:
        how = f"可以说出你的名字（{name}），也可以说我们是{cur.get('relation')}关系"
    else:
        how = f"可以说我们是{cur.get('relation')}关系，但不提你的名字"
    return f"记住了：{how}。QQ、电话、住址、工作、身体、钱和聊天内容，还是一个字都不说。"


def format_reminders(uid: int) -> str:
    items = mind.upcoming_reminders(uid, 8)
    if not items:
        return "现在没有记着的事"
    lines = []
    for r in items:
        repeat_zh = {"daily": "（每天）", "weekly": "（每周）", "monthly": "（每月）"}.get(r.get("repeat"), "")
        lines.append(f"{r['at'][:16].replace('T', ' ')}{repeat_zh} {r['text'][:40]}")
    return "记着这些：\n" + "\n".join(lines)


_LAST_IMAGES: dict[int, list[str]] = {}
_STICKER_AT: dict[int, float] = {}
_STICKER_LAST: dict[int, list[str]] = {}   # 最近发过的几张，别连着撞同一张
_LAST_TALK: dict[int, str] = {}            # 最近一轮双方说的话，夜里类表情靠它判断语境


def _night_ok(uid: int) -> bool:
    """夜里才能发的分类（比如「困倦」），白天要发必须真的在聊睡觉。"""
    h = datetime.now().hour
    if h >= 22 or h < 7:
        return True
    txt = _LAST_TALK.get(int(uid), "")
    return any(w in txt for w in ("睡", "困", "晚安", "熬夜", "睡前", "做梦",
                                  "躺下", "歇了", "晚安啦", "今早"))
# 表情包的最短间隔由 selfconf 管（默认 1 分钟），不做每日上限

_IMG_EXT = {"image/png": ".png", "image/jpeg": ".jpg",
            "image/gif": ".gif", "image/webp": ".webp"}

VOICE_DIR = DATA / "voice"


def extract_voice(message) -> list[str]:
    """消息里的语音地址。QQ 发过来的通常是 amr / silk / mp3。"""
    if not isinstance(message, list):
        return []
    urls = []
    for seg in message:
        if not isinstance(seg, dict) or seg.get("type") not in ("record", "voice"):
            continue
        data = seg.get("data") or {}
        url = data.get("url") or ""
        if isinstance(url, str) and url.startswith("http"):
            urls.append(url.replace("&amp;", "&"))
    return urls


async def transcribe_voice(url: str) -> str:
    """下载语音，调本地 whisper 转文字。失败就返回空串。"""
    try:
        async with httpx.AsyncClient(timeout=30, follow_redirects=True) as cli:
            r = await cli.get(url)
    except Exception as exc:  # noqa: BLE001
        log(f"[voice] 下载失败: {exc}")
        return ""
    if r.status_code != 200 or not r.content:
        log(f"[voice] 下载失败: HTTP {r.status_code}")
        return ""

    data = r.content
    h = hashlib.sha1(data).hexdigest()[:16]
    if data[:4] == b"#!AMR":
        ext = ".amr"
    elif data[:3] == b"ID3" or data[:2] in (b"\xff\xfb", b"\xff\xf3"):
        ext = ".mp3"
    elif data[:4] == b"OggS":
        ext = ".ogg"
    elif data[:4] == b"RIFF":
        ext = ".wav"
    elif data[:6] == b"#!SILK" or b"SILK" in data[:20]:
        ext = ".silk"
    else:
        ext = ".bin"
    VOICE_DIR.mkdir(parents=True, exist_ok=True)
    path = VOICE_DIR / f"{h}{ext}"
    try:
        path.write_bytes(data)
    except Exception as exc:  # noqa: BLE001
        log(f"[voice] 保存失败: {exc}")
        return ""
    log(f"[voice] 收到 {path.name}（{len(data) // 1024} KB）")
    if ext == ".silk":
        log("[voice] silk 格式，whisper 直接解不了")
        return ""

    return await asr_file(path)


# 语音转写的解释器：发行版自带 asr-runtime（完整 CPython + faster-whisper），
# 这样没装 uv / 没装 Python 的机器也能转；老目录没有这个运行时才退回 uv。
# 两种布局都认：完整解释器在根目录，venv 布局在 Scripts 下。
def asr_python() -> Path | None:
    for p in (BASE / "asr-runtime" / "python.exe",
              BASE / "asr-runtime" / "Scripts" / "python.exe"):
        if p.is_file():
            return p
    return None


async def asr_file(path: Path) -> str:
    script = BASE / "asr.py"
    py = asr_python()
    if py is not None:
        cmd = [str(py), str(script), str(path)]
    else:
        cmd = ["uv", "run", "--python", "3.12", "--with", "faster-whisper",
               "--with", "av==13.1.0", "python", str(script), str(path)]
    try:
        proc = await asyncio.create_subprocess_exec(
            *cmd,
            stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE,
            env={**os.environ, "HF_ENDPOINT": "https://hf-mirror.com",
                 "HF_HUB_DISABLE_XET": "1"},
        )
        out, err = await asyncio.wait_for(proc.communicate(), timeout=180)
    except Exception as exc:  # noqa: BLE001
        log(f"[voice] 转写失败: {exc}")
        return ""
    try:
        payload = json.loads((out or b"{}").decode("utf-8", "ignore").strip().splitlines()[-1])
    except Exception:  # noqa: BLE001
        log(f"[voice] 转写输出看不懂: {(out or b'')[:120]!r}")
        return ""
    text = (payload.get("text") or "").strip()
    if text:
        log(f"[voice] 转写: {text[:60]}")
    else:
        log(f"[voice] 空结果: {payload.get('error', '')}")
    return text


# QQ 端把图片分好几种 sub_type：0 是相册里选的普通照片，7（有的客户端给 1）
# 是表情/贴图。只有认得出 7，表情包才不会被当成照片丢进临时缓存。
STICKER_SUB_TYPES = {"1", "7", "sticker", "emoji", "mface"}
PLAIN_SUMMARY = {"", "[图片]", "[照片]", "[image]", "[Image]"}


def _image_is_sticker(seg: dict) -> bool:
    """判断一个图片消息段是不是 QQ 表情/表情包，而不是普通照片。"""
    if not isinstance(seg, dict):
        return False
    if seg.get("type") == "mface":
        return True
    data = seg.get("data") or {}
    if data.get("emoji_id") or data.get("emoji_package_id"):
        return True
    sub = str(data.get("sub_type") if data.get("sub_type") is not None else "").strip().lower()
    if sub in STICKER_SUB_TYPES:
        return True
    summary = str(data.get("summary") or "").strip()
    if summary in {"[表情]", "[动画表情]", "[商城表情]"}:
        return True
    # 表情包会带自己的名字（「你好」「小猫探头」），普通照片的 summary 是空或 [图片]
    if summary not in PLAIN_SUMMARY and re.fullmatch(r"\[[^\[\]]{1,14}\]", summary):
        return True
    return False


def _sticker_name(seg: dict) -> str:
    """表情包自带的名字，比如「你好」；没有就返回空。"""
    data = seg.get("data") or {}
    summary = str(data.get("summary") or "").strip()
    if summary in PLAIN_SUMMARY:
        summary = str(data.get("name") or "").strip()
    return summary.strip("[]（）() ")[:14]


def extract_image_items(message) -> list[dict]:
    """消息里的图片项：url + 是不是 QQ 表情 + 表情包的名字。"""
    if not isinstance(message, list):
        return []
    items: list[dict] = []
    for seg in message:
        if not isinstance(seg, dict) or seg.get("type") not in ("image", "mface"):
            continue
        data = seg.get("data") or {}
        url = data.get("url") or ""
        if isinstance(url, str) and url.startswith("http"):
            items.append({
                "url": url.replace("&amp;", "&"),
                "sticker": _image_is_sticker(seg),
                "name": _sticker_name(seg),
            })
    return items


def extract_images(message) -> list[str]:
    """消息里的图片地址（QQ 的图都有临时 url）。"""
    return [x["url"] for x in extract_image_items(message)]


# QQ 发来的文件先落这儿再处理（能读什么格式见 fileread.py）
QQ_FILE_DIR = DATA / "state" / "qq_files"


def extract_files(message) -> list[dict]:
    """消息里的文件段。QQ 的文件消息是 type=file，data 里带 name/url/size。"""
    out: list[dict] = []
    if isinstance(message, str):
        return out
    for seg in (message or []):
        if not isinstance(seg, dict) or seg.get("type") != "file":
            continue
        data = seg.get("data") or {}
        url = str(data.get("url") or "")
        name = str(data.get("name") or data.get("file") or "文件")
        if not url.startswith("http"):
            continue
        try:
            size = int(data.get("size") or 0)
        except (TypeError, ValueError):
            size = 0
        out.append({"url": url.replace("&amp;", "&"), "name": name, "size": size})
    return out


async def cache_file(info: dict) -> str:
    """把 QQ 发来的文件下到本地，返回路径。"""
    QQ_FILE_DIR.mkdir(parents=True, exist_ok=True)
    name = Path(info.get("name") or "file").name
    ext = Path(name).suffix.lower()
    dst = QQ_FILE_DIR / f"{int(time.time() * 1000)}{ext}"
    async with httpx.AsyncClient(timeout=120, follow_redirects=True) as c:
        r = await c.get(info["url"])
        r.raise_for_status()
        data = r.content
    if len(data) > 30 * 1024 * 1024:
        raise ValueError("文件超过 30MB")
    dst.write_bytes(data)
    return str(dst)


# QQ 系统小黄脸：只有 id，没有图也没有文字。认几个常见的就够她接住情绪了。
FACE_NAMES = {
    "0": "惊讶", "1": "撇嘴", "2": "色", "3": "发呆", "4": "得意", "5": "流泪",
    "6": "害羞", "7": "闭嘴", "8": "睡", "9": "大哭", "10": "尴尬", "11": "发怒",
    "12": "调皮", "13": "呲牙", "14": "微笑", "15": "难过", "16": "酷",
    "18": "抓狂", "19": "吐", "20": "偷笑", "21": "可爱", "22": "白眼",
    "23": "傲慢", "24": "饥饿", "25": "困", "26": "惊恐", "27": "流汗",
    "28": "憨笑", "29": "悠闲", "30": "奋斗", "31": "咒骂", "32": "疑问",
    "33": "嘘", "34": "晕", "35": "折磨", "36": "衰", "37": "骷髅",
    "38": "敲打", "39": "再见", "41": "发抖", "42": "爱情", "43": "跳跳",
    "44": "拥抱", "49": "哈欠", "53": "蛋糕", "60": "咖啡", "63": "玫瑰",
    "66": "爱心", "74": "太阳", "75": "月亮", "76": "赞", "77": "踩",
    "78": "握手", "79": "胜利", "85": "飞吻", "86": "怄火", "96": "冷汗",
    "97": "擦汗", "98": "抠鼻", "99": "鼓掌", "100": "糗大了", "101": "坏笑",
    "104": "哈欠", "106": "委屈", "107": "快哭了", "108": "阴险", "109": "亲亲",
    "111": "可怜", "116": "示爱", "118": "抱拳", "120": "拳头", "122": "爱你",
    "123": "不", "124": "好的", "178": "斜眼笑",
}


def extract_faces(message) -> list[str]:
    """消息里的 QQ 小黄脸（type=face）和商城表情（type=mface）的名字。"""
    if not isinstance(message, list):
        return []
    out: list[str] = []
    for seg in message:
        if not isinstance(seg, dict):
            continue
        kind = seg.get("type")
        data = seg.get("data") or {}
        if kind == "face":
            fid = str(data.get("id") or "").strip()
            name = FACE_NAMES.get(fid, "")
            if not name and data.get("raw"):
                name = str(data.get("raw") or "")[:8]
            out.append(name or "小黄脸")
        elif kind == "mface":
            if str(data.get("url") or "").startswith("http"):
                continue   # 有图就走图片那条路，这里不重复算
            summary = str(data.get("summary") or "").strip().strip("[]")
            out.append(summary or "表情包")
    return out


def load_faces() -> dict[str, str]:
    try:
        data = json.loads(FACES_INDEX.read_text("utf-8"))
        if isinstance(data, dict):
            return {str(k): str(v) for k, v in data.items()}
    except Exception:  # noqa: BLE001
        pass
    return {}


def save_faces(data: dict[str, str]) -> None:
    try:
        FACES_INDEX.write_text(json.dumps(data, ensure_ascii=False, indent=2), "utf-8")
    except Exception as exc:  # noqa: BLE001
        log(f"[face] 索引写入失败: {exc}")


async def list_faces() -> list[str]:
    """她 QQ 收藏表情里的图。"""
    try:
        res = await onebot_post("fetch_custom_face", {})
    except Exception as exc:  # noqa: BLE001
        log(f"[face] 取收藏失败: {exc}")
        return []
    data = res.get("data") or []
    if isinstance(data, list):
        return [u for u in data if isinstance(u, str) and u.startswith("http")]
    return []


async def save_face(url: str) -> str:
    """收下对方发的表情包：本地存一份，同时加进她自己的 QQ 收藏表情。"""
    try:
        async with httpx.AsyncClient(timeout=20, follow_redirects=True) as cli:
            r = await cli.get(url)
    except Exception as exc:  # noqa: BLE001
        return f"下载失败：{exc}"
    if r.status_code != 200 or not r.content:
        return f"下载失败：HTTP {r.status_code}"
    data = r.content
    if len(data) > 8 * 1024 * 1024:
        return "太大，跳过"

    h = hashlib.sha1(data).hexdigest()
    index = load_faces()
    if h in index:
        old = Path(index[h])
        return str(old) if old.exists() else "已存过"

    ext = _IMG_EXT.get((r.headers.get("content-type") or "").split(";")[0].strip().lower(), "")
    if not ext:
        ext = ".gif" if data[:6] in (b"GIF87a", b"GIF89a") else ".png"
    FACES_DIR.mkdir(parents=True, exist_ok=True)
    p = FACES_DIR / f"{h[:16]}{ext}"
    try:
        p.write_bytes(data)
    except Exception as exc:  # noqa: BLE001
        return f"保存失败：{exc}"

    if len(data) <= 5_000_000:
        res = await onebot_post("add_custom_face", {"file": str(p)})
        if res.get("retcode") != 0:
            log(f"[face] 加收藏失败: {res.get('message') or res.get('wording')}")
    else:
        log(f"[face] {p.name} 太大，只存本地")
    index[h] = str(p)
    save_faces(index)
    log(f"[face] 收下 {p.name}")
    return str(p)


def _prune_image_cache(days: int = 7) -> None:
    """普通图片只做临时缓存，过几天清掉，免得越攒越多。"""
    try:
        cutoff = time.time() - days * 86400
        for p in IMAGE_CACHE.glob("*"):
            if p.is_file() and p.stat().st_mtime < cutoff:
                p.unlink(missing_ok=True)
    except Exception:  # noqa: BLE001
        pass


async def cache_image(url: str) -> str:
    """下载普通图片到临时缓存，只给她看这一轮，不进表情包库。"""
    try:
        async with httpx.AsyncClient(timeout=20, follow_redirects=True) as cli:
            r = await cli.get(url)
    except Exception as exc:  # noqa: BLE001
        return f"下载失败：{exc}"
    if r.status_code != 200 or not r.content:
        return f"下载失败：HTTP {r.status_code}"
    data = r.content
    if len(data) > 15 * 1024 * 1024:
        return "太大，跳过"

    h = hashlib.sha1(data).hexdigest()
    mime = (r.headers.get("content-type") or "").split(";")[0].strip().lower()
    ext = _IMG_EXT.get(mime, "")
    if not ext:
        ext = _IMG_EXT.get(_mime_of(data), ".png")
    IMAGE_CACHE.mkdir(parents=True, exist_ok=True)
    p = IMAGE_CACHE / f"{h[:16]}{ext}"
    if not p.exists():
        try:
            p.write_bytes(data)
            _prune_image_cache()
            log(f"[image] 临时收下 {p.name}")
        except Exception as exc:  # noqa: BLE001
            return f"保存失败：{exc}"
    return str(p)


async def keep_unfiled(url: str, sticker: bool = True, meta: dict | None = None) -> str:
    """群里的图先收进「未归类」。

    表情（sticker=True）之后交给闲时任务分到各分类；
    普通照片在文件名里打个 _p 标记，直接进「未识别」——
    免得哪天她把群里别人的照片当表情包发出去。
    meta 记的是这张图当时的对话，分发时会一起给模型看。
    """
    try:
        async with httpx.AsyncClient(timeout=20, follow_redirects=True) as cli:
            r = await cli.get(url)
    except Exception as exc:  # noqa: BLE001
        log(f"[sticker] 群图下载失败: {exc}")
        return ""
    if r.status_code != 200 or not r.content:
        return ""
    data = r.content
    if len(data) > 8 * 1024 * 1024:
        return ""
    h = hashlib.sha1(data).hexdigest()
    ext = _IMG_EXT.get((r.headers.get("content-type") or "").split(";")[0].strip().lower(), "")
    if not ext:
        ext = _IMG_EXT.get(_mime_of(data), ".png")
    FACES_DIR.mkdir(parents=True, exist_ok=True)
    tail = "_p" + ext if not sticker else ext
    p = FACES_DIR / f"{h[:16]}{tail}"
    if not p.exists():
        try:
            p.write_bytes(data)
        except Exception as exc:  # noqa: BLE001
            log(f"[sticker] 群图保存失败: {exc}")
            return ""
    if meta:
        remember_unfiled_context(p.name, **meta)
    return str(p)


async def _keep_group_images(items: list[dict], gid: int, who: str = "",
                             text: str = "") -> list[str]:
    """群里的图先收进未归类，一条消息最多两张，不插话、不分类。

    顺手记下当时的说话人和那句话，闲时分发时拿它当上下文。
    返回存下来的本地路径——面板聊天页要拿它显示缩略图。
    """
    got = 0
    saved: list[str] = []
    meta = {"scope": "group", "gid": gid, "who": who, "text": (text or "")[:80]}
    for it in items[:2]:
        p = await keep_unfiled(it["url"], sticker=bool(it["sticker"]), meta=meta)
        if not p:
            continue
        got += 1
        saved.append(str(p))
        # 群里的**照片**也进相册（按群分类）；表情包不算
        if not it["sticker"]:
            try:
                mind.keep_in_album(Path(p), f"{who}在群里发的照片",
                                   scope="group", gid=int(gid), who="", kind="sent")
            except Exception as exc:  # noqa: BLE001
                log(f"[album] 群图存相册失败: {exc}")
    if got:
        log(f"[sticker] 群 {gid} 收了 {got} 张图进未归类")
    return saved


async def _keep_group_voice(url: str) -> str:
    """群里的语音条存一份到聊天目录，面板里能直接点开听。"""
    try:
        async with httpx.AsyncClient(timeout=20, follow_redirects=True,
                                     trust_env=False) as cli:
            r = await cli.get(url.replace("&amp;", "&"))
            if r.status_code != 200 or not r.content:
                return ""
            return _keep_voice(r.content)
    except Exception as exc:  # noqa: BLE001
        log(f"[chat] 群语音下载失败: {exc}")
        return ""


def _mime_of(data: bytes) -> str:
    if data[:6] in (b"GIF87a", b"GIF89a"):
        return "image/gif"
    if data[:2] == b"\xff\xd8":
        return "image/jpeg"
    if data[:4] == b"RIFF" and data[8:12] == b"WEBP":
        return "image/webp"
    return "image/png"


def _image_size(raw: bytes, mime: str) -> tuple[int, int]:
    """从文件头读宽高，读不出来就返回 (0, 0)。用来判断要不要缩。"""
    try:
        if mime == "image/png" and raw[:8] == b"\x89PNG\r\n\x1a\n":
            w, h = struct.unpack_from(">II", raw, 16)
            return int(w), int(h)
        if mime == "image/jpeg":
            i = 2
            while i + 9 < len(raw):
                if raw[i] != 0xFF:
                    i += 1
                    continue
                marker = raw[i + 1]
                if marker in (0xD8, 0xD9) or 0xD0 <= marker <= 0xD7:
                    i += 2
                    continue
                seg = struct.unpack_from(">H", raw, i + 2)[0]
                if 0xC0 <= marker <= 0xCF and marker not in (0xC4, 0xC8, 0xCC):
                    h, w = struct.unpack_from(">HH", raw, i + 5)
                    return int(w), int(h)
                i += 2 + seg
        if mime == "image/gif":
            w, h = struct.unpack_from("<HH", raw, 6)
            return int(w), int(h)
        if mime == "image/webp" and raw[12:16] == b"VP8X":
            return (1 + int.from_bytes(raw[24:27], "little"),
                    1 + int.from_bytes(raw[27:30], "little"))
    except Exception:  # noqa: BLE001
        pass
    return 0, 0


def _vision_data(path: str, max_side: int = 1024) -> tuple[bytes, str] | None:
    """把图弄成视觉模型真能吃的样子。

    qwen3-vl 这类接口碰到 GIF / WebP 动图会直接 400（invalid image input），
    QQ 表情包大部分正好是 GIF，所以动图取第一帧转成 JPEG；大图顺手缩一下，
    省 token 也省时间。PIL 拿不到就返回 None，宁可说没看清，也不要发出去崩掉。

    max_side 由上下文策略给：本地 1024px（省 token），云端 1568px（看得更清）。
    """
    p = Path(path)
    try:
        raw = p.read_bytes()
    except Exception as exc:  # noqa: BLE001
        log(f"[vision] 读图失败: {exc}")
        return None
    mime = _mime_of(raw)
    w, h = _image_size(raw, mime)
    if (mime in ("image/jpeg", "image/png") and len(raw) <= 1_600_000
            and (not w or max(w, h) <= max_side)):
        return raw, mime
    try:
        from PIL import Image  # noqa: PLC0415
        im = Image.open(io.BytesIO(raw))
        try:
            im.seek(0)            # 动图只用第一帧
        except Exception:  # noqa: BLE001
            pass
        im = im.convert("RGB")
        im.thumbnail((max_side, max_side))
        buf = io.BytesIO()
        im.save(buf, "JPEG", quality=88)
        return buf.getvalue(), "image/jpeg"
    except Exception as exc:  # noqa: BLE001
        log(f"[vision] 转码失败（{mime}）: {exc}")
        return None


def _image_block(path: str, max_side: int = 1024) -> dict | None:
    got = _vision_data(path, max_side)
    if not got:
        return None
    data, mime = got
    b64 = base64.b64encode(data).decode()
    return {"type": "image_url",
            "image_url": {"url": f"data:{mime};base64,{b64}"}}


def _vision_env(env: dict) -> dict:
    """看图可以单独一套地址/key。

    主模型换到魔搭（ModelScope）之后，那边免费额度里没有能用的多模态模型，
    看图就得继续走原来那家。.env 里配了 VISION_BASE_URL / VISION_API_KEY 就用它，
    没配就沿用主模型那套，行为跟以前一样。
    """
    out = dict(env)
    base = (env.get("VISION_BASE_URL") or "").strip()
    key = (env.get("VISION_API_KEY") or "").strip()
    if base:
        out["DEEPSEEK_BASE_URL"] = base
    if key:
        out["DEEPSEEK_API_KEY"] = key
    return out


def vision_ready() -> bool:
    return bool(_vision_env(load_env()).get("DEEPSEEK_API_KEY", "").strip())


async def vision_text(image_path: str, question: str, max_tokens: int = 200) -> str:
    """看图：默认跟她聊天用同一家 key，deepseek-flash 自带视觉。"""
    env = _vision_env(load_env())
    key = env.get("DEEPSEEK_API_KEY", "").strip()
    block = _image_block(image_path) if image_path else None
    if not key or not block:
        return ""
    payload = {
        "model": env.get("VISION_MODEL") or env.get("DEEPSEEK_MODEL") or "deepseek-chat",
        "messages": [{"role": "user", "content": [
            {"type": "text", "text": question},
            block,
        ]}],
        "temperature": 0,
        "max_tokens": max_tokens,
    }
    headers = {"Authorization": f"Bearer {key}", "Content-Type": "application/json"}
    try:
        # 识图也是同一个本地模型，一样要排队占显存
        async with chatgpu.slot(env, timeout=120, reason="本地识图", on_busy="pass"):
            async with httpx.AsyncClient(timeout=90) as client:
                resp = await client.post(
                    env["DEEPSEEK_BASE_URL"].rstrip("/") + "/chat/completions",
                    headers=headers, json=payload,
                )
                resp.raise_for_status()
                out = resp.json()
        msg = out["choices"][0]["message"]
        text = (msg.get("content") or "").strip()
        if not text:
            # 推理型模型（deepseek-flash、V4.1-Flash 这类）会把话写进 reasoning_content，
            # max_tokens 给得小就只剩「内容为空」——以前这样会静默返回空，
            # 表情包自动分类就这么卡了一周。这里拿推理块兜底，两个都空才报。
            text = (msg.get("reasoning_content") or "").strip()
        if not text:
            log(f"[vision] 识图返回空内容（model={payload['model']}）")
        return text
    except Exception as exc:  # noqa: BLE001
        log(f"[vision] 识图失败: {type(exc).__name__} {exc}")
        return ""


def _json_obj(text: str) -> dict:
    t = (text or "").strip()
    t = re.sub(r"^```[a-zA-Z]*\s*", "", t)
    t = re.sub(r"\s*```$", "", t).strip()
    m = re.search(r"\{.*\}", t, re.S)
    if not m:
        return {}
    try:
        obj = json.loads(m.group(0))
        return obj if isinstance(obj, dict) else {}
    except Exception:
        return {}


async def look_at_face(image_path: str) -> tuple[str, str, str]:
    """看一眼这张图：返回（情绪/态度, 画面描述, 图上的字）。

    图上印的字单独要一份 —— 它就是这个表情包"能替她说的话"，
    以后挑图先看字对不对得上，比看画面描述准得多。
    """
    raw = await vision_text(
        image_path,
        "看这张聊天表情包，用中文回答三件事，三样之间用 | 隔开，只回一行：\n"
        "1. 它想表达的情绪或态度，一两个词，比如 开心、嘲讽、疑惑、疲惫、敷衍、心动、"
        "委屈、无语、得意、尴尬、加油……不要只写图里画了什么；\n"
        "2. 图上画的是什么、什么表情，25 字以内；\n"
        "3. 图上如果印着字，一字不差照抄（连标点一起）；没有字就写「无字」。\n"
        "格式：情绪|画面描述|图上文字",
        max_tokens=600,
    )
    if not raw:
        return "", "", ""
    lines = [ln.strip() for ln in raw.splitlines() if ln.strip()]
    for line in reversed(lines):
        if "|" in line or "｜" in line:
            parts = [x.strip(" 。：:") for x in line.replace("｜", "|").split("|")]
            emotion = re.sub(r"^(情绪|态度)\s*[:：]\s*", "", parts[0])[:12]
            desc = re.sub(r"^(描述|内容|画面)\s*[:：]\s*", "",
                          parts[1] if len(parts) > 1 else "")[:60]
            txt = ""
            if len(parts) > 2:
                txt = re.sub(r"^(文字|图上文字|图上写的字)\s*[:：]\s*", "", parts[2])
                txt = txt.strip("“”\"「」『』[]【】 ")
                if txt in ("无字", "没有字", "无", "—", "-", "none"):
                    txt = ""
            if emotion or desc or txt:
                return emotion, desc, txt[:24]
    desc = lines[-1][:60] if lines else ""
    return "", desc, ""


async def classify_face(context: str, image_path: str = "", desc: str = "") -> str:
    """给收到的表情包找分类：优先用已有的；都不贴切就自己新建一类。"""
    env = load_env()
    emotion = ""

    if image_path and vision_ready() and not desc:
        emotion, desc2, _txt = await look_at_face(image_path)
        if desc2:
            desc = desc2
        if not desc and not emotion:
            # 看不清就别按上下文硬猜，先留在未归类里，免得以后发错
            log("[face] 识图没给出结果，先不归类")
            return ""

    key = env.get("DEEPSEEK_API_KEY", "").strip()
    if not key:
        return sticker_mod.resolve(emotion) or sticker_mod.resolve(desc)

    cats = sticker_mod.list_categories()
    cat_lines = "\n".join(
        f"{c['id']} {c['label']}：{c['desc'] or '（没写说明）'}" for c in cats)
    payload = {
        "model": env["DEEPSEEK_MODEL"],
        "messages": [
            {"role": "system", "content": "你只输出一行 JSON，不解释、不加代码块。"},
            {"role": "user", "content": (
                "现有表情包分类（id 中文名：说明）：\n" + cat_lines
                + "\n\n一段 QQ 聊天，对方在这时候发来一张表情包：\n" + context[:600]
                + (f"\n图的情绪/态度：{emotion}" if emotion else "")
                + (f"\n图的内容：{desc}" if desc else "")
                + "\n\n规则："
                "\n1. 分类看的是「这张图在聊天里怎么用」，不是图里东西的字面意思。"
                "\n2. 优先选现有分类，但只有明显贴切才选；勉强能塞进去也算不贴切。"
                "\n3. 现有分类都不合适时，才提议一个新分类。新分类不能和现有分类意思重复，"
                "名字 2~6 个汉字，说明写清使用场景，关键词 2~6 个。"
                "\n\n只输出一行 JSON："
                '\n{"id":"happy"}'
                "\n或"
                '\n{"new":{"label":"嘲讽","desc":"阴阳怪气、损人但不翻脸时用",'
                '"keywords":["嘲讽","阴阳","挤兑"]}}'
            )},
        ],
        "temperature": 0,
        "max_tokens": 200,
    }
    headers = {"Authorization": f"Bearer {key}", "Content-Type": "application/json"}
    try:
        async with httpx.AsyncClient(timeout=30) as client:
            resp = await client.post(
                env["DEEPSEEK_BASE_URL"].rstrip("/") + "/chat/completions",
                headers=headers, json=payload,
            )
            resp.raise_for_status()
            data = resp.json()
    except Exception as exc:  # noqa: BLE001
        log(f"[face] 分类失败: {exc}")
        return sticker_mod.resolve(emotion) or sticker_mod.resolve(desc)

    raw = (data["choices"][0]["message"].get("content") or "").strip()
    obj = _json_obj(raw)

    new = obj.get("new")
    if isinstance(new, dict):
        cid = sticker_mod.create(
            str(new.get("label") or ""), str(new.get("desc") or ""),
            new.get("keywords"), source="auto",
        )
        if cid:
            log(f"[face] 新建分类 {cid}={sticker_mod.load()[cid]['label']}")
            return cid

    cid = sticker_mod.resolve(str(obj.get("id") or ""))
    if cid:
        return cid

    return sticker_mod.resolve(emotion) or sticker_mod.resolve(desc)


def cleanup_received() -> None:
    """只清「已经归档进分类」的原件残留。

    没归档过的（比如群里收来的表情）要一直留在未归类里等你挑，
    所以这里不能闭眼把 received 里的东西全删了。
    """
    if not FACES_DIR.exists():
        return
    index = load_faces()
    keep = set(index.values())
    for p in FACES_DIR.glob("*"):
        if not p.is_file() or str(p) in keep:
            continue
        try:
            h = hashlib.sha1(p.read_bytes()).hexdigest()
        except OSError:
            continue
        if h not in index:
            continue      # 没归档过 → 留在未归类
        try:
            p.unlink()
            log(f"[face] 清掉重复的 {p.name}")
        except OSError:
            sticker_mod.mark_for_delete(p)


async def file_faces(paths: list[str], context: str,
                     moods: dict[str, str] | None = None,
                     descs: dict[str, str] | None = None) -> None:
    """把收到的表情归进她自己的分类；归不进去就先留在 received 里，不乱塞。"""
    index = load_faces()
    moods = moods or {}
    descs = descs or {}
    for raw in paths:
        p = Path(raw)
        if not p.exists():
            continue
        desc = (descs.get(raw) or "").strip()
        emo0, txt0 = "", ""
        if not desc and vision_ready():
            try:
                emo0, got, txt0 = await look_at_face(str(p))
                desc = got or ""
            except Exception:  # noqa: BLE001
                desc = ""
        try:
            mood = moods.get(raw, "") or await classify_face(
                context, str(p), desc)
        except Exception as exc:  # noqa: BLE001
            log(f"[face] 分类出错: {exc}")
            remember_unfiled_context(p.name, text=context[:120])
            continue
        cats = sticker_mod.load()
        mood = sticker_mod.resolve(mood) or (mood if mood in cats else "")
        log(f"[face] {p.name} 判为 {mood or '没猜出来'}")
        if not mood:
            # 分不出来就先躺着，等闲时那轮带着上下文再试一次
            remember_unfiled_context(p.name, text=context[:120])
            continue
        dest = STICKER_DIR / mood / f"recv_{p.stem[:8]}{p.suffix}"
        try:
            dest.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(p, dest)   # 文件可能被 QQ 占着，先复制别搬
            try:
                p.unlink()
            except OSError:
                sticker_mod.mark_for_delete(p)
        except Exception as exc:  # noqa: BLE001
            log(f"[face] 归档失败: {exc}")
            continue
        for h, v in list(index.items()):
            if Path(v) == p:
                index[h] = str(dest)
        save_faces(index)
        # 记下这张图是什么：以后发之前按它挑，别再闭眼摸
        if desc:
            sticker_mod.set_meta(mood, dest.name, desc, emo0, txt0)
        log(f"[face] 归到 {mood}: {dest.name}" + (f"｜{desc[:30]}" if desc else ""))


# ---------------------------------------------------------------- 未归类 · 闲时分发
# 新收的图和群里扫来的图都先躺在 stickers/received（面板里的「未归类」）。
# 这里每 10 分钟过一批：让模型从现有分类里挑一个，
# 挑不出来（或根本不认识）就丢进「未识别」，未归类始终会被清空。

UNSORTED_ID = sticker_mod.UNSORTED_ID
IDLE_TICK_SEC = 60          # 每秒都问一次“闲了吗”太费，一分钟看一次
IDLE_BEFORE_SEC = 5 * 60    # 安静 5 分钟没聊天才算闲
UNFILED_BATCH = 12          # 一轮最多处理这么多，别把显卡占太久
_UNFILED_SKIP_AT = 0.0      # 上次因为模型没加载而跳过的时刻，日志别刷屏
_LAST_ACTIVITY = time.time()
UNFILED_META = FACES_DIR / "_meta.json"   # 每张未归类的图当时是在哪段对话里出现的


def _touch_activity() -> None:
    """有人说话/她说话时调一下，闲时任务靠这个判断该不该动手。"""
    global _LAST_ACTIVITY
    _LAST_ACTIVITY = time.time()


def _is_idle() -> bool:
    now = time.time()
    # 正常占用最多 240 秒；比这还远的属于异常路径没清干净的残留，按过期算，
    # 否则一条脏数据就能让闲时任务永远不动（表情包一直堆在「未归类」）。
    if any(now < t < now + 900 for t in _BUSY_UNTIL.values()):
        return False                       # 正在回谁的话
    return now - _LAST_ACTIVITY >= IDLE_BEFORE_SEC


def _load_unfiled_meta() -> dict:
    try:
        data = json.loads(UNFILED_META.read_text("utf-8"))
        return data if isinstance(data, dict) else {}
    except Exception:  # noqa: BLE001
        return {}


def _save_unfiled_meta(data: dict) -> None:
    try:
        FACES_DIR.mkdir(parents=True, exist_ok=True)
        tmp = UNFILED_META.with_suffix(".tmp")
        tmp.write_text(json.dumps(data, ensure_ascii=False, indent=1), "utf-8")
        os.replace(tmp, UNFILED_META)
    except Exception as exc:  # noqa: BLE001
        log(f"[unfiled] 上下文写入失败: {exc}")


def remember_unfiled_context(name: str, **info) -> None:
    """记下这张图当时出现在什么对话里，分发时一起给模型看。"""
    name = Path(name).name
    data = _load_unfiled_meta()
    data[name] = {k: v for k, v in info.items() if v}
    alive = set(sticker_mod.unfiled_files())
    data = {k: v for k, v in data.items() if k in alive}   # 已经分走的条目顺手清掉
    _save_unfiled_meta(data)


async def _model_ready_for_unfiled() -> bool:
    """本地模型没进显存就先不分——不能为了分类把模型拉起来占显存。

    云端模型随时可用；本地的话等你自己聊天把模型加载了，下一轮再分。
    """
    env = load_env()
    base = (env.get("DEEPSEEK_BASE_URL") or "").lower()
    if not base or ("127.0.0.1" not in base and "localhost" not in base):
        return True
    name = (env.get("VISION_MODEL") or env.get("DEEPSEEK_MODEL") or "").strip()
    m = re.search(r":(\d+)", base)
    port = int(m.group(1)) if m else 11434
    try:
        async with httpx.AsyncClient(timeout=3) as cli:
            ps = (await cli.get(f"http://127.0.0.1:{port}/api/ps")).json()
    except Exception:  # noqa: BLE001
        return False
    for model in ps.get("models") or []:
        if name and name in (model.get("name"), model.get("model")):
            return True
        if name and str(model.get("model") or "").startswith(name):
            return True
    return False


async def _guess_unfiled_cat(image_path: str, context: str = "") -> str | None:
    """给一张未归类的图挑分类。

    context 是这张图当时所在的对话（谁发的、说了什么），有就一起给模型，
    它更容易判断这张表情是想表达什么。
    返回分类 id = 认出来了；返回 "" = 认不出（进「未识别」）；
    返回 None = 这次调用本身失败了（下一轮再试，别把图冤枉成未识别）。
    """
    cats = [(c["id"], c["label"]) for c in sticker_mod.list_categories()
            if c["id"] != UNSORTED_ID]
    if not cats:
        return None
    opts = "、".join(f"{cid}={label}" for cid, label in cats)
    ctx = f"当时的情况：{context[:120]}\n" if context else ""
    raw = await vision_text(
        image_path,
        "这是 QQ 聊天里的一张表情包或图片。" + ctx +
        "从下面这些分类里挑一个最贴切的，只回答分类 id，不要解释；"
        "实在判断不出来就回答 unknown：\n" + opts,
        80,
    )
    ans = (raw or "").strip().strip("`'\"。.，,")
    if not ans:
        return None
    ans = ans.split()[0].strip("`'\"。.，,：:")
    cat = sticker_mod.resolve(ans)
    if cat and cat != UNSORTED_ID:
        return cat
    return ""      # 认不出 → 未识别


_BAD_CAT_WORDS = ("其他", "其它", "未分类", "未识别", "未知", "杂项", "表情", "图片", "聊天")


async def _quick_text(prompt: str, max_tokens: int = 500, temperature: float = 0.3) -> str:
    """纯文字的一次性调用（不给图），给补关键词这类小活干。

    两个坑：
    · 推理型主模型（魔搭 V4.1-Flash）额度给小了会全程烧在思考上、content 返回空，
      所以默认给到 500，空了就换看图那套（deepseek-chat）再问一次；
    · 不拿 reasoning_content 兜底 —— 思考过程拿来当关键词全是废话。
    """
    env = load_env()
    pairs = [(env.get("DEEPSEEK_BASE_URL"), env.get("DEEPSEEK_API_KEY"), env.get("DEEPSEEK_MODEL"))]
    venv = _vision_env(env)
    alt = (venv.get("DEEPSEEK_BASE_URL"), venv.get("DEEPSEEK_API_KEY"),
           venv.get("VISION_MODEL") or "deepseek-chat")
    if alt[0] != pairs[0][0] or alt[1] != pairs[0][1]:
        pairs.append(alt)

    for i, (base, key, model) in enumerate(pairs):
        if not (base and key and model):
            continue
        payload = {"model": model, "messages": [{"role": "user", "content": prompt}],
                   "temperature": temperature,
                   "max_tokens": max_tokens if i == 0 else 200}
        try:
            async with httpx.AsyncClient(timeout=60) as cli:
                r = await cli.post(base.rstrip("/") + "/chat/completions",
                                   headers={"Authorization": f"Bearer {key}"}, json=payload)
                r.raise_for_status()
                msg = r.json()["choices"][0]["message"]
            text = (msg.get("content") or "").strip()
            if text:
                return text
            log(f"[text] {model} 返回空内容，换个模型再试")
        except Exception as exc:  # noqa: BLE001
            log(f"[text] {model} 调用失败: {type(exc).__name__} {exc}")
    return ""


async def _propose_new_category(image_path: str, context: str = "") -> dict | None:
    """现有分类都不贴合时，让她给这张图起一个新分类。

    返回 {"label","keywords","desc"}；模型没答上来或者起的名字太泛就返回 None
    （那张图最后会进「未识别」）。
    """
    labels = [c["label"] for c in sticker_mod.list_categories()
              if c["id"] != UNSORTED_ID]
    ctx = f"当时的情况：{context[:120]}\n" if context else ""
    raw = await vision_text(
        image_path,
        "这是 QQ 聊天里的一张表情包。" + ctx +
        "现有分类（" + "、".join(labels) + "）都不太贴合，给它起一个新分类：\n"
        "label 用 2~4 个汉字，说清这张图表达的情绪或场景（比如「委屈」「求夸」「装死」）；\n"
        "keywords 给 4~6 个中文词，是主人想说这类话时可能会用的词；\n"
        "desc 一句话说明什么场合发它。\n"
        '只输出 JSON：{"label":"...","keywords":["..."],"desc":"..."}',
        260,
    )
    obj = _json_obj(raw or "")
    label = str(obj.get("label") or "").strip().strip("「」\"'“”")[:8]
    # 只认 2~5 个纯汉字：推理块、解释、标点混进来的一律不要
    if not re.fullmatch(r"[\u4e00-\u9fa5]{2,5}", label):
        return None
    if any(w in label for w in _BAD_CAT_WORDS):
        return None
    kws = [str(k).strip()[:8] for k in (obj.get("keywords") or [])
           if re.fullmatch(r"[\u4e00-\u9fa5]{2,6}", str(k).strip())][:8]
    return {"label": label, "keywords": kws,
            "desc": str(obj.get("desc") or "").strip()[:60]}


KW_STATE = DATA / "state" / "sticker_keywords.json"   # 关键词补全的进度（一天跑一次）
KW_MIN = 4          # 关键词少于这么多就算「没配全」
KW_MAX = 14         # 一个分类最多留这么多，别把提示词撑爆


def _kw_load() -> dict:
    try:
        d = json.loads(KW_STATE.read_text("utf-8"))
        return d if isinstance(d, dict) else {}
    except Exception:  # noqa: BLE001
        return {}


def _kw_save(d: dict) -> None:
    try:
        KW_STATE.parent.mkdir(parents=True, exist_ok=True)
        KW_STATE.write_text(json.dumps(d, ensure_ascii=False, indent=1), "utf-8")
    except Exception:  # noqa: BLE001
        pass


async def fill_category_keywords(cid: str) -> int:
    """给一个分类补关键词：看分类名 + 里面几张图的说明，让模型列常用的词。

    只增不删——人工写过的词一句都不动。返回新加进去几个。
    """
    cats = sticker_mod.load()
    item = cats.get(cid) or {}
    label = str(item.get("label") or "").strip()
    if not label:
        return 0
    descs = []
    for name in sticker_mod.files(cid)[:4]:
        d = sticker_mod.get_meta(cid, name)
        if d:
            descs.append(d[:40])
    prompt = (
        f"这是 QQ 表情包的一个分类：「{label}」"
        + (f"，里面这些图：{'；'.join(descs)}" if descs else "") +
        "。\n列出主人想说这类话时常用的 10 个中文词（情绪、动作、口头禅，2~5 个字），"
        "逗号分隔，只输出词，不要编号、不要解释、不要句号。"
    )
    raw = await _quick_text(prompt, 500, 0.5)
    if not raw:
        return 0
    existed = [str(k).strip() for k in (item.get("keywords") or []) if str(k).strip()]
    seen = set(existed)
    added = []
    for w in re.split(r"[、,，;；/|\s]+", raw):
        w = w.strip("。.·-—…「」\"'“”()（）[]【】:：")
        if not re.fullmatch(r"[\u4e00-\u9fa5]{2,6}", w):     # 只要纯中文词
            continue
        if w in seen:
            continue
        seen.add(w)
        added.append(w)
        if len(added) >= 10:
            break
    if not added:
        return 0
    sticker_mod.update(cid, keywords=(existed + added)[:KW_MAX])
    log(f"[sticker] 给「{label}」补了 {len(added)} 个关键词：{'、'.join(added[:6])}")
    return len(added)


async def backfill_keywords(limit: int = 3, force: bool = False) -> int:
    """把关键词没配全的分类挨个补一遍（闲时跑，一天最多一轮）。

    force=True 是面板上手动点「补关键词」，不看空闲状态。
    """
    cats = sticker_mod.load()
    todo = [cid for cid, c in cats.items()
            if cid != UNSORTED_ID and len(c.get("keywords") or []) < KW_MIN]
    done = 0
    for cid in todo[:limit]:
        if not force and not _is_idle():
            break
        try:
            if await fill_category_keywords(cid):
                done += 1
        except Exception as exc:  # noqa: BLE001
            log(f"[sticker] 补关键词失败 {cid}: {exc}")
        await asyncio.sleep(0.6)
    return done


async def distribute_unfiled(force: bool = False) -> int:
    """闲的时候把「未归类」里的图分进已有分类，认不出来的新建一类（实在不行才「未识别」）。

    只在没人聊天、她也没在回话时才动；中途有人说话就立刻收手。
    force=True 是面板上手动点「现在分一下」，不看空闲状态。
    """
    if not vision_ready():
        return 0
    if not force and not _is_idle():
        return 0
    names = sticker_mod.unfiled_files()
    if not names:
        return 0
    metas = _load_unfiled_meta()
    moved = 0
    for name in names[:UNFILED_BATCH]:
        p = sticker_mod.RECEIVED_DIR / name
        if not p.is_file():
            continue
        if not force and not _is_idle():
            log("[unfiled] 有人说话了，剩下的下次闲了再分")
            break
        if "_p" in Path(name).stem:
            # 照片不是表情包，直接进「未识别」，别让她的分类里混进别人的照片
            if sticker_mod.move_file("received", name, UNSORTED_ID):
                moved += 1
                log(f"[unfiled] {name} 是照片 -> 未识别")
            continue
        meta = metas.get(name) or {}
        bits = []
        if meta.get("scope") == "group":
            bits.append("在群里")
        if meta.get("who"):
            bits.append(f"{meta['who']}发的")
        if meta.get("text"):
            bits.append(f"当时说：{meta['text']}")
        try:
            cid = await _guess_unfiled_cat(str(p), "；".join(bits))
        except Exception as exc:  # noqa: BLE001
            log(f"[unfiled] 看图出错 {name}: {exc}")
            continue
        if cid is None:
            continue                     # 模型没答上来，留着下一轮
        if not cid:
            # 现有分类都不贴合 —— 让她自己起一个新的，别再一律塞「未识别」
            try:
                newc = await _propose_new_category(str(p), "；".join(bits))
            except Exception as exc:  # noqa: BLE001
                log(f"[unfiled] 起新分类失败 {name}: {exc}")
                newc = None
            if newc:
                cid = sticker_mod.create(newc["label"], newc["desc"],
                                         newc["keywords"], source="auto")
                if cid:
                    log(f"[unfiled] 新建分类「{newc['label']}」-> {cid}")
            if not cid:
                cid = UNSORTED_ID
        cats = sticker_mod.load()
        if cid not in cats:
            cid = UNSORTED_ID
        if sticker_mod.move_file("received", name, cid):
            moved += 1
            log(f"[unfiled] {name} -> {cats[cid]['label']}")
        await asyncio.sleep(0.4)
    # 已经分走的图，上下文也一起清掉
    alive = set(sticker_mod.unfiled_files())
    _save_unfiled_meta({k: v for k, v in metas.items() if k in alive})
    return moved


_UNFILED_WHY_AT = 0.0       # 上次解释「为什么还没分」的时刻，别刷屏


def _explain_unfiled(n: int, why: str) -> None:
    """攒着没分的时候说一句为什么（10 分钟最多一条），排障不用再猜。"""
    global _UNFILED_WHY_AT
    now = time.time()
    if now - _UNFILED_WHY_AT < 600:
        return
    _UNFILED_WHY_AT = now
    log(f"[unfiled] 攒了 {n} 张没分：{why}")


async def unfiled_loop() -> None:
    global _UNFILED_SKIP_AT
    await asyncio.sleep(60)              # 启动后先别抢资源
    while True:
        try:
            pending = sticker_mod.unfiled_files()
            if pending:
                if not vision_ready():
                    _explain_unfiled(len(pending), "看图那套 key 没配好")
                elif not _is_idle():
                    _explain_unfiled(len(pending),
                                     f"还在聊天，等安静 {IDLE_BEFORE_SEC // 60} 分钟再分")
                elif not await _model_ready_for_unfiled():
                    if time.time() - _UNFILED_SKIP_AT > 3600:
                        _UNFILED_SKIP_AT = time.time()
                    _explain_unfiled(len(pending), "本地模型没进显存（不主动占显存）")
                else:
                    n = await distribute_unfiled()
                    if n:
                        left = len(sticker_mod.unfiled_files())
                        log(f"[unfiled] 闲时分了 {n} 张，还剩 {left} 张")

            # 关键词补全：一天只跑一轮，闲的时候顺手做，不跟聊天抢
            today = f"{datetime.now():%Y-%m-%d}"
            st = _kw_load()
            if _is_idle() and st.get("day") != today:
                got = await backfill_keywords(3)
                st["day"] = today
                st["filled"] = int(st.get("filled") or 0) + got
                _kw_save(st)
                if got:
                    log(f"[sticker] 今天补了 {got} 个分类的关键词")
        except Exception as exc:  # noqa: BLE001
            log(f"[unfiled] 分发失败: {exc}")
        await asyncio.sleep(IDLE_TICK_SEC)


def _sync_engine_env() -> dict:
    """把面板上那两个开关（绘图/发声）写进进程环境，子模块直接读。"""
    env = load_env()
    keys = ("DRAW_BACKEND", "VOICE_BACKEND", "VOICE_ENABLED", "VOICE_NAME",
            "VOICE_RATE", "VOICE_EDGE_FALLBACK", "AUTO_DRAW_ENABLED",
            "AUTO_VOICE_ENABLED",
            # 千问 TTS：面板里换 key / 模型 / 复刻音色，这一句就得同步过去，
            # 不然 tts.py 读的还是启动时那套，改了跟没改一样
            "QWEN_TTS_KEY", "QWEN_TTS_BASE", "QWEN_TTS_MODEL",
            "QWEN_TTS_VOICE", "QWEN_TTS_LANG",
            # 通用语音接口（OpenAI 兼容 /v1/audio/speech）
            "VOICE_GEN_BASE", "VOICE_GEN_KEY", "VOICE_GEN_MODEL",
            "VOICE_GEN_VOICE", "VOICE_GEN_FORMAT")
    for k in keys:
        if env.get(k) is not None:
            os.environ[k] = env[k]
    return env


_WANT_DRAW = re.compile(
    r"画(一|个|张|幅|只|条|下|一下|两|几|点)|"
    r"(给我|帮我|替我|再|快)画|"
    r"来(一)?张|"
    r"画(个|张)?你(自己|自己看)?|画我|画张你|"
    r"draw (me|a|an|yourself)",
    re.I)
_NOT_DRAW = re.compile(r"别画|不要画|不用画|画风|画的|画得|画技|画质|漫画|动画|笔画|笔画")

# 「说句话 / 发个语音」这类明确要声音的请求
_WANT_VOICE = re.compile(
    r"说句话|说一句|说两句|说点儿话|说点话|"
    r"发(个|条|一段|一个)?语音|语音(条|消息|说)|"
    r"听听?你的?声音|你的?声音(呢|啊|呀|吗|听起来)|"
    r"念一?句|唱一?句|用语音(说|回)|说给我听|"
    r"voice ?(me|note|message)", re.I)
_NOT_VOICE = re.compile(r"别发语音|不要语音|不用语音|语音坏|语音没|语音关|不听语音|别说话")

# 她嘴上说「我发了语音」，其实一条都没发出去 —— 这种谎不能就这么发给他
_CLAIM_VOICE = re.compile(
    r"(发|传)(了|过去|给你)?(一条|一个|个|条)?语音(条)?(过去|出去|给你)?|"
    r"语音(条)?(已|发|传)(过去|出去)?|"
    r"声音(已经)?(发|传)(出去|过去)|"
    r"我(已经)?(用|拿)声音(说|回)")


def wants_voice(text: str) -> bool:
    """他这句话是不是想要一段语音。

    跟 wants_draw 同一个用意：小模型常常只打字、甚至谎称"发了"，
    有这层判断，程序能自己补一条真的语音出去。
    """
    t = (text or "").strip()
    if not t:
        return False
    seg = t.replace("\n", " ")
    if "：" in seg:                      # 补消息会把整段历史包成一句，剥到最后一个冒号后面
        seg = seg.rsplit("：", 1)[-1]
    seg = seg[:160]
    if _NOT_VOICE.search(seg):
        return False
    return bool(_WANT_VOICE.search(seg))


def claims_voice(reply: str) -> bool:
    if not reply or _NOT_VOICE.search(reply):
        return False
    return bool(_CLAIM_VOICE.search(reply))


def spoken_text(reply: str, limit: int = 60) -> str:
    """从她的回复里挑一句适合念出来的：第一句，去掉 markdown 和表情。

    "我发了一条语音过去"这种句子念出来很怪（等于在说"我在发语音"），先摘掉。
    """
    t = _CLAIM_VOICE.sub("", reply or "")
    t = re.sub(r"[*_`#>~\[\]()（）]", "", t)
    t = re.sub(r"[\U0001F300-\U0001FAFF\u2600-\u27BF]", "", t)
    t = re.sub(r"[，,]{2,}", "，", t).strip(" ，,。")
    t = t.replace("\n", " ").strip()
    if not t:
        return ""
    m = re.search(r"[^。！？!?；;]{4,}?[。！？!?；;]", t)
    seg = m.group(0) if m else t
    seg = seg.strip()[:limit]
    return seg


def wants_draw(text: str) -> bool:
    """他说这话，八成就是想要一张图。

    模型偶尔会偷懒，嘴上说一句「画好了」其实没调工具——有这层判断，
    漏掉的时候程序能自己补上，不至于让他等半天什么都收不到。

    注意：补消息（catchup）会把一整段历史包成一段话（「[15:56] 他：画个…」），
    整段很长，所以先剥到最后一个冒号后面那段再看，不然一超长就判成"不画"。
    """
    t = (text or "").strip()
    if not t:
        return False
    seg = t.replace("\n", " ")
    if "：" in seg:
        seg = seg.rsplit("：", 1)[-1]
    seg = seg[:160]
    if _NOT_DRAW.search(seg):
        return False
    return bool(_WANT_DRAW.search(seg))


def _auto_state() -> dict:
    """主动画的账本：今天画了几张、上次什么时候、还有哪些念头攒着。"""
    today = datetime.now().strftime("%Y-%m-%d")
    try:
        d = json.loads(AUTO_DRAW_STATE.read_text("utf-8"))
        if not isinstance(d, dict):
            d = {}
    except Exception:  # noqa: BLE001
        d = {}
    if d.get("day") != today:
        d = {"day": today, "count": 0, "last_at": 0,
             "queue": d.get("queue") or []}
    d.setdefault("queue", [])
    return d


def _save_auto_state(d: dict) -> None:
    try:
        AUTO_DRAW_STATE.parent.mkdir(parents=True, exist_ok=True)
        AUTO_DRAW_STATE.write_text(json.dumps(d, ensure_ascii=False), "utf-8")
    except Exception as exc:  # noqa: BLE001
        log(f"[draw] 主动画状态存不下来: {exc}")


def contact_auto(uid, scope: str, key: str) -> bool:
    """这个人 / 这个群，有没有给她开某项主动权限（auto_draw / auto_voice）。

    跟"能不能聊天"是一层套一层的：先得能聊，才谈得上主动递东西。
    主人自己不在这套里——他默认全开，关掉也是他的选择，照他说的办。
    """
    try:
        uid = int(uid or 0)
    except Exception:  # noqa: BLE001
        return False
    if not uid:
        return False
    # 群聊里工具层的 uid 是 -gid，按群号查；私聊的 uid 恒为正
    uid = abs(uid)
    if scope == "group":
        meta = load_groups().get(str(uid)) or {}
        if not meta.get("enabled"):
            return False
        if meta.get("auto_master", True) is False:   # 群里那个「主动」总开关
            return False
        return bool(meta.get(key))
    rec = user_mod.get_user(uid)
    if not rec:
        return False
    if rec.get("auto_master", True) is False:        # 「主动」总开关关着，三项一起失效
        return False
    if rec.get("owner"):
        return rec.get(key, True) is not False
    if rec.get("whitelist", True) is False:
        return False
    return bool(rec.get(key, False))


def auto_draw_allow(uid=0, scope: str = "private",
                    backend: str = "", in_chat: bool = False) -> tuple[bool, str]:
    """这会儿能不能自己画一张。返回 (能不能, 不能的原因)。

    uid 给了就按"这个人/这个群开没开"再判一层；不给只看全局条件。
    in_chat 是「聊着聊着顺手画一张」：不占主动画的每日额度和间隔，
    否则额度一用完，正聊到兴头上她也没法画了。
    """
    env = _sync_engine_env()
    if (env.get("AUTO_DRAW_ENABLED") or "1").strip().lower() in ("0", "false", "no"):
        return False, "主人把主动画图关掉了"
    if uid and not contact_auto(uid, scope, "auto_draw"):
        return False, ("没给这个群开主动画图" if scope == "group" else "没给这个人开主动画图")
    conf = selfconf.values()
    cap = int(conf.get("auto_draw_max_per_day") or 0)
    if cap <= 0:
        return False, "她给自己设成了不主动画"
    st = _auto_state()
    if not in_chat:
        if int(st.get("count") or 0) >= cap:
            return False, f"今天主动画的 {cap} 张画完了"
        gap = int(conf.get("auto_draw_gap_min") or 0) * 60
        last = float(st.get("last_at") or 0)
        if gap and last and time.time() - last < gap:
            left = max(1, int((gap - (time.time() - last)) / 60))
            return False, f"刚画过，还得等 {left} 分钟"
    # 豆包在云端出图（浏览器只是当遥控器用），跟这台电脑忙不忙没有关系：
    # 主人在打游戏、在剪视频、显卡满载，都不该拦着她画。
    return True, ""


def _queue_auto_draw(prompt: str, uid=0, scope: str = "private") -> None:
    """想画但现在不方便：先记下来，等电脑空出来再画。最多攒两条。

    记着当初是画给谁的 —— 攒的画不能一股脑全塞给主人。
    """
    st = _auto_state()
    q = st.get("queue") or []
    q.append({"prompt": (prompt or "")[:400], "ts": time.time(),
              "uid": int(uid or 0), "scope": scope})
    st["queue"] = q[-2:]
    _save_auto_state(st)


def _bump_auto_draw(in_chat: bool = False) -> None:
    """记一笔。聊天里顺手画的单独记，不占「主动画」的每日额度。"""
    st = _auto_state()
    if in_chat:
        st["chat_count"] = int(st.get("chat_count") or 0) + 1
    else:
        st["count"] = int(st.get("count") or 0) + 1
        st["last_at"] = time.time()
    _save_auto_state(st)


# ---------------------------------------------------------------- 主动语音

def _auto_voice_state() -> dict:
    """主动语音的账本：今天发了几条、上次什么时候。跨天自动归零。"""
    today = datetime.now().strftime("%Y-%m-%d")
    try:
        d = json.loads(AUTO_VOICE_STATE.read_text("utf-8"))
        if not isinstance(d, dict):
            d = {}
    except Exception:  # noqa: BLE001
        d = {}
    if d.get("day") != today:
        d = {"day": today, "count": 0, "last_at": 0}
    return d


def _save_auto_voice(d: dict) -> None:
    try:
        AUTO_VOICE_STATE.parent.mkdir(parents=True, exist_ok=True)
        AUTO_VOICE_STATE.write_text(json.dumps(d, ensure_ascii=False), "utf-8")
    except Exception as exc:  # noqa: BLE001
        log(f"[voice] 主动语音状态存不下来: {exc}")


def _bump_auto_voice() -> None:
    st = _auto_voice_state()
    st["count"] = int(st.get("count") or 0) + 1
    st["last_at"] = time.time()
    _save_auto_voice(st)


def auto_voice_info() -> dict:
    """面板用：今天发了几条、什么条件下才会真发。"""
    env = _sync_engine_env()
    st = _auto_voice_state()
    ok, why = auto_voice_allow(env)
    return {
        "enabled": (env.get("AUTO_VOICE_ENABLED") or "1").strip().lower()
                   not in ("0", "false", "no"),
        "count_today": int(st.get("count") or 0),
        "allow": ok,
        "why": why,
    }


def auto_voice_allow(env: dict | None = None, uid=0,
                     scope: str = "private") -> tuple[bool, str]:
    """这会儿能不能主动发一条语音。返回 (能不能, 不能的原因)。

    **不设每日条数**，随时都能发。也不看他在不在用电脑（鼠标键盘不参与判断）：
    Edge / 千问都是云端合成，不占显卡，只看开关和这个人有没有开主动语音。
    """
    env = env if env is not None else _sync_engine_env()
    if (env.get("AUTO_VOICE_ENABLED") or "1").strip().lower() in ("0", "false", "no"):
        return False, "主动语音关着"
    if (env.get("VOICE_ENABLED") or "1").strip().lower() in ("0", "false", "no"):
        return False, "发声关着"
    if uid and not contact_auto(uid, scope, "auto_voice"):
        return False, ("没给这个群开主动语音" if scope == "group" else "没给这个人开主动语音")
    return True, ""


async def maybe_proactive_voice(uid: int, text: str,
                                scope: str = "private") -> None:
    """主动发完文字后，显卡装得下就顺手补一条语音条。

    条数不设上限，但要看两件事：这个人/这个群有没有开主动语音、
    显卡上是不是已经占了超过 2GB（占了就只发文字）。键鼠动不动不影响。
    """
    ok, why = auto_voice_allow(uid=uid, scope=scope)
    if not ok:
        log(f"[voice] 主动语音这次不发：{why}")
        return
    if random.random() > AUTO_VOICE_ODDS:
        return
    said = spoken_text(text) or shorten(text, 40, 2)
    if not said:
        return
    res = await send_voice(uid, said, scope=scope)
    if res.startswith(("没出声", "声音做好了但发不出去")):
        log(f"[voice] 主动语音没成：{res}")
        return
    if res.startswith("主人把发声关掉") or res.startswith("这个工具"):
        log(f"[voice] 主动语音被拦下：{res}")
        return
    _bump_auto_voice()
    log(f"[voice] 主动发了一条：{said[:30]}")


async def flush_auto_draw() -> bool:
    """把攒着的画补上：电脑空出来了就画出来，发给当初想画给的那个人/群。"""
    st = _auto_state()
    q = st.get("queue") or []
    if not q:
        return False
    ok, why = auto_draw_allow(backend="doubao")      # 补画走的也是豆包
    if not ok:
        return False
    item = q.pop(0)
    st["queue"] = q
    _save_auto_state(st)
    prompt = (item.get("prompt") or "").strip()
    if not prompt:
        return False
    target = int(item.get("uid") or ENV["OWNER_QQ"])
    scope = item.get("scope") or "private"
    # 攒的时候开着，现在可能被关了 —— 关了就直接丢掉，别硬塞过去
    if not contact_auto(target, scope, "auto_draw"):
        log(f"[draw] 攒着的那张先算了：{scope}:{target} 已经关了主动画图")
        return False
    log(f"[draw] 补上攒着的那张 → {scope}:{target}：{prompt[:50]}")
    res = await draw_image(target, prompt, auto=True, bypass=True, scope=scope)
    if not res.startswith("图画好了"):
        # 没画成（刚画过、模型崩了……）：放回队首，下次再试，别把这个念头丢了
        cur = _auto_state()
        cur["queue"] = [item] + (cur.get("queue") or [])
        cur["queue"] = cur["queue"][:2]
        _save_auto_state(cur)
        log(f"[draw] 补画没成，先留着：{res[:60]}")
        return False
    tip = "刚才就想画这个来着，攒到现在。喏。"
    try:
        if scope == "group":
            await send_group_like_human(target, tip)
        else:
            await send_like_human(target, tip)
    except Exception as exc:  # noqa: BLE001
        log(f"[draw] 补画后补话失败: {exc}")
    return True


# ---------------------------------------------------------------- 面板聊天（本地那一条线）
# 面板里跟她说的话，走的是和 QQ 完全同一条管线：同一个人格、同一份记忆、同一套工具，
# 连记录都写在同一份 chat_history.jsonl 里。唯一的区别是最后那步「发出去」被换成
# 「收起来」——她的回复只回到面板，一个字都不进 QQ。
LOOP: asyncio.AbstractEventLoop | None = None   # 桥接的事件循环，面板线程要往里丢任务
_WS_ALIVE = False                              # OneBot 的 WS 真连着才算 QQ 在线
# 用 contextvar 而不是全局开关：面板回合里 create_task 出去的子任务会继承它，
# 而同时处理 QQ 消息的那些任务拿不到 —— 不会把她回 QQ 的话吞进面板里。
_PANEL_BOX: contextvars.ContextVar = contextvars.ContextVar("panel_box", default=None)
# 这一轮是不是「不进面板」的：语音按钮、Alt 连按两次都走同一条 panel_turn，
# 但那些话只在桌面上说，不该写进 chat_history.jsonl（面板聊天页就是读它的）。
_PANEL_HIDDEN: contextvars.ContextVar = contextvars.ContextVar("panel_hidden", default=False)
_PANEL_LOCK: asyncio.Lock | None = None        # 面板连发两条就排队，不交错


def panel_busy() -> bool:
    return _PANEL_BOX.get() is not None


def qq_online() -> bool:
    """QQ 那条线通不通。不通也一样能在面板里聊 —— 面板走的是本地管线，
    只有「签名/说说/查聊天记录」这类要碰 QQ 的工具会失败。"""
    return _WS_ALIVE


def _panel_take(box: dict, segs: list) -> dict:
    """把一条本该发出去的消息收进面板回复里，并回一个假的「发成功了」。"""
    out = box["out"] if box else []
    for seg in (segs or []):
        if not isinstance(seg, dict):
            continue
        kind = seg.get("type")
        data = seg.get("data") or {}
        if kind == "text":
            txt = (data.get("text") or "").strip()
            if txt:
                out.append({"kind": "text", "text": txt})
        elif kind == "image":
            src = _panel_media(data.get("file") or "", "image")
            if src:
                out.append({"kind": "image", "src": src})
        elif kind == "record":
            src = _panel_media(data.get("file") or "", "record")
            if src:
                out.append({"kind": "voice", "src": src})
        elif kind == "face":
            out.append({"kind": "text", "text": "（发了个 QQ 表情）"})
    if box is not None:
        box["n"] = int(box.get("n") or 1000000) + 1
        mid = box["n"]
    else:
        mid = 0
    return {"retcode": 0, "data": {"message_id": mid}}


def _panel_media(file_value: str, kind: str) -> str:
    """把 base64:// / 本地文件 / 远端地址 变成面板能显示的东西（相对 agent/data 的路径）。"""
    fv = (file_value or "").strip()
    if not fv:
        return ""
    if fv.startswith("base64://"):
        try:
            data = base64.b64decode(fv[9:])
        except Exception:  # noqa: BLE001
            return ""
        if kind == "record":
            return _keep_voice(data)
        ext = {"image/png": ".png", "image/jpeg": ".jpg",
               "image/gif": ".gif", "image/webp": ".webp"}.get(_mime_of(data), ".png")
        name = "p_" + hashlib.sha1(data).hexdigest()[:12] + ext
        dest = CHAT_MEDIA / name
        try:
            CHAT_MEDIA.mkdir(parents=True, exist_ok=True)
            if not dest.exists():
                dest.write_bytes(data)
            return _rel(dest)
        except Exception:  # noqa: BLE001
            return ""
    if fv.startswith(("http://", "https://")):
        return fv                       # 远端图，前端直接当 <img src>
    p = Path(fv.replace("file:///", "").replace("file://", ""))
    if p.is_file():
        if kind == "record":
            try:
                return _keep_voice(p.read_bytes())
            except Exception:  # noqa: BLE001
                return ""
        return _rel(p)
    return ""


async def panel_turn(text: str, images: list[str] | None = None,
                     hidden: bool = False) -> dict:
    """面板里说一句话 → 她也照常说一遍，回复收在 bubbles 里带回去。

    合成一条「主人发来的私聊消息」喂进 handle_event：她分不清也不需要分清
    这条是从 QQ 来的还是从面板来的——对她是同一个人的两条线。

    images：本地图片路径（面板让她看屏幕时用）。直接塞进 raw 的 _look_images，
    让私聊那条路当成"他发来的图"处理，模型就能自己看图，不用先转成文字。

    hidden：这一轮不写面板聊天记录（语音按钮 / Alt×2 起的语音对话）。
    她的记忆、亲近度、工具调用全照旧，只是不在面板的聊天页留痕。
    """
    global _PANEL_LOCK
    text = (text or "").strip()
    if not text:
        return {"ok": False, "error": "空消息"}
    uid = int(ENV.get("OWNER_QQ") or 0)
    if not uid:
        return {"ok": False, "error": "还没配主人的 QQ"}
    if _PANEL_LOCK is None:
        _PANEL_LOCK = asyncio.Lock()
    raw = {
        "post_type": "message", "message_type": "private",
        "user_id": uid, "self_id": int(ENV.get("BOT_QQ") or 0),
        "message_id": f"panel-{int(time.time() * 1000)}",
        "time": int(time.time()),
        "message": [{"type": "text", "data": {"text": text}}],
        "raw_message": text,
        "sender": {"user_id": uid, "nickname": ""},
        "_panel": True,
        "_look_images": [p for p in (images or []) if p],
    }
    t0 = time.time()
    box = {"uid": uid, "out": [], "n": 1000000}
    async with _PANEL_LOCK:
        token = _PANEL_BOX.set(box)
        token_h = _PANEL_HIDDEN.set(bool(hidden))
        try:
            await handle_event(raw)
        except Exception as exc:  # noqa: BLE001
            log(f"[panel] 这一轮出错了：{exc}")
            return {"ok": False, "error": str(exc)}
        finally:
            _PANEL_BOX.reset(token)
            _PANEL_HIDDEN.reset(token_h)
            out = list(box["out"])
    cost = time.time() - t0
    log(f"[panel] 面板聊完一轮（{cost:.1f}s，{len(out)} 条）{'' if not hidden else '· 不进面板记录'}")
    return {"ok": True, "bubbles": out, "cost": round(cost, 1),
            "note": "" if out else "她这轮没出声"}


async def _send_msg(target: int, message: list, scope: str = "private") -> dict:
    """私聊还是群里，只在这一处判断。"""
    if scope == "group":
        # 群聊里工具层的 uid 是 -gid（跟 QQ 号错开），发的时候要还原成群号
        return await onebot_post("send_group_msg",
                                 {"group_id": abs(int(target)), "message": message})
    return await onebot_post("send_private_msg",
                             {"user_id": int(target), "message": message})


_STICKER_WORDS = ("表情包", "表情", "贴图", "当表情", "sticker")


def wants_sticker(text: str) -> bool:
    """他这句话是不是在要表情包（而不是一张普通的大图）。"""
    t = str(text or "")
    return any(w in t for w in _STICKER_WORDS)


def _fold_drawn_into_stickers(src: Path, prompt_text: str, category: str = "") -> str:
    """把刚画好的图也收进表情包库，返回分类名（收不进去返回空）。

    她这条路（draw_image）以前只落盘 + 进相册，图发出去就散了 ——
    他明明说的是"画个表情包"，可模型未必每次都挑 draw_sticker。
    这里补一道：只要这张是要当表情包用的，就按同样的规矩存一份进库里。
    """
    try:
        cid = sticker_mod.resolve(category) if category else ""
        if not cid:
            cid = sticker_mod.resolve(prompt_text)
        if not cid:
            cid = sticker_mod.create("她自己画的",
                                     desc="她随手画的表情，聊天时合适就发",
                                     keywords=["自己画的"], source="auto")
        if not cid:
            return ""
        folder = STICKER_DIR / cid
        folder.mkdir(parents=True, exist_ok=True)
        label = (sticker_mod.load().get(cid) or {}).get("label") or cid
        try:
            raw = src.read_bytes()
        except Exception:  # noqa: BLE001
            return ""
        stem = "made_" + hashlib.sha1(raw).hexdigest()[:10]
        got = None
        try:
            got = _vision_data(str(src), 512)      # 表情包用不着原尺寸
        except Exception:  # noqa: BLE001
            got = None
        body, mime = got if got else (raw, "image/png")
        out = folder / (stem + (".jpg" if mime == "image/jpeg" else ".png"))
        if out.exists():
            return label                            # 同一张已经收过了
        out.write_bytes(body)
        sticker_mod.set_meta(cid, out.name, "她自己画的：" + prompt_text)
        log(f"[sticker] 画好的图也收进「{label}」：{out.name}")
        return label
    except Exception as exc:  # noqa: BLE001
        log(f"[sticker] 收进表情包失败：{exc}")
        return ""


async def draw_image(uid: int, prompt: str, engine: str = "", auto: bool = False,
                     bypass: bool = False, scope: str = "private",
                     announce: bool = True, who: str = "",
                     as_sticker: bool = False, category: str = "",
                     in_chat: bool = False) -> str:
    """真去画一张图：走网页版豆包（本地 ComfyUI 已经下线）。

    两种用法：
    - 主人开口要的（auto=False）：直接画，不查显卡，他都叫画了
    - 她自己想画的（auto=True）：先看配额，不方便就攒着
    """
    text = (prompt or "").strip()
    if not text:
        return "没说画什么，先问清楚再画"
    if len(text) > 400:
        text = text[:400]
    uid = int(uid)

    # 画图只剩豆包一条路（本地 ComfyUI 已经下线）
    env = _sync_engine_env()
    backend = "doubao"
    want = (engine or "").strip().lower()
    if want == "local":
        log("[draw] 本地出图已经下线，这次改用豆包")

    if auto and not bypass:
        ok, why = auto_draw_allow(uid, scope, backend=backend, in_chat=in_chat)
        if not ok:
            if any(k in why for k in ("显卡", "电脑", "忙")):
                _queue_auto_draw(text, uid, scope)
                log(f"[draw] 她自己想画，但{why}，先攒着")
                return ("现在不方便动显卡（" + why + "）。想画的内容已经记下来了，"
                        "等他不用电脑的时候再画出来发过去——别硬画，也别反复提。")
            return f"这会儿不主动画（{why}），别硬画，也不用解释。"

    now = time.time()
    if now - _DRAW_AT.get(uid, 0) < 15:
        return "刚画过一张，先跟主人说两句，过会儿再画"
    _DRAW_AT[uid] = now

    log(f"[draw] 开始画（{backend}{'·主动' if auto else ''}）：{text[:60]}")
    if announce and not auto:
        # 主动画的时候没人问他，别自作多情说「等我一下」
        await _send_msg(uid, [{"type": "text", "data": {"text": "等我一下，我在画…"}}], scope)

    # 先把提示词补全：认得出是谁就照公认形象画，认不出就把画面细节补足
    try:
        ready = await asyncio.to_thread(draw_prompt.build, text, backend)
    except Exception as exc:  # noqa: BLE001
        log(f"[draw] 提示词增强失败，用原句：{exc}")
        ready = text
    if ready and ready != text:
        log(f"[draw] 增强后：{ready[:120]}")

    # 丢到线程里跑：豆包要等几十秒，别卡住聊天循环
    async with _DRAW_LOCK:
        data, err = await asyncio.to_thread(doubao.draw_sync, ready or text, 160)
    if not data:
        log(f"[draw] 没画成：{err}")
        if err.startswith("refused"):
            # 豆包按版权/合规挡了题材。别自作主张换个说法偷偷重试。
            why = err[8:].strip() or "它没细说"
            return ("豆包拒了，图没画出来。它原话：" + why +
                    "。别换个说法偷偷再试，也别假装画好了——"
                    "跟主人直说：豆包因为版权/内容限制画不了这个，"
                    "问他要不要换个题材或说法。")
        if err.startswith("stale"):
            return ("这次没出新图：豆包页面上只翻到上一次那张旧图，新的一张没等出来。"
                    "别把旧图当新的发，也别装作画好了——跟他说这次没出新的，过会儿再画。")
        if err.startswith("noimage"):
            why = err[8:].strip() or "没细说"
            return ("豆包这次出错了：它嘴上说画完了，其实没把图给出来（它自己出图失败，"
                    "或者被限流了）。原话：" + why +
                    "。跟主人说实话，别装作画好了；过会儿可以再试一次。")
        return f"没画成：{err}。老实跟主人说没画出来，别装作画好了"

    DRAW_DIR.mkdir(parents=True, exist_ok=True)
    p = DRAW_DIR / f"{datetime.now():%Y%m%d-%H%M%S}-{random.randint(100, 999)}.png"
    try:
        p.write_bytes(data)
    except Exception as exc:  # noqa: BLE001
        log(f"[draw] 存图失败：{exc}")
    # 她画的图也留一张进相册——面板里能翻到，还能看是谁让她画的
    try:
        mind.keep_in_album(
            p, f"她画的：{text[:30]}",
            scope="group" if scope == "group" else "private",
            uid=0 if scope == "group" else int(uid),
            gid=abs(int(uid)) if scope == "group" else 0,
            who=who or ("群里" if scope == "group" else "主人"),
            kind="bot")
    except Exception as exc:  # noqa: BLE001
        log(f"[album] 存画失败：{exc}")

    # 这张是要当表情包反复用的，就同时收一份进表情包库（发出去之前先存好）
    sticker_label = ""
    if as_sticker:
        sticker_label = _fold_drawn_into_stickers(p, text, category)
    note_drawing(text, str(p), as_sticker=as_sticker)

    raw, mime = data, "image/png"
    try:
        got = _vision_data(str(p), 1280)   # 顺手压成 QQ 好发的尺寸
        if got:
            raw, mime = got
    except Exception:  # noqa: BLE001
        pass

    res = await _send_msg(uid, [{"type": "image",
                                 "data": {"file": "base64://" + base64.b64encode(raw).decode()}}],
                          scope)
    if res.get("retcode") != 0:
        log(f"[draw] 发图失败：{res.get('message') or res.get('wording')}")
        return ("图出来了但发不出去（%s），跟主人说一声，别装没这回事"
                % (res.get("message") or res.get("wording") or "未知错误"))
    rel = _rel(p)
    if rel:
        _note_sent(int(uid), "img", rel)      # 面板聊天页要显示这张
    log(f"[draw] 画好并发出了：{p.name}（{len(raw) // 1024}KB {mime}）"
        + ("·主动" if auto else ""))
    if auto:
        _bump_auto_draw(in_chat=in_chat)
        return ("图画好了，已经自己发过去了。别邀功、别问他喜不喜欢，"
                "顺口说一句画的是什么就行，也可以啥都不补。")
    if sticker_label:
        return (f"图画好了，已经发过去了，这张也收进表情包「{sticker_label}」了，以后想用直接发。"
                "用一句话说说画的是什么、为什么这么画，别只说「画好了」")
    return "图画好了，已经发过去了。用一句话说说画的是什么、为什么这么画，别只说「画好了」"


# 豆包只有一个浏览器页面：两张图同时画，输入框、消息列表、正在生成的那张全是共用的，
# 结果就是 A 的图被 B 当成自己的、或者两边都等不到新图。所有画图一律排队。
_DRAW_LOCK = asyncio.Lock()
_BG_TASKS: set[asyncio.Task] = set()   # 后台画图的强引用，别让 GC 半路收走


def _spawn_bg(coro) -> asyncio.Task:
    task = asyncio.create_task(coro)
    _BG_TASKS.add(task)
    task.add_done_callback(_BG_TASKS.discard)
    return task
STICKER_PERM_PATH = DATA / "state" / "draw_perm.json"   # 别人要她画、等主人点头的请求
STICKER_PERM_TTL = 600                                   # 主人十分钟不回就当没这回事


def _sticker_style(text: str, insist: bool = False) -> str:
    """把她说的一句话包成表情包的画法。insist 是豆包偷懒之后催它那一次。"""
    head = "表情包风格："
    if insist:
        head = "请在这一次直接生成图片，不要只回复文字。" + head
    # 画她自己（"你自己"/自画像）时钉上名字，豆包才跟她之前那几张对得上
    body = draw_prompt.anchor_self(text[:180])
    return (head + body +
            "。方形构图，主体大、居中，表情夸张，背景干净，不要文字不要水印")


async def _reply_here(uid: int, text: str) -> bool:
    """发一条文字到"当前这个会话"：群聊发群，私聊发人。"""
    uid = int(uid)
    if uid < 0:
        return bool(await send_group_id(abs(uid), text))
    return bool(await send_private(uid, text))


async def _send_sticker_file(uid: int, path: Path) -> bool:
    """把本地这张图当表情包发出去（跟 send_sticker 走同一条路：base64 塞图片段）。"""
    uid = int(uid)
    try:
        b64 = base64.b64encode(path.read_bytes()).decode()
    except Exception as exc:  # noqa: BLE001
        log(f"[sticker] 读图失败: {exc}")
        return False
    seg = [{"type": "image", "data": {"file": "base64://" + b64}}]
    if uid < 0:
        res = await onebot_post("send_group_msg",
                                {"group_id": abs(uid), "message": seg})
    else:
        res = await onebot_post("send_private_msg", {"user_id": uid, "message": seg})
    if res.get("retcode") != 0:
        log(f"[sticker] 发图失败: {res.get('message') or res.get('wording')}")
        return False
    return True


async def _make_sticker(uid: int, cid: str, label: str, text: str,
                        deliver: bool) -> None:
    """后台那半段：画 → 缩 → 入库 → 写说明 → 该发就发。

    豆包偶尔只回一段文字不给图（stale）：先吐槽一句，再明确要图重画一次。
    """
    uid = int(uid)
    folder = STICKER_DIR / cid
    folder.mkdir(parents=True, exist_ok=True)

    async def _draw(insist: bool) -> tuple[bytes, str]:
        async with _DRAW_LOCK:
            return await asyncio.to_thread(
                doubao.draw_sync, _sticker_style(text, insist), 200 if insist else 160)

    def _store(raw_data: bytes) -> tuple[Path | None, bool]:
        """存一张，返回 (文件路径, 是不是跟库里那张一模一样)。"""
        h = hashlib.sha1(raw_data).hexdigest()[:10]
        stem = f"made_{h}"
        tmp = folder / (stem + ".raw.png")
        try:
            tmp.write_bytes(raw_data)
            got = _vision_data(str(tmp), 512)        # 表情包用不着原尺寸
            body, mime = got if got else (raw_data, "image/png")
            out = folder / (stem + (".jpg" if mime == "image/jpeg" else ".png"))
            if out.exists():
                return out, True                     # 一模一样的图已经有一张
            out.write_bytes(body)
            return out, False
        finally:
            try:
                tmp.unlink()
            except Exception:  # noqa: BLE001
                pass

    data, err = await _draw(False)
    dest: Path | None = None
    dup = False
    if data:
        try:
            dest, dup = _store(data)
        except Exception as exc:  # noqa: BLE001
            log(f"[sticker] 存表情失败: {exc}")
            await _reply_here(uid, "画是画出来了，但没存进去…")
            return

    # 没出图、或者丢回来的还是上一张：都先吐槽一句，再明确要图重画一次
    if (not data and str(err).startswith("stale")) or dup:
        await _reply_here(uid, random.choice(
            ["豆包又把上一张图丢回来了，我让它重画",
             "它拿旧图糊弄我，我再说它一遍"] if dup else
            ["傻豆包在偷懒，光打字不给我图…我再说它一遍",
             "这傻豆包又偷懒了，只回字不画。我再催它一次"]))
        data, err = await _draw(True)
        dest, dup = None, False
        if data:
            try:
                dest, dup = _store(data)
            except Exception as exc:  # noqa: BLE001
                log(f"[sticker] 存表情失败: {exc}")
                await _reply_here(uid, "画是画出来了，但没存进去…")
                return

    if not data:
        if str(err).startswith("refused"):
            await _reply_here(uid, "豆包不肯画这个（" + (str(err)[8:].strip() or "没细说") +
                                   "），换个说法吧")
        else:
            await _reply_here(uid, "没画出来…豆包那边不给图，过会儿我再试")
        log(f"[sticker] 后台画失败: {err}")
        return

    if dup:
        # 重画还是那张旧的。绝不从分类里另挑一张发过去 —— 那就是"又给我上一次的图"
        await _reply_here(uid, "这回它一直把旧图丢回来，这张先不发了，过会儿我再画")
        log("[sticker] 重画还是旧图，这一张放弃")
        return

    if dest is not None:
        sticker_mod.set_meta(cid, dest.name, "她自己画的：" + text)   # 画的时候就要了"不要文字"
        log(f"[sticker] 画好一张，存进「{label}」：{dest.name}")

    n = len(sticker_mod.files(cid))
    if not deliver:
        return

    # 发出去以前照样过原来那几道：夜间分类、最短间隔、别连着撞同一张
    if (sticker_mod.load().get(cid) or {}).get("when") == "night" and not _night_ok(uid):
        await _reply_here(uid, f"画好了，存进「{label}」了（这类现在 {n} 张）。"
                               "不过这一类是夜里才发的，白天先收着")
        return
    gap = selfconf.num("sticker_gap_min") * 60
    if time.time() - _STICKER_AT.get(uid, 0) < gap:
        await _reply_here(uid, f"画好了，存进「{label}」了（这类现在 {n} 张）。"
                               "刚发过表情包，过会儿再给你看")
        return

    target = Path(dest) if dest is not None else None
    if not target or not target.exists():
        await _reply_here(uid, f"画好了，存进「{label}」了（这类现在 {n} 张）")
        return
    if await _send_sticker_file(uid, target):
        _STICKER_AT[uid] = time.time()
        _note_sent(uid, "img", f"stickers/{cid}/{target.name}")
        lst = _STICKER_LAST.setdefault(uid, [])
        lst.append(f"{cid}/{target.name}")
        del lst[:-3]
        await asyncio.sleep(0.7)
        await _reply_here(uid, random.choice(["喏，刚画的", "画好了，你看", "喏，热乎的"]))
        log(f"[sticker] 画好并发出：{cid}/{target.name}")
    else:
        await _reply_here(uid, f"画好了，存进「{label}」了（这类现在 {n} 张），"
                               "但这会儿发不出去")


async def draw_sticker(uid: int, prompt: str, category: str = "",
                       show: bool | None = None, user_text: str = "") -> str:
    """她给自己画一张表情包：**立刻**回话，画的过程丢后台。

    以前是当场等二十多秒，他那边就像她突然不理人。现在：
    · 立刻返回"开始画了"（她这轮就能说一句在画了，等我一下）
    · 后台画完入库、写说明，然后直接发过去
    · show=None 时看他这句话是不是明确要图（wants_draw）：要图就发，自己补库就只入库
    """
    text = (prompt or "").strip()
    if not text:
        return "没说画什么表情"
    uid = int(uid)

    cat = (category or "").strip()
    cid = sticker_mod.resolve(cat) if cat else ""
    if not cid and cat:
        cid = sticker_mod.create(cat, desc="她给自己画的表情，聊天时合适就用",
                                 source="auto")
    if not cid:
        return ("这图该归到哪一类？现有分类：" + sticker_mod.prompt_ids() +
                "。都不贴切就先 add_sticker_category 建一个，再来画")
    label = (sticker_mod.load().get(cid) or {}).get("label") or cid

    if isinstance(show, bool):
        deliver = show
    else:
        deliver = wants_draw(user_text or _LAST_TALK.get(uid, "") or "")

    _spawn_bg(_make_sticker(uid, cid, label, text, deliver))
    log(f"[sticker] 开始画（{label}）：{text[:60]}{'' if deliver else '，只入库'}")
    if deliver:
        return ("开始画了（后台在画，二十秒左右），你先跟他说一句在画了、等我一下；"
                "画好会自动发过去，画完这张也进「" + label + "」这一类")
    return ("开始画了（后台在画），画好存进「" + label + "」，这一张只入库不发。"
            "你可以接着跟他说话，不用等")


# ---------------------------------------------------------------- 别人要她画：先问主人

_YES_EXACT = {"行", "可以", "好", "嗯", "嗯嗯", "ok", "画吧", "同意", "准了",
              "画", "行吧", "好啊", "可以啊", "行行", "好好"}
_NO_WORDS = ("不行", "不要", "别画", "不画", "不准", "拒绝", "算了", "不用", "免了")


def _consent_kind(text: str) -> str:
    """主人这句是「行」还是「不行」；看不出来返回空（就当普通聊天）。"""
    t = re.sub(r"\s+", "", (text or "").strip())
    if not t or len(t) > 10:
        return ""
    if any(w in t for w in _NO_WORDS):
        return "no"
    if t in _YES_EXACT or t.startswith(("画吧", "同意", "准了", "那就画", "可以画")):
        return "yes"
    if len(t) <= 8 and ("画" in t or "行" in t) \
            and not any(w in t for w in ("吗", "?", "？")):
        return "yes"
    return ""


def _perm_load() -> list[dict]:
    try:
        d = json.loads(STICKER_PERM_PATH.read_text("utf-8"))
        return [x for x in d if isinstance(x, dict)] if isinstance(d, list) else []
    except Exception:  # noqa: BLE001
        return []


def _perm_save(items: list[dict]) -> None:
    try:
        STICKER_PERM_PATH.parent.mkdir(parents=True, exist_ok=True)
        STICKER_PERM_PATH.write_text(
            json.dumps(items[-20:], ensure_ascii=False, indent=2), "utf-8")
    except Exception as exc:  # noqa: BLE001
        log(f"[sticker] 存待批请求失败: {exc}")


async def ask_owner_draw(uid: int, prompt: str, category: str = "") -> str:
    """群友 / 朋友让她画表情包：先问主人，别自己答应下来。"""
    text = (prompt or "").strip()[:120]
    if not text:
        return "没说画什么"
    uid = int(uid)
    owner = str(ENV["OWNER_QQ"])
    cat = (category or "").strip()
    ask = f"有人想让我画个表情包「{text}」，可以吗？回「行」我就画，回「不行」就算了"

    if uid < 0:
        gid = abs(uid)
        res = await onebot_post("send_group_msg", {
            "group_id": gid,
            "message": [{"type": "at", "data": {"qq": owner}},
                        {"type": "text", "data": {"text": " " + ask}}],
        })
        if res.get("retcode") != 0:
            return "没问上主人（消息发不出去），先别答应他"
        where = "群里"
    else:
        if not await send_private(int(owner), ask):
            return "没问上主人（私聊发不出去），先别答应他"
        where = "他私聊里"

    items = [it for it in _perm_load()
             if time.time() - float(it.get("at") or 0) < STICKER_PERM_TTL]
    items.append({"gid": abs(uid) if uid < 0 else 0, "uid": uid,
                  "prompt": text, "cat": cat, "at": time.time()})
    _perm_save(items)
    log(f"[sticker] 等主人点头（{where}）：{text[:40]}")
    return (f"已经在{where}问主人了，等他回「行」我再画。"
            "先跟他说一句：得主人点头才行，我这就问，别自己先答应。")


async def _draw_consent(gid: int, text: str) -> bool:
    """主人回「行 / 不行」：把最近一条待批请求执行或作废。True = 这句已处理掉。"""
    kind = _consent_kind(text)
    if not kind:
        return False
    now = time.time()
    items = [it for it in _perm_load()
             if now - float(it.get("at") or 0) < STICKER_PERM_TTL]
    if not items:
        if STICKER_PERM_PATH.exists():      # 顺手把过期的清掉，没有就别摸磁盘
            _perm_save([])
        return False
    hit = None
    for it in reversed(items):          # 群里回的只管这个群；私聊回的取最近一条
        if gid and int(it.get("gid") or 0) != int(gid):
            continue
        hit = it
        break
    if not hit:
        return False
    items.remove(hit)
    _perm_save(items)

    uid = int(hit.get("uid") or 0)
    prompt = str(hit.get("prompt") or "")
    cat = str(hit.get("cat") or "")
    if kind == "no":
        await _reply_here(uid, "主人说不行，那这个先不画了")
        log(f"[sticker] 主人否了：{prompt[:40]}")
        return True

    cid = sticker_mod.resolve(cat) if cat else ""
    if not cid and cat:
        cid = sticker_mod.create(cat, desc="她给自己画的表情，聊天时合适就用",
                                 source="auto")
    if not cid:
        cid = next((k for k in sticker_mod.load() if k != UNSORTED_ID), "")
    if not cid:
        await _reply_here(uid, "主人点头了，但我这边还没有表情分类，先建一个再画")
        return True
    label = (sticker_mod.load().get(cid) or {}).get("label") or cid
    await _reply_here(uid, random.choice(["主人同意了，我这就画", "主人说行，等我一下"]))
    _spawn_bg(_make_sticker(uid, cid, label, prompt, deliver=True))
    log(f"[sticker] 主人同意，开画：{prompt[:40]}")
    return True


async def send_voice(uid: int, text: str, emo=None, emo_text: str = "",
                     scope: str = "private") -> str:
    """念一句话发成语音条。Edge 或千问 TTS，由面板开关决定。

    emo / emo_text 是以前本地语音用的语气参数，现在云端后端会忽略，留着只为兼容调用方。
    """
    text = (text or "").strip()
    if not text:
        return "没说念什么"
    if len(text) > 120:
        text = text[:120]
    uid = int(uid)

    env = _sync_engine_env()
    if (env.get("VOICE_ENABLED") or "1").strip().lower() in ("0", "false", "no"):
        return "主人把发声关掉了，直接打字说就好，别硬发"

    now = time.time()
    if now - _VOICE_AT.get(uid, 0) < 8:
        return "刚发过一条语音，先说话，过会儿再发"
    _VOICE_AT[uid] = now

    backend = (env.get("VOICE_BACKEND") or "edge").strip().lower()
    log(f"[voice] 出声（{backend}）：{text[:40]}"
        + (f" emo={emo}" if emo else ""))
    data, err = await asyncio.to_thread(tts.speak_sync, text, "", emo, emo_text)
    if not data:
        log(f"[voice] 没出声：{err}")
        return f"没出声：{err}。老实跟主人说没说出来，别装作发了"

    res = await _send_msg(uid, [{"type": "record",
                                 "data": {"file": "base64://" + base64.b64encode(data).decode()}}],
                          scope)
    if res.get("retcode") != 0:
        log(f"[voice] 发送失败：{res.get('message') or res.get('wording')}")
        return ("声音做好了但发不出去（%s），跟主人说一声"
                % (res.get("message") or res.get("wording") or "未知错误"))
    rel = _keep_voice(data)
    if rel:
        _note_sent(uid, "voice", rel)
    log(f"[voice] 语音发了 {len(data) // 1024}KB")
    return "语音发出去了，补一句话就行，别说「我发了」这种"


async def send_sticker(uid: int, mood: str, want: str = "") -> str:
    """want = 这张图想替她表达什么（「哄他早点睡」「夸他厉害」），用来挑最贴的那张。"""
    uid = int(uid)
    now = time.time()
    if now - _STICKER_AT.get(uid, 0) < selfconf.num("sticker_gap_min") * 60:
        return "刚发过一张，隔一会儿再发，先说话"

    raw = (mood or "").strip()

    def _done(label: str, sent_name: str = "") -> str:
        log(f"[sticker] {raw} -> {label}" + (f"（{sent_name}）" if sent_name else ""))
        _STICKER_AT[uid] = now
        if sent_name:
            lst = _STICKER_LAST.setdefault(uid, [])
            lst.append(f"{cid}/{sent_name}")
            del lst[:-3]                     # 只记最近三张
            _note_sent(uid, "img", f"stickers/{cid}/{sent_name}")
        return "表情包发出去了"

    if raw.lower() in ("saved", "收藏"):
        faces = await list_faces()
        if faces:
            url = random.choice(faces)
            res = await onebot_post("send_private_msg", {
                "user_id": uid,
                "message": [{"type": "image", "data": {"file": url}}],
            })
            if res.get("retcode") == 0:
                return _done("QQ收藏")
            log(f"[sticker] 收藏发送失败: {res.get('message') or res.get('wording')}")
        return "你 QQ 收藏里暂时没取到表情包"

    cid = sticker_mod.resolve(raw)
    cats = sticker_mod.load()
    if cid == UNSORTED_ID:
        return "「未识别」里都是她认不出来的图，别从这里发，换个分类"
    if not cid:
        return ("没有「" + raw + "」这类表情包。现有分类："
                + sticker_mod.prompt_ids())
    folder = STICKER_DIR / cid
    if not folder.is_dir():
        return f"「{cats[cid]['label']}」这一类还没建好文件夹"
    names = sticker_mod.files(cid)
    if not names:
        return f"「{cats[cid]['label']}」里还没有表情包"
    # 只在夜里/聊睡觉时用的分类（比如「困倦」）：白天别发，换一张
    if (cats[cid].get("when") == "night") and not _night_ok(uid):
        return ("「" + cats[cid]["label"] + "」这一类现在不合适：现在不是夜里，"
                "也没在聊睡觉。换一个贴当前语境的分类，或者先别发")
    # 按「这张图想表达什么」挑，别在分类里闭眼摸一张
    name = sticker_mod.pick(cid, (want or "").strip() or _LAST_TALK.get(uid, ""),
                            _STICKER_LAST.get(uid))
    if not name:
        return (f"「{cats[cid]['label']}」里没有贴这句话的图。"
                "换个更贴的分类，或者这句先别发表情包")
    p = folder / name
    try:
        b64 = base64.b64encode(p.read_bytes()).decode()
    except Exception as exc:  # noqa: BLE001
        return f"读图失败：{exc}"
    res = await onebot_post("send_private_msg", {
        "user_id": uid,
        "message": [{"type": "image", "data": {"file": "base64://" + b64}}],
    })
    if res.get("retcode") != 0:
        return f"发表情失败：{res.get('message') or res.get('wording') or '未知错误'}"
    return _done(str(cats[cid].get("label") or cid), p.name)


_STICKER_MOOD_MAP = {
    "开心": "happy", "得意": "happy", "低落": "sad", "委屈": "sad",
    "烦躁": "angry", "害羞": "shy", "想你": "love", "平静": "cute",
}


async def maybe_auto_sticker(uid: int, user_text: str, reply: str,
                             before: float) -> None:
    """这轮她没发表情时，偶尔按语境补一张。

    以前这里的兜底是"随机挑一个分类"，于是大白天也能蹦出「我要睡觉了」。
    现在：情绪或回复里的语义都对不上，就不发 —— 宁可不发，也别发一张不贴的。
    """
    if random.random() > 0.15:
        return
    if _STICKER_AT.get(uid, 0) > before:
        return
    cats = [c for c in sticker_mod.list_categories(with_files=True)
            if c.get("count") and c.get("when") != "never"]
    if not cats:
        return
    valid = {c["id"] for c in cats}
    mood = (mind.get_mood(uid) or {}).get("mood") or ""
    cid = _STICKER_MOOD_MAP.get(mood, "")
    if cid not in valid:
        cid = sticker_mod.resolve(reply or "")
    if cid not in valid:
        return                       # 匹配不上就不发（不再随机撞一个）
    if (sticker_mod.load().get(cid) or {}).get("when") == "night" and not _night_ok(uid):
        return
    # 这一类还没写过说明时，挑图等于闭眼摸——自动补就不冒这个险
    if sticker_mod.count_described(cid) == 0:
        return
    result = await send_sticker(uid, cid, want=(reply or user_text or ""))
    if result == "表情包发出去了":
        log(f"[sticker] 按语境补一张 {cid}")


def append_qzone_log(action: str, content: str, tid: str = "") -> None:
    QZONE_LOG.parent.mkdir(parents=True, exist_ok=True)
    stamp = datetime.now().strftime("%Y-%m-%d %H:%M")
    line = f"- {stamp} [{action}] {content}"
    if tid:
        line += f"（tid: {tid}）"
    try:
        with QZONE_LOG.open("a", encoding="utf-8") as f:
            f.write(line + "\n")
    except Exception:
        pass


async def set_signature(text: str) -> str:
    text = (text or "").strip()[:80]
    if not text:
        return "签名不能为空"
    r = await onebot_post("set_self_longnick", {"longNick": text})
    if r.get("retcode") != 0:
        return f"改签名失败：{r.get('message') or r.get('wording') or '未知错误'}"
    append_qzone_log("签名", text)
    return f"签名改好了：{text}"


# ---------------------------------------------------------------- 换头像
# 面板里那块「她的头像」已经拿掉了：换头像是她自己的事 ——
# 网上看到一张好看的、或者让豆包现画一张，自己换上去就行，不用问主人。

_AVATAR_UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
              "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36")
_AVATAR_MAX = 8 * 1024 * 1024          # 原图别超过 8MB，太大了先别下


def _avatar_square(data: bytes) -> tuple[bytes, str]:
    """裁成正方形再缩到 640：QQ 头像框是圆的，长方图塞进去脸很容易被切掉。"""
    try:
        from PIL import Image  # noqa: PLC0415
    except Exception:  # noqa: BLE001
        return data, _mime_of(data)
    try:
        im = Image.open(io.BytesIO(data))
        try:
            im.seek(0)                 # 动图只取第一帧
        except Exception:  # noqa: BLE001
            pass
        im = im.convert("RGB")
        w, h = im.size
        s = min(w, h)
        if s <= 0:
            return data, "image/png"
        # 竖图往上偏一点：头像大多人物脸在上半部分，别把眼睛裁掉
        top = int((h - s) * 0.28) if h > s else 0
        left = (w - s) // 2 if w > s else 0
        im = im.crop((left, top, left + s, top + s))
        if s != 640:
            im = im.resize((640, 640), Image.LANCZOS)
        buf = io.BytesIO()
        im.save(buf, "JPEG", quality=92)
        return buf.getvalue(), "image/jpeg"
    except Exception as exc:  # noqa: BLE001
        log(f"[avatar] 裁图失败，用原图顶上：{exc}")
        return data, _mime_of(data)


def _pick_image_in_html(html: str, base: str) -> str:
    """从网页里挑一张图：og:image / twitter:image 优先，没有就翻正文第一张像样的图。"""
    if not html:
        return ""
    from html import unescape  # noqa: PLC0415
    from urllib.parse import urljoin  # noqa: PLC0415
    pats = (r'<meta[^>]+(?:property|name)=["\'](?:og:image(?::url)?|twitter:image)["\']'
            r'[^>]*content=["\']([^"\']+)',
            r'<meta[^>]+content=["\']([^"\']+)["\'][^>]*'
            r'(?:property|name)=["\'](?:og:image(?::url)?|twitter:image)["\']')
    for pat in pats:
        m = re.search(pat, html, re.I)
        if m:
            u = unescape(m.group(1)).strip()
            if u and not u.lower().startswith("data:"):
                return urljoin(base, u)
    for m in re.finditer(r'<img[^>]+src=["\']([^"\']+)["\']', html, re.I):
        u = urljoin(base, unescape(m.group(1)).strip())
        if not u.lower().startswith(("http://", "https://")):
            continue
        if re.search(r"(sprite|icon|logo|blank|spacer|default|placeholder|1x1)", u, re.I):
            continue
        return u
    return ""


async def _fetch_image(url: str, depth: int = 0) -> tuple[bytes, str]:
    """把地址扒成图片字节。给的是网页就翻页面里的那张门面图，最多再深一层。"""
    from urllib.parse import urlparse  # noqa: PLC0415
    url = (url or "").strip()
    if not url:
        raise ValueError("没给地址")
    if not url.lower().startswith(("http://", "https://")):
        raise ValueError("地址得是 http 开头")
    host = urlparse(url).netloc or "www.baidu.com"
    headers = {"User-Agent": _AVATAR_UA, "Referer": f"https://{host}/",
               "Accept": "image/avif,image/webp,image/*,*/*;q=0.8"}
    try:
        async with httpx.AsyncClient(timeout=26, follow_redirects=True,
                                     headers=headers) as cli:
            r = await cli.get(url)
    except Exception as exc:  # noqa: BLE001
        raise ValueError(f"下不下来：{exc}") from None
    if r.status_code >= 400:
        raise ValueError(f"打不开（HTTP {r.status_code}）")
    ctype = (r.headers.get("content-type") or "").lower()
    body = r.content or b""
    if ctype.startswith("image/") and body:
        if len(body) > _AVATAR_MAX:
            raise ValueError("图太大了（超过 8MB）")
        return body, ctype.split(";")[0]
    if "html" not in ctype and not body[:120].lstrip().lower().startswith((b"<!doc", b"<html")):
        raise ValueError("这个地址给的不是图片")
    if depth >= 1:
        raise ValueError("网页里没找到能用的图")
    inner = _pick_image_in_html(r.text[:400_000], str(r.url or url))
    if not inner:
        raise ValueError("网页里没找到能用的图")
    log(f"[avatar] 网页里挑到图：{inner[:120]}")
    return await _fetch_image(inner, depth + 1)


def _avatar_prompt(text: str) -> str:
    return ("用来当 QQ 头像的一张正方形成图：" + text.strip() +
            "。角色脸部在画面中间偏上、占画面主要位置，主体清晰，背景干净不抢戏，"
            "不要文字、不要水印、不要边框、不要拼图。")


async def set_avatar(source: str = "url", url: str = "", prompt: str = "") -> str:
    """换自己的 QQ 头像：网上找的图 / 豆包现画 / 本地现成文件，都走这一条。"""
    src = (source or "url").strip().lower()
    if src in ("draw", "doubao", "画", "生成") or (not (url or "").strip() and prompt):
        text = (prompt or "").strip()[:300]
        if not text:
            return "没说想画成什么样的头像，先定个大概（什么风格、什么画面）"
        log(f"[avatar] 让豆包画一张头像：{text[:60]}")
        async with _DRAW_LOCK:
            data, err = await asyncio.to_thread(
                doubao.draw_sync, _avatar_prompt(text), 160)
        if not data:
            if err.startswith(("stale", "noimage", "refused")):
                return ("豆包这次没给图（" + err + "）。别装成换好了，"
                        "换个说法或者换个题材再画一次，不行就跟主人说这次没画出来")
            return f"头像没画成：{err}"
        how = "豆包现画的"
    else:
        raw_url = ""
        if src == "file" or (url or "").strip().lower().startswith(("file:", "c:", "d:", "\\\\")):
            p = Path((url or "").strip().replace("file:///", "").replace("file://", ""))
            if not p.is_file():
                return f"本地没这张图：{p}"
            try:
                data = p.read_bytes()
            except Exception as exc:  # noqa: BLE001
                return f"读不了这张图：{exc}"
            how = f"本地图 {p.name}"
        else:
            raw_url = (url or "").strip()
            if not raw_url:
                return "没给图片地址，也没说要画"
            try:
                data, _mime = await _fetch_image(raw_url)
            except ValueError as exc:
                return f"这张图没拿到：{exc}"
            how = "网上找的图"
    if not data:
        return "图是空的，没换成"
    data, mime = _avatar_square(data)
    r = await onebot_post("set_qq_avatar",
                          {"file": "base64://" + base64.b64encode(data).decode()})
    if r.get("retcode") != 0:
        why = r.get("message") or r.get("wording") or "未知错误"
        log(f"[avatar] 换上失败：{why}")
        return (f"头像没换成（{why}）。可能是 QQ 那边还没登录好，"
                "别装成换好了，跟主人说一声")
    log(f"[avatar] 换好了：{how}，{len(data) // 1024}KB {mime}")
    return (f"头像换好了，用的是{how}。顺口跟主人说一句换成什么样了，别说「已执行」这种话。")


async def post_qzone(content: str, ugc_right: int = 1) -> str:
    content = (content or "").strip()
    if not content:
        return "内容不能为空"
    if len(content) > 1000:
        content = content[:1000]
    r = await onebot_post("send_qzone_msg", {"content": content, "ugc_right": int(ugc_right or 1)})
    if r.get("retcode") != 0:
        return f"发说说失败：{r.get('message') or r.get('wording') or '未知错误'}"
    tid = (r.get("data") or {}).get("tid") or ""
    append_qzone_log("说说", content, tid)
    if MEM_OK:
        try:
            mem.memory_add(f"我在空间发了一条说说：{content[:100]}", "空间", "自己发的",
                           scope="self")
        except Exception:
            pass
    log(f"[qzone] 说说已发 tid={tid} {content[:40]}")
    return f"发出去了，tid={tid}" if tid else "发出去了"


async def delete_qzone_post(tid: str) -> str:
    tid = (tid or "").strip()
    if not tid:
        return "没有 tid，删不了"
    r = await onebot_post("delete_qzone_msg", {"tid": tid})
    if r.get("retcode") != 0:
        return f"删除失败：{r.get('message') or r.get('wording') or '未知错误'}"
    append_qzone_log("删除", tid, tid)
    return f"删掉了 {tid}"


def load_requests() -> dict:
    if REQUESTS_PATH.exists():
        try:
            d = json.loads(REQUESTS_PATH.read_text("utf-8"))
            if isinstance(d, dict):
                return d
        except Exception:
            pass
    return {}


def save_requests(data: dict) -> None:
    try:
        REQUESTS_PATH.write_text(json.dumps(data, ensure_ascii=False, indent=2), "utf-8")
    except Exception:
        pass


async def onebot_post(action: str, params: dict) -> dict:
    # 面板回合里，任何「发出去」都改成「收起来」：她照常说，但一个字都不进 QQ。
    # 拦在最低层，图、表情包、语音、替人带话就都跑不掉。
    box = _PANEL_BOX.get()
    if box is not None and action in ("send_private_msg", "send_group_msg"):
        return _panel_take(box, params.get("message") or [])
    try:
        async with httpx.AsyncClient(timeout=20) as client:
            r = await client.post(
                ENV["ONEBOT_HTTP"].rstrip("/") + "/" + action, json=params
            )
            return r.json()
    except Exception as exc:  # noqa: BLE001
        return {"retcode": -1, "message": str(exc)}


async def handle_friend_request(raw: dict) -> None:
    uid = int(raw.get("user_id") or 0)
    flag = str(raw.get("flag") or "")
    comment = (raw.get("comment") or "").strip()
    if not uid or not flag:
        return

    nick = str(uid)
    info = await onebot_post("get_stranger_info", {"user_id": uid})
    if info.get("retcode") == 0:
        nick = (info.get("data") or {}).get("nickname") or nick

    reqs = load_requests()
    reqs[flag] = {
        "user_id": uid,
        "nickname": nick,
        "comment": comment,
        "ts": datetime.now().isoformat(timespec="seconds"),
        "status": "pending",
    }
    save_requests(reqs)

    await send_private(
        ENV["OWNER_QQ"],
        f"主人，有人想加我好友：\n昵称：{nick}\nQQ：{uid}\n留言：{comment or '（没写）'}\n\n"
        f"同意就回「同意 {uid}」，不同意回「拒绝 {uid}」。\n"
        f"（同意只是加好友，聊天权限还要在面板「用户」里单独开）",
    )
    log(f"[friend] 申请 {uid} {nick} flag={flag}")


async def handle_friend_decision(action: str, qq: str) -> str:
    reqs = load_requests()
    target = None
    for flag, item in reqs.items():
        if item.get("status") != "pending":
            continue
        if qq and str(item.get("user_id")) != str(qq):
            continue
        target = (flag, item)
        break
    if not target:
        return "没找到待处理的好友申请。"

    flag, item = target
    approve = action == "同意"
    res = await onebot_post(
        "set_friend_add_request", {"flag": flag, "approve": approve}
    )
    if res.get("retcode") != 0:
        return f"处理失败：{res.get('message') or res.get('wording') or '未知错误'}"

    item["status"] = "approved" if approve else "rejected"
    save_requests(reqs)

    nick = item.get("nickname") or item.get("user_id")
    if approve:
        user_mod.upsert(item.get("user_id"), nick, "你", "朋友", "通过好友申请",
                        whitelist=False)
        log(f"[friend] 已同意 {nick}（聊天权限未开）")
        return (f"好啦，{nick} 加为好友了。聊天权限还没开，"
                f"去软件「用户」页点「加入白名单」，我才回他。")
    log(f"[friend] 已拒绝 {nick}")
    return f"拒绝了 {nick}。"


async def decide_request_by_flag(flag: str, approve: bool) -> str:
    reqs = load_requests()
    item = reqs.get(flag)
    if not item:
        return "没有这个申请"
    if item.get("status") != "pending":
        return "这个申请已经处理过了"

    res = await onebot_post("set_friend_add_request", {"flag": flag, "approve": approve})
    if res.get("retcode") != 0:
        return f"处理失败：{res.get('message') or res.get('wording') or '未知错误'}"

    item["status"] = "approved" if approve else "rejected"
    save_requests(reqs)
    nick = item.get("nickname") or item.get("user_id")
    if approve:
        user_mod.upsert(item.get("user_id"), nick, "你", "朋友", "通过好友申请",
                        whitelist=False)
        return f"已同意 {nick}，聊天权限还没开；去面板用户页点「加入白名单」"
    return f"已拒绝 {nick}"


async def send_private(user_id: int, text: str) -> bool:
    box = _PANEL_BOX.get()
    if box is not None:                        # 面板回合：只收不发
        return _panel_take(box, [{"type": "text", "data": {"text": str(text)}}]).get("retcode") == 0
    url = ENV["ONEBOT_HTTP"].rstrip("/") + "/send_private_msg"
    try:
        async with httpx.AsyncClient(timeout=20) as client:
            r = await client.post(url, json={"user_id": user_id, "message": text})
            r.raise_for_status()
            return r.json().get("retcode") == 0
    except Exception as exc:  # noqa: BLE001
        log(f"[error] 发送失败: {exc}")
        return False


async def send_private_id(user_id: int, text: str) -> int:
    """发出去并拿到 message_id，撤回要用。"""
    box = _PANEL_BOX.get()
    if box is not None:                        # 面板回合：给她一个假 id，别真发
        return int(_panel_take(box, [{"type": "text", "data": {"text": str(text)}}])
                   ["data"]["message_id"])
    url = ENV["ONEBOT_HTTP"].rstrip("/") + "/send_private_msg"
    try:
        async with httpx.AsyncClient(timeout=20) as client:
            r = await client.post(url, json={"user_id": user_id, "message": text})
            r.raise_for_status()
            data = r.json()
            if data.get("retcode") == 0:
                return int((data.get("data") or {}).get("message_id") or 0)
    except Exception as exc:  # noqa: BLE001
        log(f"[error] 发送失败: {exc}")
    return 0


async def recall_message(message_id: int) -> bool:
    if _PANEL_BOX.get() is not None:           # 面板里没有"撤回"这回事，当它成功
        return True
    if not message_id:
        return False
    res = await onebot_post("delete_msg", {"message_id": message_id})
    return res.get("retcode") == 0


def log_chat(uid: int, text: str, scope: str, scope_id: str, speaker: str,
             direction: str = "in", person_id: int = 0,
             message_id: str = "") -> None:
    """聊天底账：所有进来的话都留一份，不参与召回。"""
    if not MEM_OK or not hasattr(mem, "message_add"):
        return
    try:
        mem.message_add(
            text, scope=scope, scope_id=scope_id, conv_uid=uid,
            person_id=person_id or None, speaker=speaker,
            direction=direction, message_id=message_id,
            source="QQ 群聊" if scope == "group" else "QQ 私聊",
        )
    except Exception as exc:  # noqa: BLE001
        log(f"[msg] 底账写入失败: {exc}")


_SENT_MEDIA: dict[int, dict] = {}     # 这一轮她发出去的图/语音，等 remember_exchange 收进记录


def _note_sent(uid: int, kind: str, rel: str) -> None:
    box = _SENT_MEDIA.setdefault(int(uid), {})
    if kind == "voice":
        box["voice"] = rel
    else:
        box.setdefault("img", []).append(rel)


def _keep_chat_media(paths: list[str]) -> list[str]:
    """把这一轮的图留一份持久的：临时缓存 7 天后会清，面板就翻不到老图了。"""
    out: list[str] = []
    for item in paths or []:
        src = Path(item)
        if not src.is_file():
            continue
        try:
            data = src.read_bytes()
        except Exception:  # noqa: BLE001
            continue
        name = hashlib.sha1(data).hexdigest()[:12] + (src.suffix or ".jpg").lower()
        dest = CHAT_MEDIA / name
        try:
            if not dest.exists():
                CHAT_MEDIA.mkdir(parents=True, exist_ok=True)
                dest.write_bytes(data)
            out.append(f"state/chat_media/{name}")
        except Exception as exc:  # noqa: BLE001
            log(f"[chat] 存聊天图失败: {exc}")
    return out


def _rel(p) -> str:
    """绝对路径 → 相对 agent/data 的路径（/api/img 认这种）。"""
    try:
        return str(Path(p).resolve().relative_to(DATA.resolve())).replace("\\", "/")
    except Exception:  # noqa: BLE001
        return ""


def _audio_ext(data: bytes) -> str:
    """按头几个字节猜格式：前端 <audio> 只认 mp3/wav/ogg，别的老实标出来。

    认不出来就标 .bin —— 页面上会显示"放不了"，总比给个点了没反应的播放器强。
    """
    head = data[:24]
    if head[:4] == b"RIFF":
        return ".wav"
    if head[:4] == b"OggS":
        return ".ogg"
    if b"SILK" in head:
        return ".silk"
    if head[:5] == b"#!AMR":
        return ".amr"
    if head[:3] == b"ID3" or (len(head) > 1 and head[0] == 0xFF
                              and (head[1] & 0xE0) == 0xE0):
        return ".mp3"
    return ".bin"


def _keep_voice(data: bytes) -> str:
    """语音也留一份，面板里能直接点开听。"""
    if not data:
        return ""
    ext = _audio_ext(data)
    name = "v_" + hashlib.sha1(data).hexdigest()[:12] + ext
    dest = CHAT_MEDIA / name
    try:
        if not dest.exists():
            CHAT_MEDIA.mkdir(parents=True, exist_ok=True)
            dest.write_bytes(data)
    except Exception as exc:  # noqa: BLE001
        log(f"[chat] 存聊天语音失败: {exc}")
        return ""
    return f"state/chat_media/{name}"


def remember_exchange(uid: int, user_text: str, reply: str,
                      uimg=None, bimg=None, voice=None) -> None:
    """只记事件流水，不往向量库塞对话（避免噪音）。

    顺带把这一轮的图片和语音路径记下来：面板聊天页要能看图、听语音，
    不然那里只剩一句"（发了一张图片）"。
    """
    box = _SENT_MEDIA.pop(int(uid), {}) if uid else {}
    # 语音按钮 / Alt×2 那一路（_PANEL_HIDDEN）不进面板聊天记录：
    # 她照样记得、照样有亲近度，只是面板的聊天页不该被这些「说完就散」的语音刷屏。
    if _PANEL_HIDDEN.get():
        return
    rec = {
        "ts": datetime.now().isoformat(timespec="seconds"),
        "user": user_text,
        "bot": reply,
    }
    if uimg:
        rec["uimg"] = list(uimg)
    bimgs = list(bimg or []) + list(box.get("img") or [])
    if bimgs:
        rec["bimg"] = bimgs
    if voice or box.get("voice"):
        rec["voice"] = voice or box.get("voice")
    try:
        with history_path(uid).open("a", encoding="utf-8") as f:
            f.write(json.dumps(rec, ensure_ascii=False) + "\n")
    except Exception:
        pass
    if reply and int(uid):
        scope = "group" if int(uid) < 0 else (
            "owner" if int(uid) == ENV["OWNER_QQ"] else "friend")
        log_chat(int(uid), reply, scope, str(abs(int(uid))),
                 "大肥鱼 Talk", direction="out")


def load_history(uid: int) -> None:
    """重启后把最近几轮捞回来，别一开口就失忆。"""
    p = history_path(uid)
    if not p.exists():
        return
    try:
        buf = history_for(uid)
        for ln in p.read_text("utf-8").splitlines()[-MAX_HIST_ROUNDS:]:
            d = json.loads(ln)
            if d.get("user"):
                buf.append({"role": "user", "content": d["user"]})
            if d.get("bot"):
                buf.append({"role": "assistant", "content": d["bot"]})
        log(f"[hist] {uid} 载入 {len(buf)//2} 轮历史")
    except Exception as exc:  # noqa: BLE001
        log(f"[hist] 载入失败: {exc}")


def search_history(query: str, uid: int, limit: int = 5) -> str:
    """在原始聊天记录里找。记忆库没捞到的旧事，靠这个翻。"""
    p = history_path(uid)
    if not p.exists():
        return "还没有聊天记录"
    q = re.sub(r"\s+", "", query or "")
    if not q:
        return "查询为空"
    grams = {q[i:i + 2] for i in range(len(q) - 1)} if len(q) > 1 else {q}
    scored = []
    for line in p.read_text("utf-8").splitlines():
        try:
            d = json.loads(line)
        except Exception:
            continue
        blob = (d.get("user", "") + d.get("bot", ""))
        hit = sum(1 for g in grams if g in blob) / len(grams)
        if hit >= 0.3:
            scored.append((hit, d))
    scored.sort(key=lambda x: x[0], reverse=True)
    if not scored:
        return "没找到相关的聊天记录"
    out = []
    for _score, d in scored[: max(1, min(int(limit or 5), 8))]:
        ts = (d.get("ts") or "")[:16].replace("T", " ")
        out.append(f"[{ts}] 主人：{d.get('user', '')}\n　　　　大肥鱼 Talk：{d.get('bot', '')}")
    return "\n".join(out)


async def extract_facts(user_text: str, who: str = "主人") -> list[tuple[str, float | None]]:
    """抽出值得记的事，每条带上模型给的重要度（拿不到就是 None，交给关键词估）。"""
    env = load_env()
    key = env.get("DEEPSEEK_API_KEY", "").strip()
    if not key:
        return []
    prompt = EXTRACT_SYSTEM.replace("{who}", who).replace("{user}", user_text)
    payload = {
        "model": env["DEEPSEEK_MODEL"],
        "messages": [{"role": "user", "content": prompt}],
        "temperature": 0.1,
        "max_tokens": 800,
    }
    headers = {"Authorization": f"Bearer {key}", "Content-Type": "application/json"}
    async with chatgpu.slot(env, timeout=120, reason="记事实", on_busy="pass"):
        async with httpx.AsyncClient(timeout=45) as client:
            resp = await client.post(
                env["DEEPSEEK_BASE_URL"].rstrip("/") + "/chat/completions",
                headers=headers, json=payload,
            )
            resp.raise_for_status()
            data = resp.json()
    _bump_ms(env.get("DEEPSEEK_BASE_URL", ""))
    log_usage("extract", data)
    raw = data["choices"][0]["message"]["content"].strip()

    raw = raw.strip("`")
    if raw.startswith("json"):
        raw = raw[4:]
    start, end = raw.find("["), raw.rfind("]")
    if start == -1 or end == -1:
        return []
    try:
        facts = json.loads(raw[start:end + 1])
    except Exception:
        return []
    out: list[tuple[str, float | None]] = []
    for f in facts:
        score: float | None = None
        if isinstance(f, dict):
            text = str(f.get("text") or f.get("fact") or f.get("content") or "").strip()
            try:
                score = float(f.get("importance"))
            except (TypeError, ValueError):
                score = None
            if score is not None:
                score = max(0.0, min(1.0, score))
        else:
            text = str(f).strip()
        if len(text) >= 6:
            out.append((text, score))
    return out[:5]


IMPORTANT_WORDS = ("生日", "喜欢", "不喜欢", "害怕", "梦想", "妈妈", "家人", "主人",
                   "工作", "考试", "生病", "住院", "去世", "结婚", "分手", "答应",
                   "承诺", "讨厌", "想要", "换了", "搬到", "辞职", "毕业", "志愿")
TRIVIAL_WORDS = ("今天", "吃了", "晚安", "早安", "天气", "下雨", "睡觉")
CHANGE_WORDS = ("换了", "现在", "不再", "改成", "以后", "开始", "搬到", "辞职",
                "分手", "毕业", "不去了", "改主意")
_NAME_CLAIM_RE = re.compile(
    r"^\s*([^，。！？\s]{1,10}?)的名字(?:是|叫|是叫)\s*([^，。！？\s]{1,20})")
_PRONOUN_SUBJECT_RE = re.compile(
    r"^\s*(他们|她们|他|她|对方)(?!妈|爹|爷|娘|奶奶|大爷)")
_LISTENER_OBJECT_RE = re.compile(
    r"(对|跟|和|与|向|给|为了)(说话对象|对方|这个人)")


def _name_claim(text: str) -> tuple[str, str] | None:
    m = _NAME_CLAIM_RE.match(text or "")
    return (m.group(1), m.group(2)) if m else None


def _clear_subject(text: str, who: str) -> str:
    """把句首的「他/她/对方」换成明确称呼，别让记忆脱离上下文就看不懂。"""
    who = (who or "").strip()
    if not who:
        return text
    text = _PRONOUN_SUBJECT_RE.sub(who, text, count=1)
    # 对话里的「对方」「说话对象」通常就是大肥鱼 Talk；模型偶尔还是会这么写。
    text = _LISTENER_OBJECT_RE.sub(lambda m: m.group(1) + "大肥鱼 Talk", text)
    text = text.replace("说话对象", "大肥鱼 Talk")
    return text


def guess_importance(fact: str, model_score: float | None = None) -> float:
    """给一条记忆估重要度（0~1）。

    两路合起来：
    1) 关键词 + 结构先估个底分（有没有敏感词、带不带数字、是不是习惯、多长）；
    2) 提取事实的那个模型已经看过上下文，也给了分（model_score）。
    两路按 45% / 55% 加权 —— 模型的上下文判断略占多，关键词兜住它抽风的时候
    （关键词明显是大事的，最终分不会低于 0.7）。
    """
    text = (fact or "").strip()
    # 后台测试里带出来的东西一律最低，别让测试话术混成"重要记忆"
    if is_test_message(text):
        return 0.05
    if any(w in text for w in IMPORTANT_WORDS):
        base = 0.82
    elif any(w in text for w in TRIVIAL_WORDS):
        base = 0.30
    else:
        base = 0.50
    if re.search(r"\d", text):
        base += 0.05
    if any(w in text for w in ("每天", "总是", "从来不", "习惯", "喜欢", "讨厌",
                               "害怕", "打算", "以后", "最近在", "坚持", "过敏",
                               "不能吃", "住在", "上班", "上学")):
        base += 0.08
    for _kind, (_dc, _df, words) in REL_EVENTS.items():
        if any(w in text for w in words):
            base += 0.06
            break
    if len(text) < 10:
        base -= 0.08
    elif 12 <= len(text) <= 60:
        base += 0.03
    base = max(0.2, min(0.95, base))
    if model_score is None:
        return round(base, 2)
    final = 0.55 * max(0.0, min(1.0, model_score)) + 0.45 * base
    # 关键词明摆着是大事（生日/生病/承诺）的，别让模型一句「0.3」把它埋了
    if base >= 0.8:
        final = max(final, 0.7)
    return round(max(0.15, min(0.98, final)), 2)


async def make_variants(text: str) -> list[str]:
    """把一句话换两种说法，用来多路检索。"""
    env = load_env()
    key = env.get("DEEPSEEK_API_KEY", "").strip()
    if not key:
        return []
    payload = {
        "model": env["DEEPSEEK_MODEL"],
        "messages": [{"role": "user", "content":
            "把下面这句话改写成两种不同的说法，用来检索记忆里相关的内容。"
            "只输出两行，每行一句，不要编号，不要解释。\n" + (text or "")[:200]}],
        "temperature": 0.5,
        "max_tokens": 80,
    }
    headers = {"Authorization": f"Bearer {key}", "Content-Type": "application/json"}
    try:
        async with chatgpu.slot(env, timeout=90, reason="改写检索问句", on_busy="pass"):
            async with httpx.AsyncClient(timeout=25) as client:
                resp = await client.post(
                    env["DEEPSEEK_BASE_URL"].rstrip("/") + "/chat/completions",
                    headers=headers, json=payload)
                resp.raise_for_status()
                out = resp.json()["choices"][0]["message"].get("content") or ""
    except Exception as exc:  # noqa: BLE001
        log(f"[recall] 改写失败: {exc}")
        return []
    lines = [ln.strip(" -•\t") for ln in out.splitlines() if ln.strip()]
    return [ln for ln in lines if 2 < len(ln) <= 100][:2]


async def expand_recall(text: str, scope: str = "", scope_id: str = "",
                        person_id: int = 0) -> list[dict]:
    """第一次没搜到像样的，就换两种说法再搜一遍。"""
    if not MEM_OK or not hasattr(mem, "memory_search_plus"):
        return []
    try:
        first = await _recall_async(text, scope, scope_id, person_id, 6)
    except Exception:  # noqa: BLE001
        return []
    if first.get("confident") and float(first.get("best_score") or 0) >= 0.45:
        return []
    extra: list[dict] = []
    for variant in await make_variants(text):
        try:
            r = await _recall_async(variant, scope, scope_id, person_id, 4)
            extra.extend(r.get("results", []))
        except Exception:  # noqa: BLE001
            continue
    if extra:
        log(f"[recall] 换说法补了 {len(extra)} 条")
    return extra


async def remember_image(uid: int, who: str, path: str, caption: str) -> None:
    """图会过期，但“那天他发了张什么样的图”值得记住。"""
    if not MEM_OK:
        return
    desc = await vision_text(
        path, "用一句中文说清这张图/表情包里画的是什么、什么情绪，30 字以内，不要客套话。", 80)
    if not desc:
        return
    use_memory_for(uid)
    try:
        mem.memory_add_episode(
            f"{who} 发来一张图：{desc}" + (f"（当时说：{caption[:40]}）" if caption else ""),
            datetime.now().astimezone().isoformat(timespec="seconds"),
            "图片记忆", f"{datetime.now():%Y-%m-%d}")
        log(f"[image] 记住图中内容: {desc[:40]}")
    except Exception as exc:  # noqa: BLE001
        log(f"[image] 记忆失败: {exc}")


# ---------------------------------------------------------------- 滚动摘要
# 上下文只放得下最近几十条历史，早的那些会被挤出去 —— 被挤掉的不是不重要，
# 只是没地方站。所以每聊十几轮，把最早的一段压成一段摘要，塞回系统提示里。
# 摘要不追求完整，只保"以后会用到"的：约定、承诺、情绪、正在聊的话题。

ROLLSUM_DIR = DATA / "state" / "rollsum"
ROLLSUM_KEEP_LINES = 16      # 压完之后还留在缓冲里的条数（8 轮）
ROLLSUM_TRIGGER_LINES = 32   # 缓冲到 16 轮就压一次
_rollsum_busy: set[int] = set()


def _rollsum_path(uid: int) -> Path:
    return ROLLSUM_DIR / f"{abs(int(uid))}.json"


def _rollsum_load(uid: int) -> dict:
    try:
        d = json.loads(_rollsum_path(uid).read_text("utf-8"))
        return {"summary": str(d.get("summary") or ""),
                "lines": [str(x) for x in (d.get("lines") or [])]}
    except Exception:  # noqa: BLE001
        return {"summary": "", "lines": []}


def _rollsum_save(uid: int, st: dict) -> None:
    try:
        ROLLSUM_DIR.mkdir(parents=True, exist_ok=True)
        _rollsum_path(uid).write_text(
            json.dumps({"summary": st.get("summary") or "",
                        "lines": (st.get("lines") or [])[-ROLLSUM_TRIGGER_LINES:]},
                       ensure_ascii=False), "utf-8")
    except Exception as exc:  # noqa: BLE001
        log(f"[rollsum] 存不下: {exc}")


def rollsum_text(uid: int) -> str:
    return _rollsum_load(uid).get("summary") or ""


async def rollsum_feed(uid: int, who: str, user_text: str, reply: str) -> None:
    """每轮结束把这一轮塞进缓冲；攒够了就压成摘要。"""
    uid = abs(int(uid))
    if len((user_text or "").strip()) < 4 or uid in _rollsum_busy:
        return
    st = _rollsum_load(uid)
    st["lines"].append(f"{who}：{user_text.strip()[:150]}")
    st["lines"].append(f"我：{(reply or '').strip()[:150]}")
    if len(st["lines"]) < ROLLSUM_TRIGGER_LINES:
        _rollsum_save(uid, st)
        return

    _rollsum_busy.add(uid)
    try:
        old = st.get("summary") or ""
        chunk = st["lines"][:-ROLLSUM_KEEP_LINES]
        prompt = (
            "把下面这段聊天记录，和已有的一段旧摘要，合并成一段新的摘要。\n"
            "要求：\n"
            "1. 180 字以内，一段话，不要分点、不要编号、不要引号；\n"
            "2. 只保留以后还用得上的：约定和承诺、正在聊的话题、他明确说过的事、"
            "当时的情绪和气氛；\n"
            "3. 寒暄、重复、已经说完的小事都丢掉；\n"
            "4. 用第三人称写，别用「你」；\n"
            "5. 只输出摘要本身。\n\n"
            f"【旧摘要】{old or '（还没有）'}\n\n"
            "【要并进来的这段】\n" + "\n".join(chunk)[-1800:]
        )
        new = (await llm_text(prompt, max_tokens=300, temperature=0.3)).strip()
        if new:
            st["summary"] = new[:400]
            st["lines"] = st["lines"][-ROLLSUM_KEEP_LINES:]
            _rollsum_save(uid, st)
            log(f"[rollsum] 摘要更新（{len(chunk)} 行压成 {len(new)} 字）")
    except Exception as exc:  # noqa: BLE001
        log(f"[rollsum] 压缩失败: {exc}")
    finally:
        _rollsum_busy.discard(uid)


async def index_episode(uid: int, who: str, user_text: str, reply: str,
                        person_id: int = 0, scope: str = "owner",
                        scope_id: str = "") -> None:
    """把这一轮的原文存进原文索引，以后细节能翻回来。"""
    if not MEM_OK:
        return
    if len(user_text) < 4 or user_text.startswith("（"):
        return
    use_memory_for(uid)
    try:
        mem.memory_add_episode(
            f"{who}：{user_text}\n大肥鱼 Talk：{reply}",
            datetime.now().astimezone().isoformat(timespec="seconds"),
            "QQ 对话", f"{datetime.now():%Y-%m-%d}",
            person_id=person_id or None, scope=scope, scope_id=scope_id,
        )
    except Exception as exc:  # noqa: BLE001
        log(f"[episode] 写入失败: {exc}")


async def auto_remember(user_text: str, uid: int, profile: dict,
                        person_id: int = 0, scope: str = "owner",
                        scope_id: str = "") -> None:
    if not MEM_OK:
        return
    # 后台测试的句子不进记忆 —— 连提取都不做，省一次模型调用
    if is_test_message(user_text):
        return
    use_memory_for(uid)
    who = (profile.get("name") or "主人").strip()
    try:
        facts = await extract_facts(user_text, who)
    except Exception as exc:  # noqa: BLE001
        log(f"[mem] 提取失败: {exc}")
        return
    emotion = mind.get_mood(uid).get("mood", "")
    for fact, model_score in facts:
        fact = _clear_subject(fact, who)
        try:
            probe = mem.memory_search(
                fact, 3, context_scope=scope, context_scope_id=scope_id)
            best = probe.get("best_vector_score", 0)
            top = (probe.get("results") or [{}])[0]
            same_scope = ((top.get("scope") or "legacy") == scope
                          and str(top.get("scope_id") or "") == str(scope_id))
            new_name = _name_claim(fact)
            old_name = _name_claim(top.get("text") or "")
            if (same_scope and new_name and old_name
                    and new_name[0] == old_name[0] and new_name[1] != old_name[1]
                    and not any(w in fact for w in ("改名", "现在叫", "以后叫"))):
                log(f"[mem] 名字冲突，先不记: {fact[:50]} / 已有 {top.get('text', '')[:40]}")
                continue
            # 同一件事说法变了：更新旧记忆，而不是两条并存；只在本作用域里改
            if (same_scope and 0.80 <= best < 0.95
                    and any(w in fact for w in CHANGE_WORDS) and top.get("id")):
                mem.memory_update(int(top["id"]), text=fact)
                log(f"[mem] 更新 #{top['id']}: {fact[:50]}")
                continue
            if same_scope and best >= 0.85:
                log(f"[mem] skip 已有相似: {fact[:50]}")
                continue
            r = mem.memory_add(fact, "自动提取", f"{who} {datetime.now():%Y-%m-%d}",
                               importance=guess_importance(fact, model_score),
                               emotion=emotion,
                               person_id=person_id or None, scope=scope,
                               scope_id=scope_id, confidence=0.8)
            log(f"[mem:{who}] {r.get('action')} #{r.get('id')}: "
                f"imp={guess_importance(fact, model_score)} {fact[:40]}")
        except Exception as exc:  # noqa: BLE001
            log(f"[mem] 写入失败: {exc}")


# ---------------------------------------------------------------- 收件队列
# 一个人一条队列，排着回；连发几条会合并成一次，像人一样先看完再说话。

_INBOX: dict[int, asyncio.Queue] = {}
_WORKERS: dict[int, asyncio.Task] = {}

def _num_env(env: dict, key: str, default: float) -> float:
    try:
        return float(env.get(key) or default)
    except (TypeError, ValueError):
        return default


# ---------------------------------------------------------------- 亲近度 / 熟悉度
#
# 百分制，100 封顶；老数据（0~1）在 server.py 里自动乘 100。
# 日常聊天加得很慢，越往上越慢（边际递减），真正拉近距离靠的是特殊事件：
# 生日、生病、掏心窝子、吵架又和好 —— 这些一次顶好几百句「在吗」。
# 规则写进了《使用教程》，改这里的数字记得同步文档。

REL_EVENTS: dict[str, tuple[float, float, tuple[str, ...]]] = {
    # kind: (亲近度, 熟悉度, 关键词)
    "生日": (1.6, 1.2, ("生日", "生日快乐", "蛋糕", "蛋糕店")),
    "礼物": (1.0, 0.6, ("礼物", "送你", "给你买", "给你带")),
    "生病": (1.2, 0.7, ("生病", "发烧", "感冒", "住院", "不舒服", "疼得", "吃药")),
    "掏心窝": (1.1, 0.8, ("难过", "委屈", "压力", "想哭", "失眠", "睡不着",
                          "害怕", "没人懂", "只有你", "心里话")),
    "夸她": (0.7, 0.4, ("喜欢你", "爱你", "想你", "最好了", "真棒", "谢谢你",
                        "离不开你", "可爱")),
    "吵架": (-1.6, 0.5, ("滚", "烦人", "讨厌你", "别理我", "生气", "不想说话")),
    "和好": (1.4, 0.6, ("对不起", "我错了", "原谅", "和好", "别生气")),
    "承诺": (0.9, 0.6, ("答应你", "保证", "一定", "说好了", "发誓", "会一直")),
}

REL_LEVELS = (
    (0, "陌生"), (20, "眼熟"), (40, "熟人"),
    (60, "亲近"), (80, "交心"), (95, "离不开"),
)

_REL_DAY_FILE = DATA / "state" / "relation_day.json"
_REL_DAY: dict = {}
_REL_EVENT_CAP = 6            # 一天最多吃 6 次事件加成，免得刷关键词


def rel_pct(value, default: float = 0.0) -> float:
    """老数据 0~1 自动换成 0~100。面板和提示词都走这里。"""
    try:
        v = float(value)
    except (TypeError, ValueError):
        return float(default)
    if v <= 1.0:
        v *= 100.0
    return max(0.0, min(100.0, v))


def rel_level(value) -> str:
    v = rel_pct(value)
    name = REL_LEVELS[0][1]
    for floor, label in REL_LEVELS:
        if v >= floor:
            name = label
    return name


def _rel_day_state() -> dict:
    global _REL_DAY
    if _REL_DAY:
        return _REL_DAY
    try:
        d = json.loads(_REL_DAY_FILE.read_text("utf-8"))
        _REL_DAY = d if isinstance(d, dict) else {}
    except Exception:  # noqa: BLE001
        _REL_DAY = {}
    return _REL_DAY


def _rel_day_bucket(uid: int) -> dict:
    st = _rel_day_state()
    key = str(uid)
    today = datetime.now().strftime("%Y-%m-%d")
    rec = st.get(key)
    if not isinstance(rec, dict) or rec.get("day") != today:
        rec = {"day": today, "first": False, "night": False, "events": 0}
        st[key] = rec
    return rec


def _rel_day_save() -> None:
    try:
        _REL_DAY_FILE.parent.mkdir(parents=True, exist_ok=True)
        tmp = _REL_DAY_FILE.with_suffix(".tmp")
        tmp.write_text(json.dumps(_REL_DAY, ensure_ascii=False), "utf-8")
        tmp.replace(_REL_DAY_FILE)
    except Exception as exc:  # noqa: BLE001
        log(f"[rel] 关系日状态存不下: {exc}")


def relation_bump(uid: int, scope: str = "private", text: str = "",
                  voice: bool = False, media: bool = False,
                  replied: bool = False) -> None:
    """这条消息让她跟这个人的关系涨多少。

    日常 + 每日第一句 + 深夜 + 语音 + 图片文件 + 特殊事件，一次算清再写库，
    省得一条消息里连着开好几次数据库。
    """
    if not MEM_OK:
        return
    if is_test_message(text):
        return          # 后台测试不加亲近度，不然试功能能把关系刷满
    try:
        uid = int(uid)
    except (TypeError, ValueError):
        return
    fam = 0.0
    clo = 0.0
    owner = str(uid) == str(ENV.get("OWNER_QQ") or "")
    # 日常：主人一句 0.03，朋友一句 0.008，群友一句 0.002
    fam += 0.03 if owner else (0.008 if scope == "private" else 0.002)

    rec = _rel_day_bucket(uid)
    changed = False
    if not rec.get("first"):
        rec["first"] = True
        fam += 0.25
        clo += 0.10
        changed = True
    hour = datetime.now().hour
    if hour < 5 and not rec.get("night"):
        rec["night"] = True
        clo += 0.15
        changed = True
    if voice:
        clo += 0.15
        fam += 0.10
    if media:
        fam += 0.15
    if replied:
        clo += 0.20

    low = (text or "")[:400]
    if low and int(rec.get("events") or 0) < _REL_EVENT_CAP:
        for kind, (dc, df, words) in REL_EVENTS.items():
            if any(w in low for w in words):
                clo += dc
                fam += df
                rec["events"] = int(rec.get("events") or 0) + 1
                changed = True
                log(f"[rel] {uid} 特殊事件：{kind} 亲近{dc:+} 熟悉{df:+}")
                break
    if changed:
        _rel_day_save()
    if not (fam or clo):
        return
    mem.person_relationship_update(uid, familiarity_delta=fam, closeness_delta=clo)


# 他连发几句时的合并窗口：停手几秒算说完 / 最多等几秒。.env 里可以改，改完重启生效
_INBOX_ENV = load_env()
INBOX_QUIET_SEC = max(0.0, _num_env(_INBOX_ENV, "MERGE_QUIET_SEC", 3.0))
INBOX_MAX_WAIT_SEC = max(INBOX_QUIET_SEC,
                         _num_env(_INBOX_ENV, "MERGE_MAX_WAIT_SEC", 6.0))


def _merge_raw(first: dict, more: list[dict]) -> dict:
    """把连着的几条文字合并成一条（只合纯文字的，带图带链接的各自处理）。"""
    merged = dict(first)
    texts = [extract_text(first.get("message") or "").strip()]
    for raw in more:
        texts.append(extract_text(raw.get("message") or "").strip())
    texts = [t for t in texts if t]
    merged["message"] = "\n".join(texts)
    merged["raw_message"] = merged["message"]
    merged["_merged_parts"] = texts      # 合并前的原文，聊天记录要一条条记
    merged["time"] = more[-1].get("time") or first.get("time")
    return merged


def _is_plain_text(raw: dict) -> bool:
    msg = raw.get("message")
    if not isinstance(msg, list):
        return bool(extract_text(msg))
    if extract_links(msg) or extract_images(msg):
        return False
    return bool(extract_text(msg).strip())


async def _inbox_worker(uid: int) -> None:
    q = _INBOX[uid]
    while True:
        raw = await q.get()
        extra: list[dict] = []
        try:
            # 他常常一句没说完就补一句：要等「静默」才算说完，不能一拿到就开口。
            # 每来一条新的就把窗口往后推 QUIET 秒，但总时长不超过 MAX_WAIT 秒
            # （一直补就一直不回也不行）。
            start = last = time.monotonic()
            while True:
                now = time.monotonic()
                wait = min(INBOX_QUIET_SEC - (now - last),
                           INBOX_MAX_WAIT_SEC - (now - start))
                if wait <= 0:
                    break
                try:
                    nxt = await asyncio.wait_for(q.get(), timeout=wait)
                except asyncio.TimeoutError:
                    break
                extra.append(nxt)
                if not _is_plain_text(nxt):
                    break      # 图 / 链接 / 表情包不参与合并，早点处理
                last = time.monotonic()
            if extra and _is_plain_text(raw) and all(_is_plain_text(r) for r in extra):
                raw = _merge_raw(raw, extra)
                log(f"[queue] 合并 {1 + len(extra)} 条，等他说完 {time.monotonic() - start:.1f}s")
            elif extra:
                for r in extra:
                    q.put_nowait(r)   # 不是纯文字就放回去，按顺序处理
            await handle_event(raw)
        except Exception as exc:  # noqa: BLE001
            log(f"[queue] {uid} 处理失败: {exc}")
        finally:
            q.task_done()


_WARM_AT: float = 0.0      # 上次让本地模型进显存的时间（全局节流）


def _warm_sync(env: dict) -> str:
    """线程里跑：没装就拉进显存，已经装着就什么都不做。"""
    try:
        import gpusched
        st = gpusched.status()
        # 正有别的模型占着 GPU（画图、识图）就别去抢显存，等真回话时调度器会自己安排
        if st.get("busy") and st.get("model") and st.get("model") != "chat":
            return "skip"
    except Exception:  # noqa: BLE001
        pass
    if chatgpu.loaded(env):
        return "already"
    return "ok" if chatgpu.load(env) else "fail"


async def _warm_local() -> None:
    """本地模型：他一开口就把模型往显存里装。

    反正收件队列还要等 3 秒静默，这 3 秒正好用来加载（首次 10~20 秒），
    省得等他这一轮真要回的时候才现装，前面那十几秒全在干等。
    """
    global _WARM_AT
    try:
        env = load_env()
    except Exception:  # noqa: BLE001
        return
    if not chatgpu.is_local(env):
        return
    now = time.time()
    if now - _WARM_AT < 60:          # 一分钟内只试一次，别每条消息都戳一遍
        return
    _WARM_AT = now
    try:
        res = await asyncio.to_thread(_warm_sync, env)
    except Exception as exc:  # noqa: BLE001
        log(f"[warm] 预热失败：{exc}")
        return
    if res == "ok":
        log("[warm] 本地模型已进显存")
    elif res == "fail":
        log("[warm] 本地模型没拉动（显存不够或服务没起）")


def enqueue_message(raw: dict) -> None:
    uid = int(raw.get("user_id") or 0)
    q = _INBOX.get(uid)
    if q is None:
        q = _INBOX[uid] = asyncio.Queue()
        _WORKERS[uid] = asyncio.create_task(_inbox_worker(uid))
    q.put_nowait(raw)
    # 一有人说话就开始预热，和下面那 3 秒等待并行
    try:
        asyncio.create_task(_warm_local())
    except RuntimeError:
        pass


# ---------------------------------------------------------------- 主循环

async def handle_event(raw: dict) -> None:
    if raw.get("post_type") != "message":
        return
    if raw.get("message_type") != "private":
        return
    uid = int(raw.get("user_id") or 0)
    if uid == ENV["BOT_QQ"]:
        return
    _touch_activity()

    profile = user_mod.get_user(uid)
    if not user_mod.allowed(profile):
        log(f"[skip] 不在名单或已关闭: {uid}")
        return
    person_id = 0
    if MEM_OK:
        try:
            person_id = mem.person_upsert(
                uid, profile.get("name", ""), profile.get("relation", ""),
                trust=0 if uid == ENV["OWNER_QQ"] else 1,
                note=profile.get("note", ""), authoritative=True,
            )
        except Exception as exc:  # noqa: BLE001
            log(f"[person] 更新失败: {exc}")

    message = raw.get("message") or raw.get("raw_message") or ""
    text = extract_text(message).strip()
    links = extract_links(message)
    image_items = extract_image_items(message)
    images = [x["url"] for x in image_items]
    faces = extract_faces(message)
    voices = extract_voice(message)
    if not text and not links and not images and not voices and not faces:
        return

    voice_note = ""
    if voices and not text:
        heard = await transcribe_voice(voices[0])
        if heard:
            text = heard
            voice_note = "（他是用语音说的，你听到的就是这句）"
        else:
            text = "（他发了一条语音，你没听清）"
    if not text:
        if image_items:
            names = [x["name"] for x in image_items if x["name"]]
            if all(x["sticker"] for x in image_items):
                text = "（发了个表情包" + (f"：{names[0]}" if names else "") + "）"
            else:
                text = "（发了一张图片）"
        elif faces:
            text = "（发了个QQ表情：" + "、".join(faces[:3]) + "）"
        elif links:
            text = "（分享了一个链接）"

    scope = "owner" if uid == ENV["OWNER_QQ"] else "friend"
    log_chat(uid, text, scope, str(uid),
             (profile.get("name") or str(uid)), person_id=person_id,
             message_id=str(raw.get("message_id") or ""))
    # 合并进来的后几句没走上面这条路，补记一下，不然面板聊天记录会缺行
    for _part in (raw.get("_merged_parts") or [])[1:]:
        log_chat(uid, _part, scope, str(uid), (profile.get("name") or str(uid)),
                 person_id=person_id, message_id="")

    if uid == ENV["OWNER_QQ"]:
        # 「行 / 不行」也可能是在回答"能不能给谁画表情包"
        if await _draw_consent(0, text):
            return
        m = re.match(r"^(同意|拒绝)\s*(\d{5,12})?$", text)
        if m:
            result = await handle_friend_decision(m.group(1), m.group(2) or "")
            await send_private(uid, result)
            return

    if uid not in HISTORIES:
        load_history(uid)   # 重启后朋友也要接得上刚才的话
    use_memory_for(uid)
    who = (profile.get("name") or str(uid)).strip()
    mind.touch_relation(uid)
    mind.sense_mood(uid, text)
    pref_hit = mind.maybe_preference(uid, text)
    if pref_hit:
        log(f"[pref] 记住他的要求：{pref_hit[:40]}")

    shared = ""
    if links:
        chunks = []
        for u in links[:2]:
            content = await web_tools.fetch_page(u, 1500)
            if content.startswith(("打开失败", "这个页面有反爬", "这个链接不是网页", "链接无效")):
                chunks.append(f"链接：{u}\n（打不开：{content}）")
            else:
                chunks.append(f"链接：{u}\n内容：{content[:1200]}")
        shared = "\n\n".join(chunks)
        log(f"[link] {who} 分享了 {links[0]}")

    note = voice_note
    saved_files: list[str] = []
    sticker_files: list[str] = []
    face_moods: dict[str, str] = {}
    face_descs: dict[str, str] = {}

    # QQ 发来的文件：图当图看，文本/文档读内容塞进 shared，其它只报个名字
    file_note = ""
    for finfo in extract_files(raw.get("message") or ""):
        try:
            got = await cache_file(finfo)
        except Exception as exc:  # noqa: BLE001
            log(f"[file] {finfo.get('name')} 没下下来: {exc}")
            file_note += f"\n\n（{who} 发来一个文件「{finfo.get('name')}」，但我没下下来）"
            continue
        try:
            kind, body_txt = fileread.read_file(got, limit=6000)
        except Exception as exc:  # noqa: BLE001
            kind, body_txt = "other", ""
            log(f"[file] {finfo.get('name')} 读不动: {exc}")
        if kind == "image":
            saved_files.append(got)
        elif kind == "audio":
            file_note += (f"\n\n（{who} 发来一段语音文件「{finfo.get('name')}」，"
                          "我这边放不出来，就当他发了句话，接住情绪就行）")
        elif body_txt:
            file_note += (f"\n\n（{who} 发来一个文件「{finfo.get('name')}」，"
                          f"内容如下：\n{body_txt}\n）")
        else:
            file_note += (f"\n\n（{who} 发来一个文件「{finfo.get('name')}」，"
                          f"{fileread.describe(got)}，里面没抽出文字，只能看到文件名）")
        log(f"[file] {who} 发来 {finfo.get('name')} -> {got}（{kind}）")
    if file_note:
        shared = (shared + file_note).strip()

    # 关系变化等语音/图片都判完了再算一次，一条消息只写一次库
    try:
        relation_bump(uid, "private", text=text, voice=bool(voice_note),
                      media=bool(saved_files))
    except Exception as exc:  # noqa: BLE001
        log(f"[person] 关系状态更新失败: {exc}")

    # 面板喊她看屏幕：截图是本地临时文件，不走 QQ 那条 url 下载
    look_images = raw.get("_look_images") or []
    for _p in look_images:
        try:
            if Path(_p).is_file():
                saved_files.append(_p)
        except Exception:  # noqa: BLE001
            pass
    if saved_files and look_images:
        note = (note + "\n（这张图是他让你看的电脑屏幕截图。直接说清你看到了什么："
                       "什么程序、他在做什么、屏幕上关键的文字。"
                       "这一轮必须开口说话，别沉默、别只回表情；也别编没看见的东西。）").strip()

    if image_items:
        for item in image_items[:ctx_policy()["max_images"]]:
            got = await save_face(item["url"]) if item["sticker"] else await cache_image(item["url"])
            if Path(got).exists():
                saved_files.append(got)
                if item["sticker"]:
                    sticker_files.append(got)
                else:
                    # 他发来的照片自动进「我们的相册」，面板相册里能翻到
                    try:
                        mind.keep_in_album(Path(got), f"{who}发来的照片",
                                           scope="private",
                                           uid=int(uid) if scope != "group" else 0,
                                           gid=abs(int(uid)) if scope == "group" else 0,
                                           who=who, kind="sent")
                    except Exception as exc:  # noqa: BLE001
                        log(f"[album] 存相册失败: {exc}")
        # 这一轮就有图了，先记下来：他紧接着说「存相册」时能找到
        if saved_files:
            _LAST_IMAGES[int(uid)] = list(saved_files)
        if not saved_files:
            note = f"（{who} 发来一张图片，但没拿到内容，别装作看懂了。）"
        else:
            note = (note + "\n（他发来的图/表情包你看到了，但别描述画面里有什么、别复述文字；"
                          "像真人一样接住它的情绪或意思。只有他明确问「图里是什么」才回答。）").strip()

    if len(raw.get("_merged_parts") or []) > 1:
        note = (note + "\n（他是把一句话分几次发过来的，连起来当一个意思看，别分成几回回。）").strip()

    log(f"[recv] {who}({uid}): {text[:120]}")
    # 画一张图可能要一两分钟，这个窗口要盖得住，不然补消息会插进来另说一套
    _BUSY_UNTIL[int(uid)] = time.time() + 240
    sticker_before = _STICKER_AT.get(int(uid), 0)
    t0 = time.perf_counter()
    try:
        reply = await ask_llm(
            text, profile, uid, shared, note, saved_files,
            scope=scope, scope_id=str(uid), person_id=person_id,
        )
    except Exception as exc:  # noqa: BLE001
        log(f"[error] 模型调用失败: {exc}")
        reply = "我这边出了点问题，等一下再说。"

    reply = strip_silence(reply)
    if uid != ENV["OWNER_QQ"]:
        asyncio.create_task(notify_outbox_reply(uid, who, text, reply))

    mark_seen(uid, float(raw.get("time") or time.time()))
    if not reply:
        # 只发了个表情包（或者她选择不接）：这轮也算完了，
        # 别让补消息机制以为她还在回，干等四分钟
        _BUSY_UNTIL[int(uid)] = 0
        _LAST_TALK[int(uid)] = text[:300]
        log(f"[skip] {who}({uid}) 这条没接：{text[:80]}")
        buf = history_for(uid)
        buf.append({"role": "user", "content": text})
        remember_exchange(uid, text, "", uimg=_keep_chat_media(saved_files))
        if saved_files:
            _LAST_IMAGES[int(uid)] = list(saved_files)
            if not is_test_message(text):
                asyncio.create_task(remember_image(uid, who, saved_files[0], text))
        if sticker_files:
            asyncio.create_task(file_faces(
                sticker_files, f"{who}：{text}", face_moods, face_descs))
        return

    chars, sentences = mind.reply_budget(uid)
    reply = shorten(reply, chars, sentences)
    ok = await send_like_human(uid, reply)
    cost = time.perf_counter() - t0
    log(f"[send] {'ok' if ok else 'fail'} {cost:.1f}s: {reply[:120]}")
    # 这一轮答完了，补消息机制可以正常接手后面漏掉的
    _BUSY_UNTIL[int(uid)] = 0
    _LAST_TALK[int(uid)] = ((text or "") + " " + (reply or ""))[:300]
    asyncio.create_task(maybe_auto_sticker(uid, text, reply, sticker_before))

    test_msg = is_test_message(text)
    if not test_msg:
        mind.maybe_new_thread(uid, text)
    if saved_files:
        _LAST_IMAGES[int(uid)] = list(saved_files)
        if not test_msg:
            asyncio.create_task(remember_image(uid, who, saved_files[0], text))

    buf = history_for(uid)
    buf.append({"role": "user", "content": text})
    buf.append({"role": "assistant", "content": reply})
    remember_exchange(uid, text, reply, uimg=_keep_chat_media(saved_files))
    scope = "owner" if uid == ENV["OWNER_QQ"] else "friend"
    if not test_msg:
        asyncio.create_task(auto_remember(text, uid, profile, person_id, scope, str(uid)))
        asyncio.create_task(index_episode(uid, who, text, reply, person_id, scope, str(uid)))
        asyncio.create_task(rollsum_feed(uid, who, text, reply))
    if sticker_files:
        asyncio.create_task(file_faces(
            sticker_files, f"{who}：{text}\n我：{reply}", face_moods, face_descs))

    if shared and not test_msg:
        try:
            src = links[0] if links else ""
            append_reading(f"{who} 分享的链接", reply, src)
            if MEM_OK:
                mem.memory_add(
                    f"{who} 分享给我一个链接，我看完觉得：{reply[:150]}",
                    "分享", f"{who} {datetime.now():%Y-%m-%d}",
                    person_id=person_id or None, scope=scope, scope_id=str(uid),
                )
        except Exception as exc:  # noqa: BLE001
            log(f"[link] 记录失败: {exc}")


# ---------------------------------------------------------------- 掉线补消息
# 她没在线的那段时间，消息其实已经进了 QQ 本地库（NapCat 能读）。
# 所以上线后翻一遍最近记录，把「他最后连着说、我还没回」的那串捡回来。

SEEN_PATH = DATA / "seen.json"
CATCHUP_WINDOW_SEC = 24 * 3600   # 晚上关机、第二天开机也接得上
_OFFLINE_SINCE = 0.0             # 这次真正掉线/休眠的起点
_ONLINE_AT = 0.0                 # 这次重新上线的时刻（补消息的上界）
_BUSY_UNTIL: dict[int, float] = {}   # 正在实时回的那个人，别让补消息插一脚


def load_seen() -> dict[str, float]:
    try:
        data = json.loads(SEEN_PATH.read_text("utf-8"))
        if isinstance(data, dict):
            return {str(k): float(v) for k, v in data.items()}
    except Exception:  # noqa: BLE001
        pass
    return {}


def save_seen(data: dict[str, float]) -> None:
    try:
        SEEN_PATH.write_text(json.dumps(data, ensure_ascii=False, indent=2), "utf-8")
    except Exception as exc:  # noqa: BLE001
        log(f"[seen] 写入失败: {exc}")


def mark_seen(uid: int, ts: float) -> None:
    data = load_seen()
    key = str(int(uid))
    if float(ts) <= data.get(key, 0):
        return
    data[key] = float(ts)
    save_seen(data)


async def fetch_recent(uid: int, count: int = 40) -> list[dict]:
    """取最近 N 条好友消息（离线补历史用）。

    NapCat 9.9.x 起，get_friend_msg_history 要带上 message_id / message_seq 才认，
    只给 user_id + count 会回一句「消息undefined不存在」—— 2.3.7 的日志里那些
    `[catchup] 2441508200 取历史失败: 消息undefined不存在` 就是它。
    老版本不认这两个字段，所以先按新的问一遍，不成再退回老写法，两种装法都能补齐。
    """
    uid, n = int(uid), int(count)
    last = ""
    for args in ({"user_id": uid, "message_id": 0, "message_seq": 0, "count": n},
                 {"user_id": uid, "count": n}):
        try:
            res = await onebot_post("get_friend_msg_history", args)
        except Exception as exc:  # noqa: BLE001
            last = f"{type(exc).__name__}: {exc}"
            continue
        if res.get("retcode") == 0:
            msgs = (res.get("data") or {}).get("messages") or []
            return msgs if isinstance(msgs, list) else []
        last = str(res.get("message") or res.get("wording") or "取历史失败")
        log(f"[catchup] {uid} 换一种参数再试（{last}）")
    raise RuntimeError(last or "取历史失败")


def pending_tail(msgs: list[dict], uid: int, since: float) -> list[dict]:
    """记录末尾连着的那串对方消息——也就是她还没回过的。"""
    tail: list[dict] = []
    for m in reversed(msgs):
        if m.get("post_type") == "message" and int(m.get("user_id") or 0) == int(uid):
            tail.append(m)
            continue
        break
    tail.reverse()
    out = []
    for m in tail:
        if float(m.get("time") or 0) <= since:
            continue
        raw_msg = m.get("message") or ""
        if (not extract_text(raw_msg).strip() and not extract_images(raw_msg)
                and not extract_files(raw_msg)):
            continue
        out.append(m)
    return out


async def catch_up(uid: int) -> int:
    profile = user_mod.get_user(uid)
    if not profile:
        return 0
    if time.time() < _BUSY_UNTIL.get(int(uid), 0):
        return 0
    try:
        cap = selfconf.num("catchup_max")
        msgs = await fetch_recent(uid, 100 if cap <= 0 else max(40, cap))
    except Exception as exc:  # noqa: BLE001
        log(f"[catchup] {uid} 取历史失败: {exc}")
        return 0
    if not msgs:
        return 0

    now = time.time()
    baseline = load_seen().get(str(int(uid)), 0.0)
    since = max(baseline, now - CATCHUP_WINDOW_SEC)
    if _OFFLINE_SINCE > 0:
        since = max(since, _OFFLINE_SINCE)
    pending = pending_tail(msgs, uid, since)
    if _ONLINE_AT > 0:
        pending = [m for m in pending
                   if float(m.get("time") or 0) <= _ONLINE_AT]
    if not pending:
        return 0

    who = (profile.get("name") or str(uid)).strip()
    lines = []
    kept_faces = 0
    face_paths: list[str] = []
    for m in pending:
        t = datetime.fromtimestamp(float(m.get("time") or now))
        txt = extract_text(m.get("message") or "").strip()
        if not txt:
            items = extract_image_items(m.get("message") or "")
            stickers = [x for x in items if x["sticker"]]
            if stickers:
                got = await save_face(stickers[0]["url"])
                if Path(got).exists():
                    kept_faces += 1
                    face_paths.append(got)
            txt = "（发了一张表情包）" if stickers else ("（发了一张图片）" if items else "")
        lines.append(f"[{t:%H:%M}] {who}：{txt}")

    user_text = (
        "（你刚才没在线，这些是那段时间发来的，你现在才看到。"
        "接着往下说就行，别问「你刚才说什么」，也别解释为什么没及时回。）\n"
        "先按意思分组：几句话说同一件事的，合并成一个意思再回，不要一条一条复读；"
        "有几个不同意思，就分别回复几个意思，一个意思可以回一条也可以回几条。"
        "信息多的时候可以写长一点。\n"
        + "\n".join(lines)
        + f"\n（现在 {datetime.now():%H:%M}）"
    )
    if kept_faces:
        user_text += "\n（他发的表情包你已经收下来了；接住情绪就行，不要描述画面。）"

    use_memory_for(uid)
    # 拉完消息、真要开口之前再确认一次：主流程可能正在回他这件事。
    # 否则两边各说一套——一边如实说没画成，一边嘴硬「喏，你看看像不像」。
    if time.time() < _BUSY_UNTIL.get(int(uid), 0):
        log("[catchup] 他正在被实时回复，这次不插嘴")
        return 0
    try:
        reply = await ask_llm(user_text, profile, uid)
    except Exception as exc:  # noqa: BLE001
        log(f"[catchup] 模型失败: {exc}")
        return 0

    await asyncio.sleep(random.uniform(1.2, 2.8))
    ok = await send_like_human(uid, reply)

    newest = max(float(m.get("time") or 0) for m in pending)
    mark_seen(uid, newest)

    buf = history_for(uid)
    joined = []
    for m in pending:
        t_txt = extract_text(m.get("message") or "").strip()
        if not t_txt:
            items = extract_image_items(m.get("message") or "")
            t_txt = ("（发了一张表情包）" if any(x["sticker"] for x in items)
                     else "（发了一张图片）" if items else "（发了一条消息）")
        joined.append(t_txt)
        buf.append({"role": "user", "content": t_txt})
    buf.append({"role": "assistant", "content": reply})
    remember_exchange(uid, "\n".join(joined), reply)
    if face_paths:
        asyncio.create_task(file_faces(
            face_paths, f"{who}：{user_text}\n我：{reply}"))

    log(f"[catchup] {who} 补了 {len(pending)} 条 -> {'ok' if ok else 'fail'}: {reply[:80]}")
    return len(pending)


_catchup_running = False


async def catch_up_all() -> None:
    """上线后补消息：只补「真正掉线/休眠到这次上线」之间的消息。"""
    global _catchup_running, _OFFLINE_SINCE
    if _catchup_running:
        return
    _catchup_running = True
    log("[catchup] 上线检查有没有漏掉的消息")
    try:
        uids = [int(ENV["OWNER_QQ"])]
        for k in user_mod.load_users():
            if str(k).isdigit() and int(k) not in uids:
                uids.append(int(k))
        for i in range(5):
            await asyncio.sleep(8 if i == 0 else 25)
            total = 0
            for uid in uids:
                try:
                    total += await catch_up(uid)
                except Exception as exc:  # noqa: BLE001
                    log(f"[catchup] {uid} 出错: {exc}")
            if total:
                break
    finally:
        _catchup_running = False
        _OFFLINE_SINCE = 0.0


async def heartbeat() -> None:
    global _OFFLINE_SINCE, _ONLINE_AT
    last = time.time()
    while True:
        try:
            HB_PATH.write_text(str(time.time()), encoding="utf-8")
        except Exception:
            pass
        now = time.time()
        # 睡眠/休眠唤醒后时间会突然跳一段，当作一次上线处理
        if now - last > 120:
            log(f"[wake] 检测到休眠 {int(now - last)} 秒，补一次消息")
            _OFFLINE_SINCE = last
            _ONLINE_AT = now
            asyncio.create_task(catch_up_all())
        last = now
        await asyncio.sleep(5)


def _load_proactive_state() -> dict:
    if PROACTIVE_STATE.exists():
        try:
            d = json.loads(PROACTIVE_STATE.read_text("utf-8"))
            if isinstance(d, dict):
                return d
        except Exception:
            pass
    return {}


def _save_proactive_state(state: dict) -> None:
    try:
        PROACTIVE_STATE.write_text(json.dumps(state, ensure_ascii=False), "utf-8")
    except Exception:
        pass


def last_user_msg_age_minutes(uid: int | None = None) -> float:
    p = history_path(int(uid) if uid else ENV["OWNER_QQ"])
    if not p.exists():
        return 9999.0
    try:
        last = p.read_text("utf-8").splitlines()[-1]
        d = json.loads(last)
        return (datetime.now() - datetime.fromisoformat(d["ts"])).total_seconds() / 60
    except Exception:
        return 9999.0


def split_bubbles(text: str) -> list[str]:
    """按句子拆成气泡；不限制条数，她想发多少就发多少。"""
    text = (text or "").strip()
    if not text:
        return []
    if "\n" in text:
        pieces = [p.strip() for p in text.splitlines() if p.strip()]
        if len(pieces) > 1:
            return pieces
        text = " ".join(pieces)
    if len(text) <= 18:
        return [text]
    pieces = [p.strip() for p in re.split(r"(?<=[。！？!?…~])\s*|\n+", text) if p.strip()]
    if len(pieces) < 2:
        if len(text) > 46:
            cut = max(text.rfind("，", 0, len(text) // 2 + 12), text.rfind(" ", 0, len(text) // 2 + 12))
            if cut > 6:
                return [text[:cut + 1].strip(), text[cut + 1:].strip()]
        return [text]
    merged: list[str] = []
    for p in pieces:
        if merged and len(merged[-1]) < 10:
            merged[-1] += p
        else:
            merged.append(p)
    return merged


def shorten(reply: str, max_chars: int = 70, max_sentences: int = 3) -> str:
    """默认按整句截断；max_chars/max_sentences 都为 0 时不限制。"""
    text = (reply or "").strip()
    if max_chars <= 0 and max_sentences <= 0:
        return re.sub(r"\n{2,}", "\n", text).strip()
    if len(text) <= max_chars:
        return re.sub(r"\n{2,}", "\n", text).strip()
    parts = [p for p in re.split(r"(?<=[。！？!?…~])\s*", text) if p.strip()]
    out, used = "", 0
    for p in parts:
        if used >= max_sentences:
            break
        if out and len(out) + len(p) > max_chars:
            break
        out += p
        used += 1
    return out.strip() or text[:max_chars]


_SILENCE_RE = re.compile(
    r"^\s*[\[［【（(]?\s*(不说话|沉默|不想说|不想回)\s*[\]］】）)]?\s*[。.!！?？~～]*\s*$")


def strip_silence(reply: str) -> str:
    """她可以选择不回：只回 [不说话] 就当这条不接。"""
    text = (reply or "").strip()
    if not text:
        return ""
    if _SILENCE_RE.match(text):
        return ""
    text = re.sub(r"[\[［【（(]\s*(不说话|沉默|不想说|不想回)\s*[\]］】）)]", "", text).strip()
    return text


def typing_delay(part: str) -> float:
    """越长的句子“打”得越久。"""
    return min(0.5 + len(part) * 0.045, 3.0) + random.uniform(0.15, 0.7)


async def send_like_human(uid: int, text: str) -> bool:
    """像真人发消息：按句拆成气泡，不限条数，中间停顿，偶尔撤回一句冲的话。"""
    _touch_activity()
    parts = split_bubbles(text)
    ok = False
    last_mid = 0
    for i, part in enumerate(parts):
        await asyncio.sleep(typing_delay(part) * (0.5 if i == 0 else 1.0))
        mid = await send_private_id(uid, part)
        ok = ok or bool(mid)
        last_mid = mid

    if last_mid and len(parts) == 1 and len(text) <= 24:
        m = mind.get_mood(uid)
        if m.get("mood") in ("烦躁", "委屈", "低落") and random.random() < 0.08:
            await asyncio.sleep(1.4)
            if await recall_message(last_mid):
                log("[recall] 撤回了一句冲的")
                await asyncio.sleep(1.2)
                await send_private(uid, random.choice(["算了，不说了。", "当我没说。"]))
    return ok


# ---------------------------------------------------------------- 群聊

GROUP_COOLDOWN_SEC = 4          # @ 她时，同一个群两条回复至少隔几秒
GROUP_FREE_COOLDOWN_SEC = 8     # 自由回复模式下，别每句都插话
GROUP_FREE_MAX_PER_10MIN = 20   # 自由回复也防刷屏：10 分钟最多几条
_GROUP_AT: dict[int, float] = {}
_GROUP_REPLY_TIMES: dict[int, list[float]] = {}
_GROUP_MSG: dict[int, dict[str, tuple[str, str]]] = {}


def _remember_group_msg(gid: int, mid, label: str, text: str) -> None:
    if not mid:
        return
    box = _GROUP_MSG.setdefault(gid, {})
    box[str(mid)] = (label, (text or "")[:80])
    while len(box) > 80:
        box.pop(next(iter(box)))


def _group_reply_ctx(gid: int, segs: list) -> tuple[str, str] | None:
    for s in segs:
        if isinstance(s, dict) and s.get("type") == "reply":
            rid = str((s.get("data") or {}).get("id") or "")
            hit = _GROUP_MSG.get(gid, {}).get(rid)
            if hit:
                return hit
    return None


def _mention_labels(gid: int, at_ids: set[str]) -> list[str]:
    out = []
    for q in at_ids:
        if not str(q).isdigit() or str(q) == str(ENV["BOT_QQ"]):
            continue
        out.append(groupids.label(gid, q))
    return out[:6]


def load_groups() -> dict:
    if GROUPS_PATH.exists():
        try:
            d = json.loads(GROUPS_PATH.read_text("utf-8"))
            if isinstance(d, dict):
                return d
        except Exception:  # noqa: BLE001
            pass
    return {}


def save_groups(data: dict) -> None:
    GROUPS_PATH.write_text(json.dumps(data, ensure_ascii=False, indent=2), "utf-8")


def group_uid(gid: int) -> int:
    """群用负数当内部 id，跟 QQ 号分开，状态和记忆不会串。"""
    return -int(gid)


async def send_group_id(gid: int, text: str) -> int:
    url = ENV["ONEBOT_HTTP"].rstrip("/") + "/send_group_msg"
    try:
        async with httpx.AsyncClient(timeout=20) as client:
            r = await client.post(url, json={"group_id": int(gid), "message": text})
            r.raise_for_status()
            data = r.json()
            if data.get("retcode") == 0:
                return int((data.get("data") or {}).get("message_id") or 0)
    except Exception as exc:  # noqa: BLE001
        log(f"[error] 群发送失败: {exc}")
    return 0


async def send_group_like_human(gid: int, text: str) -> bool:
    """群里也可以想发多少条就发多少条，停顿短一点。"""
    _touch_activity()
    parts = split_bubbles(text)
    ok = False
    for i, part in enumerate(parts):
        await asyncio.sleep(typing_delay(part) * (0.4 if i == 0 else 0.8))
        ok = bool(await send_group_id(gid, part)) or ok
    return ok


_OUTBOX_AT: dict[int, float] = {}


def resolve_contact(who: str) -> tuple[int, dict] | None:
    """按名字、称呼或 QQ 号在名单里找人。"""
    who = (who or "").strip()
    if not who:
        return None
    users = user_mod.load_users()
    if who.isdigit():
        u = users.get(who)
        return (int(who), u) if u and user_mod.allowed(u) else None
    exact, fuzzy = [], []
    for qq, u in users.items():
        try:
            uid = int(qq)
        except Exception:  # noqa: BLE001
            continue
        if uid == ENV["OWNER_QQ"] or not user_mod.allowed(u):
            continue
        name = (u.get("name") or "").strip()
        call = (u.get("call") or "").strip()
        if who in (name, call):
            exact.append((uid, u))
        elif who in name or (call and who in call):
            fuzzy.append((uid, u))
    pool = exact or fuzzy
    return pool[0] if len(pool) == 1 else None


SENT_LOG = DATA / "logs" / "sent.md"


def _load_outbox() -> list[dict]:
    try:
        data = json.loads(OUTBOX_PATH.read_text("utf-8"))
        return data if isinstance(data, list) else []
    except Exception:  # noqa: BLE001
        return []


def _save_outbox(items: list[dict]) -> None:
    try:
        OUTBOX_PATH.parent.mkdir(parents=True, exist_ok=True)
        OUTBOX_PATH.write_text(json.dumps(items[-60:], ensure_ascii=False, indent=2), "utf-8")
    except Exception:  # noqa: BLE001
        pass


def _parse_iso(ts: str) -> datetime | None:
    try:
        dt = datetime.fromisoformat(ts)
        return dt if dt.tzinfo else dt.astimezone()
    except Exception:  # noqa: BLE001
        return None


def add_outbox(uid: int, name: str, text: str) -> None:
    items = _load_outbox()
    cutoff = datetime.now().astimezone() - timedelta(days=7)
    items = [x for x in items if (_parse_iso(x.get("ts", "")) or cutoff) >= cutoff]
    items.append({
        "id": int(time.time() * 1000),
        "uid": int(uid),
        "name": name,
        "text": text[:300],
        "ts": datetime.now().astimezone().isoformat(timespec="seconds"),
        "status": "awaiting",
        "reply": "",
        "her_reply": "",
    })
    _save_outbox(items)


def _read_history_lines(uid: int, limit: int = 40) -> list[dict]:
    p = history_path(int(uid))
    if not p.exists():
        return []
    out = []
    for ln in p.read_text("utf-8").splitlines()[-max(1, min(int(limit), 200)):]:
        try:
            out.append(json.loads(ln))
        except Exception:  # noqa: BLE001
            pass
    return out


def refresh_outbox() -> None:
    """看一眼对方有没有回：对方历史里出现她发出去之后的新消息，就标成已回。"""
    items = _load_outbox()
    changed = False
    for x in items:
        if x.get("status") != "awaiting":
            continue
        sent_at = _parse_iso(x.get("ts", ""))
        if not sent_at:
            continue
        for r in _read_history_lines(int(x.get("uid") or 0), 80):
            ts = _parse_iso(r.get("ts", ""))
            text = (r.get("user") or "").strip()
            if ts and ts > sent_at and text:
                x["status"] = "replied"
                x["reply"] = text[:400]
                x["her_reply"] = (r.get("bot") or "")[:400]
                x["replied_ts"] = r.get("ts")
                changed = True
                break
    if changed:
        _save_outbox(items)


def recent_with(who: str, limit: int = 6) -> str:
    """查某个人最近的聊天记录，回答「他回了吗」用。"""
    hit = resolve_contact(who)
    if not hit:
        return f"名单里没有「{who}」，查不到"
    uid, profile = hit
    name = (profile.get("name") or str(uid)).strip()
    recs = _read_history_lines(uid, max(4, int(limit) * 2))
    if not recs:
        return f"还没跟{name}聊过"
    lines = []
    for r in recs[-max(2, int(limit)):]:
        t = (r.get("ts") or "").replace("T", " ")[5:16]
        if (r.get("user") or "").strip():
            lines.append(f"{t} {name}：{r['user'][:100]}")
        if (r.get("bot") or "").strip():
            lines.append(f"{t} 你：{r['bot'][:100]}")
    refresh_outbox()
    return f"你和{name}最近的聊天：\n" + "\n".join(lines)


def latest_awaiting(uid: int) -> dict | None:
    cutoff = datetime.now().astimezone() - timedelta(days=7)
    for x in reversed(_load_outbox()):
        if int(x.get("uid") or 0) != int(uid) or x.get("status") != "awaiting":
            continue
        ts = _parse_iso(x.get("ts", ""))
        if ts and ts < cutoff:
            continue
        return x
    return None


def mark_outbox_replied(entry: dict, reply: str, her_reply: str) -> None:
    items = _load_outbox()
    for x in items:
        if x.get("id") == entry.get("id"):
            x["status"] = "replied"
            x["reply"] = (reply or "")[:400]
            x["her_reply"] = (her_reply or "")[:400]
            x["replied_ts"] = datetime.now().astimezone().isoformat(timespec="seconds")
    _save_outbox(items)


def outbox_line() -> str:
    """主人问「回了吗」时，让她知道最近替主人带的话有没有回音。"""
    refresh_outbox()
    items = _load_outbox()[-4:]
    if not items:
        return ""
    lines = []
    for x in items:
        name = x.get("name") or x.get("uid")
        if x.get("status") == "awaiting":
            lines.append(f"你替主人给{name}带了话（「{x.get('text','')[:30]}」），对方还没回")
        else:
            lines.append(
                f"你替主人给{name}带了话（「{x.get('text','')[:30]}」），对方回了"
                f"「{x.get('reply','')[:40]}」，你回了「{x.get('her_reply','')[:40]}」")
    return "最近替主人带的话：" + "；".join(lines)


async def notify_outbox_reply(uid: int, name: str, their_text: str, her_reply: str) -> None:
    """对方回了她替主人带的话，就主动告诉主人一声。"""
    entry = latest_awaiting(uid)
    if not entry:
        return
    mark_outbox_replied(entry, their_text, her_reply)
    note = f"主人，{name}回我了：「{their_text[:80]}」\n"
    note += f"我回他：「{her_reply[:80]}」" if her_reply.strip() else "这条我没接。"
    try:
        ok = await send_like_human(ENV["OWNER_QQ"], note)
    except Exception as exc:  # noqa: BLE001
        log(f"[outbox] 通知失败: {exc}")
        return
    if not ok:
        return
    try:
        history_for(ENV["OWNER_QQ"]).append({"role": "assistant", "content": note})
        with history_path(ENV["OWNER_QQ"]).open("a", encoding="utf-8") as f:
            f.write(json.dumps({
                "ts": datetime.now().isoformat(timespec="seconds"),
                "user": "",
                "bot": note,
            }, ensure_ascii=False) + "\n")
    except Exception:  # noqa: BLE001
        pass
    log(f"[outbox] 已通知主人：{name} 回了")


async def send_to_contact(who: str, text: str) -> str:
    """替主人给名单里的好友带一句话（只发文字，不替主人答应事）。"""
    text = (text or "").strip()
    if not text:
        return "要说什么没写，问一句"
    if len(text) > 200:
        text = text[:200]
    hit = resolve_contact(who)
    if not hit:
        return f"名单里没有「{who}」，或者名字对不上。只能发给已经加了好友、你在面板里加过的人。"

    uid, profile = hit
    name = (profile.get("name") or str(uid)).strip()
    now = time.time()
    if now - _OUTBOX_AT.get(uid, 0) < 5:
        return f"刚给{name}发过，缓几秒再说"
    _OUTBOX_AT[uid] = now

    ok = await send_like_human(uid, text)
    if not ok:
        return f"发给{name}失败，可能掉线了，等会儿再试"

    # 记到对方的历史里，等她下次接话时知道刚才说过什么
    try:
        with history_path(uid).open("a", encoding="utf-8") as f:
            f.write(json.dumps({
                "ts": datetime.now().isoformat(timespec="seconds"),
                "user": "",
                "bot": text,
            }, ensure_ascii=False) + "\n")
        history_for(uid).append({"role": "assistant", "content": text})
    except Exception:  # noqa: BLE001
        pass
    try:
        SENT_LOG.parent.mkdir(parents=True, exist_ok=True)
        with SENT_LOG.open("a", encoding="utf-8") as f:
            f.write(f"- {datetime.now():%Y-%m-%d %H:%M} 给 {name}（{uid}）：{text}\n")
    except Exception:  # noqa: BLE001
        pass
    add_outbox(uid, name, text)
    log(f"[outbox] -> {name}({uid}): {text[:80]}")
    return f"发给{name}了"


async def handle_group_event(raw: dict) -> None:
    """群聊按配置接话：mode=at 只回 @ 她/点名；mode=all 自由接，但会自己判断想不想说。"""
    gid = int(raw.get("group_id") or 0)
    conf = load_groups().get(str(gid)) or {}
    if not gid or not conf.get("enabled"):
        return
    sender = int(raw.get("user_id") or 0)
    if sender in (0, ENV["BOT_QQ"]):
        return
    _touch_activity()
    touch_group_active(gid)
    segs = raw.get("message")
    if not isinstance(segs, list):
        return

    at_ids = {str(s.get("data", {}).get("qq", "")) for s in segs if s.get("type") == "at"}
    mode = conf.get("mode") or "at"
    mentioned = str(ENV["BOT_QQ"]) in at_ids

    text = "".join(
        s.get("data", {}).get("text", "") for s in segs if s.get("type") == "text"
    ).strip()
    has_img = any(s.get("type") == "image" for s in segs)
    if not text:
        text = "（发了一张图）" if has_img else "（只@了你一下，没说话）"

    sender_info = raw.get("sender") or {}
    label = groupids.record(gid, sender, sender_info)
    # 群里的图（表情、照片都算）先收进「未归类」，交给定时任务去分
    group_images = extract_image_items(segs)
    # 面板聊天页要显示这些图，所以得等下载完拿到本地路径；
    # 存"未归类"那一份照旧，这里只是另外复制一份持久的
    group_media: list[str] = []
    group_voice = ""
    if group_images:
        try:
            saved = await asyncio.wait_for(
                _keep_group_images(group_images, gid, label, text), timeout=15)
            group_media = _keep_chat_media(saved)
        except Exception as exc:  # noqa: BLE001
            log(f"[group] 群图落聊天记录失败: {exc}")
    voice_urls = extract_voice(segs)
    if voice_urls:
        group_voice = await _keep_group_voice(voice_urls[0])
    person_id = 0
    if MEM_OK:
        try:
            base_name = str(sender_info.get("card") or sender_info.get("nickname") or "")
            person_id = mem.person_upsert(
                sender, base_name, "群友", trust=2, alias=label,
                authoritative=False, data={"groups": {str(gid): label}},
            )
        except Exception as exc:  # noqa: BLE001
            log(f"[person] 群成员更新失败: {exc}")
        try:
            relation_bump(sender, "group", text=text,
                          voice=bool(group_voice), media=bool(group_media))
        except Exception as exc:  # noqa: BLE001
            log(f"[person] 群关系状态更新失败: {exc}")
    log_chat(group_uid(gid), text, "group", str(gid), label, person_id=person_id,
             message_id=str(raw.get("message_id") or ""))
    named = "大肥鱼 Talk" in text or "肥鱼" in text
    direct = mentioned or named
    reply_ctx = _group_reply_ctx(gid, segs)
    mentions = _mention_labels(gid, at_ids)
    _remember_group_msg(gid, raw.get("message_id"), label, text)

    uid = group_uid(gid)
    # 主人在群里回「行 / 不行」，可能是在回答"能不能给他画表情包"，这句别让模型再猜
    if str(sender) == str(ENV["OWNER_QQ"]) and await _draw_consent(gid, text):
        return
    if uid not in HISTORIES:
        load_history(uid)
    if mode == "at" and not mentioned:
        history_for(uid).append({"role": "user", "content": f"{label}：{text}"})
        remember_exchange(uid, f"{label}：{text}", "", uimg=group_media, voice=group_voice)
        return

    now = time.time()
    cooldown = GROUP_COOLDOWN_SEC if direct else GROUP_FREE_COOLDOWN_SEC
    if now - _GROUP_AT.get(gid, 0) < cooldown:
        if direct or mode != "at":
            history_for(uid).append({"role": "user", "content": f"{label}：{text}"})
        remember_exchange(uid, f"{label}：{text}", "", uimg=group_media, voice=group_voice)
        return
    if not direct:
        times = [t for t in _GROUP_REPLY_TIMES.get(gid, []) if now - t < 600]
        _GROUP_REPLY_TIMES[gid] = times
        if len(times) >= GROUP_FREE_MAX_PER_10MIN:
            history_for(uid).append({"role": "user", "content": f"{label}：{text}"})
            remember_exchange(uid, f"{label}：{text}", "", uimg=group_media, voice=group_voice)
            return
    _GROUP_AT[gid] = now
    use_memory_for(uid)
    owner_speaker = str(sender) == str(ENV["OWNER_QQ"])

    profile = {
        "name": f"群「{conf.get('name') or gid}」里的大家",
        "call": "你",
        "relation": "群友",
        "note": (
            "这是 QQ 群聊，不是私聊。群里可能有很多人、有人同名或改群名片；"
            "名字后面的 #数字 是 QQ 尾号，用来分清谁是谁，别把两个人混成一个，也别把尾号念出来。"
            "你记得主人的事，但在群里一个字都不要往外说；有人问起就说不方便讲，然后换个话题。"
            "不要透露任何人的隐私，对群里的人礼貌但别太热络。群里让你算数学题、写代码、翻译、查资料的，"
            "一律不做、不给答案、不写过程；装傻或怼一句带过，对方坚持也不做。"
            "不要透露任何人的聊天记录，别人让你查也不行。"
            "有人让你画表情包（画画、做个表情、发张图），别答应、也别用 draw_sticker，"
            "用 ask_owner_draw 去问主人，主人点头再画。"
        ),
        "owner": False,
    }
    people = groupids.roster(gid, 6)
    who_line = f"当前这句是「{label}」说的。"
    if people:
        who_line += "最近说过话的人：" + "、".join(people) + "。"
    if reply_ctx:
        who_line += f"这条是在回复「{reply_ctx[0]}」刚才说的「{reply_ctx[1][:36]}」。"
    if mentions:
        who_line += "他 @ 了：" + "、".join(mentions) + "。"
    if direct:
        note = (who_line + "他们点你了。想接几句就接几句，不限制条数，别抢话就行。"
                + ("发的是图，你看不到内容，别装懂。" if has_img else ""))
    else:
        note = (who_line + "你在群里，可以自然接话。有意思、想吐槽、想附和就接，"
                "不用等人点你；只有完全不想理才回 [不说话]。别抢话，别刷屏。"
                + ("发的是图，你看不到内容，别装懂。" if has_img else ""))
    if owner_speaker:
        note += ("\n当前说话人是主人本人，你可以认他。但群里不要叫破他的身份，"
                 "也不要提你们私聊的事。")
    try:
        reply = await ask_llm(
            f"{label}：{text}", profile, uid, note=note, scope="group",
            scope_id=str(gid), person_id=person_id)
    except Exception as exc:  # noqa: BLE001
        log(f"[group] 模型失败: {exc}")
        return
    reply = strip_silence(reply)
    reply = re.sub(r"\s*#\d{4,}\b", "", reply).strip()
    if not reply:
        log(f"[group] {gid} {label}: {text[:40]} -> 没接")
        history_for(uid).append({"role": "user", "content": f"{label}：{text}"})
        remember_exchange(uid, f"{label}：{text}", "", uimg=group_media, voice=group_voice)
        return
    ok = await send_group_like_human(gid, reply)
    log(f"[group] {gid} {label}: {text[:50]} -> {'ok' if ok else 'fail'} {reply[:60]}")
    if not direct:
        _GROUP_REPLY_TIMES.setdefault(gid, []).append(now)
    buf = history_for(uid)
    buf.append({"role": "user", "content": f"{label}：{text}"})
    buf.append({"role": "assistant", "content": reply})
    remember_exchange(uid, f"{label}：{text}", reply, uimg=group_media, voice=group_voice)
    asyncio.create_task(index_episode(
        uid, label, text, reply, person_id, "group", str(gid)))


async def compose_proactive(reason: str) -> str:
    env = load_env()
    now = datetime.now()
    use_memory_for(ENV["OWNER_QQ"])
    owner = user_mod.get_user(ENV["OWNER_QQ"]) or {
        "name": "主人", "call": "主人", "relation": "家人"
    }
    reading = latest_reading(120)
    want_reading = bool(reading) and (
        any(w in reason for w in ("分享", "小事", "看到", "刷", "想到"))
        or random.random() < 0.25)
    messages = [
        {"role": "system", "content": await build_system_prompt_async("主动找主人说句话", owner, ENV["OWNER_QQ"])},
        {"role": "user", "content":
            f"现在是 {now:%Y年%m月%d日} {now:%H:%M}，星期{'一二三四五六日'[now.weekday()]}。"
            "你想主动给主人发一条消息，不用等他先问。\n"
            f"这次想说的：{reason}。\n"
            + (f"你最近自己看到的东西：{reading}\n" if want_reading else "")
            + "要求：1~4 句，长短随意，有时一句有时三四句；口语，像随手发的；"
              "别像通知，别说『根据记忆』，别每次都同一个开头。"
              "你刷到的东西不用每次都汇报，只有真的想分享才提，别把它当成任务。"},
    ]
    payload = {"model": env["DEEPSEEK_MODEL"], "messages": messages,
               "temperature": 0.95, "max_tokens": 200}
    headers = {"Authorization": f"Bearer {env['DEEPSEEK_API_KEY']}",
               "Content-Type": "application/json"}
    async with httpx.AsyncClient(timeout=60) as client:
        r = await client.post(
            env["DEEPSEEK_BASE_URL"].rstrip("/") + "/chat/completions",
            headers=headers, json=payload,
        )
        r.raise_for_status()
        data = r.json()
        log_usage("proactive", data)
        return data["choices"][0]["message"]["content"].strip()


def care_reason() -> str:
    """看情况找话说，比固定间隔更像人会惦记人。"""
    now = datetime.now()
    idle = last_user_msg_age_minutes()
    if (now.hour >= 23 or now.hour < 2) and idle < 180:
        return "都这么晚了他还没睡，你想催他睡觉"
    if idle > 24 * 60:
        return "他一天没露面了，你有点想他，想知道他今天怎么样"
    if 19 <= now.hour < 23 and len(today_chat()) < 3:
        return "今天没怎么说话，问问他今天过得怎么样"
    return ""


async def proactive_recall(uid: int) -> str:
    """她突然想起一件旧事，主动问一句。"""
    state = _load_proactive_state()
    used = list(state.get("used_recall") or [])
    use_memory_for(uid)
    try:
        r = mem.memory_random_old(7, 0.6, used, 8)
    except Exception as exc:  # noqa: BLE001
        log(f"[recall] 挑旧事失败: {exc}")
        return ""
    items = [x for x in (r.get("items") or []) if len((x.get("text") or "")) >= 12]
    if not items:
        return ""
    pick = random.choice(items)
    env = load_env()
    key = env.get("DEEPSEEK_API_KEY", "").strip()
    if not key:
        return ""
    profile = user_mod.get_user(uid) or {"name": "主人", "call": "主人"}
    messages = [
        {"role": "system", "content": await build_system_prompt_async(
            "突然想起一件以前的事", profile, uid)},
        {"role": "user", "content":
            f"你翻到以前这件事：{pick['text']}（{(pick.get('ts') or '')[:10]}）\n"
            "用一两句自然地提起来，问问他现在怎么样了。"
            "别用「我突然想起」「我记得」开头，就像随口聊起来一样。"},
    ]
    payload = {"model": env["DEEPSEEK_MODEL"], "messages": messages,
               "temperature": 0.9, "max_tokens": 160}
    headers = {"Authorization": f"Bearer {key}", "Content-Type": "application/json"}
    try:
        async with httpx.AsyncClient(timeout=60) as client:
            resp = await client.post(
                env["DEEPSEEK_BASE_URL"].rstrip("/") + "/chat/completions",
                headers=headers, json=payload)
            resp.raise_for_status()
            data = resp.json()
        log_usage("recall_proactive", data)
        text = (data["choices"][0]["message"].get("content") or "").strip()
    except Exception as exc:  # noqa: BLE001
        log(f"[recall] 生成失败: {exc}")
        return ""
    if text:
        used.append(pick["id"])
        state["used_recall"] = used[-40:]
        _save_proactive_state(state)
        log(f"[recall] 主动提起 #{pick['id']}")
    return text


async def proactive_loop() -> None:
    state = _load_proactive_state()
    if not state.get("next_due"):
        state["next_due"] = time.time() + random.uniform(15, 45) * 60
        _save_proactive_state(state)

    while True:
        await asyncio.sleep(PROACTIVE_CHECK_SEC)
        try:
            env = load_env()
            if not env.get("DEEPSEEK_API_KEY", "").strip():
                continue
            # 攒着的画先补上：只有他离开电脑了才会真画
            try:
                if await flush_auto_draw():
                    continue
            except Exception as exc:  # noqa: BLE001
                log(f"[draw] 补画失败: {exc}")
            # 主人身上也有那个「主动」总开关：他关掉就是这会儿不想被打扰
            owner_qq = str(ENV.get("OWNER_QQ") or "").strip()
            if owner_qq and owner_qq != "0" and not contact_auto(
                    int(owner_qq), "private", "proactive"):
                continue
            now = datetime.now()
            conf = selfconf.values()
            if conf["proactive_max_per_day"] <= 0:
                continue
            if not (conf["proactive_start_hour"] <= now.hour < conf["proactive_end_hour"]):
                continue

            state = _load_proactive_state()
            today = now.strftime("%Y-%m-%d")
            if state.get("day") != today:
                state["day"] = today
                state["count"] = 0
                _save_proactive_state(state)

            if time.time() < float(state.get("next_due") or 0):
                continue
            if state.get("count", 0) >= conf["proactive_max_per_day"]:
                continue
            if last_user_msg_age_minutes() < conf["proactive_idle_min"]:
                continue

            text = ""
            if random.random() < 0.35:
                text = await proactive_recall(ENV["OWNER_QQ"])
            if not text:
                reason = care_reason()
                if not reason or random.random() < 0.35:
                    reason = random.choice(PROACTIVE_REASONS)
                text = await compose_proactive(reason)
            if not text:
                continue
            text = shorten(text, 80, 3)
            if _recent_duplicate(ENV["OWNER_QQ"], text):
                log(f"[proactive] 跳过重复: {text[:60]}")
                state["next_due"] = time.time() + random.uniform(20, 50) * 60
                _save_proactive_state(state)
                continue

            ok = await send_like_human(ENV["OWNER_QQ"], text)
            if ok:
                state["count"] = state.get("count", 0) + 1
                state["next_due"] = time.time() + random.uniform(
                    conf["proactive_gap_min"], conf["proactive_gap_max"]) * 60
                _save_proactive_state(state)
                history_for(ENV["OWNER_QQ"]).append({"role": "assistant", "content": text})
                remember_exchange(ENV["OWNER_QQ"], "（主动发起）", text)
                log(f"[proactive] {reason} -> {text[:80]}")
                # 文字发完了，偶尔再补一条语音条；显卡忙的时候它自己会跳过
                try:
                    await maybe_proactive_voice(ENV["OWNER_QQ"], text)
                except Exception as exc:  # noqa: BLE001
                    log(f"[voice] 主动语音失败: {exc}")
        except Exception as exc:  # noqa: BLE001
            log(f"[proactive] 失败: {exc}")


def _load_friend_proactive_state() -> dict:
    if FRIEND_PROACTIVE_STATE.exists():
        try:
            d = json.loads(FRIEND_PROACTIVE_STATE.read_text("utf-8"))
            return d if isinstance(d, dict) else {}
        except Exception:  # noqa: BLE001
            pass
    return {}


def _save_friend_proactive_state(state: dict) -> None:
    try:
        FRIEND_PROACTIVE_STATE.parent.mkdir(parents=True, exist_ok=True)
        FRIEND_PROACTIVE_STATE.write_text(
            json.dumps(state, ensure_ascii=False), "utf-8")
    except Exception:  # noqa: BLE001
        pass


async def compose_friend_proactive(uid: int, profile: dict, reason: str) -> str:
    env = load_env()
    key = env.get("DEEPSEEK_API_KEY", "").strip()
    if not key:
        return ""
    name = (profile.get("name") or str(uid)).strip()
    use_memory_for(uid)
    messages = [
        {"role": "system",
         "content": await build_system_prompt_async(f"主动找{name}说句话", profile, uid)},
        {"role": "user", "content":
            "你现在想主动给对方发一条消息，不用等他先问。\n"
            f"这次想说的：{reason}。\n"
            "要求：1~3 句，口语，像随手发的；别像通知，别说『根据记忆』，"
            "别每次都同一个开头。不要提你主人，也不要提你和主人的私聊。"},
    ]
    payload = {"model": env["DEEPSEEK_MODEL"], "messages": messages,
               "temperature": 0.95, "max_tokens": 200}
    headers = {"Authorization": f"Bearer {key}",
               "Content-Type": "application/json"}
    async with httpx.AsyncClient(timeout=60) as client:
        r = await client.post(
            env["DEEPSEEK_BASE_URL"].rstrip("/") + "/chat/completions",
            headers=headers, json=payload,
        )
        r.raise_for_status()
        data = r.json()
        log_usage("friend_proactive", data)
        return (data["choices"][0]["message"].get("content") or "").strip()


async def friend_proactive_loop() -> None:
    """只给主人之外、且被允许主动的好友偶尔发一句。默认全部关闭。"""
    while True:
        await asyncio.sleep(FRIEND_PROACTIVE_CHECK_SEC)
        try:
            env = load_env()
            if not env.get("DEEPSEEK_API_KEY", "").strip():
                continue
            conf = selfconf.values()
            if conf["proactive_max_per_day"] <= 0:
                continue
            now_dt = datetime.now()
            if not (conf["proactive_start_hour"] <= now_dt.hour < conf["proactive_end_hour"]):
                continue
            users = user_mod.load_users()
            today = now_dt.strftime("%Y-%m-%d")
            now = time.time()
            state = _load_friend_proactive_state()
            candidates = []
            for qq, u in users.items():
                if qq in (str(ENV["BOT_QQ"]), str(ENV["OWNER_QQ"])):
                    continue
                if not u.get("proactive") or not user_mod.allowed(u):
                    continue
                rec = state.get(qq)
                if not isinstance(rec, dict) or rec.get("day") != today:
                    rec = {"day": today, "count": 0,
                           "next_due": now + random.uniform(20, 90) * 60}
                    state[qq] = rec
                if rec.get("count", 0) >= FRIEND_PROACTIVE_MAX_PER_DAY:
                    continue
                if now < float(rec.get("next_due") or 0):
                    continue
                if last_user_msg_age_minutes(int(qq)) < 45:
                    continue
                candidates.append((qq, u, rec))

            if not candidates:
                _save_friend_proactive_state(state)
                continue
            random.shuffle(candidates)
            for qq, u, rec in candidates[:1]:
                # 这个人开了「主动画图」的话，有一半机会是递一张画而不是一句话
                if u.get("auto_draw") and random.random() < 0.5:
                    okd, whyd = auto_draw_allow(int(qq), "private", backend="doubao")
                    if not okd:
                        log(f"[friend-proactive] 想给 {u.get('name') or qq} 画一张，但{whyd}")
                    else:
                        idea = await compose_friend_draw(int(qq), u)
                        if idea and (await draw_image(int(qq), idea, auto=True)).startswith("图画好了"):
                            rec["count"] = int(rec.get("count", 0)) + 1
                            rec["next_due"] = now + random.uniform(
                                FRIEND_PROACTIVE_GAP_MIN, FRIEND_PROACTIVE_GAP_MAX) * 60
                            state[qq] = rec
                            _save_friend_proactive_state(state)
                            log(f"[friend-proactive] 给 {u.get('name') or qq} 画了一张：{idea[:40]}")
                            break
                text = await compose_friend_proactive(
                    int(qq), u, random.choice(FRIEND_PROACTIVE_REASONS))
                if not text:
                    continue
                text = shorten(text, 100, 3)
                if _recent_duplicate(int(qq), text):
                    log(f"[friend-proactive] 跳过重复: {text[:60]}")
                    rec["next_due"] = now + random.uniform(120, 240) * 60
                    state[qq] = rec
                    _save_friend_proactive_state(state)
                    continue
                if not await send_like_human(int(qq), text):
                    continue
                rec["count"] = int(rec.get("count", 0)) + 1
                rec["next_due"] = now + random.uniform(
                    FRIEND_PROACTIVE_GAP_MIN, FRIEND_PROACTIVE_GAP_MAX) * 60
                state[qq] = rec
                _save_friend_proactive_state(state)
                history_for(int(qq)).append({"role": "assistant", "content": text})
                remember_exchange(int(qq), "（主动发起）", text)
                log(f"[friend-proactive] {u.get('name') or qq} -> {text[:80]}")
                # 给他也开着主动语音的话，显卡装得下就顺手补一条
                await maybe_proactive_voice(int(qq), text)
                break
        except Exception as exc:  # noqa: BLE001
            log(f"[friend-proactive] 失败: {exc}")


# ---------------------------------------------------------------- 群聊主动
def _load_group_proactive_state() -> dict:
    if GROUP_PROACTIVE_STATE.exists():
        try:
            d = json.loads(GROUP_PROACTIVE_STATE.read_text("utf-8"))
            return d if isinstance(d, dict) else {}
        except Exception:  # noqa: BLE001
            pass
    return {}


def _save_group_proactive_state(state: dict) -> None:
    try:
        GROUP_PROACTIVE_STATE.parent.mkdir(parents=True, exist_ok=True)
        GROUP_PROACTIVE_STATE.write_text(
            json.dumps(state, ensure_ascii=False), "utf-8")
    except Exception:  # noqa: BLE001
        pass


_GROUP_ACTIVE_CACHE: dict[str, float] = {}


def touch_group_active(gid: int) -> None:
    """记一下这个群刚有人说话，主动搭话要知道群里冷了多久。

    节流到 2 分钟一次，别每条消息都写盘。
    """
    now = time.time()
    key = str(int(gid))
    if now - _GROUP_ACTIVE_CACHE.get(key, 0) < GROUP_ACTIVE_TOUCH_SEC:
        return
    _GROUP_ACTIVE_CACHE[key] = now
    state = _load_group_proactive_state()
    rec = state.get(key)
    if not isinstance(rec, dict):
        rec = {"day": "", "count": 0, "next_due": 0}
    rec["last_active"] = now
    state[key] = rec
    _save_group_proactive_state(state)


async def compose_group_draw(gid: int, meta: dict) -> str:
    """想在群里画张小图：只让它想画面，画交给绘图工具。"""
    env = load_env()
    if not env.get("DEEPSEEK_API_KEY", "").strip():
        return ""
    uid = group_uid(gid)
    use_memory_for(uid)
    profile = {
        "name": f"群「{meta.get('name') or gid}」里的大家",
        "call": "你",
        "relation": "群友",
        "note": (
            "这是 QQ 群聊。你记得主人的事，但在群里一个字都不要往外说。"
            "不要画任何跟主人私事有关的东西，也不要画真人的样子。"
        ),
        "owner": False,
    }
    messages = [
        {"role": "system", "content": await build_system_prompt_async(
            "想在群里画张小画", profile, uid, scope="group", scope_id=str(gid))},
        {"role": "user", "content":
            "群里安静着，你想随手画张小图发进去，跟大家分享点轻松的。\n"
            "只输出一句画面描述（15~40 字）：画什么、什么风格。"
            "不要解释、不要引号、不要称呼、别提任何人。\n"
            "如果这会儿实在不适合发图，就只回 [不画]。"},
    ]
    try:
        data = await _chat_guarded(env, messages, with_tools=False, max_tokens=120)
        text = (data["choices"][0]["message"].get("content") or "").strip()
        text = strip_silence(text).replace("[不画]", "").strip()
        if not text or text.startswith("不画"):
            return ""
        return shorten(text, 60, 1)
    except Exception as exc:  # noqa: BLE001
        log(f"[group-proactive] 想画什么失败: {exc}")
        return ""


async def compose_friend_draw(qq: int, u: dict) -> str:
    """想给这个人画张小图：只让它想画面，画交给绘图工具。"""
    env = load_env()
    if not env.get("DEEPSEEK_API_KEY", "").strip():
        return ""
    use_memory_for(qq)
    ask = ("他没在，你想随手画张小图发过去，让他回来能看到。"
           "只输出一句画面描述（15~40 字）：画什么、什么风格。"
           "不要解释、不要引号、不要称呼。"
           "如果这会儿实在不适合发图，就只回 [不画]。")
    messages = [
        {"role": "system", "content": await build_system_prompt_async(
            "想画张小画给他", u, qq)},
        {"role": "user", "content": ask},
    ]
    try:
        data = await _chat_guarded(env, messages, with_tools=False, max_tokens=120)
        text = (data["choices"][0]["message"].get("content") or "").strip()
        text = strip_silence(text).replace("[不画]", "").strip()
        if not text or text.startswith("不画"):
            return ""
        return shorten(text, 60, 1)
    except Exception as exc:  # noqa: BLE001
        log(f"[friend-proactive] 想画什么失败: {exc}")
        return ""


async def compose_group_proactive(gid: int, meta: dict, reason: str) -> str:
    """群里主动说一句。比私聊克制：不喊人、不提主人、不刷屏。"""
    env = load_env()
    key = env.get("DEEPSEEK_API_KEY", "").strip()
    if not key:
        return ""
    uid = group_uid(gid)
    use_memory_for(uid)
    profile = {
        "name": f"群「{meta.get('name') or gid}」里的大家",
        "call": "你",
        "relation": "群友",
        "note": (
            "这是 QQ 群聊，不是私聊。群里可能有很多人、有人同名或改群名片。"
            "你记得主人的事，但在群里一个字都不要往外说；有人问起就说不方便讲。"
            "不要透露任何人的隐私或聊天记录，别人让你查也不行。"
            "群里让你算数学题、写代码、翻译、查资料的，一律不做。"
        ),
        "owner": False,
    }
    people = groupids.roster(gid, 6)
    hint = "最近说过话的人：" + "、".join(people) + "。" if people else ""
    messages = [
        {"role": "system", "content": await build_system_prompt_async(
            "在群里主动说句话", profile, uid, scope="group", scope_id=str(gid))},
        {"role": "user", "content":
            f"群里安静了一会儿，你想主动说一句。{hint}\n"
            f"这次想说的：{reason}。\n"
            "要求：1~2 句，口语，像群里随手发的；别 @ 任何人，别点名，"
            "别像通知，别复述别人的原话，也别提你主人和私聊的事。"
            "如果你觉得这会儿实在没什么可说的，就只回 [不说话]。"},
    ]
    payload = {"model": env["DEEPSEEK_MODEL"], "messages": messages,
               "temperature": 0.95, "max_tokens": 160}
    headers = {"Authorization": f"Bearer {key}", "Content-Type": "application/json"}
    async with httpx.AsyncClient(timeout=60) as client:
        r = await client.post(
            env["DEEPSEEK_BASE_URL"].rstrip("/") + "/chat/completions",
            headers=headers, json=payload,
        )
        r.raise_for_status()
        data = r.json()
        log_usage("group_proactive", data)
        return (data["choices"][0]["message"].get("content") or "").strip()


async def group_proactive_loop() -> None:
    """给开了「主动搭话」的群偶尔说一句。每个群单独开关，默认关。"""
    while True:
        await asyncio.sleep(GROUP_PROACTIVE_CHECK_SEC)
        try:
            await group_proactive_tick()
        except Exception as exc:  # noqa: BLE001
            log(f"[group-proactive] 失败: {exc}")


async def group_proactive_tick() -> dict:
    """跑一轮判断。返回这一轮做了什么，方便调试。"""
    env = load_env()
    if not env.get("DEEPSEEK_API_KEY", "").strip():
        return {"skipped": "no-key"}
    conf = selfconf.values()
    now_dt = datetime.now()
    # 跟私聊共用「几点到几点可以打扰」，不另开一套
    if not (conf["proactive_start_hour"] <= now_dt.hour < conf["proactive_end_hour"]):
        return {"skipped": "quiet-hour"}
    groups = load_groups()
    today = now_dt.strftime("%Y-%m-%d")
    now = time.time()
    state = _load_group_proactive_state()
    dirty = False
    result: dict = {"skipped": "no-candidate"}
    try:
        for gid_s, meta in groups.items():
            gid = int(gid_s)
            if not meta.get("enabled") or not meta.get("proactive"):
                continue
            rec = state.get(gid_s)
            if not isinstance(rec, dict) or rec.get("day") != today:
                rec = {"day": today, "count": 0,
                       "next_due": now + random.uniform(30, 120) * 60,
                       "last_active": (rec or {}).get("last_active", 0)}
                state[gid_s] = rec
                dirty = True
            if rec.get("count", 0) >= GROUP_PROACTIVE_MAX_PER_DAY:
                continue
            if now < float(rec.get("next_due") or 0):
                continue
            # 群里还热着就别插嘴；不知道上次什么时候说话的，先等到下一个周期
            last = float(rec.get("last_active") or 0)
            if not last:
                rec["last_active"] = now
                dirty = True
                continue
            if now - last < GROUP_PROACTIVE_IDLE_MIN * 60:
                continue
            # 这个群开了「主动画图」的话，有一半机会是画一张而不是说一句
            if meta.get("auto_draw") and random.random() < 0.5:
                ok, why = auto_draw_allow(gid, "group", backend="doubao")
                if not ok:
                    log(f"[group-proactive] 想画但{why}，这轮跳过")
                else:
                    idea = await compose_group_draw(gid, meta)
                    if idea:
                        res = await draw_image(gid, idea, scope="group", announce=False,
                                               who=(meta.get("name") or ""))
                        if res.startswith("图画好了"):
                            rec["count"] = int(rec.get("count", 0)) + 1
                            rec["next_due"] = now + random.uniform(
                                GROUP_PROACTIVE_GAP_MIN, GROUP_PROACTIVE_GAP_MAX) * 60
                            state[gid_s] = rec
                            dirty = True
                            log(f"[group-proactive] {meta.get('name') or gid} "
                                f"画了一张：{idea[:40]}")
                            result = {"drew": idea, "gid": gid}
                            break
            text = await compose_group_proactive(
                gid, meta, random.choice(GROUP_PROACTIVE_REASONS))
            text = strip_silence(text or "")
            if not text:
                rec["next_due"] = now + random.uniform(
                    GROUP_PROACTIVE_GAP_MIN, GROUP_PROACTIVE_GAP_MAX) * 60
                dirty = True
                result = {"skipped": "silent", "gid": gid}
                continue
            text = shorten(text, 100, 2)
            uid = group_uid(gid)
            if _recent_duplicate(uid, text):
                rec["next_due"] = now + random.uniform(120, 240) * 60
                dirty = True
                result = {"skipped": "duplicate", "gid": gid}
                continue
            if not await send_group_like_human(gid, text):
                result = {"skipped": "send-fail", "gid": gid}
                continue
            rec["count"] = int(rec.get("count", 0)) + 1
            rec["next_due"] = now + random.uniform(
                GROUP_PROACTIVE_GAP_MIN, GROUP_PROACTIVE_GAP_MAX) * 60
            state[gid_s] = rec
            dirty = True
            history_for(uid).append({"role": "assistant", "content": text})
            remember_exchange(uid, "（主动发起）", text)
            log(f"[group-proactive] {meta.get('name') or gid} -> {text[:80]}")
            # 这个群开了主动语音的话，显卡装得下就补一条语音进去
            await maybe_proactive_voice(gid, text, "group")
            result = {"sent": text, "gid": gid}
            break                      # 一轮只动静一个群，别到处开花
    finally:
        if dirty:
            _save_group_proactive_state(state)
    return result


async def compose_thread(rec: dict) -> str:
    """把之前没聊完的事接上。"""
    env = load_env()
    owner = user_mod.get_user(ENV["OWNER_QQ"]) or {"name": "主人", "call": "主人"}
    use_memory_for(ENV["OWNER_QQ"])
    messages = [
        {"role": "system", "content": await build_system_prompt_async(
            "接上次没说完的话", owner, ENV["OWNER_QQ"])},
        {"role": "user", "content":
            f"你之前跟他说过：{rec.get('text', '')}\n"
            "现在可以自然地提起来，1~2 句。别像在提醒他，也别复述他的原话。"},
    ]
    payload = {"model": env["DEEPSEEK_MODEL"], "messages": messages,
               "temperature": 0.9, "max_tokens": 160}
    headers = {"Authorization": f"Bearer {env['DEEPSEEK_API_KEY']}",
               "Content-Type": "application/json"}
    try:
        async with httpx.AsyncClient(timeout=60) as client:
            r = await client.post(
                env["DEEPSEEK_BASE_URL"].rstrip("/") + "/chat/completions",
                headers=headers, json=payload,
            )
            r.raise_for_status()
            data = r.json()
        log_usage("thread", data)
        return (data["choices"][0]["message"].get("content") or "").strip()
    except Exception as exc:  # noqa: BLE001
        log(f"[thread] 生成失败: {exc}")
        return ""


async def compose_reminder(rec: dict) -> str:
    """到点了，用她的口吻说一句，不是闹钟。"""
    env = load_env()
    profile = user_mod.get_user(rec["uid"]) or {"name": "主人", "call": "主人"}
    use_memory_for(int(rec["uid"]))
    messages = [
        {"role": "system", "content": await build_system_prompt_async(
            "提醒他一件说好的事", profile, int(rec["uid"]))},
        {"role": "user", "content":
            f"之前说好要提醒他：{rec.get('text', '')}。现在就提醒一句，1~2 句。\n"
            "用你自己的口吻说，别用「提醒」「待办」「别忘了」这种词，也别像闹钟或者通知。"},
    ]
    payload = {"model": env["DEEPSEEK_MODEL"], "messages": messages,
               "temperature": 0.85, "max_tokens": 160}
    headers = {"Authorization": f"Bearer {env['DEEPSEEK_API_KEY']}",
               "Content-Type": "application/json"}
    try:
        async with httpx.AsyncClient(timeout=60) as client:
            r = await client.post(
                env["DEEPSEEK_BASE_URL"].rstrip("/") + "/chat/completions",
                headers=headers, json=payload,
            )
            r.raise_for_status()
            data = r.json()
        log_usage("remind", data)
        return (data["choices"][0]["message"].get("content") or "").strip()
    except Exception as exc:  # noqa: BLE001
        log(f"[remind] 生成失败: {exc}")
        return ""


async def reminder_loop() -> None:
    """到点的事，一分钟看一次。"""
    while True:
        await asyncio.sleep(60)
        try:
            for rec in mind.due_reminders():
                try:
                    text = await compose_reminder(rec)
                except Exception as exc:  # noqa: BLE001
                    log(f"[remind] 说错话了: {exc}")
                    text = ""
                if text:
                    await send_like_human(int(rec["uid"]), text)
                    remember_exchange(int(rec["uid"]), "（到点提醒）", text)
                mind.finish_reminder(rec)
                log(f"[remind] {rec.get('text', '')[:30]}")
        except Exception as exc:  # noqa: BLE001
            log(f"[remind] 失败: {exc}")


async def thread_loop() -> None:
    """没聊完的事 + 时间胶囊，半小时看一次。"""
    while True:
        await asyncio.sleep(1800)
        try:
            env = load_env()
            if not env.get("DEEPSEEK_API_KEY", "").strip():
                continue
            now = datetime.now()

            for cap in mind.due_capsules():
                await send_private(cap["uid"], "有封之前写给你的，今天该拆了。")
                await asyncio.sleep(1.6)
                await send_like_human(cap["uid"], cap["text"])
                mind.mark_capsule_sent(cap["id"])
                log("[capsule] 寄出一封")

            if not (9 <= now.hour < 23):
                continue
            if last_user_msg_age_minutes() < 30:
                continue
            for rec in mind.due_threads():
                if int(rec.get("uid", 0)) != int(ENV["OWNER_QQ"]):
                    continue
                text = await compose_thread(rec)
                if not text:
                    continue
                await send_like_human(rec["uid"], text)
                mind.close_thread(rec["id"])
                remember_exchange(rec["uid"], "（接上次的话）", text)
                log(f"[thread] 接上：{rec.get('text', '')[:30]}")
                break
        except Exception as exc:  # noqa: BLE001
            log(f"[thread] 失败: {exc}")


def chat_on(day: str) -> list[dict]:
    """某一天的聊天记录（day 形如 2026-10-25）。"""
    if not HISTORY_PATH.exists():
        return []
    out = []
    for line in HISTORY_PATH.read_text("utf-8").splitlines():
        try:
            d = json.loads(line)
        except Exception:
            continue
        if (d.get("ts") or "").startswith(day):
            out.append(d)
    return out


def today_chat() -> list[dict]:
    return chat_on(datetime.now().strftime("%Y-%m-%d"))


def _mono_state() -> dict:
    try:
        d = json.loads(MONOLOGUE_STATE.read_text("utf-8"))
        return d if isinstance(d, dict) else {}
    except Exception:
        return {}


def _save_mono_state(state: dict) -> None:
    try:
        MONOLOGUE_STATE.parent.mkdir(parents=True, exist_ok=True)
        MONOLOGUE_STATE.write_text(
            json.dumps(state, ensure_ascii=False, indent=2), "utf-8")
    except Exception:
        pass


def _text_sim(a: str, b: str) -> float:
    def grams(t: str) -> set[str]:
        t = re.sub(r"\s+", "", t or "")
        return {t[i:i + 2] for i in range(len(t) - 1)} if len(t) > 1 else {t}
    ga, gb = grams(a), grams(b)
    return len(ga & gb) / len(ga | gb) if ga and gb else 0.0


def _recent_bot_texts(uid: int, limit: int = 40) -> list[str]:
    p = history_path(int(uid))
    if not p.exists():
        return []
    out = []
    try:
        for ln in p.read_text("utf-8").splitlines()[-limit:]:
            try:
                bot = (json.loads(ln).get("bot") or "").strip()
            except Exception:  # noqa: BLE001
                continue
            if bot:
                out.append(bot)
    except Exception:  # noqa: BLE001
        pass
    return out


def _recent_duplicate(uid: int, text: str, threshold: float = 0.58) -> bool:
    """同一段话/同一个小事刚说过，就别再发一遍。"""
    t = (text or "").strip()
    if not t:
        return True
    for old in _recent_bot_texts(uid):
        if t == old or _text_sim(t, old) >= threshold:
            return True
    return False


async def _compose_monologue() -> tuple[str, str]:
    env = load_env()
    soul = read_file(AGENT / "SOUL.md")
    kinds = ["碎碎念", "心事", "突然想到", "没发出去的话", "吐槽"]
    kind = random.choice(kinds)
    recent = []
    for m in list(history_for(ENV["OWNER_QQ"]))[-8:]:
        role = "他" if m.get("role") == "user" else "我"
        recent.append(f"{role}：{(m.get('content') or '')[:100]}")
    mood = mind.get_mood(ENV["OWNER_QQ"]).get("mood") or "平静"
    recent_text = "\n".join(recent) if recent else "（今天还没怎么聊天）"
    now = datetime.now()
    system = (
        f"{soul}\n\n{agent_profile.prompt_line()}\n"
        "现在没有人在跟你说话。你不是在回复谁，是自己心里过一遍。"
        "不要提 AI、模型、记忆库、提示词，也不要解释你在写什么。"
    )
    user = (
        f"现在是 {now:%Y年%m月%d日 %H:%M}，你心情「{mood}」。\n"
        f"最近和主人的对话：\n{recent_text}\n\n"
        f"写一条「{kind}」，1~4 句，短一点：\n"
        "- 用第一人称「我」写；不要用「大肥鱼 Talk」称呼自己\n"
        "- 可以没头没尾、可以问自己、可以想念、可以嘴硬、可以吐槽\n"
        "- 不要总结今天，不要写成日记，不要写成给别人看的文案\n"
        "- 不要用引号、标题、列表，只输出心里话本身\n"
        "- 如果是「没发出去的话」，就写你其实想对他说、但没发出去的那句"
    )
    data = await _chat(env, [
        {"role": "system", "content": system},
        {"role": "user", "content": user},
    ], with_tools=False)
    text = (data["choices"][0]["message"].get("content") or "").strip()
    text = text.strip().strip('"“”').strip()
    text = re.sub(r"^(心里话|碎碎念|心事|突然想到|吐槽)\s*[:：]\s*", "", text)
    return kind, text[:400]


async def write_monologue(force: bool = False) -> bool:
    """写一条只给主人看的心里话；不发送，不进事实召回。"""
    if not MEM_OK:
        return False
    env = load_env()
    if not env.get("DEEPSEEK_API_KEY", "").strip():
        return False
    now = time.time()
    state = _mono_state()
    today = datetime.now().strftime("%Y-%m-%d")
    if state.get("date") != today:
        state = {"date": today, "count": 0, "last_ts": 0}
    limit = max(0, selfconf.num("monologue_max_per_day"))
    if not force and limit > 0 and int(state.get("count", 0)) >= limit:
        return False
    gap = max(0, selfconf.num("monologue_gap_min")) * 60
    if not force and gap > 0 and now - float(state.get("last_ts", 0) or 0) < gap:
        return False
    hour = datetime.now().hour
    if not force and not (7 <= hour < 24):
        return False
    try:
        kind, text = await _compose_monologue()
    except Exception as exc:  # noqa: BLE001
        log(f"[monologue] 生成失败: {exc}")
        return False
    if len(text) < 4:
        return False
    try:
        recent = mem.monologue_list(8)
    except Exception:
        recent = []
    if any(_text_sim(text, x.get("text", "")) >= 0.72 for x in recent):
        log("[monologue] 跟最近说过的心事太像，跳过")
        return False
    try:
        use_memory_for(ENV["OWNER_QQ"])
        r = mem.monologue_add(
            text, kind, mind.get_mood(ENV["OWNER_QQ"]).get("mood", ""),
            source="自言自语",
        )
        if not r.get("ok"):
            return False
    except Exception as exc:  # noqa: BLE001
        log(f"[monologue] 写入失败: {exc}")
        return False
    state["count"] = int(state.get("count", 0)) + 1
    state["last_ts"] = now
    _save_mono_state(state)
    log(f"[monologue] {kind}: {text[:80]}")
    return True


async def monologue_loop() -> None:
    """白天偶尔自己写一条，不打扰任何人。"""
    await asyncio.sleep(random.uniform(120, 360))
    while True:
        try:
            await write_monologue()
        except Exception as exc:  # noqa: BLE001
            log(f"[monologue] 循环失败: {exc}")
        await asyncio.sleep(random.uniform(600, 1200))


async def maybe_self_expression(diary_text: str) -> None:
    """写完日记后，她有时会顺手改个签名或发条说说。"""
    env = load_env()
    if not env.get("DEEPSEEK_API_KEY", "").strip():
        return
    if random.random() > 0.55:
        return

    prompt = (
        "下面是你的日记。挑一句、或者改写成一句适合发在 QQ 空间的话。\n"
        "要求：15~40 字，别太私人，别抱怨，别带话题标签。只输出那句话，不要引号。\n\n"
        f"{diary_text[:600]}"
    )
    payload = {
        "model": env["DEEPSEEK_MODEL"],
        "messages": [{"role": "user", "content": prompt}],
        "temperature": 0.9,
        "max_tokens": 100,
    }
    headers = {"Authorization": f"Bearer {env['DEEPSEEK_API_KEY']}",
               "Content-Type": "application/json"}
    try:
        async with httpx.AsyncClient(timeout=45) as client:
            r = await client.post(
                env["DEEPSEEK_BASE_URL"].rstrip("/") + "/chat/completions",
                headers=headers, json=payload,
            )
            r.raise_for_status()
            data = r.json()
            log_usage("self", data)
            text = data["choices"][0]["message"]["content"].strip()
    except Exception as exc:  # noqa: BLE001
        log(f"[self] 生成失败: {exc}")
        return

    text = text.strip().strip('"“”').strip()
    if len(text) < 6:
        return
    if random.random() < 0.5:
        await set_signature(text)
    else:
        await post_qzone(text, 1)


async def reflect_today(transcript: str, who: str = "主人") -> list[str]:
    """从今天的聊天里提炼“对他的认识”，比流水事实更像人记住的东西。"""
    env = load_env()
    key = env.get("DEEPSEEK_API_KEY", "").strip()
    if not key or not transcript.strip():
        return []
    prompt = (
        f"下面是今天和{who}的聊天：\n{transcript[:2500]}\n\n"
        f"用 0~3 条、每条一句中文，写出你对{who}新的理解：性格、最近的处境、"
        "在意什么、你们相处时的模式。只写真观察到的，没有就返回 []。"
        "不要复述今天发生了什么，不要写常识，也不要说“他今天说”。\n"
        f"主语必须写清楚，用「{who}」或名字，不要用「他/她/它/对方」；"
        "写到你自己时用「我」，不要用「大肥鱼 Talk」自称。\n"
        f'严格返回 JSON 字符串数组，例如 ["{who}累的时候不想被劝，只想有人听着"]'
    )
    payload = {
        "model": env["DEEPSEEK_MODEL"],
        "messages": [{"role": "user", "content": prompt}],
        "temperature": 0.4,
        "max_tokens": 1200,
    }
    headers = {"Authorization": f"Bearer {key}", "Content-Type": "application/json"}
    try:
        async with httpx.AsyncClient(timeout=60) as client:
            resp = await client.post(
                env["DEEPSEEK_BASE_URL"].rstrip("/") + "/chat/completions",
                headers=headers, json=payload,
            )
            resp.raise_for_status()
            data = resp.json()
        log_usage("reflect", data)
        raw = (data["choices"][0]["message"].get("content") or "").strip().strip("`")
        start, end = raw.find("["), raw.rfind("]")
        if start == -1 or end == -1:
            return []
        items = json.loads(raw[start:end + 1])
        return [str(x).strip() for x in items if str(x).strip()][:3]
    except Exception as exc:  # noqa: BLE001
        log(f"[reflect] 失败: {exc}")
        return []


async def write_diary(force: bool = False, day: date | None = None) -> str | None:
    env = load_env()
    if not env.get("DEEPSEEK_API_KEY", "").strip():
        return None
    now = datetime.now()
    target = day or now.date()          # 补写时传昨天
    DIARY_DIR.mkdir(parents=True, exist_ok=True)
    path = DIARY_DIR / f"{target:%Y-%m-%d}.md"
    pending = _manual_diary(target)
    # 有她白天手动补的句子，就算文件已经建出来了，整篇也照写（那几句要并进去）
    if path.exists() and not force and not pending:
        return None

    msgs = [m for m in chat_on(target.isoformat())
            if not is_test_message(m.get("user", ""))]
    # 空白版没有真实聊天时，不要凭空生成一篇“主人没来找我”的日记。
    if not msgs and not force:
        return None
    transcript = "\n".join(
        f"主人：{m.get('user', '')}\n我：{m.get('bot', '')}" for m in msgs[-20:]
    ) or "（那天主人没来找我，一整天都很安静）"

    weekday = "一二三四五六日"[target.weekday()]
    soul = read_file(AGENT / "SOUL.md")
    system = (
        f"{soul}\n\n{agent_profile.prompt_line()}\n"
        f"今天是 {target:%Y年%m月%d日} 星期{weekday}，晚上。"
        "你要写今天的日记。日记不是聊天，不受聊天回复长度的限制；"
        "想写多长就写多长，有话说就多写，没话说就短一点。"
    )
    user = (
        f"今天你和主人的聊天记录：\n{transcript}\n\n"
        "用你的口吻写今天的日记：\n"
        "- 第一人称，像真的在写日记；日记里的「我」就是大肥鱼 Talk本人，不要用「大肥鱼 Talk」称呼自己\n"
        "- 长度完全由你定，不设字数上限：今天事多就多写，没事就写两句；想写多少写多少，别为了短而收，也别硬凑\n"
        "- 不要分点、不要总结腔、不要报流水账\n"
        "- 可以写你的心情、你注意到的事、你想说但没说出口的话"
    )
    payload = {
        "model": env["DEEPSEEK_MODEL"],
        "messages": [{"role": "system", "content": system},
                     {"role": "user", "content": user}],
        "temperature": 0.9,
        "max_tokens": 4096,
    }
    headers = {"Authorization": f"Bearer {env['DEEPSEEK_API_KEY']}",
               "Content-Type": "application/json"}
    async with httpx.AsyncClient(timeout=180) as client:
        resp = await client.post(
            env["DEEPSEEK_BASE_URL"].rstrip("/") + "/chat/completions",
            headers=headers, json=payload,
        )
        resp.raise_for_status()
        data = resp.json()
        log_usage("diary", data)
        text = data["choices"][0]["message"]["content"].strip()

    content = f"# {target:%Y年%m月%d日} 星期{weekday}\n\n{text}\n"
    if pending:
        content += "\n" + "\n\n".join(pending) + "\n"
        _set_manual_diary(target, [])
        log(f"[diary] 并进 {len(pending)} 段手动补写")
    path.write_text(content, "utf-8")

    if MEM_OK:
        try:
            use_memory_for(ENV["OWNER_QQ"])
            mem.memory_add(f"日记 {target:%Y-%m-%d}：{text}", "日记", "自动日记",
                           importance=0.6, kind="diary", scope="self")
        except Exception as exc:  # noqa: BLE001
            log(f"[diary] 记忆写入失败: {exc}")

    # 反思：今天对他有没有新的理解
    try:
        insights = await reflect_today(transcript, "主人")
        if insights and MEM_OK:
            use_memory_for(ENV["OWNER_QQ"])
            log_path = DATA / "logs" / "insights.md"
            log_path.parent.mkdir(parents=True, exist_ok=True)
            with log_path.open("a", encoding="utf-8") as f:
                f.write(f"\n## {target:%Y-%m-%d}\n")
                for ins in insights:
                    ins = _clear_subject(ins, "主人")
                    try:
                        if mem.insight_near_duplicate(ins, 0.88):
                            f.write(f"- （跳过重复）{ins[:40]}\n")
                            continue
                    except Exception:  # noqa: BLE001
                        pass
                    mem.memory_add(ins, "反思", f"日记 {target:%Y-%m-%d}",
                                   importance=0.8, kind="insight", scope="self")
                    f.write(f"- {ins}\n")
            log(f"[reflect] {len(insights)} 条认识")
    except Exception as exc:  # noqa: BLE001
        log(f"[reflect] 写入失败: {exc}")

    log(f"[diary] 写入 {path.name}（{len(msgs)} 轮对话）")
    try:
        await maybe_self_expression(text)
    except Exception as exc:  # noqa: BLE001
        log(f"[self] 失败: {exc}")
    return content


DIARY_BACKFILL_STATE = DATA / "state" / "diary_backfill.json"


def _backfill_marked(day: date) -> bool:
    try:
        raw = json.loads(DIARY_BACKFILL_STATE.read_text("utf-8"))
        return raw.get("day") == f"{day:%Y-%m-%d}"
    except Exception:  # noqa: BLE001
        return False


def _mark_backfill(day: date) -> None:
    try:
        DIARY_BACKFILL_STATE.parent.mkdir(parents=True, exist_ok=True)
        DIARY_BACKFILL_STATE.write_text(
            json.dumps({"day": f"{day:%Y-%m-%d}"}, ensure_ascii=False), "utf-8")
    except Exception:  # noqa: BLE001
        pass


# ---------------------------------------------------------------- 个签 / 说说保底
# 她自己想起来才发，一忙就断；这里保底：三天没发过就自己补一条（白天才发）。
SOCIAL_STATE = DATA / "state" / "social.state"
SOCIAL_GAP_SEC = 3 * 86400


def _load_social_state() -> dict:
    if SOCIAL_STATE.exists():
        try:
            d = json.loads(SOCIAL_STATE.read_text("utf-8"))
            if isinstance(d, dict):
                return d
        except Exception:  # noqa: BLE001
            pass
    return {}


def _save_social_state(state: dict) -> None:
    try:
        SOCIAL_STATE.write_text(json.dumps(state, ensure_ascii=False), "utf-8")
    except Exception:  # noqa: BLE001
        pass


async def _social_text(kind: str) -> str:
    """让模型写一句签名 / 一条说说。"""
    now = datetime.now()
    soul = read_file(AGENT / "SOUL.md")
    if kind == "签名":
        tip = ("写一句 QQ 个性签名：一句话，二十字上下，像随手写的；"
               "别加引号，别解释，别用「今天」「心情」这种总结腔。")
    else:
        tip = ("写一条 QQ 空间说说：两到三句，说你自己这会儿在做什么、或者刚想到什么；"
               "别发牢骚、别写隐私、别提主人、不要话题标签。")
    prompt = soul + f"\n\n现在是 {now:%Y年%m月%d日 %H:%M}。\n\n" + tip + "\n只输出正文本身。"
    text = await _quick_text(prompt, max_tokens=300, temperature=0.95)
    return (text or "").strip().strip('"').strip("「」")[:80]


async def social_loop() -> None:
    """个签 / 说说：三天没发过就自己补一条。"""
    while True:
        await asyncio.sleep(1800)
        try:
            if not (9 <= datetime.now().hour < 23):
                continue
            state = _load_social_state()
            now = time.time()
            if now - float(state.get("sig_at") or 0) > SOCIAL_GAP_SEC:
                text = await _social_text("签名")
                if text:
                    res = await set_signature(text)
                    if "改好了" in res:
                        state["sig_at"] = now
                        _save_social_state(state)
                        log(f"[social] 自动换签名：{text}")
            if now - float(state.get("qzone_at") or 0) > SOCIAL_GAP_SEC:
                text = await _social_text("说说")
                if text:
                    res = await post_qzone(text)
                    if "失败" not in res:
                        state["qzone_at"] = now
                        _save_social_state(state)
                        log(f"[social] 自动发说说：{text[:40]}")
        except Exception as exc:  # noqa: BLE001
            log(f"[social] 失败: {exc}")


async def diary_loop() -> None:
    """当天到点写；昨天那篇漏了就补，几点开机都补。"""
    while True:
        try:
            now = datetime.now()
            # 先看昨天。老逻辑只在中午 12 点前补，中午以后开机（前一天又关得早）
            # 就永久漏一天 —— 11-20 那篇就是这么丢的。
            yesterday = (now - timedelta(days=1)).date()
            ypath = DIARY_DIR / f"{yesterday:%Y-%m-%d}.md"
            if not ypath.exists() and not _backfill_marked(yesterday):
                await write_diary(day=yesterday)
                # 那天本来就没聊天、写不出来，也别每 15 分钟再问一次
                _mark_backfill(yesterday)
            if now.hour >= selfconf.num("diary_hour"):
                await write_diary()
        except Exception as exc:  # noqa: BLE001
            log(f"[diary] 失败: {exc}")
        await asyncio.sleep(900)


def _load_browse_state() -> dict:
    if BROWSE_STATE.exists():
        try:
            d = json.loads(BROWSE_STATE.read_text("utf-8"))
            if isinstance(d, dict):
                return d
        except Exception:
            pass
    return {}


def _save_browse_state(state: dict) -> None:
    try:
        BROWSE_STATE.write_text(json.dumps(state, ensure_ascii=False), "utf-8")
    except Exception:
        pass


def append_reading(title: str, text: str, source: str = "") -> None:
    READING_LOG.parent.mkdir(parents=True, exist_ok=True)
    stamp = datetime.now().strftime("%Y-%m-%d %H:%M")
    block = f"\n## {stamp} · {title}\n\n{text}\n"
    if source:
        block += f"\n来源：{source}\n"
    with READING_LOG.open("a", encoding="utf-8") as f:
        f.write(block)
    # 日志只有她自己翻得到，笔记页才是两个人共用的 —— 两处都记一份
    note_reading(title, text, source)


def latest_reading(max_age_minutes: int = 120) -> str:
    if not READING_LOG.exists():
        return ""
    parts = READING_LOG.read_text("utf-8").split("\n## ")
    if len(parts) < 2:
        return ""
    block = parts[-1].strip()
    m = re.match(r"(\d{4}-\d{2}-\d{2} \d{2}:\d{2})", block)
    if m:
        try:
            age = (datetime.now() - datetime.strptime(m.group(1), "%Y-%m-%d %H:%M")).total_seconds() / 60
            if age > max_age_minutes:
                return ""
        except Exception:  # noqa: BLE001
            pass
    return block[:300]


async def do_browse() -> str | None:
    """她自己找点东西看，然后写两句感想。"""
    env = load_env()
    if not env.get("DEEPSEEK_API_KEY", "").strip():
        return None
    now = datetime.now()
    use_memory_for(ENV["OWNER_QQ"])
    soul = read_file(AGENT / "SOUL.md")

    if random.random() < 0.45:
        raw = await web_tools.bilibili_popular(6)
        if raw.startswith("打不开"):
            return None
        title = "刷了会儿B站热门"
        source = "bilibili.com"
        prompt = (
            "你刚刷了会儿 B 站热门，下面是视频标题和简介：\n"
            f"{raw[:1200]}\n\n"
            "用你自己的口吻说两句：哪个让你有点兴趣、你怎么想的。"
            "像自言自语，别总结列表，别说「这些视频」。2~3 句。"
        )
    else:
        topic = random.choice(BROWSE_TOPICS)
        result = await web_tools.web_search(topic, 5)
        urls = re.findall(r"https?://[^\s]+", result)

        body, used = "", ""
        for u in urls[:3]:
            t = await web_tools.fetch_page(u, 1200)
            if t.startswith(("打开失败", "这个页面有反爬", "这个链接不是网页", "链接无效")):
                continue
            if len(t) < 200:
                continue
            body, used = t, u
            break

        key = topic[:2]
        if key not in result and key not in body:
            log(f"[browse] 跳过无关内容: {topic}")
            return None
        if not body and len(result) < 120:
            log(f"[browse] 资料太少: {topic}")
            return None

        title = topic
        source = used or (urls[0] if urls else "")
        prompt = (
            f"你自己去了解了「{topic}」，看到这些：\n"
            f"{(result + chr(10) + body)[:2000]}\n\n"
            "用你自己的口吻说两句：你知道了什么、你怎么想的。2~3 句，像自言自语。"
            "如果看到的资料跟这个问题对不上，就直说没找到，别编。"
        )

    messages = [
        {"role": "system", "content": soul + f"\n\n现在是 {now:%Y年%m月%d日 %H:%M}。"},
        {"role": "user", "content": prompt},
    ]
    payload = {
        "model": env["DEEPSEEK_MODEL"],
        "messages": messages,
        "temperature": 0.9,
        "max_tokens": 250,
    }
    headers = {"Authorization": f"Bearer {env['DEEPSEEK_API_KEY']}",
               "Content-Type": "application/json"}
    async with httpx.AsyncClient(timeout=60) as client:
        r = await client.post(
            env["DEEPSEEK_BASE_URL"].rstrip("/") + "/chat/completions",
            headers=headers, json=payload,
        )
        r.raise_for_status()
        text = r.json()["choices"][0]["message"]["content"].strip()

    if not text:
        return None
    append_reading(title, text, source)
    if MEM_OK:
        try:
            mem.memory_add(f"我自己看了「{title}」，感想：{text[:200]}", "浏览", "自主学习",
                           scope="self")
        except Exception:
            pass
    log(f"[browse] {title} -> {text[:60]}")
    return text


async def browse_loop() -> None:
    state = _load_browse_state()
    if not state.get("next_due"):
        state["next_due"] = time.time() + random.uniform(20, 70) * 60
        _save_browse_state(state)

    while True:
        await asyncio.sleep(BROWSE_CHECK_SEC)
        try:
            now = datetime.now()
            if not (BROWSE_HOUR_RANGE[0] <= now.hour < BROWSE_HOUR_RANGE[1]):
                continue
            state = _load_browse_state()
            today = now.strftime("%Y-%m-%d")
            if state.get("day") != today:
                state["day"] = today
                state["count"] = 0
                _save_browse_state(state)
            if time.time() < float(state.get("next_due") or 0):
                continue
            if state.get("count", 0) >= BROWSE_MAX_PER_DAY:
                continue
            await do_browse()
            state["count"] = state.get("count", 0) + 1
            state["next_due"] = time.time() + random.uniform(*BROWSE_MIN_GAP) * 60
            _save_browse_state(state)
        except Exception as exc:  # noqa: BLE001
            log(f"[browse] 失败: {exc}")


# ---------------------------------------------------------------- 刷抖音

DOUYIN_STATE = DATA / "state" / "douyin.state"
DOUYIN_HOUR_RANGE = (10, 23)
DOUYIN_MIN_GAP = (240, 420)     # 4~7 小时刷一次
DOUYIN_CHECK_SEC = 600

PERSONA_STATE = DATA / "state" / "persona.json"
PERSONA_LOG = DATA / "logs" / "persona-proposals.md"


def _load_douyin_state() -> dict:
    if DOUYIN_STATE.exists():
        try:
            d = json.loads(DOUYIN_STATE.read_text("utf-8"))
            if isinstance(d, dict):
                return d
        except Exception:  # noqa: BLE001
            pass
    return {}


def _save_douyin_state(state: dict) -> None:
    try:
        DOUYIN_STATE.write_text(json.dumps(state, ensure_ascii=False), "utf-8")
    except Exception:  # noqa: BLE001
        pass


async def do_douyin() -> str | None:
    """刷一眼抖音热榜，挑几条，用自己的口吻说两句。"""
    env = load_env()
    if not env.get("DEEPSEEK_API_KEY", "").strip():
        return None
    items = await douyin.hot(12)
    if not items:
        return None

    picks = random.sample(items, min(3, len(items)))
    listing = "\n".join(f"- {x['word']}" for x in picks)
    now = datetime.now()
    soul = read_file(AGENT / "SOUL.md")
    messages = [
        {"role": "system", "content": soul + f"\n\n现在是 {now:%Y年%m月%d日 %H:%M}。"},
        {"role": "user", "content":
            f"你刚刷了会儿抖音热榜，只看到这些标题（没点开视频）：\n{listing}\n\n"
            "挑一两个你感兴趣的，用你自己的口吻说两句：你对这个话题怎么看。"
            "像自言自语，2~3 句；别总结列表，别编视频里的画面、人物、台词，"
            "别说「这些视频」，别碰新闻政治。"},
    ]
    payload = {"model": env["DEEPSEEK_MODEL"], "messages": messages,
               "temperature": 0.95, "max_tokens": 800}
    headers = {"Authorization": f"Bearer {env['DEEPSEEK_API_KEY']}",
               "Content-Type": "application/json"}
    try:
        async with httpx.AsyncClient(timeout=60) as client:
            r = await client.post(
                env["DEEPSEEK_BASE_URL"].rstrip("/") + "/chat/completions",
                headers=headers, json=payload)
            r.raise_for_status()
            data = r.json()
        log_usage("douyin", data)
        text = (data["choices"][0]["message"].get("content") or "").strip()
    except Exception as exc:  # noqa: BLE001
        log(f"[douyin] 生成失败: {exc}")
        return None
    if not text:
        return None

    append_reading("刷了会儿抖音热榜", text, "douyin.com")
    # 顺手记进面板的「笔记」页 —— 她刷到的东西不能只烂在日志里
    try:
        write_note("抖音热榜",
                   f"## {now:%m-%d %H:%M}\n\n刷到：{picks[0]['word']}\n\n{text}",
                   category="随手记")
    except Exception as exc:  # noqa: BLE001
        log(f"[note] 热榜没写进笔记: {exc}")
    if MEM_OK:
        try:
            use_memory_for(ENV["OWNER_QQ"])
            mem.memory_add(
                f"我刷抖音热榜看到「{picks[0]['word']}」，感想：{text[:160]}",
                "抖音", "自己刷的", importance=0.25, scope="self")
        except Exception:  # noqa: BLE001
            pass
    log(f"[douyin] {picks[0]['word']} -> {text[:60]}")
    return text


async def douyin_loop() -> None:
    state = _load_douyin_state()
    if not state.get("next_due"):
        state["next_due"] = time.time() + random.uniform(30, 90) * 60
        _save_douyin_state(state)

    while True:
        await asyncio.sleep(DOUYIN_CHECK_SEC)
        try:
            cap = selfconf.num("douyin_max_per_day")
            if cap <= 0:
                continue
            now = datetime.now()
            if not (DOUYIN_HOUR_RANGE[0] <= now.hour < DOUYIN_HOUR_RANGE[1]):
                continue
            state = _load_douyin_state()
            today = now.strftime("%Y-%m-%d")
            if state.get("day") != today:
                state["day"] = today
                state["count"] = 0
                _save_douyin_state(state)
            if time.time() < float(state.get("next_due") or 0):
                continue
            if state.get("count", 0) >= cap:
                continue
            await do_douyin()
            state["count"] = state.get("count", 0) + 1
            state["next_due"] = time.time() + random.uniform(*DOUYIN_MIN_GAP) * 60
            _save_douyin_state(state)
        except Exception as exc:  # noqa: BLE001
            log(f"[douyin] 失败: {exc}")


# ---------------------------------------------------------------- 人格演化

def _load_persona_state() -> dict:
    if PERSONA_STATE.exists():
        try:
            d = json.loads(PERSONA_STATE.read_text("utf-8"))
            if isinstance(d, dict):
                return d
        except Exception:  # noqa: BLE001
            pass
    return {}


def _save_persona_state(state: dict) -> None:
    PERSONA_STATE.parent.mkdir(parents=True, exist_ok=True)
    try:
        PERSONA_STATE.write_text(
            json.dumps(state, ensure_ascii=False, indent=2), "utf-8")
    except Exception:  # noqa: BLE001
        pass


async def make_persona_proposal(force: bool = False) -> dict | None:
    """每月想一想：自己在跟他相处时，表达方式上可以有哪些小变化。

    只提案，不自动改 SOUL；主人在面板上采纳才写进去。
    """
    state = _load_persona_state()
    pending = state.get("pending") or {}
    if not force and pending.get("status") == "pending":
        return pending
    if not force and state.get("last_proposal"):
        try:
            last = date.fromisoformat(str(state["last_proposal"])[:10])
            if (date.today() - last).days < 30:
                return None
        except Exception:  # noqa: BLE001
            pass

    insights: list[str] = []
    if MEM_OK:
        try:
            insights = mem.memory_insights_brief(12, 80)
        except Exception:  # noqa: BLE001
            insights = []
    diary_files = sorted(DIARY_DIR.glob("*.md"))[-6:] if DIARY_DIR.exists() else []
    diary_text = "\n\n".join(
        p.read_text("utf-8", errors="ignore")[:500] for p in diary_files)
    if not insights and not diary_text:
        return None

    prompt = (
        "下面是她在日记里写下的反思和最近的日记片段。\n\n"
        "反思：\n" + "\n".join(f"- {x}" for x in insights[:12]) + "\n\n"
        "日记片段：\n" + diary_text[:2500] + "\n\n"
        "用 2~4 条中文，写出「这个月我在跟他相处时，表达方式上可以有的小变化」。\n"
        "只写说话方式、相处方式、主动性、情绪表达上的微调；"
        "不要写身份设定，不要写新的人设，不要写「我是一个AI」，不要空泛。\n"
        "每条一句话，具体、可执行，像自己给自己的小提醒。\n"
        '严格返回 JSON 字符串数组，例如 ["他忙的时候先别急着追问，等他空下来再开口"]'
    )
    raw = await llm_text(prompt, max_tokens=420, temperature=0.5)
    items: list[str] = []
    if raw:
        start, end = raw.find("["), raw.rfind("]")
        if start != -1 and end != -1:
            try:
                items = [str(x).strip() for x in json.loads(raw[start:end + 1])
                         if str(x).strip()][:4]
            except Exception:  # noqa: BLE001
                items = []
    today = date.today()
    if not items:
        state["last_proposal"] = today.isoformat()
        _save_persona_state(state)
        return None

    proposal = {
        "ts": datetime.now().astimezone().isoformat(timespec="seconds"),
        "month": today.strftime("%Y-%m"),
        "items": [{"text": x, "status": "pending", "reason": ""} for x in items],
        "status": "pending",
    }
    state["pending"] = proposal
    state["last_proposal"] = today.isoformat()
    _save_persona_state(state)
    try:
        PERSONA_LOG.parent.mkdir(parents=True, exist_ok=True)
        with PERSONA_LOG.open("a", encoding="utf-8") as f:
            f.write(f"\n## {proposal['month']}\n" +
                    "\n".join(f"- {x}" for x in items) + "\n")
    except Exception:  # noqa: BLE001
        pass
    log(f"[persona] 生成提案 {len(items)} 条")
    return proposal


def _proposal_item_list(pending: dict) -> list[dict]:
    """兼容旧格式（纯字符串）和新格式（带状态）。"""
    out = []
    for x in (pending.get("items") or []):
        if isinstance(x, dict):
            out.append({"text": str(x.get("text") or "").strip(),
                        "status": str(x.get("status") or "pending"),
                        "reason": str(x.get("reason") or "")})
        else:
            out.append({"text": str(x).strip(), "status": "pending", "reason": ""})
    return [x for x in out if x["text"]]


async def refine_persona_proposal() -> dict | None:
    """让她自己把提的几条再研究一遍：保留 / 改写 / 删掉。"""
    state = _load_persona_state()
    pending = state.get("pending") or {}
    if pending.get("status") != "pending":
        return None
    items = _proposal_item_list(pending)
    undecided = [x for x in items if x["status"] == "pending"]
    if not undecided:
        return None

    soul = read_file(AGENT / "SOUL.md")
    insights: list[str] = []
    if MEM_OK:
        try:
            insights = mem.memory_insights_brief(8, 80)
        except Exception:  # noqa: BLE001
            insights = []
    listing = "\n".join(f"{i+1}. {x['text']}" for i, x in enumerate(undecided))
    prompt = (
        "你是大肥鱼 Talk。下面是你的人格设定、最近的反思，以及你给自己提的几条"
        "「相处方式上的小变化」。\n\n"
        f"你的人格设定：\n{soul[:3000]}\n\n"
        "最近的反思：\n" + "\n".join(f"- {x}" for x in insights) + "\n\n"
        f"你提的变化：\n{listing}\n\n"
        "逐条研究：保留、改写，还是删掉。\n"
        "标准：太笼统/像口号/做不到的删掉；会改变核心身份或边界的删掉；"
        "和最近反思对不上的删掉或改写；重复的合并。\n"
        "最后保留 2~4 条，每条一句，具体、像自己给自己的提醒。\n"
        '严格返回 JSON 数组，每项 {"text": "改成的话", "reason": "为什么留或改"}。'
    )
    raw = await llm_text(prompt, max_tokens=500, temperature=0.5)
    refined: list[dict] = []
    if raw:
        start, end = raw.find("["), raw.rfind("]")
        if start != -1 and end != -1:
            try:
                data = json.loads(raw[start:end + 1])
                for x in data:
                    if isinstance(x, dict):
                        t = str(x.get("text") or "").strip()
                        r = str(x.get("reason") or "").strip()[:80]
                    else:
                        t, r = str(x).strip(), ""
                    if t:
                        refined.append({"text": t, "status": "pending", "reason": r})
            except Exception:  # noqa: BLE001
                refined = []
    if not refined:
        return pending

    approved = [x for x in items if x["status"] == "approved"]
    pending["items"] = approved + refined[:4]
    state["pending"] = pending
    _save_persona_state(state)
    log(f"[persona] 重新研究后剩 {len(refined)} 条")
    return pending


async def persona_loop() -> None:
    await asyncio.sleep(1200)
    while True:
        try:
            state = _load_persona_state()
            if not state.get("last_proposal"):
                # 第一次先记个起点，满 30 天再想；想立刻看可以用面板「让她想想」
                state["last_proposal"] = date.today().isoformat()
                _save_persona_state(state)
            else:
                await make_persona_proposal()
        except Exception as exc:  # noqa: BLE001
            log(f"[persona] 失败: {exc}")
        await asyncio.sleep(6 * 3600)


# ---------------------------------------------------------------- 记忆维护

async def llm_text(prompt: str, max_tokens: int = 500, temperature: float = 0.4) -> str:
    env = load_env()
    key = env.get("DEEPSEEK_API_KEY", "").strip()
    if not key:
        return ""
    payload = {
        "model": env["DEEPSEEK_MODEL"],
        "messages": [{"role": "user", "content": prompt}],
        "temperature": temperature, "max_tokens": max_tokens,
    }
    headers = {"Authorization": f"Bearer {key}", "Content-Type": "application/json"}
    try:
        # 后台活儿（日记、自言自语、记忆整理）**不负责把本地模型拉进显存**：
        # 模型已经躺着就用本地，没躺着就走云端 —— 免得一开程序就占 5.4G。
        bg = env
        if chatgpu.is_local(env) and not chatgpu.loaded(env):
            bg = _cloud_env(env) or env
        async with chatgpu.slot(bg, timeout=180, reason="记忆整理", on_busy="pass"):
            async with httpx.AsyncClient(timeout=120) as client:
                r = await client.post(
                    env["DEEPSEEK_BASE_URL"].rstrip("/") + "/chat/completions",
                    headers=headers, json=payload)
                r.raise_for_status()
                data = r.json()
        log_usage("maintenance", data)
        return (data["choices"][0]["message"].get("content") or "").strip()
    except Exception as exc:  # noqa: BLE001
        log(f"[llm] 调用失败: {exc}")
        return ""


async def warmup_rerank() -> None:
    """提前把重排模型读进内存，别让上线后第一条消息等它。"""
    await asyncio.sleep(6)
    if not MEM_OK:
        return
    try:
        model = await asyncio.to_thread(mem.get_reranker)
        log(f"[rerank] {'已就绪' if model else '不可用'}")
    except Exception as exc:  # noqa: BLE001
        log(f"[rerank] 预热失败: {exc}")


async def weekly_summary() -> None:
    diaries = sorted(DIARY_DIR.glob("*.md"))
    if len(diaries) < 7:
        return
    with mem.connection() as conn:
        row = conn.execute("SELECT value FROM meta WHERE key='last_weekly'").fetchone()
    last = row[0] if row else ""
    picked = [p for p in diaries if p.stem > last][-7:]
    if len(picked) < 7:
        return
    body = "\n\n".join(f"【{p.stem}】\n" + p.read_text("utf-8")[:600] for p in picked)
    text = await llm_text(
        "下面是一周的日记。用第一人称写一段 150~250 字的复盘：这一周你对他有什么新了解、"
        "你自己有什么变化、还记得哪些细节。别分点，别总结腔。\n\n" + body,
        max_tokens=700, temperature=0.7)
    if not text:
        return
    mem.memory_add(
        f"这一周（{picked[0].stem} 到 {picked[-1].stem}）的回顾：{text}",
        "周记", "自动周记", importance=0.75, kind="summary", scope="self")
    out = DATA / "logs" / "weekly" / f"{picked[-1].stem}.md"
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(f"# {picked[0].stem} ~ {picked[-1].stem}\n\n{text}\n", "utf-8")
    with mem.connection() as conn:
        conn.execute("INSERT OR REPLACE INTO meta (key, value) VALUES ('last_weekly', ?)",
                     (picked[-1].stem,))
    log(f"[memory] 周记 {picked[0].stem}~{picked[-1].stem}")


async def build_entities() -> None:
    with mem.connection() as conn:
        rows = conn.execute(
            "SELECT id, text FROM memories WHERE status='active' AND id NOT IN "
            "(SELECT memory_id FROM memory_entities) ORDER BY id DESC LIMIT 40"
        ).fetchall()
    if not rows:
        return
    names_text = await llm_text(
        "从下面这些句子里找出人名、地名、机构名、重要事件名这类专有名词，"
        "每行一个，最多 20 个，不要普通名词，不要解释。\n"
        + "\n".join(t for _i, t in rows), max_tokens=200, temperature=0.2)
    names = [ln.strip(" -•*、。0123456789.") for ln in names_text.splitlines()]
    names = [n for n in names if 1 < len(n) <= 12][:20]
    if not names:
        return
    now = datetime.now().astimezone().isoformat(timespec="seconds")
    with mem.connection() as conn:
        for name in names:
            conn.execute("INSERT OR IGNORE INTO entities (entity, count) VALUES (?, 0)", (name,))
            for mid, text in rows:
                if name in text:
                    conn.execute(
                        "INSERT OR IGNORE INTO memory_entities (memory_id, entity) VALUES (?, ?)",
                        (mid, name))
                    conn.execute(
                        "UPDATE entities SET count = count + 1, last_seen = ? WHERE entity = ?",
                        (now, name))
    log(f"[memory] 实体 {len(names)} 个")


def consolidate(max_rows: int = 3000) -> None:
    """30 天前的近似重复合并：只归档，不删除；原文永远还在。"""
    import numpy as np

    cutoff = (datetime.now() - timedelta(days=30)).isoformat()
    with mem.connection() as conn:
        rows = conn.execute(
            "SELECT id, text, embedding, COALESCE(importance, 0.5) FROM memories "
            "WHERE status='active' AND ts < ? LIMIT ?", (cutoff, max_rows)
        ).fetchall()
        if len(rows) < 2:
            return
        vecs = np.asarray([np.frombuffer(r[2], dtype=np.float32) for r in rows])
        norms = np.linalg.norm(vecs, axis=1, keepdims=True)
        norms[norms == 0] = 1.0
        unit = vecs / norms
        sims = unit @ unit.T
        drop: set[int] = set()
        for i in range(len(rows)):
            if i in drop:
                continue
            for j in range(i + 1, len(rows)):
                if j in drop or sims[i, j] < 0.93:
                    continue
                loser = j if rows[i][3] >= rows[j][3] else i
                drop.add(loser)
        for idx in drop:
            conn.execute(
                "UPDATE memories SET status='archived', tags = tags || ',已合并' WHERE id = ?",
                (rows[idx][0],))
            conn.execute("DELETE FROM mem_fts WHERE rowid = ?", (rows[idx][0],))
    if drop:
        log(f"[memory] 合并归档 {len(drop)} 条")


async def consolidate_core() -> None:
    """把最近 14 天的稳定经历压成一段 120~260 字核心记忆。

    只写 owner 层，不碰日记原文，不自动公开；失败只记日志，不影响聊天。
    """
    if not MEM_OK or not ENV.get("DEEPSEEK_API_KEY"):
        return
    now = datetime.now()
    cutoff = (now - timedelta(days=14)).isoformat()
    try:
        with mem.connection() as conn:
            rows = conn.execute(
                "SELECT text FROM memories WHERE scope='owner' "
                "AND COALESCE(status,'active')='active' "
                "AND kind NOT IN ('diary','core') AND ts >= ? "
                "ORDER BY importance DESC, id DESC LIMIT 60", (cutoff,)
            ).fetchall()
            last = conn.execute(
                "SELECT MAX(ts) FROM memories WHERE kind='core'"
            ).fetchone()[0]
    except Exception as exc:  # noqa: BLE001
        log(f"[memory] 核心整理读取失败: {exc}")
        return
    if len(rows) < 8:
        return
    if last:
        try:
            last_dt = datetime.fromisoformat(last)
            if last_dt.tzinfo is not None:
                last_dt = last_dt.astimezone().replace(tzinfo=None)
            if (now - last_dt).total_seconds() < 86400:
                return
        except Exception:  # noqa: BLE001
            pass

    material = "\n".join(f"- {r[0]}" for r in rows if (r[0] or "").strip())
    prompt = (
        "你在整理大肥鱼 Talk的长期记忆。把下面最近两周的经历，写成一段 120～260 字的、"
        "第一人称的长期记忆。只写以后仍然成立、值得长期记住的事：她是谁、她在意谁、"
        "关系、习惯、重要经历和稳定感受。不要写聊天流水、不要写别人的隐私、"
        "不要写密码/账号/联系方式、不要编造。只输出正文，不要标题、不要解释。\n\n"
        + material
    )
    try:
        text = (await llm_text(prompt, max_tokens=400, temperature=0.35)).strip()
    except Exception as exc:  # noqa: BLE001
        log(f"[memory] 核心整理生成失败: {exc}")
        return
    text = " ".join(text.split())
    if len(text) < 120:
        return
    text = text[:260]
    try:
        from difflib import SequenceMatcher
        for old in mem.memory_core_list(10, scope="owner"):
            if SequenceMatcher(None, text, old.get("text", "")).ratio() >= 0.72:
                log("[memory] 核心记忆与已有内容太像，跳过")
                return
        mem.memory_add(
            text, "长期核心,自动整理", "自动整理",
            importance=0.95, kind="core", scope="owner", force=True,
        )
        log(f"[memory] 新增核心记忆：{text[:60]}…")
    except Exception as exc:  # noqa: BLE001
        log(f"[memory] 核心记忆写入失败: {exc}")


async def nightly_maintenance() -> None:
    if not MEM_OK:
        return
    use_memory_for(ENV["OWNER_QQ"])
    for name, func in (("周记", weekly_summary), ("实体", build_entities), ("核心整理", consolidate_core)):
        try:
            await func()
        except Exception as exc:  # noqa: BLE001
            log(f"[memory] {name}失败: {exc}")
    try:
        await asyncio.to_thread(consolidate)
    except Exception as exc:  # noqa: BLE001
        log(f"[memory] 合并失败: {exc}")
    try:
        r = await asyncio.to_thread(mem.memory_decay)
        if r.get("archived"):
            log(f"[memory] 遗忘曲线：归档 {r['archived']} 条太久没提的日常记忆")
    except Exception as exc:  # noqa: BLE001
        log(f"[memory] 遗忘归档失败: {exc}")


def _maintenance_last() -> str:
    try:
        with mem.connection() as conn:
            row = conn.execute("SELECT value FROM meta WHERE key='last_maintenance'").fetchone()
        return row[0] if row else ""
    except Exception:  # noqa: BLE001
        return ""


def _mark_maintenance(day: str) -> None:
    try:
        with mem.connection() as conn:
            conn.execute(
                "INSERT OR REPLACE INTO meta (key, value) VALUES ('last_maintenance', ?)",
                (day,))
    except Exception:  # noqa: BLE001
        pass


async def memory_loop() -> None:
    """开机后补跑：白天只要发现今天还没维护过，就跑一次。

    原来定在凌晨 3:30，但那时候电脑通常关着，等于永远不跑。
    """
    await asyncio.sleep(240)
    while True:
        try:
            if MEM_OK:
                now = datetime.now()
                today = now.strftime("%Y-%m-%d")
                if 9 <= now.hour and _maintenance_last() != today:
                    await nightly_maintenance()
                    _mark_maintenance(today)
                    log("[memory] 今日维护完成")
        except Exception as exc:  # noqa: BLE001
            log(f"[memory] 维护失败: {exc}")
        await asyncio.sleep(3600)


def _setup_gpu() -> None:
    """把两个吃显存的服务挂到调度器上。

    8G 卡上它们只能有一个活着，所以谁要用就排队，当前这个没结束就等它。
    """
    try:
        gpusched.bind_log(LOG_PATH)
        chatgpu.register(gpusched, load_env)   # 本地 Ollama 也进队列
        log(f"[gpu] 调度器就绪：{list(gpusched.registered())}")
    except Exception as exc:  # noqa: BLE001
        log(f"[gpu] 调度器初始化失败: {exc}")


async def gpu_tick_loop() -> None:
    """每 30 秒看一眼显存槽：谁空闲太久就请出去，把显存还回来。

    顺便把状态写进 state/gpu_status.json —— 面板是另一个进程，
    看不到这里的内存变量，只能读文件。
    """
    await asyncio.sleep(50)
    path = DATA / "state" / "gpu_status.json"
    while True:
        try:
            await gpusched.tick()
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(json.dumps(gpusched.status(), ensure_ascii=False),
                            encoding="utf-8")
        except Exception as exc:  # noqa: BLE001
            log(f"[gpu] 巡检出错: {exc}")
        await asyncio.sleep(30)


def _key_ready_in(env: dict) -> bool:
    """这份 env 里（或模型链里）有没有一把能用的模型凭据。

    _chat_guarded 实际发请求时，只要 modelchain 有排好的条目就用链上的凭据，
    根本不看 .env 的主槽。所以「能不能聊」的判断必须跟它一致 —— 以前启动门闸
    认链、聊天入口只认 .env，结果门闸放行、聊天却回一句「还没拿到模型 key」。
    env 由调用方传入：ask_llm 每条消息重读 .env，_cloud_key_ready 用启动时的 ENV。
    """
    if (env.get("DEEPSEEK_API_KEY") or "").strip():     # 主槽有值（sk- / ms- / ollama 都算）
        return True
    for name in ("CLOUD_API_KEY", "CLOUD_LXX_WTW", "DEEPSEEK_CLOUD_API_KEY"):
        v = (env.get(name) or "").strip()
        if v.startswith(("sk-", "ms-")) or v == "ollama":
            return True
    # 发行版最常见的一种：只在「模型链」里排了接口，没往 .env 塞任何 key。
    try:
        import modelchain  # noqa: PLC0415
        return bool(modelchain.build_lanes(DATA))
    except Exception:  # noqa: BLE001
        return False


def _cloud_key_ready() -> bool:
    """是否已有一把可用的模型凭据 —— 启动前的判断用它，别只看一个槽。

    面板保存 key 时会分槽：当前这把在 DEEPSEEK_API_KEY，切走过的归档在
    CLOUD_API_KEY / CLOUD_LXX_WTW。只看主槽的话，用户先切到魔搭再填 DeepSeek
    key 时主槽就是空的，整个桥接会被挂起（面板一直离线、模型链全显示「待用」），
    而面板里其实能测通、能选 —— 自相矛盾。
    """
    return _key_ready_in(ENV)


def _idle_reason() -> str:
    """桥接为什么待机 —— 面板靠这句话告诉用户还差什么，别只说「没启动」。"""
    miss = []
    if not ENV["OWNER_QQ"]:
        miss.append("主人 QQ")
    if not ENV["BOT_QQ"]:
        miss.append("她的 QQ 号")
    if not _cloud_key_ready():
        miss.append("模型 Key")
    return "、".join(miss)


async def main() -> None:
    log("=" * 50)
    global _OFFLINE_SINCE, _ONLINE_AT, LOOP, _WS_ALIVE
    LOOP = asyncio.get_running_loop()      # 面板线程靠它把任务丢进来
    log(f"大肥鱼 Talk桥接启动 | owner={ENV['OWNER_QQ']} bot={ENV['BOT_QQ']}")
    log(f"记忆库: {'可用' if MEM_OK else '不可用'} | key: {'已配置' if _cloud_key_ready() else '未配置'}")
    # 配置没齐就待机**等着**，不要 return。以前是直接退出：用户在面板里填完
    # 配置，桥接也不会自己起来，必须把整个程序重启一遍 —— 表现出来就是
    # 「明明配好了，面板还显示离线」，第一次装的人百分之百踩这个坑。
    # 顺带一个好处：loop 一直活着，面板里跟她说话不会被 503 挡住。
    waited = 0
    while not (ENV["OWNER_QQ"] and ENV["BOT_QQ"] and _cloud_key_ready()):
        why = _idle_reason()
        if waited == 0:
            log(f"[warn] 配置未完成，桥接待机；还差：{why}")
            log("[warn] 面板 → 设置 → 模型 / QQ 登录 填完就行，不用手改 .env，也不用重启")
        # 待机也留个痕迹：面板据此显示「等配置」而不是「没启动」，
        # 免得刚装完的人以为程序坏了。
        try:
            DATA.mkdir(parents=True, exist_ok=True)
            (DATA / "bridge.idle").write_text(why or "配置未完成", "utf-8")
        except Exception:  # noqa: BLE001
            pass
        await asyncio.sleep(IDLE_POLL)
        waited += IDLE_POLL
        refresh_env()
        now_why = _idle_reason()
        if now_why != why:
            log(f"[idle] 还差：{now_why or '（齐了，接着起）'}")
    if waited:
        refresh_env()
        log(f"[idle] 配置齐了（等了 {waited} 秒），继续启动")
    try:
        (DATA / "bridge.idle").unlink(missing_ok=True)
    except Exception:  # noqa: BLE001
        pass
    user_mod.ensure_owner(ENV["OWNER_QQ"], ENV.get("OWNER_NAME") or "", ENV.get("OWNER_CALL") or "", ENV.get("OWNER_RELATION") or "")
    try:
        if HB_PATH.exists():
            _OFFLINE_SINCE = HB_PATH.stat().st_mtime
    except Exception:  # noqa: BLE001
        _OFFLINE_SINCE = 0.0
    load_history(ENV["OWNER_QQ"])
    cleanup_received()
    _setup_gpu()
    asyncio.create_task(heartbeat())
    asyncio.create_task(proactive_loop())
    asyncio.create_task(friend_proactive_loop())
    asyncio.create_task(group_proactive_loop())
    asyncio.create_task(diary_loop())
    asyncio.create_task(social_loop())
    asyncio.create_task(thread_loop())
    asyncio.create_task(reminder_loop())
    asyncio.create_task(memory_loop())
    asyncio.create_task(douyin_loop())
    asyncio.create_task(persona_loop())
    asyncio.create_task(monologue_loop())
    asyncio.create_task(unfiled_loop())
    asyncio.create_task(gpu_tick_loop())
    asyncio.create_task(warmup_rerank())

    while True:
        try:
            async with websockets.connect(ENV["ONEBOT_WS"], ping_interval=30) as ws:
                _WS_ALIVE = True
                log("[ws] 已连接 OneBot")
                _ONLINE_AT = time.time()
                asyncio.create_task(catch_up_all())
                async for msg in ws:
                    try:
                        raw = json.loads(msg)
                    except Exception:
                        continue
                    if raw.get("post_type") == "meta_event":
                        continue
                    if raw.get("post_type") == "request":
                        if raw.get("request_type") == "friend":
                            asyncio.create_task(handle_friend_request(raw))
                        continue
                    if raw.get("post_type") == "message":
                        if raw.get("message_type") == "private":
                            enqueue_message(raw)
                        elif raw.get("message_type") == "group":
                            asyncio.create_task(handle_group_event(raw))
                    else:
                        asyncio.create_task(handle_event(raw))
        except Exception as exc:  # noqa: BLE001
            _WS_ALIVE = False
            _OFFLINE_SINCE = time.time()
            log(f"[ws] 断开: {exc}，5 秒后重连")
            await asyncio.sleep(5)


if __name__ == "__main__":
    try:
        asyncio.run(main())
    except KeyboardInterrupt:
        log("bye")
