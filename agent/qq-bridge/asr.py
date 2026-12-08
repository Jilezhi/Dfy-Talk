"""把一条语音转成文字。由 bridge.py 通过 uv 调用：

    uv run --python 3.12 --with faster-whisper --with av==13.1.0 python asr.py <音频文件>

模型放在 qq-bridge/models/asr/base（直接下载的 CT2 文件，不走 HF 的 snapshot）。
"""

from __future__ import annotations

import json
import os
import sys
from pathlib import Path

os.environ.setdefault("HF_ENDPOINT", "https://hf-mirror.com")

MODEL_DIR = Path(__file__).resolve().parent / "models" / "asr"
MODEL_SIZE = os.environ.get("ASR_MODEL", "base")


def main() -> int:
    if len(sys.argv) < 2:
        print(json.dumps({"text": "", "error": "no input"}, ensure_ascii=False))
        return 2
    path = sys.argv[1]
    if not Path(path).is_file():
        print(json.dumps({"text": "", "error": "file not found"}, ensure_ascii=False))
        return 2
    try:
        from faster_whisper import WhisperModel
    except Exception as exc:  # noqa: BLE001
        print(json.dumps({"text": "", "error": f"import failed: {exc}"}, ensure_ascii=False))
        return 3

    try:
        MODEL_DIR.mkdir(parents=True, exist_ok=True)
        local = MODEL_DIR / MODEL_SIZE
        source = str(local) if (local / "model.bin").is_file() else MODEL_SIZE
        model = WhisperModel(source, device="cpu", compute_type="int8",
                             download_root=str(MODEL_DIR))
        segments, info = model.transcribe(
            path, language="zh", vad_filter=True, beam_size=1,
            initial_prompt="以下是普通话的句子，用简体中文。",
        )
        text = "".join(s.text for s in segments).strip()
        print(json.dumps({"text": text, "duration": round(info.duration, 1)},
                         ensure_ascii=False))
        return 0
    except Exception as exc:  # noqa: BLE001
        print(json.dumps({"text": "", "error": str(exc)}, ensure_ascii=False))
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
