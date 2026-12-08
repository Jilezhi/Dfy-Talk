"""画图前的提示词增强：先认出画的是谁，再补全画面。

两个用途：

1. **公众已经记住的形象**（动漫/游戏角色、电影人物、形象库里登记过的角色……）
   不能凭印象瞎画。先查外观设定，再画，出来的才像那么回事。
2. **随手一句话**（"画个下雨天"）也要补成画面描述：主体、动作、服装、
   光线、构图、风格，否则模型只能瞎猜。

对外只有一个入口：`build(text, backend)`，返回可以直接喂给绘图后端的提示词。
失败一律退回原句，绝不因为增强不了就不画。
"""

from __future__ import annotations

import json
import os
import re
from datetime import datetime
from pathlib import Path

import httpx

AGENT = Path(__file__).resolve().parent.parent
DATA = AGENT / "data"
CHARS_PATH = DATA / "state" / "characters.json"
LOG_PATH = DATA / "logs" / "bridge.log"


def _note(msg: str, *args) -> None:
    """跟 bridge 写同一份日志，排查时一眼能看到增强有没有生效。"""
    if args:
        try:
            msg = msg % args
        except Exception:  # noqa: BLE001
            pass
    line = f"{datetime.now():%Y-%m-%d %H:%M:%S} {msg}"
    print(line, flush=True)
    try:
        LOG_PATH.parent.mkdir(parents=True, exist_ok=True)
        with LOG_PATH.open("a", encoding="utf-8") as f:
            f.write(line + "\n")
    except OSError:
        pass

# 幼年 / Q 版形态的识别词
_CHIBI = re.compile(r"q版|Q版|幼年|幼崽|小时候|小时|小只|二头身|迷你|宝宝|"
                    r"child|chibi|kid|young|baby", re.I)

NAME = ""          # 出厂没有固定形象；形象库里有 self=true 的那条才算她自己
# 画的是她自己：只认这些通用说法。具体长相从形象库（state/characters.json）里读，
# 出厂是空的——使用者想让她有固定形象，自己在形象库里加一条并标 self。
_SELF_WORDS = re.compile(
    r"你自己|她自己|自画像|自拍|画自己|画个我|我本人|你本人|"
    r"我长什么样|你长什么样|你的样子")


def _self_entry() -> tuple[str, dict]:
    """形象库里标了 self 的那条（她的固定形象）。没有就返回空。"""
    chars = load_chars()
    for name, item in chars.items():
        if name.startswith("_") or not isinstance(item, dict):
            continue
        if item.get("self"):
            return name, item
    return "", {}


def is_self(text: str) -> bool:
    t = text or ""
    return bool(_SELF_WORDS.search(t))


def anchor_self(text: str) -> str:
    """画她自己时，保证提示词里有她的名字。

    同一个绘图会话里反复出现同一个名字，它就对得上之前那几张，脸、发型、体型都稳；
    只写外观描述，每次出来的都是另一个人。形象库里没标 self 就原样返回。
    """
    t = (text or "").strip()
    name, _ = _self_entry()
    if not t or not name or name in t or not is_self(t):
        return t
    return name + "。" + t
# 用户自己写得很具体的英文/长描述，就不用再折腾
_HAS_CN = re.compile(r"[\u4e00-\u9fff]")

# 形象库：出厂是空的。想让她有固定形象，就往 state/characters.json 里加角色
# （面板「形象库」页能加，也可以直接编辑这个文件）：
#   名字: {aliases: [...], forms: {adult: {zh, en}, chibi: {zh, en}}}
# 其中给她自己那条加上 "self": true，画「你自己」时才会自动钉上这个名字。
DEFAULT_CHARS = {
    "_note": ("自己往里加角色就行：别名写全一点，forms 里 adult / chibi 各写一段中文和英文描述。"
              "她自己的形象加 \"self\": true。"),
}


# ---------------------------------------------------------------- 小工具

def _env_file() -> dict:
    """读 qq-bridge/.env，跟其他模块保持同一份配置。"""
    out: dict[str, str] = {}
    p = Path(__file__).resolve().parent / ".env"
    try:
        for line in p.read_text(encoding="utf-8").splitlines():
            line = line.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            k, v = line.split("=", 1)
            out[k.strip()] = v.strip().strip('"').strip("'")
    except OSError:
        pass
    return out


def enabled() -> bool:
    v = (_env_file().get("DRAW_ENHANCE") or os.environ.get("DRAW_ENHANCE") or "1")
    return v.strip().lower() not in ("0", "false", "no", "off")


