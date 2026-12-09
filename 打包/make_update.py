# -*- coding: utf-8 -*-
"""生成「在线更新」的清单和补丁包。

用法（在 打包 目录下）：
    python make_update.py                       # 以 payload-lite 为准，出到 dist/
    python make_update.py --src payload-lite --out dist
    python make_update.py --notes "这版修了什么"  # 写进清单的更新说明
    python make_update.py --bump 2.3.7          # 顺手改 payload 里的 VERSION

产出（全部放进 dist/，直接整个传到 R2）：
    update.json             清单（含签名）
    core-<版本>.zip         相对上一版变更的文件（小）
    corefull-<版本>.zip     白名单内全部文件（跨版本升级 / 本地被改坏时用）
    exe-<版本>.zip          主程序（只有 exe 变过才出）

白名单只覆盖「会变的代码和少量资源」，models / asr-runtime / napcat 这些
大件永远不进更新包 —— 它们从发布到现在没变过，让用户重下就是耍流氓。
"""
from __future__ import annotations

import argparse
import base64
import hashlib
import json
import pathlib
import re
import sys
import zipfile
from datetime import datetime, timezone, timedelta

# ---------------------------------------------------------------- 白名单

# (目录相对于 payload, 允许的后缀；None = 全部允许；True = 只这一层，不递归)
RULES = [
    ("agent/memory", None, "rec"),          # 面板 + 向量检索代码
    ("agent/qq-bridge", (".py",), "top"),   # 只 bridge.py 这一层，不进 models/napcat
    ("系统", None, "rec"),
    ("资源", None, "rec"),
]
# 顶层零散文件也一起管
TOP_FILES = ["VERSION", "大肥鱼 Talk.ico", "隐藏启动NapCat.vbs"]
EXE_NAME = "大肥鱼 Talk.exe"
# Gitee 免费仓库单文件上限；超过就得靠 R2 直连或手动传
GITEE_FILE_LIMIT = 50 * 1024 * 1024


def r2_public_base(keys_dir: pathlib.Path) -> str:
    """R2 的公开访问前缀（keys/r2.json 里的 public_base），读不到就空串。"""
    try:
        doc = json.loads((keys_dir / "r2.json").read_text("utf-8"))
        return (doc.get("public_base") or "").rstrip("/")
    except Exception:  # noqa: BLE001
        return ""

# 永远不碰（用户数据 / 大件 / 运行时生成）
SKIP_DIRS = {"__pycache__", "data", "models", "asr-runtime", "napcat", "logs"}
SKIP_SUFFIX = {".pyc", ".log", ".bak", ".old", ".tmp", ".swp"}


