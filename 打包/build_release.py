from __future__ import annotations

import argparse
import pathlib
import shutil
import sys
import time
import zipfile


ROOT = pathlib.Path(__file__).resolve().parent.parent
OUT = ROOT / "输出"


def unzip(src: pathlib.Path, dst: pathlib.Path) -> None:
    dst.mkdir(parents=True, exist_ok=True)
    with zipfile.ZipFile(src) as z:
        items = z.infolist()
        total = sum(i.file_size for i in items)
        done = 0
        for i in items:
            if i.is_dir():
                continue
            target = dst / i.filename
            target.parent.mkdir(parents=True, exist_ok=True)
            with z.open(i) as fsrc, target.open("wb") as fdst:
                shutil.copyfileobj(fsrc, fdst)
            done += i.file_size
            if done and len(items) > 50 and done % (300 << 20) < (8 << 20):
                print(f"  解压 {done/1073741824:.2f} / {total/1073741824:.2f} GB", flush=True)


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--from", dest="src", required=True)
    ap.add_argument("--old", default="2.3.6")
    ap.add_argument("--new", default="2.3.7")
    ap.add_argument("--work", default="_build_release")
    args = ap.parse_args()

    src = pathlib.Path(args.src)
    if not src.is_file():
        raise SystemExit(f"找不到 {src}")

    work = OUT / args.work
    if work.exists():
        shutil.rmtree(work, ignore_errors=True)
    t0 = time.time()
    print(f"解包 {src.name} -> {work}")
    unzip(src, work)
    print(f"解包完成 {time.time()-t0:.0f}s")

    tops = [p for p in work.iterdir() if p.is_dir()]
    if len(tops) != 1:
        raise SystemExit(f"顶层目录不是 1 个：{[p.name for p in tops]}")
    old_dir = tops[0]
    new_dir = work / f"大肥鱼 Talk {args.new}"
    if old_dir.name != new_dir.name:
        old_dir.rename(new_dir)
    print("顶层目录:", new_dir.name)

    payload = new_dir / "payload"
    if not (payload / "VERSION").is_file():
        raise SystemExit("payload/VERSION 不存在")

    sys.path.insert(0, str(ROOT / "agent" / "qq-bridge"))
    import os
    os.environ["DFY_UPDATE_ROOT"] = str(payload)
    import updater
    print("payload 本地版本:", updater.local_version(), "| root:", updater.EXE_DIR)
    r = updater.check()
    man = r.pop("_manifest", None)
    print(f"远端 {r.get('remote')} newer={r.get('newer')} 要下 {r.get('size',0)/1048576:.2f} MB")
    if not man or not r.get("newer"):
        raise SystemExit("没有可用的更新（清单可能还是旧版本，稍等缓存刷新再试）")
    res = updater.run_update(man, r["base"])
    print("更新结果:", res)
    print("payload 现在的版本:", updater.local_version())

    removed = 0
    for p in payload.rglob("*.bak_*"):
        try:
            p.unlink()
            removed += 1
        except OSError:
            pass
    print("清掉残留 .bak:", removed)

    html = (payload / "agent/memory/ui/static/index.html").read_text("utf-8")
    assets = payload / "agent/memory/ui/static/assets"
    print("校验：群号", "1139501911" in html, "| 源下拉", "updSrcSel" in html,
          "| QQ群图", (assets / "feedback-qq-group.png").exists(),
          "| 残留公众号", "公众号" in html or (assets / "feedback-qr.png").exists())
    print(f"总计 {time.time()-t0:.0f}s，目录 {new_dir}")


if __name__ == "__main__":
    main()
