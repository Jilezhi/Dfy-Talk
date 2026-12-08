# -*- mode: python ; coding: utf-8 -*-
"""
大肥鱼 Talk（发行版）· 安装器打包 spec

把 installer.py 打成安装器 exe。**payload 不进 exe**：全量 payload 1.8G
（含 NapCat + QQ），塞进来光是启动解压就要几分钟。交付形态是
「安装器.exe + 同目录 payload/ 文件夹」，installer.py 的 payload_dir()
会优先读 exe 旁边那份。
"""

from PyInstaller.utils.hooks import collect_all

datas = []
hiddenimports = []
for pkg in ["tkinter"]:
    try:
        d, b, h = collect_all(pkg)
        datas += d
        hiddenimports += h
    except Exception:
        pass

a = Analysis(
    ["installer.py"],
    pathex=[],
    binaries=[],
    datas=datas,
    hiddenimports=hiddenimports,
    hookspath=[],
    runtime_hooks=[],
    excludes=["test", "unittest", "pydoc", "matplotlib", "scipy", "pandas", "torch"],
    noarchive=False,
)

pyz = PYZ(a.pure)

exe = EXE(
    pyz,
    a.scripts,
    a.binaries,
    a.datas,
    [],
    name="大肥鱼 Talk 安装器",
    debug=False,
    bootloader_ignore_signals=False,
    strip=False,
    upx=False,
    console=False,
    icon="大肥鱼 Talk.ico",
    disable_windowed_traceback=False,
)
