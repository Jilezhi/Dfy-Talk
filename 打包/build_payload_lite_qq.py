from __future__ import annotations

import argparse
import pathlib
import shutil
import time


ROOT = pathlib.Path(__file__).resolve().parent.parent
OUT = ROOT / "输出"


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--src", default=str(ROOT / "打包" / "payload-lite"))
    ap.add_argument("--work", default="_build_lite")
    args = ap.parse_args()

    src = pathlib.Path(args.src)
    work = OUT / args.work
    if work.exists():
        shutil.rmtree(work, ignore_errors=True)
    work.mkdir(parents=True)

    t0 = time.time()
    print(f"复制 payload {src} -> {work / 'payload'}", flush=True)
    shutil.copytree(src, work / "payload")
    print(f"  复制完成 {time.time()-t0:.0f}s", flush=True)

    qq_src = src / "agent/qq-bridge/napcat/_installer/QQ.exe"
    if not qq_src.is_file():
        qq_src = ROOT / "agent/qq-bridge/napcat/_installer/QQ.exe"
    dst = work / "payload/agent/qq-bridge/napcat/_installer/QQ.exe"
    print(f"放入 QQ 安装包 {qq_src.stat().st_size/1048576:.0f} MB", flush=True)
    shutil.copy2(qq_src, dst)

    sh = work / "payload/agent/qq-bridge/napcat/_installer"
    print("_installer 内容:", sorted(p.name for p in sh.iterdir()))
    total = sum(p.stat().st_size for p in (work / "payload").rglob("*") if p.is_file())
    print(f"payload 共 {total/1073741824:.2f} GB，用时 {time.time()-t0:.0f}s")


if __name__ == "__main__":
    main()
