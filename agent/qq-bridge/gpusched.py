"""显存调度器：8G 卡上同一时刻只伺候一个本地模型。

本地语音（IndexTTS）和本地出图（ComfyUI）已经下线，现在注册进来的只有
本地聊天模型（Ollama，约 5.4G）。调度器本身没动 —— 以后要再接本地模型，
照 ModelSpec 注册一条就行。

这里只维护一个"显存槽"，四状态：
    empty ──load──> running ──release──> idle ──超时/别人要──> unload ──> empty

规矩只有两条：
1. 谁在跑就不打断，后来者排队等着（绝不抢占）。
2. 同一模型并发不排队，只加计数。

卸载优先走服务自己的软卸载接口，不杀进程。
"""

from __future__ import annotations

import asyncio
import inspect
import logging
import os
import time
from contextlib import asynccontextmanager
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Awaitable, Callable

log = logging.getLogger("gpusched")

# 统一空闲卸载时间：谁闲着超过这么久就把显存还回去。
# 想改不用动代码，.env 里写 GPU_IDLE_SEC=180 就行。
IDLE_SEC = float(os.environ.get("GPU_IDLE_SEC") or 300)

_LOG_PATH: Path | None = None


def bind_log(path: Path) -> None:
    """跟 bridge 写同一份日志，出问题时能顺着时间线看。"""
    global _LOG_PATH
    _LOG_PATH = Path(path)


def _note(msg: str) -> None:
    line = f"{datetime.now():%Y-%m-%d %H:%M:%S} [gpu] {msg}"
    if _LOG_PATH is not None:
        try:
            with open(_LOG_PATH, "a", encoding="utf-8") as f:
                f.write(line + "\n")
        except Exception:  # noqa: BLE001
            pass
    log.info(msg)


class GpuBusy(RuntimeError):
    """拿不到显存槽：别人还在用，或者排队超时。调用方该回落。"""


@dataclass
class ModelSpec:
    id: str
    label: str
    vram_mb: int
    load: Callable[[], Awaitable[bool]]
    unload: Callable[[], Awaitable[None]]
    healthy: Callable[[], bool]
    idle_unload_sec: float = -1.0      # <0 = 跟全局 IDLE_SEC 走；0 = 永不自动卸
    keep_warm: bool = False            # True = 常驻，不因空闲被卸
    on_preempt: Callable[[], None] | None = None   # 被别人挤掉时通知一声


_specs: dict[str, ModelSpec] = {}

_cur = ""            # 当前占着槽的模型 id
_state = "empty"     # empty | switching | running | idle
_users = 0           # 正在用它的调用方数量
_waiting = 0         # 在排队等槽的数量
_loaded_at = 0.0
_last_used = 0.0
_lock: asyncio.Lock | None = None
_history: list[dict] = []


def _lk() -> asyncio.Lock:
    """懒创建：模块导入时可能还没有事件循环。"""
    global _lock
    if _lock is None:
        _lock = asyncio.Lock()
    return _lock


def idle_sec() -> float:
    """现读一次：.env 里的 GPU_IDLE_SEC 可能比本模块导入还晚生效。"""
    try:
        return float(os.environ.get("GPU_IDLE_SEC") or IDLE_SEC)
    except ValueError:
        return IDLE_SEC


def register(spec: ModelSpec) -> None:
    if spec.idle_unload_sec is not None and spec.idle_unload_sec < 0:
        spec.idle_unload_sec = idle_sec()
    _specs[spec.id] = spec


def registered() -> dict[str, ModelSpec]:
    return dict(_specs)


def _mark(kind: str, model: str, note: str = "") -> None:
    _history.append({"t": time.time(), "kind": kind, "model": model, "note": note})
    del _history[:-12]


@asynccontextmanager
async def use(model_id: str, timeout: float = 180.0, reason: str = ""):
    """占住显存槽用一会儿。出了 with 就释放。

        async with gpusched.use("tts", reason="发语音") as spec:
            ...
    """
    global _users, _waiting

    spec = _specs.get(model_id)
    if spec is None:
        raise KeyError(f"没注册的模型：{model_id}")

    # 快路径：槽里已经是它，直接加计数，不排队
    if _cur == model_id and _state == "running":
        _users += 1
        try:
            yield spec
        finally:
            _release(model_id)
        return

    _waiting += 1
    try:
        await asyncio.wait_for(_switch_to(model_id, spec, reason), timeout)
    except asyncio.TimeoutError:
        busy = _specs.get(_cur)
        who = busy.label if busy else "别的模型"
        _note(f"排队 {timeout:.0f}s 超时，{who} 还没让出来")
        raise GpuBusy(f"显卡正忙：{who} 还在用") from None
    finally:
        _waiting -= 1

    try:
        yield spec
    finally:
        _release(model_id)


def _free_vram_mb() -> int | None:
    """显卡还剩多少显存。问不到就返回 None（当作不知道，别拦着）。"""
    try:
        import subprocess
        out = subprocess.run(
            ["nvidia-smi", "--query-gpu=memory.free", "--format=csv,noheader,nounits"],
            capture_output=True, timeout=6).stdout.decode("utf-8", "replace").strip()
        return int(float(out.splitlines()[0].strip()))
    except Exception:  # noqa: BLE001
        return None


