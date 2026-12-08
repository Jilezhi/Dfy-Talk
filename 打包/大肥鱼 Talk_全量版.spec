# -*- mode: python ; coding: utf-8 -*-
"""
大肥鱼 Talk · 全量版安装器打包 spec

全量版 = 轻量版 + NapCat/QQ 壳（锁定 9.9.33-52230），开箱即用。
payload 在 build_full/agent（由 build_payload_full.py 组装，已排除全部个人隐私）。

注意用 onedir（EXE + COLLECT）而不是 onefile：
payload 2.3G 塞 onefile 的话，用户每次打开安装器都要先解压一遍，太慢。
onedir 时 payload 直接躺在 _internal/payload 里，安装时原地读取。
"""

from PyInstaller.utils.hooks import collect_all

datas = [
    # 主程序
    ("dist/大肥鱼 Talk.exe", "payload"),
    ("dist/大肥鱼 Talk.ico", "payload"),
    ("dist/提示条.ps1", "payload"),
    ("dist/隐藏启动NapCat.vbs", "payload"),
    # agent 目录（代码 + 三个内置模型 + NapCat/QQ 壳，已排除个人数据）
    ("build_full/agent", "payload/agent"),
]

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
    [],
    exclude_binaries=True,          # onedir：二进制交给 COLLECT
    name="大肥鱼 Talk_全量版_安装器",
    debug=False,
    bootloader_ignore_signals=False,
    strip=False,
    upx=False,
    console=False,
    icon="大肥鱼 Talk.ico",
    disable_windowed_traceback=False,
)

coll = COLLECT(
    exe,
    a.binaries,
    a.datas,
    strip=False,
    upx=False,
    name="大肥鱼 Talk_全量版_安装器",
)
