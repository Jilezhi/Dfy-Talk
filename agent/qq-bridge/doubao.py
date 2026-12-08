# -*- coding: utf-8 -*-
"""豆包网页生图：用 Edge 的调试端口控制浏览器，不引入新依赖。

为什么不用无头模式：豆包生图需要登录态，而且要等前端渲染出图，
无头模式容易被识别成机器人。所以用一个独立 profile 的**有界面**浏览器，
登录一次以后由 CDP 驱动它输提示词、取图。
"""
from __future__ import annotations

import asyncio
import ctypes
import ctypes.wintypes
import hashlib
import json
import os
import re
import subprocess
import time
from pathlib import Path

import httpx
import websockets

BASE = Path(__file__).resolve().parent
PROFILE = BASE.parent / "data" / "state" / "doubao_profile"
PORT = 9223
HOME = "https://www.doubao.com/chat/"

_CREATE_NO_WINDOW = 0x08000000

# 最近画出来的图（按内容 sha1 + 一张"缩略指纹"记）。豆包的图床地址是带签名的，
# 页面重渲染一次老图的 URL 就变了，光比 URL 挡不住"把上一次那张又发一遍"。
#
# 光记 sha1 也不够，踩过两次：
#   · 半小时就"失忆" —— 上一张是 40 分钟前画的，再画时已经认不出来，旧图当新图发；
#   · 同一张图重编码/改尺寸后 sha1 就变了 —— 页面把它换了个地址重新压一遍，
#     内容一模一样，哈希对不上。
# 所以现在同时记一个 dHash（9x8 灰度差分指纹），重编码/改尺寸基本不动它。
_DRAWS_STATE = BASE.parent / "data" / "state" / "doubao_draws.json"
_DRAW_DIR = BASE.parent / "data" / "state" / "draw"     # 以前画的原图，用来补指纹库
_RECENT_TTL = 7 * 86400   # 一周内画过的都认得出
_MAX_REMEMBER = 200       # 最多记这么多条，再多就丢最老的
_DHASH_GAP = 6            # 指纹汉明距离 <= 6 就当同一张（轻微压缩、改尺寸都还在里头）


def _log(msg: str) -> None:
    try:
        from bridge import log as _b_log      # 延迟导入，避免循环依赖
        _b_log(msg)
    except Exception:  # noqa: BLE001
        print(msg, flush=True)


def _recent_hashes() -> list[dict]:
    """读回来（只读，不剪枝）。剪枝放在写入时做，不然读一次就把老记录清掉了。

    单条脏数据（ts 不是数字之类）只丢那一条，别让整份记录都读不出来 ——
    以前这里一崩就当"从没画过"，紧接着就把上一张旧图当新图发了。
    """
    try:
        j = json.loads(_DRAWS_STATE.read_text("utf-8"))
    except Exception:  # noqa: BLE001
        return []
    items = j.get("items") if isinstance(j, dict) else j
    now = time.time()
    out: list[dict] = []
    for x in (items or []):
        if not isinstance(x, dict):
            continue
        try:
            ts = float(x.get("ts") or 0)
        except Exception:  # noqa: BLE001
            ts = 0.0
        if not ts or now - ts < _RECENT_TTL:
            out.append(x)
    return out


def _dhash(data: bytes) -> str:
    """9x8 灰度差分指纹（16 位十六进制）。

    同一张图换地址、重新压一遍、缩个尺寸，这个值几乎不变；
    换一张新画的图，基本都对不上。PIL 不在就返回空，退化成只比 sha1。
    """
    try:
        import io

        from PIL import Image
        with Image.open(io.BytesIO(data)) as im:
            g = im.convert("L").resize((9, 8), Image.LANCZOS)
            px = list(g.getdata())
        bits = 0
        for y in range(8):
            row = y * 9
            for x in range(8):
                bits = (bits << 1) | (1 if px[row + x] > px[row + x + 1] else 0)
        return f"{bits:016x}"
    except Exception:  # noqa: BLE001
        return ""


def _same_pic(a: str, b: str) -> bool:
    if not a or not b:
        return False
    try:
        return (int(a, 16) ^ int(b, 16)).bit_count() <= _DHASH_GAP
    except Exception:  # noqa: BLE001
        return False


def _remember(data: bytes) -> None:
    """把这张图记下来（sha1 + 指纹），下次再见到就认得出是旧的。"""
    if not data:
        return
    h = hashlib.sha1(data).hexdigest()
    fp = _dhash(data)
    items = [x for x in _recent_hashes() if x.get("h") != h]
    items.append({"h": h, "p": fp, "ts": time.time()})
    try:
        _DRAWS_STATE.parent.mkdir(parents=True, exist_ok=True)
        _DRAWS_STATE.write_text(
            json.dumps({"items": items[-_MAX_REMEMBER:]}, ensure_ascii=False), "utf-8")
    except Exception:  # noqa: BLE001
        pass


def _seen_before(data: bytes) -> bool:
    """这张图是不是刚刚画过的（内容一样，或者只是换个尺寸/压缩重来一遍）。"""
    if not data:
        return False
    _backfill_once()
    h = hashlib.sha1(data).hexdigest()
    fp = _dhash(data)
    for x in _recent_hashes():
        if x.get("h") == h:
            return True
        if _same_pic(fp, str(x.get("p") or "")):
            return True
    return False


_BACKFILLED = False


