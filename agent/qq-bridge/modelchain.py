# -*- coding: utf-8 -*-
"""通用模型链：自己填接口的聊天模型，按面板里排的顺序轮换。

一个模型 = 一条 lane：

    {"id": "m1", "name": "魔搭 DeepSeek", "kind": "openai",
     "base": "https://api-inference.modelscope.cn/v1",
     "key": "ms-xxx", "model": "deepseek-ai/DeepSeek-V4.1-Flash-1017",
     "on": true}

· kind=openai —— 任何 OpenAI 兼容接口（/chat/completions、/models）
· kind=ollama —— 本机 Ollama，base 一般 http://127.0.0.1:11434/v1，key 留空也行

存放在 agent/data/state/model_chain.json，面板和 bridge 读同一份；
改完不用重启：按文件 mtime 判断要不要重读。

某条不通就在内存里记 5 分钟冷却，这期间直接跳过它，
免得每条消息都先在那个坏掉的接口上撞一次。
"""
from __future__ import annotations

import json
import os
import threading
import time
from pathlib import Path

import httpx

CHAIN_NAME = "model_chain.json"
DEFAULT_OLLAMA_BASE = "http://127.0.0.1:11434/v1"
DEFAULT_OLLAMA_ROOT = "http://127.0.0.1:11434"
COOLDOWN_SEC = 300.0            # 失败后多久内不再试这一条

_lock = threading.Lock()
_cache: dict = {"path": "", "mtime": 0.0, "data": None}
_down: dict[str, float] = {}     # lane id -> 冷却到期时间


# ------------------------------------------------------------------ 读写

def path_of(data_dir: Path | str) -> Path:
    return Path(data_dir) / "state" / CHAIN_NAME


def _blank() -> dict:
    return {"version": 1, "items": []}


def load(data_dir: Path | str) -> dict:
    """读模型链。文件不在 / 写坏了都返回空链，不抛异常。"""
    p = path_of(data_dir)
    try:
        st = p.stat()
    except OSError:
        return _blank()
    with _lock:
        if _cache["path"] == str(p) and _cache["mtime"] == st.st_mtime and _cache["data"]:
            return _cache["data"]
    try:
        raw = json.loads(p.read_text("utf-8"))
    except Exception:  # noqa: BLE001
        return _blank()
    if not isinstance(raw, dict):
        raw = {"items": raw if isinstance(raw, list) else []}
    items = []
    seen = set()
    for it in (raw.get("items") or []):
        if not isinstance(it, dict):
            continue
        base = str(it.get("base") or "").strip().rstrip("/")
        model = str(it.get("model") or "").strip()
        if not base or not model:
            continue
        iid = str(it.get("id") or "").strip() or f"m{len(items) + 1}"
        while iid in seen:
            iid += "x"
        seen.add(iid)
        items.append({
            "id": iid,
            "name": str(it.get("name") or "").strip() or model,
            "kind": "ollama" if str(it.get("kind") or "").lower() == "ollama" else "openai",
            "base": base,
            "key": str(it.get("key") or "").strip(),
            "model": model,
            "on": bool(it.get("on", True)),
        })
    data = {"version": 1, "items": items}
    with _lock:
        _cache.update({"path": str(p), "mtime": st.st_mtime, "data": data})
    return data


def save(data_dir: Path | str, items: list[dict]) -> dict:
    """存模型链（先清洗再落盘），返回存进去的样子。"""
    p = path_of(data_dir)
    p.parent.mkdir(parents=True, exist_ok=True)
    clean, seen = [], set()
    for it in (items or []):
        if not isinstance(it, dict):
            continue
        base = str(it.get("base") or "").strip().rstrip("/")
        model = str(it.get("model") or "").strip()
        if not base or not model:
            continue
        iid = str(it.get("id") or "").strip() or f"m{len(clean) + 1}"
        while iid in seen:
            iid += "x"
        seen.add(iid)
        clean.append({
            "id": iid,
            "name": str(it.get("name") or "").strip() or model,
            "kind": "ollama" if str(it.get("kind") or "").lower() == "ollama" else "openai",
            "base": base,
            "key": str(it.get("key") or "").strip(),
            "model": model,
            "on": bool(it.get("on", True)),
        })
    tmp = p.with_suffix(".tmp")
    tmp.write_text(json.dumps({"version": 1, "items": clean},
                              ensure_ascii=False, indent=2), "utf-8")
    os.replace(tmp, p)
    with _lock:
        _cache.update({"path": str(p), "mtime": p.stat().st_mtime,
                       "data": {"version": 1, "items": clean}})
    return {"version": 1, "items": clean}


# ------------------------------------------------------------------ 冷却

def mark_down(lane_id: str, sec: float = COOLDOWN_SEC) -> None:
    with _lock:
        _down[str(lane_id)] = time.time() + max(5.0, sec)


def mark_up(lane_id: str) -> None:
    with _lock:
        _down.pop(str(lane_id), None)


def is_down(lane_id: str) -> bool:
    with _lock:
        until = _down.get(str(lane_id), 0.0)
        if until and until <= time.time():
            _down.pop(str(lane_id), None)
            return False
        return bool(until)


def down_list() -> dict[str, float]:
    """还在冷却里的：{id: 剩余秒}。面板上给个「刚失败」的标。"""
    now = time.time()
    out = {}
    with _lock:
        for k, v in list(_down.items()):
            if v <= now:
                _down.pop(k, None)
            else:
                out[k] = round(v - now, 1)
    return out


