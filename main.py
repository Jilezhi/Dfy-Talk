#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""大肥鱼 Talk · 桌面外壳

一个进程里同时跑四件事：

    后端（FastAPI + uvicorn，127.0.0.1:8766）
    QQ 桥接（bridge.py，走 NapCat 的 OneBot WS）
    窗口（pywebview + WebView2）
    托盘（pystray）

关键行为：**点窗口的叉号不退出程序，只是把窗口藏进托盘**。
所以双击快捷方式永远是"把窗口叫出来"，服务一直活着，不会重启、不会重新加载模型。

用法：
    python main.py                 正常启动（显示窗口）
    python main.py --tray          开机自启：只留托盘，不弹窗口
    python main.py --no-bridge     只开面板，不连 QQ（调试用）
    python main.py --port 8767     换端口（调试用，和旧版本并存）
    python main.py --agent-dir D:\\AI\\Dfy\\大肥鱼 Talk\\agent
"""

from __future__ import annotations

import argparse
import asyncio
import ctypes
import json
import os
import re
import socket
import subprocess
import sys
import threading
import time
import traceback
import urllib.parse
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

APP_NAME = "大肥鱼 Talk"
APP_ID = "DfyCompanion"
DEFAULT_PORT = 8766

# 窗口几何（物理像素）。和老版本保持一致：1920×1080 上是 1574×906，顶部留 59。
# 冷启动时先显示这一页。后端要 3-4 秒才响应，这段时间如果什么都不显示，
# 用户就是在盯空桌面 —— 有个转圈页，感知上快得多。
LOADING_HTML = """<!doctype html>
<html><head><meta charset="utf-8"><style>
html,body{margin:0;height:100%;overflow:hidden;
  background:linear-gradient(160deg,#0a1729 0%,#10314f 55%,#0d2340 100%);}
.wrap{height:100%;display:flex;flex-direction:column;align-items:center;
  justify-content:center;font-family:"Microsoft YaHei UI","Segoe UI",sans-serif;
  color:#dbeaff;-webkit-user-select:none;user-select:none;}
.ring{width:46px;height:46px;border-radius:50%;
  border:3px solid rgba(120,180,255,.18);border-top-color:#5aa9ff;
  animation:spin .85s linear infinite;margin-bottom:20px;}
@keyframes spin{to{transform:rotate(360deg)}}
.t{font-size:15px;letter-spacing:.6px;font-weight:600}
.s{font-size:12px;color:#7ba4d4;margin-top:9px;letter-spacing:.3px}
</style></head><body><div class="wrap">
  <div class="ring"></div>
  <div class="t">大肥鱼 Talk 正在准备</div>
  <div class="s">马上就好</div>
</div></body></html>"""

WIN_W, WIN_H, WIN_Y = 1574, 906, 59


# 打包成「无控制台」程序（pythonw / PyInstaller --windowed）时，Python 的
# sys.stdout / sys.stderr 是 None。uvicorn、logging 一往 stderr 写就抛
# AttributeError，进程还没开窗口就死了（表现是双击没反应、日志只到一半）。
# 所以第一件事就是把这两个洞堵上。
class _DevNull:
    encoding = "utf-8"

    def write(self, *_args, **_kwargs) -> int:
        return 0

    def flush(self) -> None:
        pass

    def isatty(self) -> bool:
        return False


if sys.stdout is None:
    sys.stdout = _DevNull()          # type: ignore[assignment]
if sys.stderr is None:
    sys.stderr = _DevNull()          # type: ignore[assignment]

FROZEN = bool(getattr(sys, "frozen", False))
HERE = (Path(sys.executable).resolve().parent if FROZEN else Path(__file__).resolve().parent)

# 目录约定（改结构时只改这里）：脚本/系统/资源 三处是 exe 按固定路径找的，
# 别再挪。老的平铺路径保留在下面的 _pick() 里，升级过来的旧目录也能用。
DIR_SCRIPT = HERE / "脚本"        # 人双击的：启动、装开机任务
DIR_SYSTEM = HERE / "系统"        # 程序自己调的：提示条、NapCat 静默启动
DIR_ASSET = HERE / "资源"         # 图标


def _pick(name: str, folder: Path) -> Path:
    """先找新目录，没有再回退到根目录（兼容老结构）。"""
    p = folder / name
    return p if p.is_file() else (HERE / name)


def _read_version() -> str:
    """版本号只有一个来源：程序目录下的 VERSION 文件。"""
    for base in (HERE, HERE.parent):
        try:
            p = base / "VERSION"
            if p.is_file():
                v = p.read_text(encoding="utf-8").strip().splitlines()
                if v and v[0].strip():
                    return v[0].strip()
        except OSError:
            pass
    return "0.0.0"


APP_VERSION = _read_version()


state: dict = {
    "window": None,
    "tray": None,
    "toast": None,
    "agent": None,
    "data_dir": None,
    "backend_ready": False,
    "hide_on_start": False,
    "quitting": False,
    "notified": False,
    "port": DEFAULT_PORT,
}
_log_lock = threading.Lock()
_log_path: Path | None = None


def local_get(port: int, path: str, timeout: float = 1.5) -> str | None:
    """访问 127.0.0.1 的 GET，返回响应体；失败返回 None。

    不用 urllib：它会读 http_proxy，把回环请求先丢给代理（连不上再回退，白等 1-2 秒）；
    而且 OpenerDirector 不是线程安全的，主线程和 HTTP 线程共用会互相踩。
    http.client 每次新建连接，直连、干净、线程安全。
    """
    import http.client

    try:
        conn = http.client.HTTPConnection("127.0.0.1", port, timeout=timeout)
        try:
            conn.request("GET", path, headers={"Connection": "close"})
            resp = conn.getresponse()
            body = resp.read()
            if resp.status != 200:
                return None
            return body.decode("utf-8", "replace")
        finally:
            conn.close()
    except Exception:
        return None


# ---------------------------------------------------------------- 日志

def log(msg: str) -> None:
    line = time.strftime("%H:%M:%S") + " " + msg
    with _log_lock:
        try:
            print(line, flush=True)
        except Exception:
            pass
        if _log_path is not None:
            try:
                _log_path.parent.mkdir(parents=True, exist_ok=True)
                with open(_log_path, "a", encoding="utf-8") as fh:
                    fh.write(line + "\n")
            except Exception:
                pass


# ---------------------------------------------------------------- 路径

def find_agent_dir(explicit: str | None) -> Path:
    cands: list[Path] = []
    if explicit:
        cands.append(Path(explicit))
    env = os.environ.get("DFY_AGENT_DIR")
    if env:
        cands.append(Path(env))
    # 合并后只有一种布局：exe / main.py 旁边就是 agent/
    cands.append(HERE / "agent")
    for c in cands:
        try:
            if (c / "memory" / "ui" / "app.py").is_file():
                return c.resolve()
        except OSError:
            continue
    raise SystemExit("找不到 agent 目录（用 --agent-dir 指定，或设 DFY_AGENT_DIR）")


# ---------------------------------------------------------------- 窗口显示 / 隐藏

def is_visible() -> bool:
    return bool(state.get("visible"))


def show_panel(tab: str = "") -> None:
    win = state.get("window")
    if win is None:
        return
    try:
        win.show()
        win.restore()
        state["visible"] = True
    except Exception as exc:
        log(f"[窗口] 显示失败: {exc}")
        return
    if tab:
        # 面板是单页应用，切页只能靠它自己的 switchTab
        try:
            win.evaluate_js(f"switchTab({tab!r})")
        except Exception as exc:
            log(f"[窗口] 切页失败: {exc}")

    # 光 show() 不够：窗口可能被其它窗口压在下面（用户以为"没开"）。
    # 摆回固定尺寸，再试着抢前台（托盘菜单走这里；双击那条路是第二个进程去抢）。
    try:
        hwnd = _own_top_window()
        if hwnd:
            _place_window(hwnd)
            force_foreground(hwnd)
    except Exception as exc:
        log(f"[窗口] 置前失败: {exc}")


def hide_panel() -> None:
    win = state.get("window")
    if win is None:
        return
    try:
        win.hide()
        state["visible"] = False
    except Exception as exc:
        log(f"[窗口] 隐藏失败: {exc}")


def local_post(port: int, path: str, payload: dict | None = None,
               timeout: float = 5.0) -> str | None:
    """往 127.0.0.1 发 JSON POST，返回响应体；失败返回 None。

    跟 local_get 一样绕开 urllib（它读 http_proxy，回环请求会被先丢给代理）。
    """
    import http.client

    try:
        conn = http.client.HTTPConnection("127.0.0.1", port, timeout=timeout)
        try:
            body = b"" if payload is None else json.dumps(payload).encode("utf-8")
            conn.request("POST", path, body=body,
                         headers={"Connection": "close",
                                  "Content-Type": "application/json"})
            resp = conn.getresponse()
            data = resp.read()
            return data.decode("utf-8", "replace") if resp.status == 200 else None
        finally:
            conn.close()
    except Exception:
        return None


def gpu_used_mb() -> int | None:
    """当前显存占用（MB）。查不到就返回 None，别让退出流程因此失败。"""
    try:
        out = subprocess.run(
            ["nvidia-smi", "--query-gpu=memory.used", "--format=csv,noheader,nounits"],
            capture_output=True, timeout=8,
            creationflags=0x08000000).stdout.decode("ascii", "replace").strip()
        return int(out.splitlines()[0])
    except Exception:  # noqa: BLE001
        return None


def _ports() -> int:
    """从配置里取 Ollama 端口，取不到就用 11434。

    端口是可配的（本地模型填了别的地址也能认）。
    """
    from urllib.parse import urlparse

    agent = os.environ.get("AGENT_DIR") or ""
    cfg = _read_env_simple(Path(agent)) if agent else {}

    def _port(url: str, default: int) -> int:
        try:
            p = urlparse(url if "//" in url else "http://" + url).port
            return p or default
        except Exception:  # noqa: BLE001
            return default

    return _port(cfg.get("DEEPSEEK_BASE_URL") or os.environ.get("DEEPSEEK_BASE_URL")
                 or "http://127.0.0.1:11434", 11434)


def _unload_chat_model() -> None:
    """把 Ollama 里正躺着的模型请出显存。

    这里不问调度器（它在 bridge 线程的事件循环里，跨线程调很别扭），
    直接打 Ollama 的 keep_alive=0 —— 请求落地它就真的放掉权重了。
    """
    port = _ports()
    names: list[str] = []
    raw = local_get(port, "/api/ps", timeout=3)
    if raw:
        try:
            names = [m.get("name", "") for m in json.loads(raw).get("models", [])]
        except Exception:  # noqa: BLE001
            names = []
    names = [n for n in names if n]
    if not names:
        log("[退出] 聊天模型没在显存里")
        return
    for n in names:
        ok = local_post(port, "/api/generate", {"model": n, "keep_alive": 0},
                        timeout=15)
        log(f"[退出] 聊天模型 {n} " + ("已要求卸载" if ok is not None else "卸载请求失败"))


def _release_vram() -> None:
    """退出前把显存清干净（只关心聊天模型）。

    本地 Ollama 模型占 5~7G，退出后如果还挂着，下次开游戏或者重新打开面板
    都会撞上"显存不够"。
    """
    before = gpu_used_mb()
    try:
        _unload_chat_model()
    except Exception as exc:  # noqa: BLE001
        log(f"[退出] 聊天模型没收掉: {exc}")

    # 等显存真降下来再走：Ollama / 语音进程卸载都要一两秒，
    # 直接 os._exit 会把没走完的卸载打断。
    for _ in range(16):
        used = gpu_used_mb()
        if used is not None and used < 1200:
            break
        time.sleep(0.5)
    after = gpu_used_mb()
    if before is not None and after is not None:
        log(f"[退出] 显存 {before}MB → {after}MB")


def quit_app() -> None:
    if state["quitting"]:
        return
    state["quitting"] = True
    # 让后端那个 NapCat 看门狗立刻闭嘴：它每 20 秒查一次端口，
    # 退出这几秒里要是正好赶上"连续两次不通 + 距上次已满 3 分钟"，就会再拉一个起来，
    # 然后主程序退掉、NapCat 变孤儿。既然同一进程，用一个环境变量通知最省事。
    os.environ["DFY_QUITTING"] = "1"
    log("[退出] 正在结束…")
    # 清理显存要几秒，先把标题改掉给个"正在关"的反馈，不然像是点了没反应
    try:
        hwnd = _own_top_window()
        if hwnd:
            ctypes.windll.user32.SetWindowTextW(hwnd, "大肥鱼 Talk · 正在退出…")
    except Exception:  # noqa: BLE001
        pass
    # 总开关：退出面板 = 连带停掉 NapCat，不留后台进程（只停 NapCat 自己的 QQ，
    # 不碰用户手动登录的系统 QQ）。
    stop_napcat()
    # 豆包生图那个藏在后台的浏览器也一起收掉，别留孤儿进程
    try:
        import asyncio
        import sys as _sys
        _agent = os.environ.get("AGENT_DIR") or ""
        qb = str(Path(_agent) / "qq-bridge") if _agent else ""
        if qb and qb not in _sys.path:
            _sys.path.insert(0, qb)
        import doubao as _doubao
        asyncio.run(_doubao.close_browser())
        log("[退出] 豆包浏览器已关闭")
    except Exception as exc:
        log(f"[退出] 豆包浏览器没收掉: {exc}")

    # 本地聊天模型（Ollama）不会跟着这个 exe 一起死，不显式收掉会把 5~7G 留在卡上
    try:
        _release_vram()
    except Exception as exc:  # noqa: BLE001
        log(f"[退出] 显存没收干净: {exc}")

    # 顺序很重要：先关面板，再摘图标，最后退出。
    # 反过来的话会出现"托盘图标已经没了、面板还杵在桌面上"——看着像卡死了。
    try:
        win = state.get("window")
        if win is not None:
            win.destroy()
            time.sleep(0.15)                # destroy 是异步的，给它一点时间收尾
    except Exception:  # noqa: BLE001
        pass

    # 托盘图标必须在进程退出前真正摘掉。
    # pystray 的 stop() 只是往它自己的消息循环里投一条消息，由那条线程负责
    # Shell_NotifyIcon(NIM_DELETE) + 销毁隐藏窗口；要是那条消息还没被处理就
    # os._exit，任务栏里的图标就成了"僵尸"，得鼠标划一下才消失。
    # 所以这里必须等它的线程真的结束再往下走。
    try:
        tray = state.get("tray")
        if tray is not None:
            tray.stop()
            th = getattr(tray, "_thread", None)
            for _ in range(25):                     # 最多等 2.5 秒
                if th is None or not th.is_alive():
                    break
                time.sleep(0.1)
            if th is not None and th.is_alive():
                # 兜底：直接让它销毁隐藏窗口，窗口没了图标自然跟着没了
                log("[退出] 托盘线程没停，强制关掉它的隐藏窗口")
                try:
                    hwnd = getattr(tray, "_hwnd", 0)
                    if hwnd:
                        ctypes.windll.user32.PostMessageW(hwnd, 0x0010, 0, 0)  # WM_CLOSE
                except Exception as exc:  # noqa: BLE001
                    log(f"[退出] 强制关托盘窗口失败: {exc}")
                time.sleep(0.25)
            else:
                log("[退出] 托盘图标已摘掉")
    except Exception as exc:  # noqa: BLE001
        log(f"[退出] 托盘没收掉: {exc}")
    time.sleep(0.2)
    os._exit(0)


# ---------------------------------------------------------------- 控制口（单实例 + 托盘/外部调用）

class _CtrlHandler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, *args):        # 不刷访问日志
        pass

    def _send(self, payload: dict) -> None:
        body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        try:
            self.send_response(200)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Access-Control-Allow-Origin", "*")
            self.end_headers()
            self.wfile.write(body)
        except Exception:
            pass

    def do_GET(self):                    # noqa: N802
        self._route()

    def do_POST(self):                   # noqa: N802
        self._route()

    def _route(self) -> None:
        raw = self.path
        path = raw.split("?")[0].rstrip("/") or "/"
        if path == "/ping":
            self._send({"ok": True, "app": APP_ID, "backend": state["backend_ready"]})
        elif path == "/show":
            # 可以带 ?tab=chat 直接落到某一页
            tab = ""
            if "?" in raw:
                q = urllib.parse.parse_qs(raw.split("?", 1)[1])
                tab = (q.get("tab") or [""])[0]
            show_panel(tab)
            self._send({"ok": True, "hwnd": _own_top_window()})
        elif path == "/hide":
            hide_panel()
            self._send({"ok": True})
        elif path == "/state":
            self._send({"ok": True, "visible": is_visible(), "backend": state["backend_ready"]})
        elif path == "/quit":
            self._send({"ok": True})
            threading.Thread(target=quit_app, daemon=False).start()
        else:
            self._send({"ok": False, "error": "unknown"})


def start_ctrl_server(port: int) -> ThreadingHTTPServer | None:
    try:
        srv = ThreadingHTTPServer(("127.0.0.1", port), _CtrlHandler)
    except OSError:
        return None
    threading.Thread(target=srv.serve_forever, name="ctrl", daemon=True).start()
    return srv


def ctrl_call(port: int, action: str, timeout: float = 1.5) -> dict | None:
    body = local_get(port, f"/{action}", timeout)
    if body is None:
        return None
    try:
        return json.loads(body)
    except Exception:
        return None


# ---------------------------------------------------------------- 后端与桥接

def _read_env_simple(agent: Path) -> dict:
    out = {}
    p = agent / "qq-bridge" / ".env"
    try:
        for line in p.read_text("utf-8").splitlines():
            line = line.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            k, v = line.split("=", 1)
            out[k.strip()] = v.strip().strip('"').strip("'")
    except Exception:
        pass
    return out


def start_backend(agent: Path, port: int) -> None:
    os.environ["AGENT_DIR"] = str(agent)
    # 告诉后端「外壳在哪」：设置页的开机自启要指向外壳目录里的启动器
    os.environ["DFY_HOME"] = str(HERE)
    if FROZEN:
        # 打包后告诉后端「我自己在哪」，设置页开机关机自启就指向这个 exe --tray
        os.environ["DFY_EXE"] = str(Path(sys.executable).resolve())
    sys.path.insert(0, str(agent / "memory" / "ui"))
    import uvicorn                        # noqa: PLC0415
    import app as backend                 # noqa: PLC0415

    cfg = uvicorn.Config(backend.app, host="127.0.0.1", port=port,
                         log_level="warning", access_log=False)
    server = uvicorn.Server(cfg)

    def _run() -> None:
        try:
            server.run()
        except Exception:
            log("[后端] 崩了:\n" + traceback.format_exc())

    threading.Thread(target=_run, name="uvicorn", daemon=True).start()


def start_bridge(agent: Path) -> None:
    bridge_dir = agent / "qq-bridge"
    sys.path.insert(0, str(bridge_dir))
    try:
        import bridge                     # noqa: PLC0415
    except Exception:
        log("[桥接] 导入失败:\n" + traceback.format_exc())
        return

    def _run() -> None:
        try:
            asyncio.run(bridge.main())
        except Exception:
            log("[桥接] 崩了:\n" + traceback.format_exc())

    threading.Thread(target=_run, name="bridge", daemon=True).start()


NAPCAT_TASK = "大肥鱼TalkNapCat"

# 大肥鱼自己的开机自启（面板「设置 → 开机自启」读写的就是这个值）
# 发行版单独用一个值名：机器上可能同时装着一份原版，用同名会互相覆盖，
# 谁后启动就把对方的自启抢过来。
AUTOSTART_KEY = r"Software\Microsoft\Windows\CurrentVersion\Run"
AUTOSTART_NAME = "大肥鱼 Talk·发行版"


def _napcat_task_cmd() -> str:
    """把计划任务的详情抓出来（拿不到就返回空串）。"""
    try:
        r = subprocess.run(
            ["schtasks", "/query", "/tn", NAPCAT_TASK, "/fo", "LIST", "/v"],
            capture_output=True, timeout=10,
            creationflags=CREATE_NO_WINDOW,
        )
        if r.returncode != 0:
            return ""
        return (r.stdout or b"").decode("gbk", "replace")
    except Exception:  # noqa: BLE001
        return ""


def napcat_task_vbs() -> Path | None:
    """把计划任务里它**真正在跑**的那个 vbs 抠出来（抠不到返回 None）。

    不跟「我们希望的路径」比 —— 目录整理、换盘、从旧版升级上来时，
    任务里存的都是老路径。只要那个文件真在，任务就照样能跑；
    文件不在才叫坏，好坏跟它在哪个文件夹无关。
    """
    out = _napcat_task_cmd()
    if not out:
        return None
    m = (re.search(r'"([^"\r\n]+?\.vbs)"', out, re.I)
         or re.search(r'([A-Za-z]:\\[^"\r\n]*?\.vbs)', out, re.I))
    if not m:
        return None
    raw = m.group(1).strip().strip('"')
    try:
        return Path(raw)
    except Exception:  # noqa: BLE001
        return None


def napcat_task_ok() -> bool:
    """任务在，而且它指的那个脚本真的存在（存在就一定能跑起来）。"""
    vbs = napcat_task_vbs()
    return bool(vbs and vbs.is_file())


def heal_napcat_task() -> bool:
    """任务还指着老路径、那份 vbs 已经不在了 —— 就地补一个转发脚本。

    为什么不改计划任务：改它要管理员，也就是要弹 UAC。换成「在任务指的
    位置放一个几行的转发脚本」，普通权限就能写，开机链路当场接回来，
    用户什么都不用点、也不会被 UAC 拦。
    """
    vbs = napcat_task_vbs()
    if not vbs or vbs.is_file():
        return False
    real = _pick("隐藏启动NapCat.vbs", DIR_SYSTEM)
    if not real.is_file():
        log("[NapCat] 找不到 系统\\隐藏启动NapCat.vbs，没法补转发")
        return False
    lines = [
        "' 大肥鱼 Talk · 计划任务兼容脚本（自动生成，别删）",
        "'",
        f"' 开机任务里登记的路径是这一份，真正的逻辑在：{real}",
        "' 目录整理后任务还指着老位置；为了不弹 UAC 重新登记，就在这里转一手。",
        "Option Explicit",
        "Dim fso, sh, target, i, cmd",
        'target = "%s"' % real,
        'Set fso = CreateObject("Scripting.FileSystemObject")',
        "If Not fso.FileExists(target) Then WScript.Quit 2",
        'cmd = ""',
        "For i = 0 To WScript.Arguments.Count - 1",
        '    cmd = cmd & " " & WScript.Arguments(i)',
        "Next",
        'Set sh = CreateObject("WScript.Shell")',
        'sh.Run "wscript.exe //nologo //B """ & target & """ " & cmd, 0, False',
    ]
    try:
        vbs.parent.mkdir(parents=True, exist_ok=True)
        vbs.write_text("\r\n".join(lines) + "\r\n", encoding="gbk", errors="replace")
        log(f"[NapCat] 任务指向的老脚本不在了，已补转发：{vbs}")
        return True
    except Exception as exc:  # noqa: BLE001
        log(f"[NapCat] 补转发失败：{exc}")
        return False


def ensure_autostart() -> bool:
    """把开机自启写进 HKCU\\Run（不需要管理员），返回是否写成功。

    面板那个开关读的是同一个值，所以用户在面板里关掉就是删掉它；
    这里只在「值不存在」时补上，不会跟用户的手动选择打架。

    注意访问权限：创建时只要了 KEY_SET_VALUE 的句柄是不能 QueryValueEx 的，
    会直接抛 WinError 5（拒绝访问）——必须把 KEY_QUERY_VALUE 一起申请。
    """
    if not FROZEN:
        return True                   # 开发期跑 python main.py，别污染注册表
    exe = Path(sys.executable).resolve()
    cmd = f'"{exe}" --tray'
    try:
        import winreg                 # noqa: PLC0415
        with winreg.CreateKeyEx(winreg.HKEY_CURRENT_USER, AUTOSTART_KEY, 0,
                                winreg.KEY_SET_VALUE | winreg.KEY_QUERY_VALUE) as k:
            try:
                cur, _ = winreg.QueryValueEx(k, AUTOSTART_NAME)
            except FileNotFoundError:
                cur = ""
            if str(cur or "").strip() == cmd:
                return True
            winreg.SetValueEx(k, AUTOSTART_NAME, 0, winreg.REG_SZ, cmd)
        log(f"[自启] 已写入开机自启：{cmd}")
        return True
    except Exception as exc:  # noqa: BLE001
        log(f"[自启] 写注册表失败：{exc}")
        return False


def spawn_napcat_plain(agent: Path) -> None:
    """没有可用计划任务时的兜底：不提权，直接静默跑一次启动脚本。

    故意不用 runas —— 一路弹 UAC 的开机体验没人受得了。普通权限下 QQ
    注入有可能失败（QQNT.dll v2:-8），失败了就当这次没起来，下次开机
    或者面板里点「重新登录」再说，总比每次拦一个确认框强。
    """
    vbs = _pick("隐藏启动NapCat.vbs", DIR_SYSTEM)
    bot = (_read_env_simple(agent).get("BOT_QQ") or "").strip()
    if not vbs.is_file() or not bot:
        log("[NapCat] 兜底拉不起来：缺 系统\\隐藏启动NapCat.vbs 或 .env 里的 BOT_QQ")
        return
    _m = ensure_onebot11(int(bot) if bot.isdigit() else 0)
    if _m:
        log("[NapCat] " + _m)
    try:
        subprocess.Popen(
            ["wscript.exe", "//nologo", "//B", str(vbs), bot],
            cwd=str(HERE), creationflags=CREATE_NO_WINDOW,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        log("[NapCat] 已直接拉起（不提权）")
    except Exception as exc:  # noqa: BLE001
        log(f"[NapCat] 直接拉起失败：{exc}")


def first_run_setup(agent: Path) -> None:
    """首次运行，把「换台电脑还得手动设置」的两件事一次做掉。

    只跑一次（写标记文件）。之后用户在面板里怎么开关，这里都不会覆盖。
    """
    data_dir = Path(state.get("data_dir") or (agent / "data"))
    flag = data_dir / "state" / "setup_done.flag"
    if flag.is_file():
        return

    log("[自启] 首次运行，开始自动配置")
    # 自启没写成就别落标记，下次启动接着补 —— 否则一次失败就永远不再试
    autostart_ok = ensure_autostart()

    if napcat_task_ok():
        log("[自启] NapCat 计划任务已存在，不用重建")
    elif heal_napcat_task():
        log("[自启] 任务指的老脚本不在，已补转发，开机链路接回来了")
    else:
        # 任务本身没有（新机器 / 被删了）：建任务必须管理员，会弹 UAC。
        # 这里一律不提权，交给安装器（安装时就是管理员）或者下次开机再试。
        log("[自启] 没有可用的 NapCat 计划任务；不提权、不弹 UAC，先用面板「重新登录」顶一下")
        return                    # 不写标记，留着下次启动再自愈

    if not autostart_ok:
        log("[自启] 开机自启这次没写成，下次启动再试")
        return                    # 同样不写标记

    flag.parent.mkdir(parents=True, exist_ok=True)
    flag.write_text(time.strftime("%Y-%m-%d %H:%M:%S"), encoding="utf-8")
    log("[自启] 首次配置完成")


def _boot_sequence(agent: Path) -> None:
    """开机线程：先补配置，再拉 NapCat。顺序不能反 —— 任务建好才拉得起来。"""
    try:
        first_run_setup(agent)
    except Exception as exc:  # noqa: BLE001
        log(f"[自启] 首次配置出错：{exc}")
    ensure_napcat()


def napcat_deps_problems() -> list[str]:
    """检查 NapCat 的运行时依赖是否完整（node_modules 那 66 个包）。

    多半是被杀毒软件拦掉了。缺了就别拉起了 —— NapCat 会在启动瞬间崩一屏
    英文堆栈（Cannot find package 'express'），那个窗口一关就等于 QQ 掉线，
    用户完全不知道发生了什么。宁可这里先拦住，写一句中文进日志。
    """
    agent_dir = Path(state.get("agent") or (HERE / "agent"))
    inst = agent_dir / "qq-bridge" / "napcat" / "_installer"
    if not inst.is_dir():
        return []
    shells = sorted(inst.glob("NapCat*.Shell"))
    if not shells:
        return []                      # 还没装 NapCat，不算依赖问题

    problems: list[str] = []
    for sh in shells:
        for nd in sh.glob("versions/*/resources/app/napcat"):
            nm = nd / "node_modules"
            if not nm.is_dir():
                problems.append(f"{sh.name} 缺 node_modules")
            elif not (nm / "express" / "package.json").is_file():
                problems.append(f"{sh.name} 缺 express")
    return problems


def ensure_napcat() -> None:
    """面板起来时把 NapCat 一起带起来。

    以前：面板开了，QQ 还掉着 —— 要么点「重新登录」，要么等 app.py 里的看门狗
    40 秒后自己发现。现在双击快捷方式就等于「面板 + QQ 一起上线」。

    走计划任务而不是直接拉 exe：那个任务是最高的管理员权限，QQ 注入才不会被挡
    （非管理员拉起会崩在 QQNT.dll，报 error code v2:-8），而且不需要点 UAC。
    """
    if port_in_use(3000):
        log("[NapCat] 已经在跑")
        return
    _deps = napcat_deps_problems()
    if _deps:
        log("[NapCat] 依赖不完整，不拉起：" + "；".join(_deps))
        log("[NapCat] 修法：把 agent\\qq-bridge\\napcat 整个目录加入杀毒软件白名单，"
            "再删掉 _installer\\NapCat*.Shell 重新装一次 QQ")
        return
    # 拉起之前把 OneBot 的 3000 / 3001 补上。包里没带这份配置，NapCat 初次跑
    # 给的是空数组 —— 端口永远不监听，桥接就一直 WinError 1225（远程计算机拒绝连接）。
    _b = (_read_env_simple(Path(state.get("agent") or os.environ.get("DFY_AGENT_DIR")
                                or os.environ.get("AGENT_DIR") or (HERE / "agent"))
                            ).get("BOT_QQ") or "").strip()
    _m = ensure_onebot11(int(_b) if _b.isdigit() else 0)
    if _m:
        log("[NapCat] " + _m)
    # 端口还没通，但引导进程已经在起了：正常启动要 10~30 秒才监听 3000，
    # 这一段里绝不能当"没在跑"再拉一次 —— 两个 QQ 抢同一个数据目录会双双卡死，
    # 谁也不监听端口，然后看门狗再来一次，越积越多。
    waiting = napcat_boot_alive()
    if waiting:
        log(f"[NapCat] 引导进程已经在（{waiting} 个），等它把端口起来，不重复拉")
        return
    if not napcat_task_ok() and heal_napcat_task():
        log("[NapCat] 任务路径已接回（补了转发脚本）")
    if not napcat_task_ok():
        # 连转发都补不上：说明任务本身不在。不提权、不弹 UAC，直接静默起一次。
        log("[NapCat] 没有可用的计划任务，直接拉起（不提权）")
        spawn_napcat_plain(Path(state.get("agent") or (HERE / "agent")))
        return
    log("[NapCat] 没在跑，拉起计划任务")
    try:
        r = subprocess.run(
            ["schtasks", "/run", "/tn", NAPCAT_TASK],
            capture_output=True, timeout=20,
            creationflags=CREATE_NO_WINDOW,
        )
        log(f"[NapCat] schtasks 返回 {r.returncode}")
    except Exception as exc:  # noqa: BLE001
        log(f"[NapCat] 拉起失败: {exc}")


# NapCat 的 QQ 进程路径锚点：NapCat 从它自己的目录拉起 QQ.exe（不是系统 QQ），
# 用这个路径精确识别，只杀 NapCat 的 QQ，绝不碰用户手动登录的系统 QQ。
# 从 agent 目录现算，别写死盘符 —— 装到哪都对。
NAPCAT_QQ_REL = (Path("qq-bridge") / "napcat" / "_installer"
                 / "NapCat.52230.Shell" / "QQ.exe")


def napcat_qq_exe() -> Path:
    """NapCat 自己那份 QQ.exe。目录名带版本号，发行包不带 QQ 时用户自己装，
    版本名可能变 —— 固定路径找不到就扫 NapCat*.Shell。"""
    agent = (state.get("agent") or os.environ.get("DFY_AGENT_DIR")
             or os.environ.get("AGENT_DIR"))
    base = Path(agent) if agent else (HERE / "agent")
    inst = base / "qq-bridge" / "napcat" / "_installer"
    fixed = inst / "NapCat.52230.Shell" / "QQ.exe"
    if fixed.is_file():
        return fixed.resolve()
    try:
        for d in sorted(inst.glob("NapCat*.Shell"), reverse=True):
            p = d / "QQ.exe"
            if p.is_file():
                return p.resolve()
    except OSError:
        pass
    return (base / NAPCAT_QQ_REL).resolve()


def ensure_onebot11(bot_qq: int) -> str:
    """拉起 NapCat 之前补一次 OneBot 网络配置（3000 HTTP / 3001 WS）。

    包里没带这份模板，NapCat 初次运行给的是空数组 —— 端口永远不监听，
    桥接就一直 WinError 1225（远程计算机拒绝连接）。实现在
    agent/qq-bridge/napcat_cfg.py，面板的「重新登录」也调同一份，别两边各写一套。
    """
    try:
        agent = Path(state.get("agent") or os.environ.get("DFY_AGENT_DIR")
                     or os.environ.get("AGENT_DIR") or (HERE / "agent"))
        sys.path.insert(0, str(agent / "qq-bridge"))
        import napcat_cfg  # noqa: PLC0415
        return napcat_cfg.ensure(agent, bot_qq)
    except Exception as exc:  # noqa: BLE001
        log(f"[NapCat] 补 OneBot 配置失败：{exc}")
        return ""


def _wmic_processes() -> list[tuple[int, str]]:
    """用 wmic 拿 (PID, 可执行文件路径) 列表。wmic 是系统自带，不走 PowerShell/cmd 脚本。"""
    try:
        r = subprocess.run(
            ["wmic", "process", "get", "ProcessId,ExecutablePath", "/format:csv"],
            capture_output=True, timeout=30,
            creationflags=CREATE_NO_WINDOW,
        )
        out = r.stdout.decode("gbk", "replace")
    except Exception:  # noqa: BLE001
        return []
    rows: list[tuple[int, str]] = []
    for line in out.splitlines():
        parts = line.split(",")
        # CSV 形如: 节点名,ExecutablePath,ProcessId  —— 也可能顺序不同，按表头找列
        if len(parts) < 3 or not parts[-1].strip().isdigit():
            continue
        pid = int(parts[-1].strip())
        path = parts[1].strip() if len(parts) == 3 else parts[0].strip()
        rows.append((pid, path))
    return rows


def _kill_pid(pid: int) -> bool:
    """用 Windows API 直接终止进程，不依赖 taskkill / PowerShell。"""
    PROCESS_TERMINATE = 0x0001
    kernel32 = ctypes.windll.kernel32
    handle = kernel32.OpenProcess(PROCESS_TERMINATE, False, pid)
    if not handle:
        return False
    try:
        return bool(kernel32.TerminateProcess(handle, 0))
    finally:
        kernel32.CloseHandle(handle)


def napcat_boot_alive() -> int:
    """数一下还有几个 NapCat 引导进程活着（不管 3000 端口通没通）。

    只看进程名：计划任务是最高权限跑的，普通权限读不到它的路径，
    但进程名在 tasklist 里始终可见。返回 0 就是真没有。
    """
    try:
        r = subprocess.run(
            ["tasklist", "/FI", "IMAGENAME eq NapCatWinBootMain.exe", "/NH", "/FO", "CSV"],
            capture_output=True, timeout=20,
            creationflags=CREATE_NO_WINDOW,
        )
        out = r.stdout.decode("gbk", "replace")
    except Exception:  # noqa: BLE001
        return 0
    return sum(1 for line in out.splitlines() if "NapCatWinBootMain.exe" in line)


def stop_napcat() -> None:
    """退出面板时，把 NapCat 连同它的 QQ 一起停掉，不留后台进程。

    只动 NapCat 自己目录里拉起的 QQ.exe / NapCatWinBootMain.exe，
    用户手动登录的系统 QQ 绝不碰。
    """
    log("[NapCat] 退出面板，停掉 NapCat …")

    # 1) 停计划任务（防止它待会儿又被触发）
    try:
        subprocess.run(
            ["schtasks", "/end", "/tn", NAPCAT_TASK],
            capture_output=True, timeout=20,
            creationflags=CREATE_NO_WINDOW,
        )
    except Exception:  # noqa: BLE001
        pass

    # 2) 精确终止 NapCat 的 QQ 进程 + 引导进程
    napcat_dir = str(napcat_qq_exe().parent).lower()
    killed = 0
    for pid, path in _wmic_processes():
        pl = path.lower()
        if pl == napcat_dir + r"\qq.exe" or "napcatwinbootmain" in pl:
            if _kill_pid(pid):
                killed += 1

    # 3) 计划任务是最权限跑的，本程序是普通权限时杀不掉 —— 说清楚，别假装停干净了。
    #    以前这里只报「已停 N 个」，N 可以是 0，而下次启动又会再拉一个，越积越多。
    left = napcat_boot_alive()
    if left:
        log(f"[NapCat] 已停 {killed} 个；还有 {left} 个引导进程权限比本程序高，没杀掉。"
            "请以管理员身份退出一次，或手动结束 NapCatWinBootMain.exe")
    else:
        log(f"[NapCat] 已停 {killed} 个相关进程")


def wait_backend(port: int, seconds: float = 60.0) -> bool:
    # 超时给足 3 秒：/api/home 在后端启动初期要 1.2 秒左右（同时在建索引、加载模型），
    # 之前用 1.0 秒会一直判定"没起来"，白等满 60 秒才开窗口。
    deadline = time.time() + seconds
    while time.time() < deadline:
        if local_get(port, "/api/home", 3.0) is not None:
            state["backend_ready"] = True
            return True
        time.sleep(0.2)
    return False


def port_in_use(port: int) -> bool:
    import socket
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.settimeout(0.4)
        return s.connect_ex(("127.0.0.1", port)) == 0


def force_foreground(hwnd: int) -> bool:
    """把窗口强行带到最前并抢到焦点。

    前台锁的规则是「只有当前前台进程才能改前台」，所以这件事得由**用户刚点起来的
    那个进程**做（它刚启动，Windows 会给它这个权限）。已经常驻的进程自己调
    SetForegroundWindow 通常会被系统忽略，只闪一下任务栏按钮。

    先 AttachThreadInput 挂到前台线程上，绕开软限制，再抢焦点。
    """
    if not hwnd:
        return False
    u = ctypes.windll.user32
    k = ctypes.windll.kernel32
    try:
        u.ShowWindow(hwnd, 9)                     # SW_RESTORE（最小化也能还原）
        u.BringWindowToTop(hwnd)
        # 再顶一下 TOPMOST 后放开：前台锁挡得住"抢焦点"，但挡不住"浮到最上层"，
        # 至少让窗口从别的窗口后面露出来。
        SWP_NOSIZE, SWP_NOMOVE, SWP_SHOWWINDOW = 0x0001, 0x0002, 0x0040
        u.SetWindowPos(hwnd, -1, 0, 0, 0, 0, SWP_NOSIZE | SWP_NOMOVE | SWP_SHOWWINDOW)
        u.SetWindowPos(hwnd, -2, 0, 0, 0, 0, SWP_NOSIZE | SWP_NOMOVE)

        fg = u.GetForegroundWindow()
        tid_fg = u.GetWindowThreadProcessId(fg, None) if fg else 0
        tid_me = k.GetCurrentThreadId()
        attached = False
        if tid_fg and tid_fg != tid_me:
            attached = bool(u.AttachThreadInput(tid_me, tid_fg, True))
        try:
            u.SetForegroundWindow(hwnd)
            u.SetFocus(hwnd)
        finally:
            if attached:
                u.AttachThreadInput(tid_me, tid_fg, False)
        return u.GetForegroundWindow() == hwnd
    except Exception as exc:
        log(f"[窗口] 抢前台失败: {exc}")
        return False


# ---------------------------------------------------------------- 上线提示条

CREATE_NO_WINDOW = 0x08000000


def _powershell() -> str:
    windir = os.environ.get("SystemRoot") or r"C:\Windows"
    return str(Path(windir) / "System32" / "WindowsPowerShell" / "v1.0" / "powershell.exe")


def show_toast(text: str, sub: str = "", life_ms: int = 0):
    """在桌面中下方弹一条蓝色圆角提示（独立进程，WPF 画的，抗锯齿）。

    life_ms=0 表示常驻，直到 stop_toast() 写停止标记。
    这是"启动要花几秒"期间唯一能看见的反馈，没它用户会以为双击没反应。
    """
    ps1 = _pick("提示条.ps1", DIR_SYSTEM)
    if not ps1.is_file():
        log("[提示] 找不到 提示条.ps1，跳过")
        return None

    data = Path(state["data_dir"] or ".")
    logs = data / "logs"
    stop_file = data / "toast.stop"
    ico = _pick("大肥鱼 Talk.ico", DIR_ASSET)

    env = os.environ.copy()
    env["DFY_TOAST_TEXT"] = text
    env["DFY_TOAST_SUB"] = sub
    env["DFY_TOAST_LIFE"] = str(life_ms)
    env["DFY_TOAST_STOP"] = str(stop_file)
    env["DFY_TOAST_ICON"] = str(ico)
    env["DFY_TOAST_LOG"] = str(logs / "toast.log")

    try:
        logs.mkdir(parents=True, exist_ok=True)
        if stop_file.exists():
            stop_file.unlink()
    except Exception:
        pass

    try:
        proc = subprocess.Popen(
            [_powershell(), "-NoProfile", "-Sta", "-ExecutionPolicy", "Bypass",
             "-WindowStyle", "Hidden", "-File", str(ps1)],
            env=env,
            creationflags=CREATE_NO_WINDOW,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
        log(f"[提示] 弹出「{text}」")
        return proc
    except Exception as exc:
        log(f"[提示] 弹出失败: {exc}")
        return None


def stop_toast(wait: float = 1.4) -> None:
    """让提示条自己淡出（写停止标记），最多等 wait 秒，还没走就收掉。"""
    proc = state.get("toast")
    if proc is None:
        return
    data = Path(state["data_dir"] or ".")
    try:
        (data / "toast.stop").write_text("stop", encoding="utf-8")
    except Exception:
        pass

    deadline = time.time() + wait
    while time.time() < deadline:
        if proc.poll() is not None:
            break
        time.sleep(0.06)
    if proc.poll() is None:
        try:
            proc.terminate()
        except Exception:
            pass
    state["toast"] = None
    try:
        (data / "toast.stop").unlink(missing_ok=True)
    except Exception:
        pass
    log("[提示] 已收起")


# ---------------------------------------------------------------- 窗口外观（图标 / 尺寸）

def find_app_icon(agent: Path) -> Path | None:
    """大肥鱼的 .ico。打包后就在 exe 旁边，开发期在外壳目录。"""
    for p in (DIR_ASSET / "大肥鱼 Talk.ico",
              HERE / "大肥鱼 Talk.ico",
              agent.parent / "大肥鱼 Talk.ico",
              Path(sys.executable).with_suffix(".ico")):
        try:
            if p.is_file():
                return p
        except OSError:
            continue
    return None


def _own_top_window() -> int:
    """枚举本进程的顶层窗口，按标题前缀认出面板本体。

    不能用 Process.MainWindowHandle 那套：进程里还有 GDI+ Window、.NET 广播窗口、
    MSCTFIME 这些带标题的顶层窗口，认错了就会把图标/尺寸设到别人身上。
    """
    import ctypes
    from ctypes import wintypes

    user32 = ctypes.windll.user32
    pid = os.getpid()
    hits: list[int] = []

    proto = ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HWND, wintypes.LPARAM)

    def _cb(hwnd, _lparam):
        p = wintypes.DWORD()
        user32.GetWindowThreadProcessId(hwnd, ctypes.byref(p))
        if p.value != pid:
            return True
        n = user32.GetWindowTextLengthW(hwnd)
        if n <= 0:
            return True
        buf = ctypes.create_unicode_buffer(n + 1)
        user32.GetWindowTextW(hwnd, buf, n + 1)
        if buf.value.startswith(APP_NAME):
            hits.append(int(hwnd))
            return False
        return True

    user32.EnumWindows(proto(_cb), 0)
    return hits[0] if hits else 0


def _apply_icon(hwnd: int, ico: Path) -> bool:
    """标题栏（小图标）+ 任务栏 / Alt+Tab（大图标）都换掉。"""
    import ctypes

    user32 = ctypes.windll.user32
    IMAGE_ICON = 1
    LR_LOADFROMFILE = 0x0010
    WM_SETICON = 0x0080
    ok = False
    for kind, px in ((1, 32), (0, 16)):          # ICON_BIG, ICON_SMALL
        h = user32.LoadImageW(None, str(ico), IMAGE_ICON, px, px, LR_LOADFROMFILE)
        if h:
            user32.SendMessageW(hwnd, WM_SETICON, kind, h)
            ok = True
    return ok


def _place_window(hwnd: int) -> tuple[int, int]:
    """把窗口钉成 WIN_W×WIN_H，水平居中、顶部留 WIN_Y。返回实际尺寸。"""
    import ctypes

    user32 = ctypes.windll.user32
    sw = user32.GetSystemMetrics(0)
    sh = user32.GetSystemMetrics(1)
    w = min(WIN_W, sw - 60)
    h = min(WIN_H, sh - 120)
    x = max(0, (sw - w) // 2)
    y = WIN_Y
    SWP_NOZORDER = 0x0004
    SWP_NOACTIVATE = 0x0010
    user32.SetWindowPos(hwnd, 0, x, y, w, h, SWP_NOZORDER | SWP_NOACTIVATE)
    return w, h


def polish_window(agent: Path, port: int) -> None:
    """窗口一出来就接管：先显示加载页，后端就绪后再换成面板。"""
    hwnd = 0
    for _ in range(40):
        hwnd = _own_top_window()
        if hwnd:
            break
        time.sleep(0.2)

    if hwnd:
        # 先把窗口亮出来（内容是加载页）—— 用户 1-2 秒内就能看到东西，
        # 而不是盯着空桌面等后端把模型/索引准备好。
        if not state["hide_on_start"]:
            try:
                _place_window(hwnd)
                ok = force_foreground(hwnd)
                state["visible"] = True
                log(f"[外观] 窗口已显示（加载页）{'，已置前' if ok else ''}")
            except Exception as exc:
                log(f"[外观] 显示窗口出错: {exc}")
        else:
            try:
                _place_window(hwnd)      # 藏着的窗口也先摆好，等下打开时不用再挪
            except Exception:
                pass
    else:
        log("[外观] 没找到面板窗口")

    ready = wait_backend(port, 60)
    log(f"[外观] 后端{'已就绪' if ready else '超时（仍然尝试加载）'}")

    win = state.get("window")
    if win is not None:
        try:
            win.load_url(f"http://127.0.0.1:{port}/")
        except Exception as exc:
            log(f"[外观] 切换到面板失败: {exc}")

    # 到这里窗口建好了、页面也在加载了，才允许挂托盘图标
    evt = state.get("ready_evt")
    if evt is not None:
        evt.set()

    if not hwnd:
        return

    ico = find_app_icon(agent)
    if ico is not None:
        try:
            if _apply_icon(hwnd, ico):
                log(f"[外观] 图标已换成 {ico.name}")
        except Exception as exc:
            log(f"[外观] 设置图标出错: {exc}")

    try:
        w, h = _place_window(hwnd)
        log(f"[外观] 窗口固定为 {w}×{h} @ y={WIN_Y}")
    except Exception:
        pass


# ---------------------------------------------------------------- 托盘

def tray_image(agent: Path):
    from PIL import Image                  # noqa: PLC0415

    for p in [DIR_ASSET / "大肥鱼 Talk.ico", HERE / "大肥鱼 Talk.ico",
              agent.parent / "大肥鱼 Talk.ico",
              Path(sys.executable).with_suffix(".ico")]:
        try:
            if p.is_file():
                img = Image.open(p)
                img = img.convert("RGBA")
                return img
        except Exception:
            continue
    # 兜底：纯色圆角块，保证托盘有图标
    return Image.new("RGBA", (64, 64), (0, 108, 220, 255))


def tray_when_ready(agent: Path) -> None:
    """等后端真就绪、窗口也建好了，再挂托盘图标。

    托盘是"随时能用"的入口：图标一出现，右键「打开陪伴」就必须立刻把面板亮出来。
    如果提前挂（后端还没好、窗口还没建），用户点了没反应 —— 比不挂更糟。
    """
    evt = state.get("ready_evt")
    if evt is not None:
        evt.wait(80)
    start_tray(agent)


def start_tray(agent: Path) -> None:
    import pystray                         # noqa: PLC0415
    from pystray import Menu, MenuItem     # noqa: PLC0415

    def on_open(icon=None, item=None):
        show_panel()

    def on_hide(icon=None, item=None):
        hide_panel()

    def on_data(icon=None, item=None):
        try:
            os.startfile(str(agent / "data"))   # noqa: S606
        except Exception as exc:
            log(f"[托盘] 打开数据目录失败: {exc}")

    def on_quit(icon=None, item=None):
        # 关键：不能在这个回调里直接退。这个回调就跑在托盘的"消息循环"线程上，
        # 而摘图标（NIM_DELETE）也是那条线程处理的消息——被 quit_app 占住几秒，
        # 窗口就一直挂着，表现就是图标留在任务栏、要鼠标划过才消失。
        # 所以丢到另一条线程里退，回调立刻返回，消息循环能继续跑。
        threading.Thread(target=quit_app, name="quit", daemon=False).start()

    menu = Menu(
        MenuItem("打开陪伴", on_open, default=True),
        MenuItem("收进托盘", on_hide),
        Menu.SEPARATOR,
        MenuItem("打开数据目录", on_data),
        Menu.SEPARATOR,
        MenuItem("退出", on_quit),
    )
    icon = pystray.Icon(APP_ID, tray_image(agent), APP_NAME, menu)
    state["tray"] = icon
    icon.run_detached()
    log("[托盘] 已挂上（服务已就绪，菜单可立即响应）")


# ---------------------------------------------------------------- 主流程

def main() -> int:
    ap = argparse.ArgumentParser(description=APP_NAME)
    ap.add_argument("--port", type=int, default=int(os.environ.get("DFY_PORT") or DEFAULT_PORT))
    ap.add_argument("--ctrl-port", type=int, default=0)
    ap.add_argument("--agent-dir", default=None)
    ap.add_argument("--data-dir", default=None, help="数据目录（默认 agent/data），调试时可指向副本")
    ap.add_argument("--tray", action="store_true", help="只留托盘，不弹面板（开机自启用）")
    ap.add_argument("--no-bridge", action="store_true", help="不连 QQ（调试用）")
    args = ap.parse_args()

    global _log_path

    agent = find_agent_dir(args.agent_dir)
    if args.data_dir:
        data_dir = Path(args.data_dir).resolve()
        os.environ["AGENT_DATA_DIR"] = str(data_dir)
    else:
        data_dir = Path(os.environ.get("AGENT_DATA_DIR") or (agent / "data")).resolve()
    _log_path = data_dir / "logs" / "shell.log"
    state["agent"] = agent
    state["port"] = args.port
    state["data_dir"] = data_dir
    state["hide_on_start"] = args.tray

    log("=" * 46)
    log(f"{APP_NAME} {APP_VERSION} 启动 | agent={agent} | data={data_dir} | port={args.port} | tray={args.tray} | bridge={not args.no_bridge}")

    ctrl_port = args.ctrl_port or (args.port + 2)

    # 已经在跑？把它的窗口叫出来，自己退出（这就是"双击快捷方式秒开"）
    if ctrl_call(ctrl_port, "ping"):
        if args.tray:
            # 开机自启撞上已经开着的实例：别把面板怼到脸上，安静退出
            log("已经有一个实例在跑，开机自启这次不动它")
            return 0
        log("已经有一个实例在跑，把它的面板叫出来")
        res = ctrl_call(ctrl_port, "show") or {}
        hwnd = int(res.get("hwnd") or 0)
        # 让「自己」去抢前台：用户刚双击的就是这个进程，只有它有这个权限
        ok = force_foreground(hwnd) if hwnd else False
        log(f"面板 hwnd={hwnd}，置前{'成功' if ok else '未生效（窗口已显示）'}")
        return 0

    ctrl = start_ctrl_server(ctrl_port)
    if ctrl is None:
        log(f"控制口 {ctrl_port} 被别的程序占了，退出")
        return 1
    log(f"[控制口] 127.0.0.1:{ctrl_port}")

    if port_in_use(args.port):
        log(f"端口 {args.port} 已经被占用（旧版本还在跑？），退出")
        return 1

    # 走到这里说明是真·冷启动（要拉服务，快不了）。先弹「上线中」，别让人以为双击没反应。
    # 面板/托盘已经存在的情况在上面 ping 那一步就 return 了，不会弹。
    #
    # 固定 2.2 秒自己淡出 —— 不要"面板出来才收起"：开机自启（--tray）根本不显示面板，
    # 那样提示会一直挂在屏幕下方，像没人管一样。
    state["toast"] = show_toast("大肥鱼 Talk 上线中", "正在启动服务，稍等一下", 2200)

    start_backend(agent, args.port)
    if not args.no_bridge:
        start_bridge(agent)

    # 面板和 QQ 一起上线：NapCat 没在跑就用计划任务提权拉起来（静默，无黑框）。
    # 放线程里做，不挡窗口创建 —— 面板该秒开还是秒开。
    threading.Thread(target=_boot_sequence, args=(agent,),
                     name="napcat-boot", daemon=True).start()
    # 托盘稍后再挂：等后端就绪 + 窗口建好（ready_evt），这样图标一出现就能用
    state["ready_evt"] = threading.Event()
    threading.Thread(target=tray_when_ready, args=(agent,), name="tray-wait", daemon=True).start()
    # 注意：这里不再等后端。窗口先开出来显示加载页，后端就绪由 polish_window
    # 在那个线程里等，等到了再 load_url 换成真正的面板 —— 用户不用盯着空桌面。

    import webview                        # noqa: PLC0415

    # pywebview 里 WinForms 用 AutoScaleMode.Dpi，而进程又是 DPI aware 的，
    # 两者叠加会把 1574 再乘一次缩放比（125% → 1967，直接超出屏幕）。
    # 这里先按缩放比折回去，让"创建出来的尺寸"接近目标，避免先胖后瘦的闪动；
    # 真正的定稿交给 polish_window 用 SetWindowPos 做。
    def ui_scale() -> float:
        try:
            dpi = ctypes.windll.user32.GetDpiForSystem()
            if dpi:
                return dpi / 96.0
        except Exception:
            pass
        return 1.0

    scale = ui_scale()
    window = webview.create_window(
        f"{APP_NAME} · v{APP_VERSION}", html=LOADING_HTML,
        width=int(WIN_W / scale), height=int(WIN_H / scale), min_size=(1024, 680),
        hidden=args.tray,
    )
    state["window"] = window
    state["visible"] = not args.tray

    def on_closing():
        """叉号 = 收进托盘，不退出进程。

        pywebview 的约定：处理器返回 **False** 表示"取消这次关闭"。
        （返回 True/None 会被当成允许关闭 —— 这里搞反过，导致点叉直接退出。）
        收进托盘这一步是静默的，不弹任何通知（用户明确不要）。
        """
        if state["quitting"]:
            return True                  # 真退出，允许关
        log("[窗口] 点了叉号 -> 收进托盘")
        state["visible"] = False
        threading.Thread(target=lambda: (time.sleep(0.05), hide_panel()), daemon=True).start()
        return False                     # 取消关闭：窗口藏起来，进程继续跑

    window.events.closing += on_closing

    log("[窗口] 进入消息循环")
    try:
        # polish_window 在 pywebview 的独立线程里跑：先亮窗口（加载页），
        # 等后端就绪再换成面板，用纯 Win32 调用设图标和尺寸。
        webview.start(polish_window, (agent, args.port))
    except Exception as exc:  # noqa: BLE001
        # 干净的 Windows 上可能没装 WebView2 运行时（Win10 1809 之前的镜像、
        # 精简版系统）。这时内嵌窗口起不来，但服务已经跑着了 —— 退回默认浏览器，
        # 别让用户看到程序"闪一下就没了"。
        log(f"[窗口] 内嵌窗口起不来：{type(exc).__name__}: {exc}")
        log("[窗口] 多半是缺 WebView2 运行时，改用系统默认浏览器打开面板")
        url = f"http://127.0.0.1:{args.port}/"
        try:
            import webbrowser
            webbrowser.open(url)
            log(f"[窗口] 已请求浏览器打开 {url}")
        except Exception as exc2:  # noqa: BLE001
            log(f"[窗口] 浏览器也打不开：{exc2}，请手动访问 {url}")
        state["visible"] = True
        while not state["quitting"]:
            time.sleep(1.0)
    finally:
        stop_toast(0.6)                  # 万一没走到 polish 那一步，这里兜住
        log("[窗口] 消息循环结束")
        if not state["quitting"]:
            quit_app()
    return 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except KeyboardInterrupt:
        quit_app()
