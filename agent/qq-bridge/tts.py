# -*- coding: utf-8 -*-
"""发声（TTS）：云端 Edge 或千问 TTS。

桥接只管调 speak()，用哪个后端由 .env 的 VOICE_BACKEND 决定（edge / qwen）。
本地 IndexTTS 那条路已经砍掉，不再占显卡、也不再拉本地服务。
"""
from __future__ import annotations

import asyncio
import base64
import json
import os
import re
import time
from pathlib import Path

import httpx

BASE = Path(__file__).resolve().parent
DATA = Path(os.environ.get("AGENT_DATA_DIR") or (BASE.parent / "data"))

DEFAULT_VOICE = "zh-CN-XiaoxiaoNeural"
# 云端备选音色：都是免费、不用 key 的
EDGE_VOICES = [
    ("zh-CN-XiaoxiaoNeural", "晓晓 · 温柔女声"),
    ("zh-CN-XiaoyiNeural", "晓伊 · 活泼女声"),
    ("zh-CN-XiaomengNeural", "晓梦 · 甜一点"),
    ("zh-CN-liaoning-XiaobeiNeural", "晓北 · 东北话"),
    ("zh-CN-shaanxi-XiaoniNeural", "晓妮 · 陕西话"),
    ("zh-TW-HsiaoChenNeural", "晓臻 · 台湾腔"),
]

# ---------------------------------------------------------------- 千问 TTS
# 两条接口并存，按模型名分流：
#   qwen-audio-3.x-tts-*  → /services/audio/tts/SpeechSynthesizer   支持复刻音色
#   qwen3-tts-flash       → /services/aigc/multimodal-generation    只有系统音色
# 两条都是「POST 一次拿 24 小时有效的 OSS 链接，再下载」：非流式时
# output.audio.data 是空串、url 有值，所以一定要走下载那条路。
QWEN_DEFAULT_BASE = "https://dashscope.aliyuncs.com/api/v1"
QWEN_DEFAULT_MODEL = "qwen-audio-3.0-tts-flash"
QWEN_DEFAULT_VOICE = "longanhuan_v3.6"
QWEN_TTS_PATH = "/services/aigc/multimodal-generation/generation"
QWEN_AUDIO_PATH = "/services/audio/tts/SpeechSynthesizer"
QWEN_CLONE_PATH = "/services/audio/tts/customization"

# 设置页「模型」下拉。只放业务空间里真授权了的 —— 没授权的选了也是 403/401，
# 所以这里跟开通列表保持一致：3.0 的 flash 和 plus。
QWEN_MODELS = [
    ("qwen-audio-3.0-tts-flash", "qwen-audio-3.0-flash"),
    ("qwen-audio-3.0-tts-plus", "qwen-audio-3.0-plus"),
]

# 3.0 这两个共用同一批系统音色（都是 _v3.6 那代）。
# 音色跨模型不通用，所以表还是按模型分开写，以后加新代次直接补一项。
_QWEN_30_VOICES = [
    ("longanhuan_v3.6", "龙安欢 · 活泼女声"),
    ("longjielidou_v3.6", "龙杰力豆"),
    ("loongeva_v3.6", "龙伊娃"),
    ("loongjohn", "龙约翰 · 男声"),
]

QWEN_MODEL_VOICES: dict[str, list[tuple[str, str]]] = {
    "qwen-audio-3.0-tts-flash": _QWEN_30_VOICES,
    "qwen-audio-3.0-tts-plus": _QWEN_30_VOICES,
}

# 老名字留着，别的地方可能还在用
QWEN_VOICES = QWEN_MODEL_VOICES["qwen-audio-3.0-tts-flash"]

# 复刻出来的音色存在这儿（{voices:[{id,name,model,created}]}），跨重启不丢
QWEN_VOICE_FILE = DATA / "state" / "qwen_voices.json"


def _env(key: str, default: str = "") -> str:
    return (os.environ.get(key) or default).strip()


def backend() -> str:
    """只认 edge / qwen；.env 里残留的 local 一律当 edge，不再起本地服务。"""
    b = (_env("VOICE_BACKEND", "edge") or "edge").lower()
    return b if b in ("edge", "qwen") else "edge"