# ------------------------------------------------------------------ 给 bridge 用

def build_lanes(data_dir: Path | str) -> list[dict]:
    """按面板里的顺序生成候选通道；关掉的、正在冷却的都跳过。

    返回的每一条都带 _LANE / _CHAIN_ID / _CHAIN_NAME，
    结构跟 bridge 原来的 lane 一致，_chat() 那边不用改。
    """
    cfg = load(data_dir)
    items = [it for it in cfg["items"] if it.get("on")]
    if not items:
        return []
    live = [it for it in items if not is_down(it["id"])]
    # 全在冷却里就照原样来 —— 宁可撞一次，也别直接不说话
    picked = live or items
    lanes = []
    for it in picked:
        key = it.get("key") or ("ollama" if it["kind"] == "ollama" else "")
        lanes.append({
            "DEEPSEEK_BASE_URL": it["base"],
            "DEEPSEEK_MODEL": it["model"],
            "DEEPSEEK_API_KEY": key,
            "_LANE": "local" if it["kind"] == "ollama" else "chain",
            "_CHAIN_ID": it["id"],
            "_CHAIN_NAME": it.get("name") or it["model"],
        })
    return lanes


# ------------------------------------------------------------------ 探活 / 拉模型

def _auth(key: str) -> dict:
    key = (key or "").strip()
    return {"Authorization": f"Bearer {key}"} if key else {}


def probe(item: dict, timeout: float = 25.0) -> dict:
    """发一句最短的话，看这个模型通不通。

    返回 {"ok": bool, "ms": 毫秒, "msg": 说明, "reply": 模型回的那句}
    """
    base = str(item.get("base") or "").strip().rstrip("/")
    model = str(item.get("model") or "").strip()
    if not base or not model:
        return {"ok": False, "ms": 0, "msg": "接口地址或模型名没填", "reply": ""}
    t0 = time.perf_counter()
    try:
        with httpx.Client(timeout=timeout, trust_env=False) as c:
            r = c.post(f"{base}/chat/completions",
                       headers={"Content-Type": "application/json", **_auth(item.get("key", ""))},
                       json={"model": model, "messages": [{"role": "user", "content": "在吗"}],
                             "max_tokens": 8, "stream": False})
        ms = int((time.perf_counter() - t0) * 1000)
        if r.status_code >= 400:
            return {"ok": False, "ms": ms,
                    "msg": f"HTTP {r.status_code}：{(r.text or '')[:160]}", "reply": ""}
        data = r.json() or {}
        msg = ((data.get("choices") or [{}])[0].get("message") or {})
        reply = str(msg.get("content") or msg.get("reasoning_content") or "").strip()
        return {"ok": True, "ms": ms, "msg": "通了" if reply else "通了（没返回文字）",
                "reply": reply[:60]}
    except Exception as exc:  # noqa: BLE001
        ms = int((time.perf_counter() - t0) * 1000)
        return {"ok": False, "ms": ms, "msg": f"{type(exc).__name__}: {exc}"[:200], "reply": ""}


def fetch_models(base: str, key: str = "", timeout: float = 20.0) -> dict:
    """读接口支持的模型列表（GET {base}/models）。"""
    base = (base or "").strip().rstrip("/")
    if not base:
        return {"ok": False, "models": [], "msg": "接口地址没填"}
    try:
        with httpx.Client(timeout=timeout, trust_env=False) as c:
            r = c.get(f"{base}/models", headers=_auth(key))
        if r.status_code >= 400:
            return {"ok": False, "models": [],
                    "msg": f"HTTP {r.status_code}：{(r.text or '')[:160]}"}
        data = r.json() or {}
        rows = data.get("data") if isinstance(data, dict) else data
        models = []
        for it in (rows or []):
            mid = str((it or {}).get("id") or "").strip() if isinstance(it, dict) else str(it)
            if mid:
                models.append(mid)
        models = sorted(set(models))
        return {"ok": True, "models": models, "msg": f"共 {len(models)} 个模型"}
    except Exception as exc:  # noqa: BLE001
        return {"ok": False, "models": [], "msg": f"{type(exc).__name__}: {exc}"[:200]}


def scan_ollama(root: str = "", timeout: float = 6.0) -> dict:
    """扫本机 Ollama：返回装着哪些模型、各多大。"""
    root = (root or "").strip().rstrip("/") or DEFAULT_OLLAMA_ROOT
    try:
        with httpx.Client(timeout=timeout, trust_env=False) as c:
            r = c.get(f"{root}/api/tags")
        if r.status_code >= 400:
            return {"ok": False, "running": False, "models": [],
                    "msg": f"HTTP {r.status_code}"}
        data = r.json() or {}
        out = []
        for it in (data.get("models") or []):
            name = str(it.get("name") or it.get("model") or "").strip()
            if not name:
                continue
            out.append({
                "name": name,
                "size_mb": round(int(it.get("size") or 0) / 1048576),
                "family": str(it.get("details", {}).get("family") or ""),
            })
        out.sort(key=lambda x: x["name"])
        return {"ok": True, "running": True, "models": out,
                "msg": f"Ollama 在跑，装了 {len(out)} 个模型"}
    except Exception as exc:  # noqa: BLE001
        return {"ok": False, "running": False, "models": [],
                "msg": f"没连上 Ollama（{type(exc).__name__}）"}
