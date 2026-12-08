"""魔搭（ModelScope）的登录态与魔粒余量。

为什么要有这个文件：魔搭现在的免费额度是「魔粒」，每天登录才发（200 + 50，
短期 24 小时过期）。她要是拿魔搭当云端模型用，你哪天忘了登录，额度就见底了。

做法：用一个**专用的 Edge 用户目录**（登一次，之后登录态一直在里面），
无头打开一次魔搭页面，把页面上显示的魔粒剩余读回来。如果页面只剩
「登录 / 注册」，说明登录态失效了：记下来，面板标红，并提醒主人手动扫一次码。

**什么时候读**：只有两个入口——面板启动时一次、你手动点「刷新」时一次。
这里不再挂每天定时的后台线程（以前固定 9 点多跑一趟，白白开一次 Edge）。

只做"打开页面读一眼"这一件事，不碰账号密码、不碰验证码、不模拟点击。
"""
from __future__ import annotations

import json
import os
import re
import subprocess
import sys
import threading
from datetime import datetime
from pathlib import Path

AGENT = Path(os.environ.get("AGENT_DIR") or Path(__file__).resolve().parents[1])
STATE_DIR = Path(os.environ.get("AGENT_DATA_DIR") or (AGENT / "data")) / "state"
STATE = STATE_DIR / "modelscope.json"
PROFILE = STATE_DIR / "msedge_profile"
LOG = STATE_DIR / "modelscope.log"

HOME_URL = "https://modelscope.cn/magicube/usage"
MARKET_URL = "https://modelscope.cn/"

_EDGE_CANDIDATES = (
    r"C:\Program Files (x86)\Microsoft\Edge\Application\msedge.exe",
    r"C:\Program Files\Microsoft\Edge\Application\msedge.exe",
)
_lock = threading.Lock()


def _log(msg: str) -> None:
    line = f"[{datetime.now():%Y-%m-%d %H:%M:%S}] {msg}"
    try:
        STATE_DIR.mkdir(parents=True, exist_ok=True)
        with LOG.open("a", encoding="utf-8") as fh:
            fh.write(line + "\n")
            if fh.tell() > 200_000:      # 别无限长
                pass
    except Exception:  # noqa: BLE001
        pass


def _read() -> dict:
    try:
        return json.loads(STATE.read_text("utf-8"))
    except Exception:  # noqa: BLE001
        return {}


def _write(d: dict) -> None:
    STATE_DIR.mkdir(parents=True, exist_ok=True)
    tmp = STATE.with_suffix(".tmp")
    tmp.write_text(json.dumps(d, ensure_ascii=False, indent=2), "utf-8")
    tmp.replace(STATE)


def find_edge() -> str | None:
    for p in _EDGE_CANDIDATES:
        if Path(p).exists():
            return p
    for name in ("msedge", "chrome"):
        from shutil import which
        hit = which(name)
        if hit:
            return hit
    return None


# ---------------------------------------------------------------- 每天一次

def _text_of(html: str) -> str:
    """把渲染后的 DOM 压成纯文本，够找关键词就行。"""
    html = re.sub(r"<script[\s\S]*?</script>", " ", html, flags=re.I)
    html = re.sub(r"<style[\s\S]*?</style>", " ", html, flags=re.I)
    text = re.sub(r"<[^>]+>", " ", html)
    text = text.replace("&nbsp;", " ").replace("&amp;", "&")
    return re.sub(r"\s+", " ", text)


# 余额这几个说法优先，别抓到「每日 200 魔粒」那种规则说明
_BAL_PATTERNS = (
    r"(?:我的|剩余|可用|当前|账户|我的魔粒)[^0-9]{0,10}魔粒[^0-9]{0,10}(\d{1,7}(?:\.\d+)?)",
    r"魔粒[^0-9]{0,10}(?:余额|剩余|可用)[^0-9]{0,10}(\d{1,7}(?:\.\d+)?)",
    r"魔粒[^0-9]{0,6}(\d{1,7}(?:\.\d+)?)(?!\s*(?:魔粒|/|每次|次))",
    r"(\d{1,7}(?:\.\d+)?)\s*魔粒",
)


def parse(html: str) -> dict:
    """从渲染后的页面里判断登录态、抠出魔粒余额。"""
    text = _text_of(html)
    logged_in = not re.search(r"登录\s*/\s*注册", text)
    out = {"logged_in": logged_in, "magicube": None, "snippet": ""}
    if "魔粒" not in text:
        return out
    if not logged_in:
        # 没登录时页面也会显示「我的魔粒 0」，那是假数，别当真
        i = text.find("我的魔粒")
        out["snippet"] = text[max(0, i - 20):i + 40].strip() if i >= 0 else ""
        return out
    for pat in _BAL_PATTERNS:
        m = re.search(pat, text)
        if not m:
            continue
        try:
            val = float(m.group(1))
        except Exception:  # noqa: BLE001
            continue
        # 明显是规则说明里的数字（200/50/10/20/100/150 之类）就别当余额
        if val in (200, 50, 10, 20, 100, 150, 500):
            continue
        out["magicube"] = val
        s = max(0, m.start() - 30)
        out["snippet"] = text[s:m.end() + 30].strip()
        break
    if out["magicube"] is None:
        i = text.find("魔粒")
        out["snippet"] = text[max(0, i - 40):i + 60].strip()
    return out