def enabled() -> bool:
    return _env("VOICE_ENABLED", "1").lower() not in ("0", "false", "no", "")


async def edge_speak(text: str, voice: str = "", rate: str = "+0%") -> tuple[bytes, str]:
    """云端 Edge：不要 key、不要显存，1~3 秒出结果。"""
    try:
        import edge_tts
    except ImportError:
        return b"", "没装 edge-tts（pip install edge-tts）"
    voice = voice or _env("VOICE_NAME", DEFAULT_VOICE) or DEFAULT_VOICE
    rate = rate or _env("VOICE_RATE", "+0%") or "+0%"
    try:
        com = edge_tts.Communicate(text, voice, rate=rate)
        buf = bytearray()
        async for chunk in com.stream():
            if chunk.get("type") == "audio" and chunk.get("data"):
                buf.extend(chunk["data"])
        if len(buf) < 500:
            return b"", "云端没返回声音"
        return bytes(buf), ""
    except Exception as exc:  # noqa: BLE001
        return b"", f"云端语音失败：{exc}"


def generic_cfg() -> dict:
    """通用语音接口的配置（OpenAI 兼容 /v1/audio/speech）。"""
    return {
        "base": (_env("VOICE_GEN_BASE") or "").strip().rstrip("/"),
        "key": (_env("VOICE_GEN_KEY") or "").strip(),
        "model": (_env("VOICE_GEN_MODEL") or "tts-1").strip(),
        "voice": (_env("VOICE_GEN_VOICE") or "alloy").strip(),
        "format": ((_env("VOICE_GEN_FORMAT") or "mp3").strip().lower() or "mp3"),
    }


def generic_ready() -> bool:
    return bool(generic_cfg()["base"])


async def generic_speak(text: str) -> tuple[bytes, str]:
    """通用 TTS：POST {base}/audio/speech，返回 (音频字节, 错误说明)。

    兼容 OpenAI 那套：body 是 {model, input, voice, response_format}。
    自己搭的 TTS 服务（GPT-SoVITS / CosyVoice / fish-speech 的 OpenAI 兼容层）都吃这个。
    """
    c = generic_cfg()
    if not c["base"]:
        return b"", "通用语音接口没填地址"
    payload = {
        "model": c["model"],
        "input": text,
        "voice": c["voice"],
        "response_format": c["format"],
    }
    headers = {"Content-Type": "application/json"}
    if c["key"]:
        headers["Authorization"] = f"Bearer {c['key']}"
    try:
        async with httpx.AsyncClient(timeout=150, trust_env=False) as client:
            r = await client.post(f"{c['base']}/audio/speech", headers=headers, json=payload)
        if r.status_code >= 400:
            return b"", f"通用语音 HTTP {r.status_code}：{(r.text or '')[:140]}"
        if len(r.content) < 800:
            return b"", f"通用语音返回的东西不像音频（{len(r.content)} 字节）"
        return r.content, ""
    except Exception as exc:  # noqa: BLE001
        return b"", f"通用语音连不上：{type(exc).__name__}: {exc}"


def qwen_ready() -> bool:
    """填了 key 就算配好了（真正能不能用要发了才知道）。"""
    return bool(_env("QWEN_TTS_KEY"))


def qwen_model() -> str:
    m = _env("QWEN_TTS_MODEL", QWEN_DEFAULT_MODEL) or QWEN_DEFAULT_MODEL
    return m if m in QWEN_MODEL_VOICES else QWEN_DEFAULT_MODEL


def model_voices(model: str = "") -> list[tuple[str, str]]:
    """某个模型的系统音色。跨模型不通用，所以表是按模型分开的。"""
    return QWEN_MODEL_VOICES.get(model or qwen_model()) or []


def voice_model(voice: str) -> str:
    """这个音色该配哪个模型。

    复刻音色的 ID 长这样：qwen-audio-3.0-tts-flash-dfy-77fc6a49…，
    前缀就是创建时绑定的 target_model —— 拿它反推，不用另存映射表。
    系统音色就按表反查，查不到返回空表示"跟着当前模型走"。
    """
    v = (voice or "").strip()
    if not v:
        return ""
    if v.startswith("qwen-audio-"):
        for m, _ in QWEN_MODELS:
            if v.startswith(m + "-"):
                return m
        m = re.match(r"^(qwen-audio-[\d.]+-tts-[a-z]+)", v)
        return m.group(1) if m else QWEN_DEFAULT_MODEL
    for m, vs in QWEN_MODEL_VOICES.items():
        if v in {x[0] for x in vs}:
            return m
    return ""