async def _switch_to(model_id: str, spec: ModelSpec, reason: str) -> None:
    global _cur, _state, _users, _loaded_at, _last_used

    async with _lk():
        # 二次确认：刚排队期间可能已经被别人切好了
        if _cur == model_id and _state in ("running", "idle") and spec.healthy():
            _users += 1
            _state = "running"
            return

        # 先挡住后来的快路径，免得切换途中有人插进来
        _state = "switching"

        # 等当前使用者自然结束。不打断、不发信号，就等它自己 release。
        waited = 0.0
        while _users > 0:
            await asyncio.sleep(0.2)
            waited += 0.2

        if _cur and _cur != model_id:
            # 被挤掉的那一方先打个招呼（聊天被语音挤掉时，它会临时改走云端）
            bumped = _specs.get(_cur)
            if bumped is not None and bumped.on_preempt is not None:
                try:
                    bumped.on_preempt()
                except Exception:  # noqa: BLE001
                    pass
            await _do_unload(_cur, reason or "换模型")

        # 槽里没记着、但其实还活着的模型也要收掉：
        # 面板重启过、或者上次是手动起的服务，状态就丢了，
        # 不清理的话会两个模型一起占着显存，最后一起 OOM。
        for mid, sp in list(_specs.items()):
            if mid == model_id:
                continue
            try:
                if sp.healthy():
                    _note(f"{sp.label} 还占着显存，先收掉")
                    out = sp.unload()
                    if inspect.isawaitable(out):
                        await out
                    _mark("unload", mid, "清理遗留")
            except Exception as exc:  # noqa: BLE001
                _note(f"清理 {sp.label} 出错：{exc}")

        # 装之前先看地方够不够。显卡上跑着游戏/剪辑时，硬装只会装到一半 OOM，
        # 不如直接说"这次装不下"，让上层走云端（聊天→DeepSeek、语音→Edge、画图→豆包）。
        # 注意口径：vram_mb 是"装完以后 nvidia-smi 会多出来多少"，
        # 而系统本身要占 600~700MB，所以空闲显存比它少 400MB 以内仍然装得下。
        free = _free_vram_mb()
        need = int(spec.vram_mb - 400)
        if free is not None and free < need:
            _cur, _state = "", "empty"
            _mark("skip", model_id, f"显存只剩 {free}MB")
            _note(f"显存只剩 {free}MB，不够 {spec.label}（要 {spec.vram_mb}MB），这次不加载")
            raise GpuBusy(f"显存不够：只剩 {free}MB，{spec.label}要 {spec.vram_mb}MB")

        ok = False
        try:
            # load 都是阻塞的（拉进程、等模型进显存，几十秒），丢线程里，
            # 不然整个聊天循环跟着卡住 —— 那期间连「我在画」都发不出去。
            ok = await asyncio.to_thread(spec.load)
            # 有人把 load 写成 async 了？顺手兼容一下，不然拿到的是协程对象（永远为真）
            if inspect.isawaitable(ok):
                ok = await ok
        except Exception as exc:  # noqa: BLE001
            _note(f"加载 {spec.label} 抛错：{exc}")

        if not ok:
            _cur, _state = "", "empty"
            _mark("fail", model_id, reason)
            _note(f"加载 {spec.label} 失败")
            raise GpuBusy(f"{spec.label} 没加载起来")

        _cur = model_id
        _users = 1
        _state = "running"
        _loaded_at = time.time()
        _mark("load", model_id, reason)
        extra = f"，先等了 {waited:.0f}s" if waited >= 1 else ""
        _note(f"载入 {spec.label}（{spec.vram_mb}MB{extra}）")


async def _do_unload(model_id: str, why: str) -> None:
    global _cur, _state
    spec = _specs.get(model_id)
    if spec is not None:
        try:
            out = spec.unload()
            # 同步的 unload 也认（拿回来的是 None，直接跳过）
            if inspect.isawaitable(out):
                await out
        except Exception as exc:  # noqa: BLE001
            _note(f"卸载 {spec.label} 出错：{exc}")
        _mark("unload", model_id, why)
        _note(f"卸下 {spec.label}（{why}）")
    _cur = ""
    _state = "empty"


def _release(model_id: str) -> None:
    """计数减一。这里不能 await，也不能拿锁 —— 否则会跟切换锁互相等死。"""
    global _users, _state, _last_used
    if _cur != model_id:
        return
    _users = max(0, _users - 1)
    if _users == 0 and _state == "running":
        _state = "idle"
        _last_used = time.time()


async def tick() -> None:
    """巡检调用：空闲够久就卸掉，把显存还回去。"""
    if not _cur or _state != "idle" or _users > 0:
        return
    spec = _specs.get(_cur)
    if spec is None or spec.keep_warm or spec.idle_unload_sec <= 0:
        return
    if time.time() - _last_used < spec.idle_unload_sec:
        return
    async with _lk():
        if _cur and _state == "idle" and _users == 0:
            await _do_unload(_cur, "空闲超时")


async def release_all(why: str = "手动释放") -> None:
    """把槽空出来（面板按钮、程序退出时用）。正在跑的不动。"""
    async with _lk():
        if _cur and _users == 0:
            await _do_unload(_cur, why)


def status() -> dict:
    spec = _specs.get(_cur)
    return {
        "model": _cur,
        "label": spec.label if spec else "",
        "state": _state,
        "vram_mb": spec.vram_mb if spec else 0,
        "users": _users,
        "waiting": _waiting,
        "busy": _users > 0,
        "loaded_sec": int(time.time() - _loaded_at) if _cur else 0,
        "idle_sec": int(time.time() - _last_used)
        if _cur and _state == "idle" else 0,
        "history": [
            {**h, "ago": int(time.time() - h["t"])} for h in _history[-6:]
        ],
        "models": {
            k: {"label": v.label, "vram_mb": v.vram_mb,
                "keep_warm": v.keep_warm, "idle_sec": int(v.idle_unload_sec or 0)}
            for k, v in _specs.items()
        },
    }
