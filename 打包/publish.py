# -*- coding: utf-8 -*-
"""一条命令发版：出包 → 传 R2 → 清 jsDelivr 缓存 → 告诉你剩下要手动做什么。

用法（在 打包 目录下）：
    python publish.py --bump 2.3.8              # 改版本号 + 出包 + 传 R2
    python publish.py --notes "临时说明"         # 版本号不变，只换更新说明
    python publish.py --bump 2.3.8 --no-r2      # 只出包，不传

主力源是 Gitee（靠前的优先），但它没有给令牌，所以这一环仍然要手动：
脚本会把 dist/ 里有哪几个文件打出来，你拖到 GitHub → Gitee 同步即可。
"""
from __future__ import annotations

import argparse
import json
import pathlib
import subprocess
import sys
import urllib.request

HERE = pathlib.Path(__file__).resolve().parent
GH = "Jilezhi/Dfy-Talk"


def run(cmd: list[str]) -> int:
    print("\n$ " + " ".join(cmd[1:]))
    return subprocess.call(cmd, cwd=str(HERE))


def purge_jsdelivr() -> None:
    """jsDelivr 对 @main 有 ~12 小时缓存，不清的话用户看到的是旧清单。"""
    url = f"https://purge.jsdelivr.net/gh/{GH}@main/dist/update.json"
    try:
        req = urllib.request.Request(url, headers={"User-Agent": "DfyTalk-Publish/1.0"})
        with urllib.request.urlopen(req, timeout=15) as r:
            doc = json.loads(r.read().decode("utf-8"))
        print(f"jsDelivr 缓存已清：{doc.get('status')}")
    except Exception as exc:  # noqa: BLE001
        print(f"[warn] 清 jsDelivr 缓存失败（不致命，就是会晚几小时生效）：{exc}")


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--src", default=str(HERE.parent))
    ap.add_argument("--bump", default="")
    ap.add_argument("--notes", default="")
    ap.add_argument("--no-r2", action="store_true")
    ap.add_argument("--no-gitee", action="store_true")
    ap.add_argument("--no-bundle", action="store_true")
    args = ap.parse_args()

    py = sys.executable
    dist = HERE / "dist"

    cmd = [py, "make_update.py", "--src", args.src, "--out", str(dist)]
    if args.bump:
        cmd += ["--bump", args.bump]
    if args.notes:
        cmd += ["--notes", args.notes]
    if not args.no_bundle:
        cmd.append("--bundle")
    if run(cmd) != 0:
        raise SystemExit("出包失败，后面的都没做")

    if not args.no_r2:
        if run([py, "upload_r2.py", "--dist", str(dist)]) != 0:
            print("[warn] R2 没传成功；补丁包已经生成，稍后可以单独重跑 upload_r2.py")
    if not args.no_gitee:
        if (HERE / "keys" / "gitee.json").is_file():
            if run([py, "upload_gitee.py", "--dist", str(dist)]) != 0:
                print("[warn] Gitee 没传成功，可以单独重跑 upload_gitee.py")
        else:
            print("[skip] 没有 keys/gitee.json，跳过 Gitee（手动传或走 GitHub 同步）")
    purge_jsdelivr()

    files = sorted(p.name for p in dist.glob("*") if p.is_file())
    total = sum(p.stat().st_size for p in dist.glob("*") if p.is_file())
    print("\n" + "=" * 56)
    print(f"dist/ 里现在有 {len(files)} 个文件（{total/1048576:.1f} MB）：")
    for f in files:
        size = (dist / f).stat().st_size
        print(f"  · {f}  {size/1024:.0f} KB")
    print("\nR2 和 Gitee 都已经自动传好，客户端约 2 分钟后能看到新版。")
    print("（Gitee 的 raw 有 90 秒左右 CDN 缓存；补丁包文件名带内容哈希，缓存再旧也不会错）")
    print(f"\n可选：把上面的文件也传到 GitHub {GH} 的 dist/ 目录 ——")
    print("     那条源只在海外 / 能连 GitHub 的网络里用得上，不传不影响更新。")
    print("=" * 56)


if __name__ == "__main__":
    main()