def qwen_voice() -> str:
    """当前音色：.env 里那个对得上就直接用，对不上退回该模型第一个系统音色。"""
    v = _env("QWEN_TTS_VOICE")
    if v and (v.startswith("qwen-audio-") or v in {x[0] for x in model_voices()}):
        return v
    vs = model_voices()
    return vs[0][0] if vs else QWEN_DEFAULT_VOICE


def _speed_factor() -> float:
    """VOICE_RATE 的 "+20%" 换成接口要的倍率（0.5~2.0）。"""
    try:
        pct = float((_env("VOICE_RATE", "+0%") or "+0%").replace("%", "").replace("+", ""))
    except ValueError:
        return 1.0
    return max(0.5, min(2.0, 1.0 + pct / 100.0))


async def qwen_speak(text: str, voice: str = "", lang: str = "",
                     base: str = "", key: str = "", model: str = "") -> tuple[bytes, str]:
    """千问 TTS（qwen3-tts-flash）：POST 一次拿 OSS 链接，再下载成字节。

    两个坑：
    · 非流式返回里 `output.audio.data` 是空串，音频只在 `output.audio.url`；
    · 链接 24 小时过期，所以当场下载，不留链接。
    """
    text = (text or "").strip()
    if not text:
        return b"", "没话可说"
    base = (base or _env("QWEN_TTS_BASE", QWEN_DEFAULT_BASE) or QWEN_DEFAULT_BASE).rstrip("/")
    key = (key or _env("QWEN_TTS_KEY")).strip()
    if not key:
        return b"", "还没填千问的 API Key（设置 → 语音 → 千问 TTS）"
    # 音色自己带着模型：复刻音色看 ID 前缀，系统音色查表。
    # 这样上面选哪个音色，就用它绑定的那个模型合成，不会串模型报错。
    voice = voice or qwen_voice()
    model = voice_model(voice) or model or qwen_model()
    legacy = model.startswith("qwen3-")

    if legacy:
        path = QWEN_TTS_PATH
        lang = lang or _env("QWEN_TTS_LANG", "Chinese") or "Chinese"
        payload = {"model": model,
                   "input": {"text": text[:600], "voice": voice, "language_type": lang}}
    else:
        path = QWEN_AUDIO_PATH
        payload = {"model": model,
                   "input": {"text": text[:1200], "voice": voice,
                             "format": "wav", "sample_rate": 24000,
                             "rate": _speed_factor()}}
    headers = {"Authorization": f"Bearer {key}", "Content-Type": "application/json"}
    try:
        async with httpx.AsyncClient(timeout=60, trust_env=False) as c:
            r = await c.post(base + path, headers=headers, json=payload)
            if r.status_code != 200:
                return b"", f"千问语音失败 HTTP {r.status_code}：{r.text[:140]}"
            body = r.json()
    except Exception as exc:  # noqa: BLE001
        return b"", f"千问语音请求失败：{exc}"

    audio = ((body.get("output") or {}).get("audio") or {})
    # 有的网关直接把 base64 塞在 data 里，优先用它（省一次下载）
    b64 = (audio.get("data") or "").strip()
    if b64:
        try:
            return base64.b64decode(b64), ""
        except Exception:  # noqa: BLE001
            pass

    link = (audio.get("url") or "").strip()
    if not link:
        code = (body.get("code") or "").strip()
        msg = (body.get("message") or "").strip()
        return b"", f"千问没返回音频：{code} {msg}".strip() or "千问没返回音频"
    try:
        async with httpx.AsyncClient(timeout=90, trust_env=False) as c:
            a = await c.get(link)
            if a.status_code != 200:
                return b"", f"下载千问音频失败 HTTP {a.status_code}"
            data = a.content
    except Exception as exc:  # noqa: BLE001
        return b"", f"下载千问音频失败：{exc}"
    if len(data) < 500:
        return b"", "千问返回的音频太短，可能没合成成功"
    return data, ""


