"""看看主人这会儿是不是正在用电脑。

只有"真要占本地显卡"的事才来问这句（本地 ComfyUI 出图、主动语音）。
豆包是在云端出图，跟这台电脑忙不忙无关 —— bridge.auto_draw_allow 里直接放行。
主人开口要画就更不问了：他都叫画了，卡一下也认。
"""

from __future__ import annotations

import ctypes
import ctypes.wintypes
import subprocess

# 判定阈值（主人可以在面板上改的是另外一份，这里是兜底默认）
VRAM_BUSY_MB = 2500      # 显卡已经被占了这么多，说明有别的程序在用
IDLE_BUSY_SEC = 180      # 键鼠 3 分钟内有动作，就算在忙
UTIL_BUSY_PCT = 50       # 显卡利用率过半，多半在跑游戏/渲染（桌面波动能到 20%，别设太低）


class _LASTINPUTINFO(ctypes.Structure):
    _fields_ = [("cbSize", ctypes.c_uint), ("dwTime", ctypes.c_uint)]


def idle_seconds() -> float:
    """键鼠多久没动了（秒）。取不到就返回一个很大的数，当作空闲。"""
    try:
        li = _LASTINPUTINFO()
        li.cbSize = ctypes.sizeof(li)
        if not ctypes.windll.user32.GetLastInputInfo(ctypes.byref(li)):
            return 1e9
        k32 = ctypes.windll.kernel32
        k32.GetTickCount64.restype = ctypes.c_ulonglong
        return max(0.0, (k32.GetTickCount64() - int(li.dwTime)) / 1000.0)
    except Exception:  # noqa: BLE001
        return 1e9


def gpu() -> tuple[int, int]:
    """(显存已用 MB, 利用率 %)。没显卡或者查不到就返回 (0, 0)。"""
    try:
        out = subprocess.run(
            ["nvidia-smi", "--query-gpu=memory.used,utilization.gpu",
             "--format=csv,noheader,nounits"],
            capture_output=True, timeout=6).stdout.decode("utf-8", "replace").strip()
        line = out.splitlines()[0]
        used, util = [x.strip() for x in line.split(",")[:2]]
        return int(float(used)), int(float(util))
    except Exception:  # noqa: BLE001
        return 0, 0


def busy(vram_mb: int | None = None, idle_sec: int = IDLE_BUSY_SEC,
         util_pct: int = UTIL_BUSY_PCT) -> tuple[bool, str]:
    """现在方便占显卡吗？返回 (忙不忙, 原因)。

    vram_mb=None 表示"这事儿压根不吃显存"（比如豆包走浏览器出图），
    那就只看主人在不在电脑前，显卡上跑着什么跟他无关。
    """
    idle = idle_seconds()
    if idle < idle_sec:
        return True, "你正在用电脑"
    if vram_mb is None:
        return False, ""
    used, util = gpu()
    if used > vram_mb:
        return True, f"显卡上还有别的程序在跑，已经占了 {used}MB"
    if util > util_pct:
        return True, f"显卡正忙着（利用率 {util}%）"
    return False, ""