def sha256_of(path: pathlib.Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def collect(src: pathlib.Path) -> dict[str, dict]:
    """扫描 payload，返回 {相对路径: {sha256,size}}，只收白名单。"""
    out: dict[str, dict] = {}

    def add(p: pathlib.Path) -> None:
        if not p.is_file():
            return
        low = p.name.lower()
        if p.suffix.lower() in SKIP_SUFFIX or ".bak" in low or low.endswith(("~",)):
            return
        rel = p.relative_to(src).as_posix()
        out[rel] = {"sha256": sha256_of(p), "size": p.stat().st_size}

    # exe 也算顶层文件。漏了它 exe_changed 永远是 False，主程序改了也出不出版本，
    # 客户端靠 need_exe 判断「这次要换主程序、更完要重启」。
    for rel in [*TOP_FILES, EXE_NAME]:
        add(src / rel)

    for rel_dir, suffixes, mode in RULES:
        root = src / rel_dir
        if not root.is_dir():
            continue
        it = root.rglob("*") if mode == "rec" else root.glob("*")
        for p in it:
            if any(part in SKIP_DIRS for part in p.relative_to(src).parts):
                continue
            if suffixes and p.suffix.lower() not in suffixes:
                continue
            add(p)
    return out


# ---------------------------------------------------------------- 版本

def read_version(src: pathlib.Path) -> tuple[str, str, str]:
    p = src / "VERSION"
    if not p.is_file():
        return "0.0.0", "", ""
    lines = p.read_text("utf-8").strip().splitlines()
    ver = lines[0].strip() if lines else "0.0.0"
    build = lines[1].strip() if len(lines) > 1 else ""
    # 更新说明只要「这一版」那段：往下读到下一个 2.x.y 标题就停，
    # 别把整份 CHANGELOG 塞进客户端清单里。
    body: list[str] = []
    for ln in lines[2:]:
        if re.fullmatch(r"\d+\.\d+\.\d+", ln.strip()):
            break
        body.append(ln)
    notes = "\n".join(body).strip()
    return ver, build, notes[:2000]


def ver_key(v: str) -> tuple:
    """2.3.10 > 2.3.9：按数字段比，别用字符串比。"""
    parts = []
    for seg in (v or "0").split("."):
        num = "".join(c for c in seg if c.isdigit())
        parts.append(int(num) if num else 0)
    while len(parts) < 3:
        parts.append(0)
    return tuple(parts[:3])


# ---------------------------------------------------------------- 打包

def make_zip(out: pathlib.Path, src: pathlib.Path, files: list[str]) -> tuple[str, int, pathlib.Path]:
    """打完包把内容哈希写进文件名，返回 (sha256, 大小, 最终路径)。

    为什么要改名：Gitee 的 raw 走 CDN，覆盖同名文件后还有一两分钟旧缓存；
    如果清单是新的、补丁包还是旧缓存，客户端算 sha256 就会对不上。
    名字里带哈希 = 同一 URL 永远是同一份字节，缓存再旧也不会错。
    """
    out.parent.mkdir(parents=True, exist_ok=True)
    tmp = out.with_suffix(out.suffix + ".tmp")
    with zipfile.ZipFile(tmp, "w", zipfile.ZIP_DEFLATED, compresslevel=9) as z:
        for rel in files:
            z.write(src / rel, rel)
    digest = sha256_of(tmp)
    final = out.with_name(f"{out.stem}-{digest[:8]}{out.suffix}")
    if final.exists():
        final.unlink()
    tmp.replace(final)
    return digest, final.stat().st_size, final


# ---------------------------------------------------------------- 签名

def load_key(keys_dir: pathlib.Path):
    from cryptography.hazmat.primitives import serialization  # noqa: PLC0415
    p = keys_dir / "update_ed25519.key"
    if not p.is_file():
        raise SystemExit(f"找不到签名私钥：{p}\n先跑 make_keys.py 生成一对。")
    return serialization.load_pem_private_key(p.read_bytes(), password=None)


def canonical(obj: dict) -> bytes:
    body = {k: v for k, v in obj.items() if k != "sig"}
    return json.dumps(body, sort_keys=True, separators=(",", ":"),
                      ensure_ascii=False).encode("utf-8")


def sign(obj: dict, priv) -> str:
    return base64.b64encode(priv.sign(canonical(obj))).decode("ascii")


# ---------------------------------------------------------------- 主流程

def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--src", default="payload-lite")
    ap.add_argument("--out", default="dist")
    ap.add_argument("--keys", default="keys")
    ap.add_argument("--prev", default="", help="上一版 update.json，默认找 dist/update.json")
    ap.add_argument("--notes", default="", help="覆盖清单里的更新说明")
    ap.add_argument("--channel", default="stable")
    ap.add_argument("--bump", default="", help="把 payload 的 VERSION 首行改成这个版本")
    ap.add_argument("--force-exe", action="store_true", help="即使 exe 没变也出一份")
    ap.add_argument("--bundle", action="store_true",
                    help="再打一个整包 dfy-update-<版本>.zip（清单+补丁，方便传网盘/群）")
    args = ap.parse_args()

    here = pathlib.Path(__file__).resolve().parent
    src = (here / args.src).resolve()
    out = (here / args.out).resolve()
    keys = (here / args.keys).resolve()
    if not src.is_dir():
        raise SystemExit(f"payload 目录不存在：{src}")

    if args.bump:
        p = src / "VERSION"
        lines = p.read_text("utf-8").splitlines() if p.is_file() else []
        if len(lines) < 2:
            lines += ["", ""]
        lines[0] = args.bump
        lines[1] = datetime.now().strftime("%Y-%m-%d")
        p.write_text("\n".join(lines) + "\n", "utf-8")
        print(f"VERSION 已改成 {args.bump}")

    ver, build, notes = read_version(src)
    notes = args.notes or notes
    files = collect(src)
    print(f"版本 {ver}（{build}），白名单文件 {len(files)} 个，"
          f"共 {sum(v['size'] for v in files.values()) / 1048576:.1f} MB")

    prev_path = pathlib.Path(args.prev) if args.prev else (out / "update.json")
    prev = {}
    if prev_path.is_file():
        try:
            prev = json.loads(prev_path.read_text("utf-8"))
        except Exception as exc:  # noqa: BLE001
            print(f"[warn] 上一版清单读不出来（{exc}），按首版处理")
            prev = {}
    prev_files = prev.get("files") or {}
    prev_ver = prev.get("version") or ""

    changed = sorted(p for p, meta in files.items()
                     if prev_files.get(p, {}).get("sha256") != meta["sha256"])
    removed = sorted(p for p in prev_files if p not in files)
    exe_rel = EXE_NAME
    exe_changed = exe_rel in files and (
        prev_files.get(exe_rel, {}).get("sha256") != files[exe_rel]["sha256"])

    print(f"相对 {prev_ver or '（无）'}：变更 {len(changed)} 个、删除 {len(removed)} 个、"
          f"exe {'变了' if exe_changed else '没变'}")

    out.mkdir(parents=True, exist_ok=True)
    packages = []

    # 1) 增量包：只放变更文件（exe 单独走）
    delta_files = [p for p in changed if p != exe_rel]
    if delta_files:
        d, s, final = make_zip(out / f"core-{ver}.zip", src, delta_files)
        name = final.name
        packages.append({"id": "core", "kind": "delta", "url": name,
                         "sha256": d, "size": s, "paths": delta_files})
        print(f"  {name}: {len(delta_files)} 个文件 / {s/1024:.0f} KB")

    # 2) 全量代码包：跨版本升级用（不含 exe）
    all_wo_exe = [p for p in files if p != exe_rel]
    d, s, final = make_zip(out / f"corefull-{ver}.zip", src, all_wo_exe)
    name = final.name
    packages.append({"id": "corefull", "kind": "full", "url": name,
                     "sha256": d, "size": s, "paths": all_wo_exe})
    print(f"  {name}: {len(all_wo_exe)} 个文件 / {s/1024:.0f} KB")

    # 3) 主程序：只在变的时候出
    if (exe_changed or args.force_exe) and exe_rel in files:
        d, s, final = make_zip(out / f"exe-{ver}.zip", src, [exe_rel])
        name = final.name
        pkg = {"id": "exe", "kind": "exe", "url": name,
               "sha256": d, "size": s, "paths": [exe_rel]}
        # Gitee 免费版单文件上限 50 MB，主程序包 60~70 MB 传不上去（upload_gitee 会跳过它）。
        # 给这个包一个绝对地址，客户端直接从 R2 拉，不用管 base 是哪个源。
        if s > GITEE_FILE_LIMIT:
            base_pub = r2_public_base(keys)
            if base_pub:
                pkg["url_full"] = f"{base_pub}/dist/{name}"
                print(f"  {name}: {s/1048576:.1f} MB 超过 Gitee 单文件上限，"
                      f"清单里给它单独写了 R2 地址")
            else:
                print(f"  [warn] {name} 超过 Gitee 上限，但读不到 r2.json 的 public_base，"
                      f"这个包只能靠网页手动传或从整包导入")
        packages.append(pkg)

    manifest = {
        "schema": 1,
        "channel": args.channel,
        "version": ver,
        "build": build,
        "prev": prev_ver,
        "published": datetime.now(timezone(timedelta(hours=8))).isoformat(timespec="seconds"),
        "notes": notes,
        "files": files,
        "removed": removed,
        "packages": packages,
    }
    manifest["sig"] = sign(manifest, load_key(keys))

    (out / "update.json").write_text(
        json.dumps(manifest, ensure_ascii=False, indent=1), "utf-8")
    (out / f"update-{ver}.json").write_text(
        json.dumps(manifest, ensure_ascii=False, indent=1), "utf-8")
    total = sum(p["size"] for p in packages)
    print(f"清单写好：{out/'update.json'}　本次要传 {len(packages)} 个包 / {total/1048576:.1f} MB")
    if prev_ver and ver_key(ver) <= ver_key(prev_ver):
        print(f"[warn] 版本没变大（{prev_ver} → {ver}），客户端不会认为这是新版")

    # 清掉 dist 里已经没人引用的旧补丁包，免得越堆越多（远端不删，老链接仍有效）
    keep = {p["url"] for p in packages} | {f"dfy-update-{ver}.zip"}
    for old in list(out.glob("*.zip")):
        if old.name not in keep:
            try:
                old.unlink()
            except OSError:
                pass

    if args.bundle:
        # 整包：清单 + 所有补丁塞一个 zip，用户可以从任何地方（网盘/群文件）拿到，
        # 拖进面板 → 验签 → 装。清单放根目录，补丁放 dist/ 下，解包时两种都能认。
        bundle = out / f"dfy-update-{ver}.zip"
        with zipfile.ZipFile(bundle, "w", zipfile.ZIP_DEFLATED, compresslevel=9) as z:
            z.write(out / "update.json", "update.json")
            for pkg in packages:
                z.write(out / pkg["url"], "dist/" + pkg["url"])
        print(f"整包：{bundle.name} / {bundle.stat().st_size/1048576:.1f} MB"
              f"（可以传网盘或群文件，用户拖进「更新」卡片就能装）")


if __name__ == "__main__":
    sys.exit(main())