# ---------------------------------------------------------------- 音色复刻
# 复刻不是 qwen-audio 那个合成模型干的，而是 voice-enrollment：
#   1) create_voice 传样本音频（data URI 或公网 URL）+ target_model + prefix
#   2) 轮询 query_voice 直到 status=OK（实测 6 秒左右）
#   3) 拿回来的 voice_id 直接填进合成的 voice 参数
# 音色绑死 target_model，所以「建音色的模型」和「合成用的模型」必须是同一个。


def _clone_store() -> dict:
    try:
        if QWEN_VOICE_FILE.is_file():
            d = json.loads(QWEN_VOICE_FILE.read_text("utf-8"))
            if isinstance(d, dict) and isinstance(d.get("voices"), list):
                return d
    except Exception:  # noqa: BLE001
        pass
    return {"voices": []}


def _save_clone_store(d: dict) -> None:
    try:
        QWEN_VOICE_FILE.parent.mkdir(parents=True, exist_ok=True)
        QWEN_VOICE_FILE.write_text(json.dumps(d, ensure_ascii=False, indent=2), "utf-8")
    except OSError:
        pass


def clone_voices() -> list[dict]:
    """本地记着的复刻音色（id/name/model/created）。"""
    return [v for v in (_clone_store().get("voices") or []) if v.get("id")]


def _clone_mime(p: Path) -> str:
    return {".mp3": "audio/mpeg", ".m4a": "audio/mp4", ".wav": "audio/wav",
            ".ogg": "audio/ogg", ".flac": "audio/flac"}.get(p.suffix.lower(), "audio/wav")


async def qwen_voice_create(name: str, audio_path: str, model: str = "",
                            base: str = "", key: str = "") -> tuple[dict, str]:
    """拿一段录音建复刻音色，返回 ({id,name,model,created}, 错误说明)。"""
    p = Path(audio_path or "")
    if not p.is_file():
        return {}, f"找不到音频文件：{audio_path}"
    if p.stat().st_size > 10 * 1024 * 1024:
        return {}, "音频超过 10MB，剪一段 10~20 秒的再传"
    base = (base or _env("QWEN_TTS_BASE", QWEN_DEFAULT_BASE) or QWEN_DEFAULT_BASE).rstrip("/")
    key = (key or _env("QWEN_TTS_KEY")).strip()
    if not key:
        return {}, "还没填千问的 API Key"
    model = model or qwen_model()
    if model.startswith("qwen3-"):
        return {}, "qwen3-tts-flash 不支持音色复刻，换成 qwen-audio-3.x"
    name = (name or "").strip()[:24] or "她的声音"
    # prefix 只许字母数字下划线、≤10 字符（多一个都报 InvalidParameter）；
    # 用时间戳凑成 dfy+7 位，中文名只存本地给自己看
    prefix = "dfy" + str(int(time.time()))[-7:]
    try:
        b64 = base64.b64encode(p.read_bytes()).decode()
    except OSError as exc:
        return {}, f"读不了这个音频：{exc}"
    payload = {"model": "voice-enrollment",
               "input": {"action": "create_voice", "target_model": model,
                         "prefix": prefix,
                         "audio": f"data:{_clone_mime(p)};base64,{b64}"}}
    headers = {"Authorization": f"Bearer {key}", "Content-Type": "application/json"}
    try:
        async with httpx.AsyncClient(timeout=180, trust_env=False) as c:
            r = await c.post(base + QWEN_CLONE_PATH, headers=headers, json=payload)
            if r.status_code != 200:
                return {}, f"建音色失败 HTTP {r.status_code}：{r.text[:180]}"
            out = (r.json().get("output") or {})
            vid = (out.get("voice_id") or out.get("voice") or "").strip()
            if not vid:
                return {}, f"没拿到音色 ID：{str(out)[:160]}"
            status = (out.get("status") or "").upper()
            for _ in range(60):
                if status in ("OK", "DEPLOYED", "SUCCESS"):
                    break
                if status and status not in ("DEPLOYING", "PENDING"):
                    return {}, f"音色状态异常：{status}"
                await asyncio.sleep(1.5)
                try:
                    q = await c.post(base + QWEN_CLONE_PATH, headers=headers,
                                     json={"model": "voice-enrollment",
                                           "input": {"action": "query_voice",
                                                     "voice_id": vid}})
                    if q.status_code == 200:
                        status = (((q.json() or {}).get("output") or {})
                                  .get("status") or "").upper()
                except Exception:  # noqa: BLE001
                    pass
            rec = {"id": vid, "name": name, "model": model,
                   "created": time.strftime("%Y-%m-%d %H:%M")}
            d = _clone_store()
            vs = [v for v in (d.get("voices") or []) if v.get("id") != vid]
            vs.insert(0, rec)
            d["voices"] = vs
            _save_clone_store(d)
            return rec, ""
    except Exception as exc:  # noqa: BLE001
        return {}, f"建音色请求失败：{exc}"


