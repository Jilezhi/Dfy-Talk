# -*- coding: utf-8 -*-
"""本地模型的上下文窗口：档位、预算、存取。

面板（设置页那根滑杆）和桥接（历史 / 图 / 记忆的预算）共用这一份，
免得两边各写一套数字，最后对不上。

两个要点：
1. Ollama 的 `/v1/chat/completions` 不认 `num_ctx`，窗口只能在服务启动时由
   `OLLAMA_CONTEXT_LENGTH` 定，所以换档必须重启 Ollama。
2. 人设 + 22 个工具说明固定吃掉约 5000 token，档位越小，留给历史的空间越少，
   预算得跟着缩，否则 Ollama 会从前面静默截断（人设都可能被切掉）。
"""
from __future__ import annotations

import json
from pathlib import Path

# 只有这几档，滑杆就卡在这些点上
CTX_OPTIONS: tuple[int, ...] = (8192, 12288, 16384, 32768, 65536, 262144, 524288, 1048576)
CTX_LABELS: dict[int, str] = {
    8192: "8k",
    12288: "12k",
    16384: "16k",
    32768: "32k",
    65536: "64k",
    262144: "256k",
    524288: "512k",
    1048576: "1M",
}
DEFAULT_CTX = 16384

# hist / hist_image 的单位是「条消息」，一轮问答 = 2 条
TIERS: dict[int, dict] = {
    8192: {"hist": 24, "hist_image": 8, "max_images": 2, "image_side": 1024,
           "recall": 4, "recall_chars": 100},
    12288: {"hist": 48, "hist_image": 12, "max_images": 2, "image_side": 1024,
            "recall": 6, "recall_chars": 120},
    16384: {"hist": 80, "hist_image": 20, "max_images": 3, "image_side": 1024,
            "recall": 8, "recall_chars": 150},
    32768: {"hist": 160, "hist_image": 40, "max_images": 4, "image_side": 1024,
            "recall": 10, "recall_chars": 180},
    65536: {"hist": 300, "hist_image": 80, "max_images": 5, "image_side": 1280,
            "recall": 12, "recall_chars": 200},
    262144: {"hist": 400, "hist_image": 120, "max_images": 6, "image_side": 1568,
             "recall": 12, "recall_chars": 200},
    524288: {"hist": 400, "hist_image": 120, "max_images": 6, "image_side": 1568,
             "recall": 12, "recall_chars": 200},
    1048576: {"hist": 400, "hist_image": 120, "max_images": 6, "image_side": 1568,
              "recall": 12, "recall_chars": 200},
}

# 内存里最多留多少条（按最大档存，切小档只是用得更少，不丢数据）
MAX_HIST_STORE = max(t["hist"] for t in TIERS.values())


def label(ctx: int) -> str:
    return CTX_LABELS.get(ctx, f"{ctx // 1024}k")


def normalize(ctx: int) -> int:
    """不在档位里就落到不比它大的最近一档；比最小档还小就抬到 8k。"""
    if ctx in TIERS:
        return ctx
    lower = [c for c in CTX_OPTIONS if c <= ctx]
    return lower[-1] if lower else CTX_OPTIONS[0]


def load(path: Path) -> int:
    """读当前档位，文件不存在/坏了就当 16k。"""
    try:
        raw = json.loads(path.read_text("utf-8"))
        return normalize(int(raw.get("ctx") or 0))
    except Exception:  # noqa: BLE001
        return DEFAULT_CTX


def save(path: Path, ctx: int) -> int:
    ctx = normalize(ctx)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps({"ctx": ctx}, ensure_ascii=False), "utf-8")
    return ctx


def tier(ctx: int) -> dict:
    return TIERS[normalize(ctx)]
