# -*- mode: python ; coding: utf-8 -*-
"""
大肥鱼 Talk（发行版）· payload 组装脚本

从发行版自己的 agent 目录复制程序骨架到 打包/payload/agent，
给 Inno Setup / PyInstaller 打安装包用。

用法：
    python build_payload_full.py                    # lite（默认）
    python build_payload_full.py --variant full     # 带已解压 QQ + NapCat
    python build_payload_full.py --dry-run          # 只统计，不落盘

两个变体：
    lite  不带 QQ 客户端。payload 约 0.6 GB —— 发 GitHub Release / 演示 / 合规版。
          用户装完要自己跑一次 _installer\\NapCatInstaller.exe 下载 QQ。

    full  带已解压的 NapCat.52230.Shell（内含 QQ 9.9.33 本体）+ 314 MB 的 QQ 安装包。
          payload 约 2.09 GB —— 只能走私域分发（GitHub Release 单文件上限 2 GB）。
          用户装完直接能用，不用跑安装器、不用等 300 MB 下载，
          离线也能重装 QQ。

排除：
  - agent/data/                       聊天记录、记忆、相册（隐私）
  - agent/qq-bridge/.env*             密钥（只留 .env.example）
  - qq-bridge/napcat/**/cache         扫过的二维码
  - qq-bridge/napcat/**/config/*      账号配置、WebUI token（**只保留** onebot11.json
                                      和 napcat.json 两份无隐私的通用模板）
  - qq-bridge/napcat/**/guild1.db*    QQ 频道库（可能含用户数据）
  - napcat 之外的 node_modules        前端构建产物
  - __pycache__ / *.pyc / *.log / *.bak / *.tmp

保留（这两条是踩过坑写下的，别再改回去）：
  - qq-bridge/napcat/**/node_modules  ★ NapCat 的 express 等 66 个运行时依赖全在这，
                                        删了这个变量装出来就是
                                        "Cannot find package 'express'" 崩溃。
  - NapCat.XXXXX.Shell/QQ.exe         ★ 这是 Shell 的启动器，不是腾讯安装包。
                                        只跳过 _installer 根目录那个 314 MB 安装包。
"""

import shutil
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent            # 打包/
ROOT = HERE.parent                                # 项目根
SRC = ROOT / "agent"
DST = HERE / "payload" / "agent"

# 任何位置都排除
EXCLUDE_DIRS_ALWAYS = {"__pycache__", ".git", ".vscode"}

# agent 业务数据目录（防止把本机聊天记录打进包）
EXCLUDE_DIRS_DATA = {"data", "notes", "backups"}

# NapCat 只整体排除 cache（扫过的二维码）
NAPCAT_SKIP_DIRS = {"cache"}

# config 目录不能整体排除 —— 里面有两份**通用模板**，装了但没有它们，
# NapCat 会用默认配置（OneBot 端口/WS 可能不对），大肥鱼就永远连不上。
# 这两份不含 QQ 号、不含 token，可以带：
NAPCAT_CONFIG_KEEP = {"onebot11.json", "napcat.json"}

EXCLUDE_FILES = {
    "FACT.md", "chat-facts.md",
    ".env", ".env.bak",
    "CACHEDIR.TAG",
}
EXCLUDE_SUFFIX = (".pyc", ".pyo", ".log", ".tmp", ".bak")

SKIP_DIR_SUFFIX = (".Shell",)     # NapCat.XXXXX.Shell = 已部署的 QQ 本体 + NapCat


def excluded_dir(name: str, rel_parts: tuple, variant: str) -> bool:
    """判断一个目录要不要跳过。rel_parts 是它相对 agent/ 的路径分段。"""
    if name in EXCLUDE_DIRS_ALWAYS:
        return True

    in_napcat = "napcat" in rel_parts

    # ★ node_modules 在 napcat 里是运行时依赖，绝不能删
    if name == "node_modules":
        return not in_napcat

    if name in EXCLUDE_DIRS_DATA:
        return True

    if in_napcat and name in NAPCAT_SKIP_DIRS:
        return True

    # 只有 lite 才跳过已部署的 Shell
    if variant == "lite" and name.endswith(SKIP_DIR_SUFFIX):
        return True

    return False


def excluded_file(name: str, rel_parts: tuple, variant: str) -> bool:
    """判断一个文件要不要跳过。"""
    low = name.lower()
    in_napcat = "napcat" in rel_parts

    # napcat 的 config 目录：只留通用模板，其余（含 QQ 号 / WebUI token）一律不带
    if in_napcat and "config" in rel_parts:
        return name not in NAPCAT_CONFIG_KEEP

    if name == "QQ.exe":
        # lite：任何 QQ 都不带。
        # full：全带 —— 包括 _installer 根下那个 314 MB 安装包（离线重装 QQ 用），
        #       以及 Shell 内部的启动器。
        return variant == "lite"

    # QQ 频道数据库，可能含用户数据，不带
    if name.startswith("guild1.db"):
        return True

    if name in EXCLUDE_FILES:
        return True
    if low.endswith(EXCLUDE_SUFFIX):
        return True
    if low.startswith(".env"):
        return True
    return False