async def qwen_voice_delete(voice_id: str, base: str = "",
                            key: str = "") -> tuple[bool, str]:
    """删音色：先删远端，删不掉就只清本地（返回的 err 说明远端情况）。"""
    vid = (voice_id or "").strip()
    if not vid:
        return False, "没给音色 ID"
    base = (base or _env("QWEN_TTS_BASE", QWEN_DEFAULT_BASE) or QWEN_DEFAULT_BASE).rstrip("/")
    key = (key or _env("QWEN_TTS_KEY")).strip()
    err = ""
    if key:
        try:
            async with httpx.AsyncClient(timeout=60, trust_env=False) as c:
                r = await c.post(base + QWEN_CLONE_PATH,
                                 headers={"Authorization": f"Bearer {key}",
                                          "Content-Type": "application/json"},
                                 json={"model": "voice-enrollment",
                                       "input": {"action": "delete_voice",
                                                 "voice_id": vid}})
                if r.status_code != 200:
                    err = f"远端没删掉（HTTP {r.status_code} {r.text[:100]}）"
        except Exception as exc:  # noqa: BLE001
            err = f"远端没删掉：{exc}"
    d = _clone_store()
    d["voices"] = [v for v in (d.get("voices") or []) if v.get("id") != vid]
    _save_clone_store(d)
    return True, err


def audio_mime(data: bytes) -> str:
    """按文件头猜 MIME：千问给 wav，Edge 给 mp3。"""
    if len(data) >= 12 and data[:4] == b"RIFF" and data[8:12] == b"WAVE":
        return "audio/wav"
    if data[:3] == b"ID3" or (len(data) > 1 and data[0] == 0xFF and data[1] & 0xE0 == 0xE0):
        return "audio/mpeg"
    if data[:4] == b"OggS":
        return "audio/ogg"
    return "audio/mpeg"


async def speak(text: str, voice: str = "", emo=None,
                emo_text: str = "") -> tuple[bytes, str]:
    """按开关选后端（edge / qwen），返回 (音频字节, 错误说明)。"""
    text = (text or "").strip()
    if not text:
        return b"", "没话可说"
    if len(text) > 300:
        text = text[:300]
    kind = backend()

    if kind == "generic":
        data, err = await generic_speak(text)
        if data:
            return data, ""
        # 自己那套接口没配好 / 服务没开，退 Edge，别让她变哑巴
        if _env("VOICE_EDGE_FALLBACK", "1").lower() in ("1", "true", "yes"):
            cloud, cerr = await edge_speak(text, "")
            if cloud:
                return cloud, ""
            return b"", f"{err}；Edge 也没成：{cerr}"
        return b"", err

    if kind == "qwen":
        data, err = await qwen_speak(text, voice)
        if data:
            return data, ""
        # 千问没成（key 没填 / 欠费 / 网络）就退 Edge，别因为云端一个 key 的问题把她变成哑巴
        if _env("VOICE_EDGE_FALLBACK", "1").lower() in ("1", "true", "yes"):
            cloud, cerr = await edge_speak(text, "")
            if cloud:
                return cloud, ""
            return b"", f"{err}；Edge 也没成：{cerr}"
        return b"", err

    return await edge_speak(text, voice)


def speak_sync(text: str, voice: str = "", emo=None,
               emo_text: str = "") -> tuple[bytes, str]:
    """给同步调用方（工具调用跑在子线程里）用。"""
    try:
        return asyncio.run(speak(text, voice, emo, emo_text))
    except Exception as exc:  # noqa: BLE001
        return b"", f"合成失败：{exc}"