def load_chars() -> dict:
    if not CHARS_PATH.exists():
        try:
            CHARS_PATH.parent.mkdir(parents=True, exist_ok=True)
            CHARS_PATH.write_text(json.dumps(DEFAULT_CHARS, ensure_ascii=False, indent=2),
                                  encoding="utf-8")
        except OSError as exc:
            _note("形象库写不进去：%s", exc)
        return DEFAULT_CHARS
    try:
        return json.loads(CHARS_PATH.read_text(encoding="utf-8"))
    except Exception as exc:  # noqa: BLE001
        _note("形象库读坏了，用默认的：%s", exc)
        return DEFAULT_CHARS


def match_character(text: str) -> tuple[str, str, dict] | None:
    """看看这句话里有没有提到形象库里认得的角色。返回 (名字, 形态, 描述)。"""
    chars = load_chars()
    form = "chibi" if _CHIBI.search(text) else "adult"
    for name, item in chars.items():
        if name.startswith("_") or not isinstance(item, dict):
            continue
        aliases = item.get("aliases") or [name]
        if not any(a and a in text for a in aliases):
            continue
        forms = item.get("forms") or {}
        sheet = forms.get(form) or forms.get("adult") or {}
        if sheet:
            return name, form, sheet
    # 没提别的角色，但说了「你自己 / 自画像」——形象库里标了 self 的那条就是她
    if is_self(text):
        name, item = _self_entry()
        forms = item.get("forms") or {}
        sheet = forms.get(form) or forms.get("adult") or {}
        if sheet:
            return name, form, sheet
    return None


def _chan(env: dict, key: str, base: str, model: str) -> dict | None:
    key = (key or "").strip()
    if not key or key == "ollama":
        return None
    return {"key": key, "base": (base or "https://api.deepseek.com").rstrip("/"),
            "model": (model or "deepseek-chat").strip()}


def _lanes(env: dict) -> list[dict]:
    """主通道 + 备用通道。主通道（魔搭）魔粒用完会 429，得能落到官方那家。"""
    out = []
    a = _chan(env,
              env.get("DEEPSEEK_API_KEY") or os.environ.get("DEEPSEEK_API_KEY") or "",
              env.get("DEEPSEEK_BASE_URL") or "https://api.deepseek.com",
              env.get("DEEPSEEK_MODEL") or "deepseek-chat")
    if a:
        out.append(a)
    ck = (env.get("CLOUD_API_KEY") or env.get("DEEPSEEK_CLOUD_API_KEY") or "").strip()
    if not ck:
        for k, v in env.items():
            v = str(v or "").strip()
            if str(k).startswith("CLOUD_") and len(v) > 30 and (
                    v.startswith("sk-") or v.startswith("ms-")):
                ck = v
                break
    b = _chan(env, ck,
              env.get("CLOUD_BASE_URL") or env.get("DEEPSEEK_CLOUD_BASE_URL") or "",
              env.get("CLOUD_MODEL") or env.get("DEEPSEEK_CLOUD_MODEL") or "deepseek-chat")
    if b and not (a and b["base"] == a["base"] and b["model"] == a["model"]):
        out.append(b)
    return out


def _llm(messages: list, max_tokens: int = 400, timeout: float = 25) -> str:
    lanes = _lanes(_env_file())
    if not lanes:
        return ""
    for i, ln in enumerate(lanes):
        try:
            with httpx.Client(timeout=timeout, trust_env=False) as c:
                r = c.post(f"{ln['base']}/chat/completions",
                           headers={"Authorization": f"Bearer {ln['key']}",
                                    "Content-Type": "application/json"},
                           json={"model": ln["model"], "messages": messages,
                                 "temperature": 0.3, "max_tokens": max_tokens})
                r.raise_for_status()
                got = (r.json()["choices"][0]["message"].get("content") or "").strip()
                if got:
                    return got
        except Exception as exc:  # noqa: BLE001
            _note("增强用的模型没回话（%s @ %s）：%s", ln["model"], ln["base"], exc)
    return ""


async def _search_lore(entity: str) -> str:
    """查这个角色长什么样。查不到就算了，别卡住画图。"""
    try:
        import tools as web_tools
        res = await web_tools.web_search(f"{entity} 角色 外观 设定 发色 服装", 4)
        return (res or "").strip()[:1200]
    except Exception as exc:  # noqa: BLE001
        _note("查设定失败：%s", exc)
        return ""


# ---------------------------------------------------------------- 主流程