def _backfill_once() -> None:
    """把以前画过、但指纹库里没记的图补进去。

    踩过的坑：指纹库被清过一次（只剩两条），于是页面把上午 12:05 那张表情包
    重新渲染一遍就成了"新图"发出去。本地 `state/draw` 里存的就是当初下载的原图，
    内容完全对得上 —— 扫一遍补进去，历史就认得了。
    每个进程只扫一次，代价不到一秒。
    """
    global _BACKFILLED
    if _BACKFILLED:
        return
    _BACKFILLED = True
    try:
        d = _DRAW_DIR
        if not d.is_dir():
            return
        known = {x.get("h") for x in _recent_hashes()}
        items = _recent_hashes()
        added = 0
        for f in sorted(d.glob("*"), key=lambda x: x.stat().st_mtime)[-_MAX_REMEMBER:]:
            try:
                if not f.is_file() or f.stat().st_size < 120_000:
                    continue
                data = f.read_bytes()
                h = hashlib.sha1(data).hexdigest()
                if h in known:
                    continue
                items.append({"h": h, "p": _dhash(data), "ts": f.stat().st_mtime})
                known.add(h)
                added += 1
            except Exception:  # noqa: BLE001
                continue
        if not added:
            return
        items.sort(key=lambda x: float(x.get("ts") or 0))
        _DRAWS_STATE.parent.mkdir(parents=True, exist_ok=True)
        _DRAWS_STATE.write_text(
            json.dumps({"items": items[-_MAX_REMEMBER:]}, ensure_ascii=False), "utf-8")
        _log(f"[doubao] 指纹库补了 {added} 张历史图（现在 {len(items)} 条）")
    except Exception as exc:  # noqa: BLE001
        _log(f"[doubao] 补指纹库失败: {exc}")


def browser_exe() -> str:
    cands = [
        Path(os.environ.get("PROGRAMFILES(X86)", r"C:\Program Files (x86)"))
        / "Microsoft" / "Edge" / "Application" / "msedge.exe",
        Path(os.environ.get("PROGRAMFILES", r"C:\Program Files"))
        / "Microsoft" / "Edge" / "Application" / "msedge.exe",
        Path(os.environ.get("PROGRAMFILES", r"C:\Program Files"))
        / "Google" / "Chrome" / "Application" / "chrome.exe",
        Path(os.environ.get("LOCALAPPDATA", ""))
        / "Google" / "Chrome" / "Application" / "chrome.exe",
    ]
    for p in cands:
        if p.exists():
            return str(p)
    return ""


def cdp_alive() -> bool:
    try:
        with httpx.Client(timeout=2, trust_env=False) as c:
            return c.get(f"http://127.0.0.1:{PORT}/json/version").status_code == 200
    except Exception:  # noqa: BLE001
        return False