def copy_tree(src: Path, dst: Path, variant: str, dry: bool) -> tuple[int, int, int]:
    """返回 (复制文件数, 跳过文件数, 总字节数)。"""
    n_files = n_skip = n_bytes = 0
    dst.mkdir(parents=True, exist_ok=True)

    for root, dirs, files in src.walk():
        rel = root.relative_to(src)
        rel_parts = rel.parts

        dirs[:] = [d for d in dirs if not excluded_dir(d, rel_parts + (d,), variant)]

        for f in files:
            if excluded_file(f, rel_parts, variant):
                n_skip += 1
                continue
            srcf = root / f
            try:
                n_bytes += srcf.stat().st_size
            except OSError:
                pass
            if not dry:
                out = dst / rel / f
                out.parent.mkdir(parents=True, exist_ok=True)
                shutil.copy2(srcf, out)
            n_files += 1

    return n_files, n_skip, n_bytes


def check_napcat_payload(agent_dir: Path) -> tuple[bool, list[str]]:
    """打包后自检：NapCat 的运行时依赖是否完整。

    这一步是防呆用的 —— 以前 Node 少了 express 不会有人发现，
    要等用户装完双击才看到一屏英文报错。
    """
    notes: list[str] = []
    installer = agent_dir / "qq-bridge" / "napcat" / "_installer"
    shells = sorted(installer.glob("NapCat*.Shell")) if installer.is_dir() else []

    if not shells:
        return True, ["payload 未带 NapCat Shell（lite 变体，跳过自检）"]

    ok = True
    for sh in shells:
        napcat_dirs = list(sh.glob("versions/*/resources/app/napcat"))
        if not napcat_dirs:
            ok = False
            notes.append(f"[失败] {sh.name}: 找不到 versions/*/resources/app/napcat")
            continue
        for nd in napcat_dirs:
            nm = nd / "node_modules"
            if not nm.is_dir():
                ok = False
                notes.append(f"[失败] {sh.name}: 缺 node_modules（NapCat 起不来）")
                continue
            if not (nm / "express" / "package.json").is_file():
                ok = False
                notes.append(f"[失败] {sh.name}: node_modules 里没有 express")
            pkgs = [p for p in nm.iterdir() if p.is_dir()]
            if len(pkgs) < 60:
                ok = False
                notes.append(f"[失败] {sh.name}: 依赖包只有 {len(pkgs)} 个（应 ≥66）")
            if not (nd / "napcat.mjs").is_file():
                ok = False
                notes.append(f"[失败] {sh.name}: 缺 napcat.mjs")
            if ok:
                notes.append(f"[通过] {sh.name}: {len(pkgs)} 个依赖包，express 在位")
    return ok, notes


def main(argv: list[str]) -> int:
    variant = "lite"
    dry = False
    dst = DST                      # 默认 打包/payload/agent
    if "--variant" in argv:
        i = argv.index("--variant")
        if i + 1 < len(argv):
            variant = argv[i + 1]
    if "--out" in argv:
        # 指定另一个 payload 目录（末尾自动补 agent/），避免覆盖现有 full payload
        i = argv.index("--out")
        if i + 1 < len(argv):
            dst = Path(argv[i + 1]) / "agent"
    if "--dry-run" in argv:
        dry = True

    if variant not in ("lite", "full"):
        print(f"未知变体：{variant}（只能是 lite 或 full）")
        return 2

    if not SRC.is_dir():
        print(f"找不到源目录：{SRC}")
        return 2

    print(f"变体：{variant}{'（dry-run，不落盘）' if dry else ''}")
    print(f"源　：{SRC}")
    print(f"目标：{dst}")

    if not dry and dst.exists():
        print("清理旧 payload…")
        shutil.rmtree(dst, ignore_errors=True)

    n, skip, total = copy_tree(SRC, dst, variant, dry)

    if not dry:
        ex = SRC / "qq-bridge" / ".env.example"
        if ex.is_file():
            shutil.copy2(ex, dst / "qq-bridge" / ".env.example")
            n += 1

        # 安装时由安装器写 install.json；这里放一份「默认启用豆包」兜底
        state = dst / "data" / "state"
        state.mkdir(parents=True, exist_ok=True)
        (state / "install.json").write_text('{"doubao_draw": true}\n', "utf-8")

    print(f"\n复制完成：{n} 个文件，跳过 {skip} 个")
    print(f"payload 体积：{total / 1024 / 1024 / 1024:.2f} GB")

    print("\n=== NapCat 依赖自检 ===")
    ok, notes = check_napcat_payload(SRC if dry else dst)
    for line in notes:
        print(" ", line)
    if not ok:
        print("\n自检未通过：这个包装到别人电脑上会报 Cannot find package 'express'。")
        print("修法：确认源目录 agent\\qq-bridge\\napcat\\_installer\\NapCat*.Shell")
        print("      的 versions\\*\\resources\\app\\napcat\\node_modules 存在且完整。")
        return 1

    print(f"\n输出：{dst}")
    print("下一步：用 Inno Setup 编译 打包\\大肥鱼 Talk_轻量版.iss" if variant == "lite"
          else "下一步：用 Inno Setup 编译安装包（full 变体体积大，编译和压缩会慢很多）")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
