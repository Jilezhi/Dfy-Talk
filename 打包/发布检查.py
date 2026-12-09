# -*- coding: utf-8 -*-
r"""发版前自查：版本号在 6 处是否一致。

    python 打包\发布检查.py
    python 打包\发布检查.py --root "D:\AI\Dfy Talk发行版" --external "D:\AI\000\06-仓库文档"

加 --release 再核对「两套产出物」齐不齐（成品包 + 升级包）：

    python 打包\发布检查.py --external "D:\AI\000\06-仓库文档" --release
"""
from __future__ import annotations

import argparse
import json
import pathlib
import re
import sys

OK = "OK  "
BAD = "FAIL"


def first_version_line(text: str) -> str:
    for line in text.splitlines():
        line = line.strip()
        if re.fullmatch(r"\d+\.\d+\.\d+", line):
            return line
    return ""


def first_heading_version(text: str) -> str:
    m = re.search(r"^##\s+(\d+\.\d+\.\d+)", text, re.M)
    return m.group(1) if m else ""


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--root", default=str(pathlib.Path(__file__).resolve().parents[1]))
    ap.add_argument("--external", default="",
                    help="仓库文档目录（CHANGELOG.md / README.md 在那里时传进来）")
    ap.add_argument("--release", action="store_true",
                    help="再核对两套产出物：成品包 输出\\<版本>\\Talk.<版本>.zip + 升级包 打包\\dist\\")
    args = ap.parse_args()

    root = pathlib.Path(args.root)
    ext = pathlib.Path(args.external) if args.external else root

    ver_file = root / "VERSION"
    if not ver_file.is_file():
        print(f"{BAD} 找不到 {ver_file}")
        return 1
    want = first_version_line(ver_file.read_text("utf-8"))
    print(f"VERSION 首行：{want}\n")

    rows = []

    def check(name: str, got: str, hint: str = "") -> None:
        rows.append((name, got or "（没找到版本号）", got == want, hint))

    # 1) dist 清单
    for dist in (root / "打包" / "dist" / "update.json",
                 root / "输出" / "中间件" / "dist" / "update.json",
                 root / "dist" / "update.json"):
        if dist.is_file():
            doc = json.loads(dist.read_text("utf-8"))
            check(f"{dist.relative_to(root)} 的 version", str(doc.get("version", "")))
            pkgs = [p.get("url", "") for p in doc.get("packages") or []]
            miss = [u for u in pkgs if not (dist.parent / u).is_file()]
            rows.append((f"{dist.relative_to(root)} 的包是否都在本地",
                         "都在" if not miss else "缺 " + ", ".join(miss), not miss, ""))
            break

    # 2) 文档
    doc = root / "文档"
    p = doc / "更新日志.md"
    if p.is_file():
        check("文档/更新日志.md 顶部条目", first_heading_version(p.read_text("utf-8")))
    p = doc / "使用教程.md"
    if p.is_file():
        m = re.search(r"适用版本：(\d+\.\d+\.\d+)", p.read_text("utf-8"))
        check("文档/使用教程.md 适用版本", m.group(1) if m else "")
    p = doc / "目录说明.md"
    if p.is_file():
        m = re.search(r"（发行版 (\d+\.\d+\.\d+)）", p.read_text("utf-8"))
        check("文档/目录说明.md 标题版本", m.group(1) if m else "")

    # 3) 对外文档（仓库里那两份）
    p = ext / "CHANGELOG.md"
    if p.is_file():
        check("CHANGELOG.md 顶部条目", first_heading_version(p.read_text("utf-8")))
    else:
        rows.append(("CHANGELOG.md", "没找到，跳过", True, "用 --external 指定仓库文档目录"))
    p = ext / "README.md"
    if p.is_file():
        text = p.read_text("utf-8")
        m = re.search(r"Talk\.(\d+\.\d+\.\d+)\.zip", text)
        check("README.md 里的安装包名", m.group(1) if m else "")
        old = sorted({v for v in re.findall(r"\b2\.3\.\d\b", text) if v != want})
        rows.append(("README.md 是否残留旧版本号",
                     "没有" if not old else "还有 " + ", ".join(old), not old,
                     "旧版本号常出现在「磁盘要求 / 下载大小」那几句"))
    else:
        rows.append(("README.md", "没找到，跳过", True, "用 --external 指定"))

    # 4) 文档里是否残留别的 2.3.x（更新日志除外，它本来就有历史）
    # 三类行不算残留：对比句（「2.3.6 → 2.3.7 是 4.27 MB」）、代码块里的示例命令
    # （示例本来就该写下一个版本号，比如 --bump 2.3.8 / --tag v2.3.8）、行内命令
    skip_marks = ("→", "--bump", "--tag v", "--old", "--new", "--manifest",
                  "--asset", "--dir", "--out", "--name", "--from")
    for name in ("使用教程.md", "目录说明.md", "打包规范.md"):
        p = doc / name
        if not p.is_file():
            continue
        body, in_code = [], False
        for ln in p.read_text("utf-8").splitlines():
            if ln.strip().startswith("```"):
                in_code = not in_code
                continue
            if in_code or any(m in ln for m in skip_marks):
                continue
            body.append(ln)
        old = sorted({v for v in re.findall(r"\b2\.3\.\d\b", "\n".join(body)) if v != want})
        rows.append((f"文档/{name} 残留旧版本号",
                     "没有" if not old else "还有 " + ", ".join(old), not old,
                     "对比句、代码块示例已排除，这里报的是正文描述"))

    # 5) 两套产出物（--release 才查）：成品包给新用户，升级包给老用户，缺一半就是半个版本
    if args.release:
        full = root / "输出" / want / f"Talk.{want}.zip"
        if full.is_file():
            rows.append((f"成品包 输出\\{want}\\Talk.{want}.zip",
                         f"{full.stat().st_size / 1048576:.1f} MB", True, ""))
        else:
            rows.append((f"成品包 输出\\{want}\\Talk.{want}.zip", "缺", False,
                         "新用户装不上：跑 build_release.py → make_zip.py"))
        dist = root / "打包" / "dist"
        names = sorted(p.name for p in dist.glob("*") if p.is_file()) if dist.is_dir() else []
        patch = [n for n in names if n.startswith(("core-", "corefull-"))]
        rows.append(("升级包 打包\\dist\\ 里的补丁包",
                     f"{len(patch)} 个" if patch else "缺", bool(patch),
                     "老用户更新不了：跑 publish.py"))

    width = max(len(r[0]) for r in rows) + 2
    bad = 0
    for name, got, okay, hint in rows:
        flag = OK if okay else BAD
        if not okay:
            bad += 1
        print(f"{flag}  {name:<{width}} {got}" + (f"   ← {hint}" if hint and not okay else ""))

    print()
    if bad:
        print(f"{bad} 处不一致。改完再发版 —— 版本号散在 6 个地方，漏一处用户就会看到两个版本。")
        return 1
    print("全部一致，可以发版。")
    return 0


if __name__ == "__main__":
    sys.exit(main())