def start_browser(url: str = HOME, offscreen: bool = False) -> str:
    """起一个带调试端口的独立浏览器。已经在跑就直接复用。

    offscreen=True 时把窗口挪到屏幕外——她自己在后台画图，不弹窗打扰主人，
    但浏览器确实是**有界面**的（无头模式容易被豆包当成机器人，也不方便扫码）。
    """
    exe = browser_exe()
    if not exe:
        return ""
    if cdp_alive():
        return exe
    PROFILE.mkdir(parents=True, exist_ok=True)
    args = [
        exe,
        f"--remote-debugging-port={PORT}",
        f"--user-data-dir={PROFILE}",
        "--no-first-run",
        "--no-default-browser-check",
        # 窗口藏到后台时，别让 Chromium 把页面当"不可见"降频：
        # 一降频 ProseMirror 的 innerText 会读成空，图片也可能不解码。
        "--disable-features=Translate,msEdgeSplitScreen,CalculateNativeWinOcclusion",
        "--disable-background-timer-throttling",
        "--disable-backgrounding-occluded-windows",
        "--disable-renderer-backgrounding",
    ]
    if offscreen:
        args += ["--window-position=-24000,-24000", "--window-size=1000,760"]
    args.append(url)
    try:
        subprocess.Popen(args, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    except Exception:  # noqa: BLE001
        return ""
    for _ in range(40):
        if cdp_alive():
            if offscreen:
                set_window_visible(False)   # 藏起来：任务栏也不留图标
                time.sleep(0.8)
                set_window_visible(False)
            return exe
        time.sleep(0.5)
    return ""


# ---------------------------------------------------------------- 窗口显隐
# 主人要求：豆包浏览器常驻后台，不占桌面、不占任务栏。登录时临时叫出来，
# 登录完再挪回屏幕外；平时画图完全在后台跑。
#
# 为什么不用 ShowWindow(SW_HIDE)：窗口一"真隐藏"，Chromium 就把页面当不可见，
# 豆包聊天里的图片懒加载不触发，抓到的永远是空白占位图。所以改成
# 「挪到屏幕外 + 从任务栏摘掉」，窗口在系统看来还是可见的，只是人看不到。

_SW_SHOW = 5
_SW_HIDE = 0
_SWP_NOZORDER = 0x0004
_SWP_NOACTIVATE = 0x0010
_GWL_EXSTYLE = -20
_WS_EX_TOOLWINDOW = 0x00000080
_WS_EX_APPWINDOW = 0x00040000
_OFFSCREEN = -24000


def _profile_pids() -> list[int]:
    """命令行里带 doubao_profile 的浏览器主进程。"""
    if os.name != "nt":
        return []
    try:
        out = subprocess.run(
            ["wmic", "process", "where", "name='msedge.exe' or name='chrome.exe'",
             "get", "ProcessId,CommandLine", "/format:csv"],
            capture_output=True, timeout=20,
            creationflags=_CREATE_NO_WINDOW).stdout.decode("gbk", "replace")
    except Exception:  # noqa: BLE001
        return []
    pids = []
    for line in out.splitlines():
        if "doubao_profile" not in line.lower():
            continue
        pid_s = line.rstrip().rsplit(",", 1)[-1].strip()
        if pid_s.isdigit():
            pids.append(int(pid_s))
    return pids


def _top_windows(pids: set[int]) -> list[int]:
    """按进程找顶层窗口。隐藏的窗口也要能枚举到，不然叫不出来。"""
    if os.name != "nt" or not pids:
        return []
    user32 = ctypes.windll.user32
    found: list[int] = []
    WNDENUMPROC = ctypes.WINFUNCTYPE(ctypes.c_bool, ctypes.c_void_p, ctypes.c_void_p)

    def cb(hwnd, _lparam):  # noqa: ANN001
        pid = ctypes.c_ulong()
        user32.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
        if pid.value in pids:
            buf = ctypes.create_unicode_buffer(64)
            user32.GetClassNameW(hwnd, buf, 64)
            if buf.value.startswith("Chrome_WidgetWin"):
                found.append(hwnd)
        return True

    user32.EnumWindows(WNDENUMPROC(cb), 0)
    return found


def _set_toolwindow(hwnd: int, on: bool) -> None:
    """加/去 WS_EX_TOOLWINDOW：加了任务栏就不显示这个窗口的按钮。"""
    user32 = ctypes.windll.user32
    style = user32.GetWindowLongW(hwnd, _GWL_EXSTYLE)
    if on:
        style = (style | _WS_EX_TOOLWINDOW) & ~_WS_EX_APPWINDOW
    else:
        style = (style | _WS_EX_APPWINDOW) & ~_WS_EX_TOOLWINDOW
    user32.SetWindowLongW(hwnd, _GWL_EXSTYLE, style)


def _move(hwnd: int, x: int, y: int, w: int, h: int) -> None:
    ctypes.windll.user32.SetWindowPos(
        hwnd, 0, x, y, w, h, _SWP_NOZORDER | _SWP_NOACTIVATE)


def set_window_visible(visible: bool) -> int:
    """显示 = 挪回屏幕中间；隐藏 = 挪到屏幕外 + 摘掉任务栏按钮。"""
    wins = _top_windows(set(_profile_pids()))
    user32 = ctypes.windll.user32
    sw = user32.GetSystemMetrics(0)
    sh = user32.GetSystemMetrics(1)
    for h in wins:
        if visible:
            _set_toolwindow(h, False)
            _move(h, max(40, (sw - 1100) // 2), max(30, (sh - 820) // 2), 1100, 820)
            user32.ShowWindow(h, _SW_SHOW)
        else:
            _set_toolwindow(h, True)
            _move(h, _OFFSCREEN, _OFFSCREEN, 1000, 760)
            user32.ShowWindow(h, _SW_SHOW)   # 保持"可见"，图片才会加载
    return len(wins)


def hide_window() -> int:
    """挪到屏幕外、任务栏也不留按钮；进程照跑，画图不受影响。"""
    return set_window_visible(False)


def show_window() -> int:
    n = set_window_visible(True)
    for h in _top_windows(set(_profile_pids())):
        ctypes.windll.user32.SetForegroundWindow(h)
        break
    return n


def pages() -> list[dict]:
    try:
        with httpx.Client(timeout=3, trust_env=False) as c:
            return c.get(f"http://127.0.0.1:{PORT}/json").json()
    except Exception:  # noqa: BLE001
        return []


def find_page(match: str) -> dict:
    """找地址里带 match 的那个标签页。"""
    all_pages = [p for p in pages() if p.get("type") == "page"]
    for p in all_pages:
        if match in (p.get("url") or ""):
            return p
    return {}


def wait_page(match: str, timeout: float = 25) -> dict:
    """等页面真的导航过去。刚启动时 url 还是 about:blank，急着连会连到空白页。"""
    end = time.time() + timeout
    while time.time() < end:
        p = find_page(match)
        if p.get("webSocketDebuggerUrl"):
            return p
        time.sleep(0.5)
    return find_page(match)


class CDP:
    """够用的最小 CDP 客户端：执行 JS、取值、导航。

    支持 async with 复用一条 WebSocket：输入文字这类操作必须**同一条连接里
    连着发**（focus 完立刻 insertText），中间断开一次焦点就被别的控件抢走了。
    """

    def __init__(self, ws_url: str):
        self.ws_url = ws_url
        self._id = 0
        self._ws = None

    async def __aenter__(self):
        self._ws = await websockets.connect(self.ws_url, ping_interval=None,
                                            max_size=32 * 1024 * 1024)
        return self

    async def __aexit__(self, *exc):  # noqa: ANN002
        if self._ws is not None:
            try:
                await self._ws.close()
            except Exception:  # noqa: BLE001
                pass
            self._ws = None

    async def send(self, method: str, params: dict | None = None, timeout: float = 30):
        if self._ws is not None:
            return await self._send_on(self._ws, method, params, timeout)
        async with websockets.connect(self.ws_url, ping_interval=None,
                                      max_size=32 * 1024 * 1024) as ws:
            return await self._send_on(ws, method, params, timeout)

    async def _send_on(self, ws, method: str, params: dict | None,
                       timeout: float) -> dict:
        self._id += 1
        mid = self._id
        await ws.send(json.dumps({"id": mid, "method": method,
                                  "params": params or {}}))
        end = time.time() + timeout
        while time.time() < end:
            try:
                raw = await asyncio.wait_for(ws.recv(), timeout=max(1, end - time.time()))
            except asyncio.TimeoutError:
                break
            try:
                msg = json.loads(raw)
            except Exception:  # noqa: BLE001
                continue
            if msg.get("id") == mid:
                return msg
        return {}

    async def js(self, expr: str, timeout: float = 30):
        r = await self.send("Runtime.evaluate", {
            "expression": expr, "returnByValue": True, "awaitPromise": True,
        }, timeout=timeout)
        res = (r.get("result") or {}).get("result") or {}
        if "value" in res:
            return res["value"]
        return None


async def js(expr: str, timeout: float = 30, match: str = "doubao"):
    page = wait_page(match, 20)
    if not page.get("webSocketDebuggerUrl"):
        return None
    return await CDP(page["webSocketDebuggerUrl"]).js(expr, timeout)


# ---------------------------------------------------------------- 页面操作

INPUT_SEL = '.tiptap.ProseMirror, div[contenteditable="true"], textarea'

# 2026-11 豆包改版：真正的输入框变成了 textarea[data-testid=chat_input_input]，
# 老的 .tiptap.ProseMirror 还在 DOM 里，但已经是 visibility:hidden 的镜像层 ——
# 往它身上 focus + insertText，字进不去，校验读回来是空，画图就一直报
# 「输入框写不进去（页面可能改版了）」。所以一律先挑「看得见」的那个。
_PICK_INPUT_JS = r"""
  const pickInput = () => {
    const vis = (el) => !!el && el.getClientRects().length > 0
        && getComputedStyle(el).visibility !== 'hidden'
        && getComputedStyle(el).display !== 'none';
    const cands = [
      ...document.querySelectorAll('textarea[data-testid="chat_input_input"]'),
      ...document.querySelectorAll('textarea'),
      ...document.querySelectorAll('div[contenteditable="true"]'),
      document.querySelector('.tiptap.ProseMirror'),
    ];
    for (const el of cands) {
      if (vis(el) && !el.disabled && !el.readOnly) return el;
    }
    return null;
  };
"""

_JS_FOCUS = r"""
(() => {
""" + _PICK_INPUT_JS + r"""
  const el = pickInput();
  if (!el) return 'no-input';
  el.focus();
  el.click();
  return 'ok';
})()
"""

_JS_CLEAR = r"""
(() => {
""" + _PICK_INPUT_JS + r"""
  const el = pickInput();
  if (!el) return 'no-input';
  el.focus();
  if (el.tagName === 'TEXTAREA') {
    const setter = Object.getOwnPropertyDescriptor(HTMLTextAreaElement.prototype, 'value').set;
    setter.call(el, '');
  } else {
    el.innerHTML = '<p><br></p>';
  }
  el.dispatchEvent(new Event('input', {bubbles: true}));
  return 'cleared';
})()
"""

_JS_IMAGES = r"""
(() => {
  const all = [...document.querySelectorAll('img')];
  const ok = (el) => {
    const s = el.src || '';
    if (!s || s.startsWith('data:')) return false;
    if (s.includes('lf-flow-web-cdn')) return false;   // 界面静态图
    if (s.includes('/rc/icon/')) return false;         // 图标
    if (s.includes('user-avatar') || s.includes('passport')) return false;
    if (!el.complete) return false;
    return el.naturalWidth >= 600;                     // 气泡占位只有 320，真图 1024
  };
  // 优先只在「生图结果」的图片格子里找，别把别处的图当成果
  const boxed = [...document.querySelectorAll(
    '.image-box-grid img, [class*="image-box"] img, [class*="image-wrapper"] img')]
    .filter(ok);
  const use = boxed.length ? boxed : all.filter(ok);
  // 带上它在文档里的位置：位置比发送前最后一张还靠前的，一定是老图
  return JSON.stringify(use.map(el => ({s: el.src, i: all.indexOf(el)})));
})()
"""

_JS_LOGINED = r"""
(() => {
  const leaves = [...document.querySelectorAll('button, [role="button"], a, span, div')]
    .filter(el => el.children.length === 0);
  const norm = s => (s || '').replace(/\s+/g, '');
  const hasLoginBtn = leaves.some(el => {
    const s = norm(el.textContent);
    return s && s.length <= 6 && s.includes('登录');
  });
  // 窗口藏起来时 innerText 会读成空，只有 textContent 靠谱
  const txt = document.body ? (document.body.textContent || '') : '';
  return {hasLoginBtn, len: txt.length, text: txt.slice(0, 120)};
})()
"""


async def _cdp() -> CDP | None:
    page = wait_page("doubao", 15)
    if not page.get("webSocketDebuggerUrl"):
        return None
    return CDP(page["webSocketDebuggerUrl"])


async def logged_in(timeout: float = 20) -> bool:
    page = wait_page("doubao", timeout)
    if not page.get("webSocketDebuggerUrl"):
        return False
    r = await CDP(page["webSocketDebuggerUrl"]).js(_JS_LOGINED, 12)
    if not r:
        return False
    if r.get("hasLoginBtn"):
        return False
    return True


# ---------------------------------------------------------------- 窗口管理
# 面板上「打开登录 / 检查 / 关掉窗口」都走这里，跟网页读取那套 profile 分开，
# 免得登录豆包时把知乎、微博的登录态关掉。

async def _browser_ws() -> str:
    """浏览器级的调试地址（不是某个标签页的）。"""
    try:
        with httpx.Client(timeout=2, trust_env=False) as c:
            v = c.get(f"http://127.0.0.1:{PORT}/json/version").json()
        return str(v.get("webSocketDebuggerUrl") or "")
    except Exception:  # noqa: BLE001
        return ""


async def open_home() -> bool:
    """登录用：把窗口叫出来停在豆包上（已经开着就显示出来）。"""
    if not cdp_alive():
        return bool(start_browser(HOME))
    if find_page("doubao.com"):
        show_window()
        return True
    ws = await _browser_ws()
    if not ws:
        return False
    try:
        await CDP(ws).send("Target.createTarget", {"url": HOME}, timeout=10)
        show_window()
        return True
    except Exception:  # noqa: BLE001
        return False


def _kill_profile_procs() -> int:
    """兜底：只收命令行里带 doubao_profile 的浏览器进程。"""
    if os.name != "nt":
        return 0
    try:
        out = subprocess.run(
            ["wmic", "process", "where",
             "name='msedge.exe' or name='chrome.exe'",
             "get", "ProcessId,CommandLine", "/format:csv"],
            capture_output=True, timeout=20,
            creationflags=_CREATE_NO_WINDOW).stdout.decode("gbk", "replace")
    except Exception:  # noqa: BLE001
        return 0
    k32 = ctypes.windll.kernel32
    killed = 0
    for line in out.splitlines():
        if "doubao_profile" not in line.lower():
            continue
        pid_s = line.rstrip().rsplit(",", 1)[-1].strip()
        if not pid_s.isdigit():
            continue
        h = k32.OpenProcess(0x0001, False, int(pid_s))
        if h:
            k32.TerminateProcess(h, 0)
            k32.CloseHandle(h)
            killed += 1
    return killed


async def close_browser() -> int:
    """关掉生图用的浏览器；主人自己开的浏览器一个都不碰。"""
    if not cdp_alive():
        return _kill_profile_procs()
    ws = await _browser_ws()
    if ws:
        try:
            await CDP(ws).send("Browser.close", {}, timeout=6)
        except Exception:  # noqa: BLE001
            pass
    for _ in range(20):
        if not cdp_alive():
            return 1
        await asyncio.sleep(0.4)
    return _kill_profile_procs() or 1


def _window_visible() -> bool:
    """窗口是不是真在桌面上（挪到屏幕外算"没显示"）。"""
    if os.name != "nt":
        return False
    wins = _top_windows(set(_profile_pids()))
    user32 = ctypes.windll.user32
    for h in wins:
        if not user32.IsWindowVisible(h):
            continue
        rect = ctypes.wintypes.RECT()
        user32.GetWindowRect(h, ctypes.byref(rect))
        if rect.left > -10000:
            return True
    return False


async def state() -> dict:
    """给面板看的状态：窗口开没开、豆包登没登、能不能用。"""
    alive = cdp_alive()
    li = None
    if alive:
        try:
            li = await logged_in(8)
        except Exception:  # noqa: BLE001
            li = None
    return {
        "alive": alive,
        "visible": _window_visible() if alive else False,
        "logged_in": li,
        "browser": browser_exe(),
        "profile": str(PROFILE),
        "port": PORT,
        "home": HOME,
    }


async def open_image_skill() -> bool:
    """点底部的「图像生成」，进入画图模式。"""
    expr = r"""
    (() => {
      const btn = [...document.querySelectorAll('button, [role="button"], div')]
        .filter(el => el.offsetParent !== null && (el.innerText || '').trim() === '图像生成')
        .pop();
      if (!btn) return 'not-found';
      btn.click();
      return 'clicked';
    })()
    """
    return (await js(expr, 15)) == "clicked"


_JS_INPUT_TEXT = r"""
(() => {
""" + _PICK_INPUT_JS + r"""
  const el = pickInput();
  if (!el) return '';
  return el.tagName === 'TEXTAREA' ? (el.value || '') : (el.textContent || '');
})()
"""


_JS_CLICK_SEND = r"""
(() => {
  const b = document.querySelector('.send-btn-wrapper button')
         || document.querySelector('button[data-testid="chat_input_send_button"]')
         || document.querySelector('#flow-end-msg-send');
  if (!b) return 'no-btn';
  b.click();
  return 'clicked';
})()
"""


async def type_prompt(text: str) -> bool:
    """往输入框写字并真发出去。

    两个坑都在这里：
    1. 窗口藏在后台时 innerText 读成空，校验只认 textContent；
    2. 豆包输入框**回车不发送**，必须点右下角那个发送按钮。
    """
    page = wait_page("doubao", 25)
    if not page.get("webSocketDebuggerUrl"):
        return False
    async with CDP(page["webSocketDebuggerUrl"]) as cdp:
        await cdp.send("Runtime.evaluate",
                       {"expression": _JS_CLEAR, "returnByValue": True})
        await asyncio.sleep(0.15)
        r = await cdp.send("Runtime.evaluate",
                           {"expression": _JS_FOCUS, "returnByValue": True})
        if ((r.get("result") or {}).get("result") or {}).get("value") == "no-input":
            return False
        await cdp.send("Input.insertText", {"text": text})
        await asyncio.sleep(0.35)
        got = await cdp.send("Runtime.evaluate",
                             {"expression": _JS_INPUT_TEXT, "returnByValue": True})
        txt = ((got.get("result") or {}).get("result") or {}).get("value") or ""
        if not txt or text.strip()[:6] not in txt:
            return False

        # 点发送按钮；发出去之后输入框会被清空，一眼就能验
        await cdp.js(_JS_CLICK_SEND)
        for _ in range(6):
            await asyncio.sleep(0.5)
            got = await cdp.js(_JS_INPUT_TEXT)
            if not (got or "").strip():
                return True
        # 按钮点不动时退回回车，最后再试一次
        await cdp.js(_JS_FOCUS)
        for kind in ("keyDown", "keyUp"):
            await cdp.send("Input.dispatchKeyEvent", {
                "type": kind, "key": "Enter", "code": "Enter",
                "windowsVirtualKeyCode": 13, "nativeVirtualKeyCode": 13,
                "text": "\r" if kind == "keyDown" else "",
            })
        await asyncio.sleep(1.0)
        got = await cdp.js(_JS_INPUT_TEXT)
        return not (got or "").strip()


async def press_enter() -> None:
    cdp = await _cdp()
    if not cdp:
        return
    for kind in ("keyDown", "keyUp"):
        await cdp.send("Input.dispatchKeyEvent", {
            "type": kind, "key": "Enter", "code": "Enter",
            "windowsVirtualKeyCode": 13, "nativeVirtualKeyCode": 13,
            "text": "\r" if kind == "keyDown" else "",
        })


async def clear_input() -> None:
    await js(_JS_CLEAR, 10)


async def wait_input(timeout: float = 45) -> bool:
    """等豆包的输入框渲染出来。

    刚把浏览器拉起来时页面还在加载，DOM 里连输入框都没有，
    这时候去写必然失败——所以画图前先等它准备好。
    """
    expr = r"""
    (() => {
    """ + _PICK_INPUT_JS + r"""
      return !!pickInput();
    })()
    """
    end = time.time() + timeout
    while time.time() < end:
        if await js(expr, 10):
            return True
        await asyncio.sleep(1.5)
    return False


async def new_chat() -> bool:
    """开一个新对话再画：别把画图塞进主人正在聊的那个会话里。"""
    expr = r"""
    (() => {
      const bs = [...document.querySelectorAll('button[aria-label="新对话"]')];
      const b = bs.find(x => x.offsetParent !== null) || bs[0];
      if (!b) return 'no-btn';
      b.click();
      return 'clicked';
    })()
    """
    return (await js(expr, 12)) == "clicked"


# ---------------------------------------------------------------- 画图专用对话
# 所有图都画在同一个对话里，主人把它置顶就行；每次开新对话会把列表刷乱。

DRAW_CHAT = BASE.parent / "data" / "state" / "draw_chat.json"


def draw_chat_url() -> str:
    try:
        return str(json.loads(DRAW_CHAT.read_text("utf-8")).get("url") or "")
    except Exception:  # noqa: BLE001
        return ""


def set_draw_chat(url: str) -> str:
    """记下画图对话的地址（只认 /chat/<id>，别把首页记进去）。"""
    url = (url or "").split("?")[0].split("#")[0]
    if "/chat/" not in url:
        return ""
    try:
        DRAW_CHAT.parent.mkdir(parents=True, exist_ok=True)
        DRAW_CHAT.write_text(
            json.dumps({"url": url, "ts": time.time()}, ensure_ascii=False), "utf-8")
    except Exception:  # noqa: BLE001
        return ""
    return url


async def ensure_draw_chat() -> str:
    """让页面停在那个固定对话上；没有就新建一个。返回对话地址（新建时为空）。"""
    target = draw_chat_url()
    cur = await js("location.href", 10) or ""
    if target and cur.startswith(target):
        return target
    if target:
        await js(f"location.href = {json.dumps(target)}", 10)
        if await wait_input(25):
            return target
        # 地址打不开：多半是那个对话被删了，重新建一个
        set_draw_chat("")
    await new_chat()
    await asyncio.sleep(1.5)
    return ""


async def images() -> list[dict]:
    """页面上现在的图：[{s: 地址, i: 文档里的位置}]。"""
    raw = await js(_JS_IMAGES, 15)
    if not raw:
        return []
    try:
        got = json.loads(raw) if isinstance(raw, str) else raw
    except Exception:  # noqa: BLE001
        return []
    out = []
    for x in (got or []):
        if isinstance(x, dict) and x.get("s"):
            out.append({"s": str(x["s"]), "i": int(x.get("i") or 0)})
    return out


async def settle_page(wait: float = 1.2) -> None:
    """把消息列表滚到底，等图片都加载出来再记"现在已经有哪些图"。

    豆包的消息列表是懒加载的：没滚到的地方 <img> 还没有 src / 还没 complete，
    _JS_IMAGES 会把它们筛掉。这时候记下来的 before 就漏了上一张，
    等它加载出来，同一张图就成了"新图"被发出去 —— 这是"又给我上一次那张"的来源之一。
    """
    js_scroll = r"""
    (() => {
      const cands = [...document.querySelectorAll(
        '[class*="scroll"], [class*="message-list"], [class*="chat-list"]')];
      cands.forEach(e => { try { e.scrollTop = e.scrollHeight; } catch (x) {} });
      try { window.scrollTo(0, document.body.scrollHeight); } catch (x) {}
      return 1;
    })()
    """
    try:
        await js(js_scroll, 5)
    except Exception:  # noqa: BLE001
        pass
    await asyncio.sleep(wait)


_JS_MSG_INFO = r"""
(() => {
  const ns = [...document.querySelectorAll('[class*="message-content"]')];
  const texts = ns.map(n => (n.innerText || '').trim()).filter(Boolean);
  const last = texts[texts.length - 1] || '';
  return JSON.stringify({ n: texts.length, t: last.slice(0, 300) });
})()
"""

# 豆包拒绝时说的话：版权、违规、内容限制……等下去也不会有图
_REFUSE = re.compile(
    r"版权|无法创作|无法生成|暂时无法|换个主题|换个其他|不能生成|不能创作|"
    r"违反|违规|敏感|内容限制|无法完成|不便创作|换个话题")

# 它嘴上说画完了——正常情况下图几秒内就出来，迟迟没有就是它自己出图失败了
_DONE = re.compile(r"已完成|画好了|生成好了|做好了|出图完成|完成啦|这版保留|已为你生成")


async def msg_info() -> tuple[int, str]:
    """(消息条数, 最后一条文本)。

    只看文本不够——同一句话再问一次，豆包会回一模一样的拒绝，
    文本没变不代表没发生新事，所以还得看条数涨了没有。
    """
    try:
        raw = await js(_JS_MSG_INFO, 8)
        info = json.loads(raw) if raw else {}
        return int(info.get("n") or 0), (info.get("t") or "")
    except Exception:  # noqa: BLE001
        return 0, ""


async def last_image_fp(before: list[dict]) -> str:
    """发送前页面上最后一张图的内容指纹。

    它是最可能被"重新渲染"出来的那张：豆包没出图、只是把上一条结果又画了一遍时，
    新地址指向的就是它。拿到它的指纹，就能当场认出"这张是旧的"。
    """
    if not before:
        return ""
    try:
        last = max(before, key=lambda x: int(x.get("i") or 0))
    except Exception:  # noqa: BLE001
        return ""
    data = await download(str(last.get("s") or ""))
    return _dhash(data) if data else ""


async def wait_new_image(before: list[dict], timeout: float = 120,
                         min_bytes: int = 120_000,
                         ref_fp: str = "") -> tuple[str, bytes, str]:
    """等一张真图出来。

    光看"多了一张图"不够——豆包会先塞一个 300px 的气泡占位图，
    URL 也在图床上，就很容易抓错。所以每张新图都真下载一次，
    体积够大才算数（占位图 60KB 左右，真图几百 KB 到几 MB）。

    更麻烦的是"把旧图当新图"：豆包图床地址带签名，页面重渲染一次老图的 URL
    就变了，于是它混进"新图"里。三道闸一起拦：
      1. 位置 —— 比发送前最后一张还靠前的，连下都不下；
      2. 内容 —— 跟发送前最后那张（ref_fp）、跟一周内画过的任何一张撞了就跳过；
      3. 体积 —— 太小的是占位图，不算。

    还有种情况：豆包直接回一句"由于版权限制无法创作"，那就永远等不到图。
    所以顺带盯着最后一条消息：多出一条新回复、内容又是拒绝，立刻收工，
    别让主人干等两分钟还以为在画。
    """
    old = {str(x.get("s")) for x in before}
    try:
        max_i = max([int(x.get("i") or 0) for x in before], default=-1)
    except Exception:  # noqa: BLE001
        max_i = -1
    tried: set[str] = set()
    base_n, _ = await msg_info()
    done_at = 0.0
    stale = 0
    end = time.time() + timeout
    while time.time() < end:
        now = await images()
        cands = [x for x in now
                 if str(x.get("s")) not in old and str(x.get("s")) not in tried]
        last_i = max([int(x.get("i") or 0) for x in now], default=-1)
        for item in reversed(cands):
            u = str(item.get("s"))
            tried.add(u)
            idx = int(item.get("i") or 0)
            if idx <= max_i and idx != last_i:
                # 位置比发送前最后一张还靠前，而且后面还有更靠后的图 —— 这是聊天记录里的老图。
                # （只在"它确实是最后一张"时才放行，免得消息列表重建、下标整体变小被误杀）
                continue
            data = await download(u)
            if len(data) < min_bytes:
                continue
            fp = _dhash(data)
            if ref_fp and _same_pic(fp, ref_fp):
                stale += 1
                _log(f"[doubao] 这张跟发送前最后一张一样（{len(data) // 1024}KB），跳过")
                continue
            if _seen_before(data):
                stale += 1
                _log(f"[doubao] 这张是以前画过的（{len(data) // 1024}KB），跳过")
                continue
            _remember(data)
            await asyncio.sleep(0.5)
            return u, data, ""
        n, t = await msg_info()
        if n > base_n and t:
            if _REFUSE.search(t):
                return "", b"", "refused:" + t.strip().replace("\n", " ")[:90]
            if _DONE.search(t):
                # 它说画完了，再给 12 秒等图；一直等不到就是它自己没出图
                if not done_at:
                    done_at = time.time()
                elif time.time() - done_at > 12:
                    return "", b"", "noimage:" + t.strip().replace("\n", " ")[:90]
        await asyncio.sleep(2)
    if stale:
        return "", b"", "stale:页面上只有上一次那张图，没等到新的"
    return "", b"", ""


async def download(url: str) -> bytes:
    try:
        async with httpx.AsyncClient(timeout=40, follow_redirects=True,
                                     trust_env=False) as c:
            r = await c.get(url)
            if r.status_code == 200 and len(r.content) > 5000:
                return r.content
    except Exception:  # noqa: BLE001
        pass
    return b""


# 提示词里已经带了"画/图"这类字，就不用再加前缀（免得读起来像复读）
_ASK_WORDS = re.compile(r"画|绘|出图|生成.{0,4}(图|照|画)|插画|立绘|表情包|头像|壁纸|海报|poster")


def as_draw_request(prompt: str) -> str:
    """把一句描述包成"明确要图"的请求。

    豆包是通用对话模型：只说「一只橘猫在屋顶打盹」它会先给你写一段文字描写，
    所以每次都得把"我要的是图片"写死在里面。
    """
    p = (prompt or "").strip().rstrip("。．.！!～~").strip()
    if not p:
        return ""
    if _ASK_WORDS.search(p[:48]):
        return p + "。请直接生成图片，不要只用文字描述画面。"
    return "画一张图：" + p + "。请直接生成图片，不要只回复文字。"


async def generate(prompt: str, timeout: float = 200,
                   auto_start: bool = True) -> tuple[bytes, str]:
    """对外的入口：画完把窗口藏回后台，不留在桌面上。"""
    try:
        return await _generate_inner(prompt, timeout, auto_start)
    finally:
        if cdp_alive():
            hide_window()


async def _generate_inner(prompt: str, timeout: float = 200,
                          auto_start: bool = True) -> tuple[bytes, str]:
    """让豆包画一张图。返回 (图片字节, 状态说明)。

    走的是对话式入口：直接在输入框说"画一张…"，豆包自己会调生图。
    比点「图像生成」技能稳——技能面板的 DOM 偶有改动，输入框这个不会变。

    窗口没开就自己拉起来（藏在屏幕外），主人不用管窗口。
    """
    if not browser_exe():
        return b"", "这台电脑没找到 Edge 或 Chrome"
    if not cdp_alive():
        if not auto_start:
            return b"", "浏览器没开"
        if not start_browser(HOME, offscreen=True):
            return b"", "浏览器起不来（可能是 Edge 被别的程序锁住了）"
    if not await wait_input(45):
        return b"", "豆包页面没打开（网络慢，或者被墙了一会儿），过会儿再试"
    if not await logged_in(20):
        return b"", "豆包还没登录（面板 → 设置 → 豆包生图 → 打开豆包登录，扫个码）"

    # 图都画在同一个固定对话里（主人把它置顶了），别每次刷一个新的把列表搞乱
    try:
        await ensure_draw_chat()
    except Exception:  # noqa: BLE001
        pass

    said = as_draw_request(prompt)
    if not said:
        return b"", "没说画什么"
    await settle_page()
    before = await images()
    # 发送前最后那张的指纹：它最可能被"重新渲染"成一张假新图
    ref_fp = await last_image_fp(before)
    if not await type_prompt(said):
        return b"", "输入框写不进去（页面可能改版了）"

    # 第一次画：把这次落脚的对话记下来，之后一直用它
    if not draw_chat_url():
        await asyncio.sleep(0.6)
        cur = await js("location.href", 8) or ""
        set_draw_chat(cur)

    url, data, err = await wait_new_image(before, timeout, ref_fp=ref_fp)

    # 它只回了一段文字、没出图：点「图像生成」把模式掰过去，再用更硬的写法重试一次。
    # 这是「后台只看到豆包说了一段话」的主因 —— 提示词没被识别成生图需求。
    if not data and not err:
        _log("[doubao] 只回了文字没出图，切「图像生成」再试一次")
        try:
            if await open_image_skill():
                await asyncio.sleep(1.0)
        except Exception as exc:  # noqa: BLE001
            _log(f"[doubao] 点「图像生成」没成：{exc}")
        hard = "用图像生成画一张：" + (prompt or "").strip()[:380] + "。必须是图片，不要文字描写。"
        await settle_page(0.8)
        before2 = await images()
        ref2 = await last_image_fp(before2)
        if await type_prompt(hard):
            url, data, err = await wait_new_image(before2, max(60.0, timeout * 0.7),
                                                  ref_fp=ref2)
        if not data and not err:
            return b"", "noimage:它只回了文字、没出图（重试也没成）"

    if err:
        return b"", err
    if not data:
        return b"", "等了很久没看到图（可能触发了限流，或者没识别成生图需求）"
    return data, ""



def draw_sync(prompt: str, timeout: float = 200) -> tuple[bytes, str]:
    """同步版：桥接那边把生图丢到子线程跑，免得卡住聊天的事件循环。"""
    try:
        return asyncio.run(generate(prompt, timeout))
    except Exception as exc:  # noqa: BLE001
        return b"", f"生图出错了：{exc}"


def state_sync() -> dict:
    try:
        return asyncio.run(state())
    except Exception:  # noqa: BLE001
        return {"alive": cdp_alive(), "logged_in": None, "browser": browser_exe(),
                "profile": str(PROFILE), "port": PORT, "home": HOME}
