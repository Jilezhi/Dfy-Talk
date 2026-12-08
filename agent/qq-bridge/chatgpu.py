# -*- coding: utf-8 -*-
"""本地聊天模型（Ollama）也挂到显存调度器上。

为什么需要这一层：Ollama 自己不讲道理 —— 谁调它，它就把 5.4G 塞进显存，
塞不下就报错，也不会先问问语音或画图同不同意。8G 卡上三个模型互斥，
所以聊天也得排队进那个单槽。

和别的模型不一样的地方：
  · 它不是我们拉起的进程，加载/卸载只能通过 Ollama 的 HTTP 接口请求；
  · Ollama 自己也有 keep_alive 倒计时，会和调度器抢着卸 —— 所以加载时把
    keep_alive 拉长（默认 30 分钟），卸不卸由调度器说了算；
  · 云端模型（DeepSeek）不走显存，slot() 直接空转，一点开销都没有。
"""
from __future__ import annotations

import asyncio
import time
from contextlib import asynccontextmanager

import httpx

# 实测 qwen3-vl:8b-instruct Q4_K_M：size_vram 5.15G，留点余量报 5.6G
VRAM_MB = 5600
# 被别的模型（语音、画图）从显存里挤掉之后，撑一会儿先走云端，别紧接着又抢回来
PREEMPT_SEC = 300.0
_preempt_at = 0.0
KEEP_ALIVE = "30m"          # 只用来压住 Ollama 自己的倒计时，真正的卸载看调度器
UNLOAD_WAIT = 8.0           # 等它真的从显存里退出来


def mark_preempted() -> None:
    """被别人挤掉了：接下来 PREEMPT_SEC 秒内聊天走云端，不去争显存。"""
    global _preempt_at
    _preempt_at = time.time()


def should_use_cloud() -> bool:
    return bool(_preempt_at) and time.time() - _preempt_at < PREEMPT_SEC


def mark_local_ok() -> None:
    """本地又能用了 —— 下次照常用本地。"""
    global _preempt_at
    _preempt_at = 0.0


def is_local(env: dict) -> bool:
    """看 base_url 判断：本地 Ollama 才需要占显存。"""
    base = str((env or {}).get("DEEPSEEK_BASE_URL") or "").strip().lower()
    return any(k in base for k in ("127.0.0.1", "localhost", "0.0.0.0", "::1", ":11434"))


def _root(env: dict) -> str:
    """http://127.0.0.1:11434/v1 → http://127.0.0.1:11434"""
    base = str((env or {}).get("DEEPSEEK_BASE_URL") or "http://127.0.0.1:11434").rstrip("/")
    return base[:-3] if base.endswith("/v1") else base


def _model(env: dict) -> str:
    return str((env or {}).get("DEEPSEEK_MODEL") or "qwen3-vl:8b-instruct").strip()


def loaded(env: dict) -> bool:
    """模型是不是真的躺在显存里（/api/ps 里 size_vram 大于 0）。"""
    if not is_local(env):
        return False
    try:
        with httpx.Client(timeout=2.5, trust_env=False) as c:
            r = c.get(_root(env) + "/api/ps")
            if r.status_code != 200:
                return False
            for m in (r.json() or {}).get("models") or []:
                name = str(m.get("name") or m.get("model") or "")
                if name.split(":")[0] in _model(env) and int(m.get("size_vram") or 0) > 0:
                    return True
    except Exception:  # noqa: BLE001
        return False
    return False


def _who() -> str:
    """谁把我拉进显存的 —— 记下调用链，省得事后猜。"""
    import traceback
    frames = [f"{f.name}" for f in traceback.extract_stack()[-6:-1]]
    return " < ".join(reversed(frames))


def load(env: dict) -> bool:
    """让它进显存。空 prompt 只是触发加载，不会真生成。"""
    try:
        print(f"[chatgpu] 拉取 {_model(env)}，调用链：{_who()}", flush=True)
        with httpx.Client(timeout=180, trust_env=False) as c:
            r = c.post(_root(env) + "/api/generate",
                       json={"model": _model(env), "prompt": "", "stream": False,
                             "keep_alive": KEEP_ALIVE})
            if r.status_code != 200:
                return False
        return loaded(env)
    except Exception:  # noqa: BLE001
        return False


def unload(env: dict) -> None:
    """keep_alive=0 立刻请出去，然后等显存真的掉下来。"""
    try:
        with httpx.Client(timeout=30, trust_env=False) as c:
            c.post(_root(env) + "/api/generate",
                   json={"model": _model(env), "keep_alive": 0, "stream": False})
    except Exception:  # noqa: BLE001
        return
    end = time.time() + UNLOAD_WAIT
    while time.time() < end:
        if not loaded(env):
            return
        time.sleep(0.4)


@asynccontextmanager
async def slot(env: dict, timeout: float = 120.0, reason: str = "本地回话",
               on_busy: str = "raise"):
    """本地模型才排队占槽；云端 API 直接穿过去，不碰调度器。

    on_busy="pass" 给旁路任务用（识图、记事实）：排不上队就算了，
    照常发请求让它自己失败，别把整条消息带崩。
    """
    if not is_local(env):
        yield None
        return
    import gpusched

    try:
        async with gpusched.use("chat", timeout=timeout, reason=reason) as spec:
            yield spec
    except KeyError:
        # 调度器里没注册（比如面板进程复用了这个函数）—— 宁可照常调用，也别让人说不了话
        yield None
    except gpusched.GpuBusy:
        if on_busy == "pass":
            yield None
        else:
            raise


def register(sched, env_getter) -> None:
    """把聊天模型挂到调度器上。

    env_getter 每次现读 .env：面板里换了模型（本地↔云端、换一个本地模型），
    不用重启也得跟着变。

    注意两个回调的形状是**不一样**的，抄别人的注册时别抄错：
      load   必须是同步函数（调度器自己丢进线程跑，是 async 会被当协程对象吞掉）
      unload 必须是 async 函数（调度器直接 await 它）
    """
    import gpusched

    async def _unload() -> None:
        await asyncio.to_thread(unload, env_getter())

    sched.register(gpusched.ModelSpec(
        id="chat",
        label="本地聊天模型",
        vram_mb=VRAM_MB,
        load=lambda: load(env_getter()),
        unload=_unload,
        healthy=lambda: loaded(env_getter()),
        idle_unload_sec=-1,    # 跟全局 IDLE_SEC（默认 5 分钟）走
        keep_warm=False,
        on_preempt=mark_preempted,
    ))
