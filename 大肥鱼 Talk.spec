# -*- mode: python ; coding: utf-8 -*-
"""
大肥鱼 Talk · 轻量版打包 spec

打包 main.py 为单文件 exe（在项目根目录执行：python -m PyInstaller 大肥鱼 Talk.spec）。个人数据（.env / data / USER.md）和 NapCat
一律不在这里打包 —— 它们由 Inno Setup 决定，或者由 agent 目录在运行时按需生成。

关键点：
1. main.py 顶层只用标准库，重依赖都是函数内延迟 import，
   PyInstaller 静态分析看不到，必须用 collect_all 显式收集。
2. 三个本地模型（bge / rerank / asr）是数据文件，不在 exe 里，随 agent 目录走。
"""

from PyInstaller.utils.hooks import collect_all, collect_submodules

# ---- 隐藏依赖显式收集（延迟 import 的模块）----
hidden = []
datas = []
binaries = []
hiddenimports = []

for pkg in [
    "uvicorn", "fastapi", "starlette", "pydantic",
    "webview", "pystray", "PIL",
    "fastembed", "tokenizers", "onnxruntime",
    "websockets", "httpx", "anyio",
    "edge_tts", "aiohttp",
]:
    try:
        d, b, h = collect_all(pkg)
        datas += d
        binaries += b
        hiddenimports += h
    except Exception:
        pass

# 桥接 / 后端会用到的
hiddenimports += [
    "bridge", "app", "mind", "users", "tools", "stickers",
    "agent_profile", "public_profile", "selfconf", "coreidentity",
    "douyin", "groupids", "asr", "modelchain", "chatgpu", "ctxprof",
    "gpusched", "msquota", "fileread", "doubao",
    "uvicorn.logging", "uvicorn.loops", "uvicorn.loops.auto",
    "uvicorn.protocols", "uvicorn.protocols.http", "uvicorn.protocols.http.auto",
    "uvicorn.protocols.websockets", "uvicorn.protocols.websockets.auto",
    "uvicorn.lifespan", "uvicorn.lifespan.on",
    "win32timezone", "win32api", "win32con", "win32gui",
]

a = Analysis(
    ["main.py"],
    pathex=[],
    binaries=binaries,
    datas=datas,
    hiddenimports=hiddenimports,
    hookspath=[],
    runtime_hooks=[],
    excludes=[
        "tkinter", "test", "unittest", "pydoc", "doctest",
        "matplotlib", "scipy", "pandas", "torch", "tensorflow",
        "IPython", "jupyter", "notebook",
    ],
    noarchive=False,
)

pyz = PYZ(a.pure)

exe = EXE(
    pyz,
    a.scripts,
    a.binaries,
    a.datas,
    [],
    name="大肥鱼 Talk",
    debug=False,
    bootloader_ignore_signals=False,
    strip=False,
    upx=False,
    console=False,          # GUI 程序，无控制台黑框
    icon="资源/大肥鱼 Talk.ico",
    version=None,
    disable_windowed_traceback=False,
)