async def prepare(text: str, backend: str = "local") -> tuple[str, str]:
    """返回 (中文增强版, 英文提示词)。哪个后端用哪份由调用方决定。"""
    text = (text or "").strip()
    if not text or not enabled():
        return text, text
    if not _HAS_CN.search(text) and len(text) > 60:
        return text, text          # 本来就写得很具体的英文，不折腾

    hit = match_character(text)
    lore = ""
    who = ""
    form = "adult"
    if hit:
        who, form, sheet = hit
        lore = f"【{who}（{'幼年/Q版' if form == 'chibi' else '成年'}形态）固定设定】\n{sheet.get('zh', '')}"
        _note("[增强] 命中形象库：%s（%s）", who, form)
    else:
        # 让它判断这句话里有没有需要查的“具体角色”
        guess = _llm([
            {"role": "system", "content":
             "判断用户要画的图里，主体是不是一个**已经存在、有公认形象的具体角色或人物**"
             "（动漫/游戏/影视角色、知名吉祥物、公众人物等）。"
             "只回一行 JSON：{\"search\":true/false,\"entity\":\"角色名\"}。"
             "如果只是普通事物（猫、风景、一杯咖啡）或用户自创的形象，search 填 false，entity 留空。"},
            {"role": "user", "content": text},
        ], max_tokens=80)
        m = re.search(r"\{.*\}", guess, re.S)
        if m:
            try:
                info = json.loads(m.group(0))
            except Exception:  # noqa: BLE001
                info = {}
            if info.get("search") and (info.get("entity") or "").strip():
                who = (info.get("entity") or "").strip()
                lore = await _search_lore(who)
                if lore:
                    lore = f"【网上查到的{who}外观设定】\n{lore}"
                    _note("[增强] 查了 %s 的外观设定（%d 字）", who, len(lore))

    composed = _llm([
        {"role": "system", "content":
         "你是绘图提示词工程师。根据【参考设定】和【画面要求】写一段画面描述。\n"
         "规则：\n"
         "1. 如果给了设定，外观必须忠实于它——发色、发型、服装、配饰、体型、标志物都要对上，"
         "不要自己编，也不要漏掉最有辨识度的特征。\n"
         "   如果设定里给了角色名，**画面描述的第一句就先写这个名字**"
         "（例如角色名本身），再写外观和动作；同一个名字反复出现，画面才稳。\n"
         "2. 补全画面：主体在做什么、什么场景、什么光线、什么构图。\n"
         "3. 用户没指定的地方可以合理补充，但别改变主体身份。\n"
         "4. 输出两段，中间用 ===EN=== 单独一行分隔：\n"
         "   第一段：中文画面描述（80~150 字，连贯的一段话）；\n"
         "   第二段：英文 Stable Diffusion 提示词（逗号分隔的短语，只写画面内容，"
         "不要中文、不要引号、不要解释）。"},
        {"role": "user", "content":
         (f"【参考设定】\n{lore}\n\n【画面要求】\n{text}" if lore
          else f"【画面要求】\n{text}")},
    ], max_tokens=600)

    if "===EN===" in composed:
        zh, en = composed.split("===EN===", 1)
    else:
        zh, en = composed, ""
    zh = zh.strip()
    en = en.strip().strip('"').strip()
    if not zh:
        return anchor_self(text), text
    if who:
        # 名字必须在场：写提示词的那步偶尔会漏掉，这里兜一道
        zh = _named(zh, who, form)
    if not en:
        en = _fallback_en(text, zh)
    return zh, en


def _named(zh: str, who: str, form: str) -> str:
    """把角色名放到画面描述最前面（已经有了就不动）。"""
    who = (who or "").strip()
    if not who or who in zh:
        return zh
    head = f"{who}（{'Q版幼年形态' if form == 'chibi' else '成年形态'}）"
    return f"{head}。{zh}"


def _fallback_en(text: str, zh: str) -> str:
    """英文没生成出来时，退一步：单独翻一段，保证本地后端不吃中文。"""
    got = _llm([
        {"role": "system", "content":
         "把中文画面描述翻成一句英文 Stable Diffusion 提示词：逗号分隔的短语，"
         "只写画面内容，不要中文、不要引号、不要解释。"},
        {"role": "user", "content": zh or text},
    ], max_tokens=250)
    return got.strip().strip('"') or text


def build(text: str, backend: str = "local") -> str:
    """同步入口：本地后端拿英文，豆包拿中文增强版。出任何岔子都退回原句。"""
    import asyncio

    try:
        zh, en = asyncio.run(prepare(text, backend))
    except Exception as exc:  # noqa: BLE001
        _note("提示词增强失败，用原句：%s", exc)
        return text
    if backend == "local":
        return en or text
    return zh or text