def _dump_dom(headless: bool = True, timeout: int = 90) -> str:
    edge = find_edge()
    if not edge:
        raise RuntimeError("没找到 Edge，装一个或者把路径写进 .env 的 EDGE_PATH")
    PROFILE.mkdir(parents=True, exist_ok=True)
    args = [edge,
            f"--user-data-dir={PROFILE}",
            "--no-first-run", "--no-default-browser-check",
            "--disable-features=Translate,ChromeWhatsNewUI",
            "--lang=zh-CN"]
    if headless:
        args += ["--headless=new", "--disable-gpu",
                 "--virtual-time-budget=9000", "--dump-dom"]
    args.append(HOME_URL)
    proc = subprocess.run(args, capture_output=True, timeout=timeout)
    out = (proc.stdout or b"").decode("utf-8", "replace")
    if not out.strip():
        err = (proc.stderr or b"").decode("utf-8", "replace").strip()
        low = err.lower()
        if "already in use" in low or "user data directory is already" in low:
            raise RuntimeError("魔搭窗口还开着，占着同一个用户目录；先关掉那个窗口再检查")
        raise RuntimeError(f"Edge 没输出内容（退出码 {proc.returncode}）{('：' + err[:120]) if err else ''}")
    return out


def check(notify: bool = True) -> dict:
    """跑一次：打开页面 → 判断登录态 → 记余额。返回最新的状态字典。

    撞上另一次检查（后台每小时那次、或者你连点两下）时不自己再开一个 Edge：
    先等它跑完（最多 90 秒），直接借它刚写下来的结果 —— 这样点「刷新」也能拿到真值，
    而不是把上一次的旧数字当成新的给你。真等不到才回 busy，让上面明说"这次没查成"。
    """
    if not _lock.acquire(timeout=5):
        if _lock.acquire(timeout=90):
            _lock.release()
            st = _read()
            _log(f"撞上另一次检查，借它的结果：魔粒 {st.get('magicube')}")
            return {**st, "borrowed": True}
        return {**_read(), "busy": True}
    try:
        started = datetime.now()
        st = _read()
        try:
            html = _dump_dom(headless=True)
            if len(html) < 2000:
                raise RuntimeError("页面没抓到内容（Edge 没起来？）")
            got = parse(html)
            st.update({
                "logged_in": got["logged_in"],
                "magicube": got["magicube"],
                "snippet": got["snippet"],
                "last_check": started.isoformat(timespec="seconds"),
                "error": "",
            })
            if got["logged_in"]:
                st["last_ok"] = st["last_check"]
                _log(f"登录正常，魔粒 {got['magicube']}｜{got['snippet'][:60]}")
            else:
                _log("登录态失效（页面只剩登录/注册）")
        except Exception as exc:  # noqa: BLE001
            st.update({"last_check": started.isoformat(timespec="seconds"),
                       "error": str(exc)[:200]})
            _log(f"检查失败：{exc}")
        st["next_at"] = ""
        _write(st)
        if notify and not st.get("logged_in") and not st.get("error"):
            notify_owner("大肥鱼的魔搭登录过期了，魔粒领不到了。\n"
                         "打开面板 → 模型 → 魔搭，点一下「扫码登录」就行。")
        return st
    finally:
        _lock.release()


# ---------------------------------------------------------------- 登录窗口

def open_login_window() -> dict:
    """用同一个用户目录开一个有头窗口，让主人扫码登录。"""
    edge = find_edge()
    if not edge:
        raise RuntimeError("没找到 Edge")
    PROFILE.mkdir(parents=True, exist_ok=True)
    subprocess.Popen([edge, f"--user-data-dir={PROFILE}",
                      "--no-first-run", "--no-default-browser-check",
                      HOME_URL],
                     creationflags=getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0))
    st = _read()
    st["login_opened_at"] = datetime.now().isoformat(timespec="seconds")
    _write(st)
    _log("已打开登录窗口")
    return {"ok": True}


# ---------------------------------------------------------------- 调用计数

def calls() -> dict:
    d = _read()
    today = datetime.now().strftime("%Y-%m-%d")
    if d.get("calls_day") != today:
        return {"day": today, "n": 0}
    return {"day": today, "n": int(d.get("calls") or 0)}


def bump_call(n: int = 1) -> None:
    """桥接每调一次魔搭就记一笔，面板上能看到今天用掉多少。"""
    today = datetime.now().strftime("%Y-%m-%d")
    d = _read()
    if d.get("calls_day") != today:
        d["calls_day"] = today
        d["calls"] = 0
    d["calls"] = int(d.get("calls") or 0) + n
    d["calls_at"] = datetime.now().isoformat(timespec="seconds")
    _write(d)


# ---------------------------------------------------------------- 通知主人

def notify_owner(text: str) -> None:
    """登录过期时用 OneBot 直接私聊主人（不依赖桥接进程在不在）。"""
    try:
        env = {}
        p = AGENT / "qq-bridge" / ".env"
        for ln in p.read_text("utf-8").splitlines():
            ln = ln.strip()
            if ln and not ln.startswith("#") and "=" in ln:
                k, v = ln.split("=", 1)
                env[k.strip()] = v.strip()
        owner = env.get("OWNER_QQ", "").strip()
        http = env.get("ONEBOT_HTTP", "http://127.0.0.1:3000").rstrip("/")
        if not owner:
            return
        import httpx
        httpx.post(f"{http}/send_private_msg",
                   json={"user_id": int(owner), "message": text}, timeout=8)
        _log(f"已通知主人：{text[:40]}")
    except Exception as exc:  # noqa: BLE001
        _log(f"通知失败：{exc}")


def status() -> dict:
    st = _read()
    c = calls()
    st["today_calls"] = c["n"]
    st["next_at"] = ""            # 不再定时跑；面板显示"上次更新"就行
    st["edge"] = bool(find_edge())
    return st


if __name__ == "__main__":
    print(json.dumps(check(notify=False), ensure_ascii=False, indent=2))
