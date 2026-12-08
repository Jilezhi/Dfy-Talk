"""大肥鱼 Talk的联网工具：搜索 + 读网页

国内网络现实：DDG / 维基百科不通，用 Bing 中国站。
百度百科有反爬，但 Bing 的摘要里经常直接带百科内容。
"""

from __future__ import annotations

import asyncio
import ctypes
import html as htmlmod
import json
import os
import re
import shutil
import sqlite3
import subprocess
import tempfile
import time
from datetime import date, datetime
from pathlib import Path

import httpx

BASE = Path(__file__).resolve().parent

WMO = {
    0: "晴", 1: "少云", 2: "多云", 3: "阴",
    45: "雾", 48: "冻雾",
    51: "小毛毛雨", 53: "毛毛雨", 55: "大毛毛雨",
    56: "冻毛毛雨", 57: "强冻毛毛雨",
    61: "小雨", 63: "中雨", 65: "大雨",
    66: "冻雨", 67: "强冻雨",
    71: "小雪", 73: "中雪", 75: "大雪", 77: "雪粒",
    80: "阵雨", 81: "强阵雨", 82: "暴雨",
    85: "阵雪", 86: "强阵雪",
    95: "雷阵雨", 96: "雷阵雨伴冰雹", 99: "强雷暴伴冰雹",
}


def _env(key: str, default: str = "") -> str:
    p = BASE / ".env"
    if p.exists():
        for line in p.read_text("utf-8").splitlines():
            line = line.strip()
            if line.startswith(key + "="):
                return line.split("=", 1)[1].strip().strip('"').strip("'")
    return default

UA = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
        "(KHTML, like Gecko) Chrome/120.0 Safari/537.36"
    ),
    "Accept-Language": "zh-CN,zh;q=0.9",
}

_TAG = re.compile(r"<[^>]+>")
_SCRIPT = re.compile(r"<(script|style)[^>]*>.*?</\1>", re.S | re.I)
_WS = re.compile(r"[ \t\r\f\v]+")


def clean(text: str) -> str:
    text = _SCRIPT.sub(" ", text)
    text = _TAG.sub(" ", text)
    text = htmlmod.unescape(text)
    text = _WS.sub(" ", text)
    text = re.sub(r"\n\s*\n+", "\n", text)
    return text.strip()


async def web_search(query: str, limit: int = 5) -> str:
    """用 Bing 搜索，返回编号结果：标题 / 摘要 / 链接。"""
    query = (query or "").strip()
    if not query:
        return "查询为空"
    limit = max(1, min(int(limit or 5), 8))
    try:
        async with httpx.AsyncClient(headers=UA, timeout=20, follow_redirects=True) as c:
            r = await c.get("https://cn.bing.com/search", params={"q": query, "setlang": "zh-CN"})
            r.raise_for_status()
            page = r.text
    except Exception as exc:  # noqa: BLE001
        return f"搜索失败：{exc}"

    blocks = re.findall(r'<li class="b_algo".*?</li>', page, re.S)[:limit]
    lines = []
    for i, block in enumerate(blocks, 1):
        m = re.search(r'<h2[^>]*>\s*<a[^>]*href="([^"]+)"[^>]*>(.*?)</a>', block, re.S)
        if not m:
            continue
        url = m.group(1)
        title = clean(m.group(2))
        sn = re.search(r"<p[^>]*>(.*?)</p>", block, re.S)
        snippet = clean(sn.group(1)) if sn else ""
        lines.append(f"{i}. {title}\n   {snippet}\n   {url}")
    return "\n".join(lines) if lines else "没有搜到结果"


async def fetch_page(url: str, max_chars: int = 2000) -> str:
    """抓网页正文。分层：桌面身份 → 手机身份 → 本地浏览器（带登录态）。

    现实是几种墙混在一起：
      · CSDN 这种只认设备的 —— 换手机 UA 就过；
      · 知乎、微博这种认登录的 —— 得用自己那份登录态，见 browser_login()；
      · 36氪、百家号这种纯 JS 渲染的 —— 只能让浏览器真跑一遍；
      · 一半以上的站（51CTO / 博客园 / 腾讯云 / B站专栏 / 网易 / 搜狐）根本不防。
    换不换 UA 只能"失败之后试"，不能一上来就用手机身份：
    简书、豆瓣、搜狐的手机版反而是几十字的空壳。
    """
    url = (url or "").strip()
    if not url.startswith(("http://", "https://")):
        return "链接无效"

    cached = _cache_get(url)
    if cached:
        return cached[: max(200, int(max_chars))]

    site = _site_of(url)
    await _throttle(_host_of(url))
    desktop = None          # 留一份最好的响应，最后兜底标题/摘要用
    reasons: list[str] = []

    # ⓪ 已登录的站：
    #    · tier=full（知乎/微博/小红书）—— 匿名 httpx 必被挡，直接浏览器带 Cookie 拿；
    #    · tier=limit 但最近撞过墙 —— 也别再撞了，直接用登录态浏览器。
    #    没登录就开浏览器等于拿 IP 去攒风控分，所以这里一律要求 logged。
    logged = profile_login_state(site) if site in LOGIN_SITES else False
    conf = LOGIN_SITES.get(site) or {}
    fresh_block = time.time() - _SITE_BLOCKED.get(site, 0) < _BLOCK_MEMORY
    if logged and _browser_usable() and (conf.get("tier") == "full" or fresh_block):
        html_b = await asyncio.to_thread(browser_dump, url, 25)
        if html_b:
            text_b = _article_text(html_b, site)
            if not _blocked(200, text_b):
                _cache_put(url, text_b)
                return text_b[: max(200, int(max_chars))]
            reasons.append("浏览器 登录态仍是空页")
        else:
            reasons.append("浏览器 没跑起来")

    # ① / ② 两种身份交替试。CSDN 桌面身份永远是 521，先试它纯属浪费配额
    order = (("手机", UA_MOBILE), ("桌面", UA)) if site in _MOBILE_FIRST \
        else (("桌面", UA), ("手机", UA_MOBILE))
    for tag, headers in order:
        status, html, ctype, err = await _http_get(url, headers)
        _HOST_LAST[_host_of(url)] = time.time()
        if err:
            reasons.append(f"{tag} {err}")
            continue
        # 有些站（豆瓣就是）返回 200 但 content-type 是空的，不能拿这个直接判死，
        # 看正文像不像 HTML 更可靠。
        if "html" not in ctype and "text" not in ctype:
            looks_html = html.lstrip()[:15].lower().startswith(("<!doc", "<html", "<!doctype"))
            if not (looks_html or len(html) > 500):
                if status in (404, 410):
                    return "这个页面不存在（链接可能已经失效了）"
                return f"这个链接不是网页（{ctype.split(';')[0] or '未知类型'}）"
        text = _article_text(html, site)
        if desktop is None or len(text) > len(desktop[2]):
            desktop = (html, status, text)
        if status in (404, 410):       # 404 页往往有一大段"推荐阅读"，别当成正文
            return "这个页面不存在（链接可能已经失效了）"
        why = _blocked(status, text)
        if not why:
            _cache_put(url, text)
            return text[: max(200, int(max_chars))]
        reasons.append(f"{tag} {why}")

    # ②.⑤ 被限频了（CSDN 5xx + 很短的一页）：等一会儿再试一次手机身份
    #      已经登录的站不用等这一步——下一步的登录态浏览器比"等 6 秒再撞"更靠谱
    last = reasons[-1] if reasons else ""
    if (not logged and site in _MOBILE_FIRST
            and ("HTTP 5" in " ".join(reasons) or "只有" in last)):
        await asyncio.sleep(6)
        status, html, ctype, err = await _http_get(url, UA_MOBILE)
        _HOST_LAST[_host_of(url)] = time.time()
        if not err and "html" in ctype + "text":
            text = _article_text(html, site)
            if not _blocked(status, text):
                _cache_put(url, text)
                return text[: max(200, int(max_chars))]
            reasons.append("手机 重试仍被挡")

    # ③ 本地浏览器：带独立 profile 的登录态，能跑 JS
    #    只在「确实登录过」时才开：没登录就开等于拿 IP 去撞风控，还慢。
    #    ⓪ 里已经用过的就不重复开（省 25 秒）。
    used_browser = logged and _browser_usable() and (
        conf.get("tier") == "full" or fresh_block)
    if (site in LOGIN_SITES and _browser_usable() and not used_browser
            and profile_login_state(site)
            and LOGIN_SITES[site].get("tier") != "full"):
        html_b = await asyncio.to_thread(browser_dump, url, 25)
        if html_b:
            text_b = _article_text(html_b, site)
            if not _blocked(200, text_b):
                _cache_put(url, text_b)
                return text_b[: max(200, int(max_chars))]
            reasons.append("浏览器 仍被挡")
            if desktop is None or len(text_b) > len(desktop[2]):
                desktop = (html_b, 200, text_b)

    # 这一轮没读到：记下来。登录用户下次同一站直接用浏览器，省掉撞墙这一趟
    if site in LOGIN_SITES:
        _SITE_BLOCKED[site] = time.time()

    # ④ 兜底：能给标题/摘要就给，别再让她瞎猜
    title, desc = _meta_of(desktop[0]) if desktop else ("", "")
    head = "这个页面读不到正文"
    if conf.get("tier") == "full" and not logged:
        head = f"{conf['name']}需要登录才能看全文（面板 → 设置 → 网页读取里登一次）"
    elif conf.get("tier") == "limit":
        head = f"{conf['name']}这会儿被拦了，登录一次会稳很多（面板 → 设置 → 网页读取）"
    elif "安全验证" in " ".join(reasons) or "HTTP 403" in " ".join(reasons):
        head = "这个页面有反爬，读不到正文"
    elif "HTTP 5" in " ".join(reasons):
        head = "站点在限频，这会儿读不到（过几分钟再试）"
    if title or desc:
        return f"{head}。\n标题：{title or '（无）'}\n摘要：{desc or '（无）'}"
    return f"{head}（{('；'.join(reasons))[:80]}）"


# ---------------------------------------------------------------- 抓取底层
UA_MOBILE = {
    "User-Agent": (
        "Mozilla/5.0 (iPhone; CPU iPhone OS 17_0 like Mac OS X) "
        "AppleWebKit/605.1.15 (KHTML, like Gecko) Version/17.0 Mobile/15E148 Safari/604.1"
    ),
    "Accept-Language": "zh-CN,zh;q=0.9",
}

# 认得出来的"没读到东西"
_BLOCK_WORDS = (
    "安全验证", "请完成验证", "Security Verification", "访问过于频繁",
    "环境异常", "人机验证", "Just a moment", "请开启JavaScript",
    "Enable JavaScript", "访问被拒绝", "您的访问出现异常",
)

# 登录态清单：app.py 的「网页读取」读这张表来渲染登录按钮
#
# cookie 必须是「真的登录了」才会出现的那种：知乎匿名访问也会种 d_c0/_xsrf、
# 36氪匿名也会种 _wafchallengeid，拿条数判断一定会误报成已登录。
# 所以每个站给一组候选名，任一命中才算——名字将来变了也不会整条失效。
#
# tier 决定登录值不值：
#   full  —— 不登录根本读不到全文，必须先登录（登录后直接走浏览器，带 Cookie 一次到位）
#   limit —— 不登录也能读，但登录后不像机器人，限频/风控明显更松（还是 httpx 优先，被挡才开浏览器）
LOGIN_SITES = {
    "zhihu.com": {
        "name": "知乎", "tier": "full",
        "login": "https://www.zhihu.com/signin",
        "cookies": ("z_c0",),
        "why": "不登录只有一句话的摘要",
        "check": "https://www.zhihu.com/question/19550225",
    },
    "weibo.com": {
        "name": "微博", "tier": "full",
        "login": "https://weibo.com/login.php",
        "cookies": ("SUB",),
        "why": "不登录看不了正文",
        "check": "https://weibo.com/",
    },
    "xiaohongshu.com": {
        "name": "小红书", "tier": "full",
        "login": "https://www.xiaohongshu.com/explore",
        "cookies": ("web_session",),
        "why": "不登录只给一个空壳",
        "check": "https://www.xiaohongshu.com/explore",
    },
    "csdn.net": {
        "name": "CSDN", "tier": "limit",
        "login": "https://passport.csdn.net/login",
        "cookies": ("UserToken", "UserName", "UserInfo"),
        "why": "不登录容易被限频（连读两篇就拦）",
        "check": "https://blog.csdn.net/ngtnmd/article/details/122387214",
    },
    "juejin.cn": {
        "name": "掘金", "tier": "limit",
        "login": "https://juejin.cn/login",
        "cookies": ("sessionid",),
        "why": "部分专栏要登录，且匿名有限频",
        "check": "https://juejin.cn/",
    },
    "douban.com": {
        "name": "豆瓣", "tier": "limit",
        "login": "https://accounts.douban.com/passport/login",
        "cookies": ("dbcl2",),
        "why": "匿名只给「载入中」空壳，登了才出正文",
        "check": "https://www.douban.com/",
    },
    "bilibili.com": {
        "name": "B站", "tier": "limit",
        "login": "https://passport.bilibili.com/login",
        "cookies": ("SESSDATA",),
        "why": "专栏/长文不登录会截断",
        "check": "https://www.bilibili.com/read/home",
    },
    "36kr.com": {
        "name": "36氪", "tier": "limit",
        "login": "https://36kr.com/",
        # 只认 user_id：sajssdk_* 这些匿名访问也会种，拿去判断会一律误报成已登录
        "cookies": ("user_id",),
        "why": "有 WAF 挑战，登录后浏览器更容易过",
        "check": "https://36kr.com/",
    },
    "baijiahao.baidu.com": {
        "name": "百家号", "tier": "limit",
        "login": "https://baijiahao.baidu.com/",
        "cookies": ("BDUSS",),
        "why": "纯 JS 渲染，登录后更稳",
        "check": "https://baijiahao.baidu.com/",
    },
}

BROWSER_PROFILE = BASE.parent / "data" / "state" / "browser_profile"
# 桌面身份永远吃闭门羹的站：直接上手机身份，省一次配额
_MOBILE_FIRST = {"csdn.net"}
# 同一个站两次请求至少隔这么久（CSDN 连发几次就会被限频，20 秒后自己恢复）
_HOST_GAP = 4.0
_HOST_LAST: dict[str, float] = {}
# 哪个站最近被拦过：登录用户下次直接走浏览器，不必先用匿名身份撞一次墙
_SITE_BLOCKED: dict[str, float] = {}
_BLOCK_MEMORY = 1800.0
_CACHE: dict[str, tuple[float, str]] = {}
_CACHE_TTL = 600
_CACHE_MAX = 80


def _cache_get(url: str) -> str:
    hit = _CACHE.get(url)
    if not hit:
        return ""
    ts, text = hit
    if time.time() - ts > _CACHE_TTL:
        _CACHE.pop(url, None)
        return ""
    return text


def _cache_put(url: str, text: str) -> None:
    if len(text) < 120:
        return
    if len(_CACHE) >= _CACHE_MAX:
        oldest = min(_CACHE.items(), key=lambda kv: kv[1][0])[0]
        _CACHE.pop(oldest, None)
    _CACHE[url] = (time.time(), text)


def _site_of(url: str) -> str:
    host = re.sub(r"^https?://", "", url).split("/")[0].lower()
    # 登录表里登记过的站优先认，别在下面再维护一份
    for key in LOGIN_SITES:
        if host == key or host.endswith("." + key):
            return key
    for key in ("jianshu.com", "douban.com", "bilibili.com"):
        if host == key or host.endswith("." + key):
            return key
    if host.endswith("weibo.cn"):          # 微博的手机域名算同一个站
        return "weibo.com"
    return host


def _host_of(url: str) -> str:
    return re.sub(r"^https?://", "", url).split("/")[0].lower()


async def _throttle(host: str) -> None:
    """同一个站别连着猛敲，CSDN 这种会直接限频。"""
    wait = _HOST_GAP - (time.time() - _HOST_LAST.get(host, 0))
    if wait > 0:
        await asyncio.sleep(min(wait, _HOST_GAP))
    _HOST_LAST[host] = time.time()


def _blocked(status: int, text: str) -> str:
    """没读到东西就返回原因，读到了返回空字符串。"""
    if status in (401, 403, 405, 412, 429, 451, 503, 521):
        return f"HTTP {status}"
    head = text[:900]
    for w in _BLOCK_WORDS:
        if w in head:
            return w
    if len(text) < 200:
        return f"只有 {len(text)} 字"
    return ""


async def _http_get(url: str, headers: dict) -> tuple[int, str, str, str]:
    """返回 (状态码, HTML, content-type, 错误)。错误为空表示请求成功。"""
    try:
        async with httpx.AsyncClient(headers=headers, timeout=20,
                                     follow_redirects=True) as c:
            r = await c.get(url)
            ctype = (r.headers.get("content-type") or "").lower()
            return r.status_code, _decode(r), ctype, ""
    except Exception as exc:  # noqa: BLE001
        return 0, "", "", type(exc).__name__


def _decode(resp) -> str:
    """按响应头 / meta 猜编码，猜不到先 UTF-8 再 GB18030。"""
    raw = resp.content
    m = re.search(r"charset=([\w-]+)", resp.headers.get("content-type", ""), re.I)
    tries = [m.group(1)] if m else []
    m2 = re.search(rb"<meta[^>]+charset=[\"']?([\w-]+)", raw[:4096], re.I)
    if m2:
        tries.append(m2.group(1).decode("ascii", "ignore"))
    for enc in tries:
        try:
            return raw.decode(enc, "replace")
        except LookupError:
            continue
    try:
        return raw.decode("utf-8")
    except UnicodeDecodeError:
        return raw.decode("gb18030", "replace")


# 站点正文：起点标记 + 终点标记，比"整页去标签"干净得多
_ARTICLE_RULES = {
    "csdn.net": (
        r'<div[^>]+id=["\']content_views["\'][^>]*>',
        (r'<div[^>]+id=["\']treeSkill["\']', r'<div[^>]+class=["\'][^"\']*hide-article-box'),
    ),
    "zhihu.com": (
        r'<div[^>]+class=["\'][^"\']*RichText[^"\']*Post-RichText[^>]*>',
        (r'<div[^>]+class=["\']ContentItem-actions', r'<div[^>]+class=["\']RichContent-actions'),
    ),
    "juejin.cn": (r"<article[^>]*>", (r"</article>",)),
    "jianshu.com": (
        r'<div[^>]+class=["\'][^"\']*show-content[^>]*>',
        (r'<div[^>]+class=["\'][^"\']*show-foot', r"<div[^>]+id=[\"']free-reward"),
    ),
    "xiaohongshu.com": (
        r'<div[^>]+class=["\'][^"\']*(?:note-text|desc)[^"\']*[^>]*>',
        (r'<div[^>]+class=["\'][^"\']*(?:comments|engage-bar)',),
    ),
    "douban.com": (
        r'<div[^>]+class=["\'][^"\']*(?:note|article)[^"\']*[^>]*>',
        (r'<div[^>]+class=["\'][^"\']*comment', r'<div[^>]+id=["\']comments'),
    ),
    "bilibili.com": (
        r'<div[^>]+class=["\'][^"\']*article-content[^"\']*[^>]*>',
        (r'<div[^>]+class=["\'][^"\']*article-holder-end', r'<div[^>]+class=["\'][^"\']*comment'),
    ),
    "36kr.com": (
        r'<div[^>]+class=["\'][^"\']*articleDetailContent[^"\']*[^>]*>',
        (r'<div[^>]+class=["\'][^"\']*(?:articleDetailBottom|related)',),
    ),
    "baijiahao.baidu.com": (
        r'<div[^>]+class=["\'][^"\']*(?:article-content|bjh-article)[^"\']*[^>]*>',
        (r'<div[^>]+class=["\'][^"\']*(?:recommend|comment)',),
    ),
}


def _article_text(html: str, site: str) -> str:
    """先按站点抓正文，抓不到再退回整页。"""
    rule = _ARTICLE_RULES.get(site)
    if rule:
        start, ends = rule
        m = re.search(start, html, re.I)
        if m:
            rest = html[m.end():]
            cut = len(rest)
            for pat in ends:
                mm = re.search(pat, rest, re.I)
                if mm and mm.start() < cut:
                    cut = mm.start()
            piece = rest[:cut]
            # CSDN 正文顶上挂着一个「文章目录」，占前 200 字，去掉
            if site == "csdn.net":
                piece = re.sub(r'<div[^>]+class=["\'][^"\']*\btoc\b[^"\']*["\'][^>]*>.*?</div>',
                               " ", piece, flags=re.S | re.I)
            text = clean(piece)
            if len(text) >= 150:
                return text
    return clean(html)


def _meta_of(html: str) -> tuple[str, str]:
    """标题 + 摘要（og:description / description），给读不到时兜底用。"""
    title = ""
    m = re.search(r"<title[^>]*>(.*?)</title>", html or "", re.S | re.I)
    if m:
        title = clean(m.group(1))[:80]
    desc = ""
    for tag in re.findall(r"<meta\b[^>]*>", html or "", re.I):
        attrs = dict((k.lower(), v) for k, v in
                     re.findall(r'([\w:-]+)\s*=\s*["\']([^"\']*)["\']', tag))
        key = attrs.get("name") or attrs.get("property")
        if key and key.lower() in ("description", "og:description") and attrs.get("content"):
            desc = clean(attrs["content"])[:160]
            break
    return title, desc


def browser_exe() -> str:
    """找一个现成的浏览器，不额外装 Chromium。"""
    cands = [
        os.environ.get("PROGRAMFILES(X86)", r"C:\Program Files (x86)") + r"\Microsoft\Edge\Application\msedge.exe",
        os.environ.get("PROGRAMFILES", r"C:\Program Files") + r"\Microsoft\Edge\Application\msedge.exe",
        os.environ.get("PROGRAMFILES", r"C:\Program Files") + r"\Google\Chrome\Application\chrome.exe",
        os.environ.get("PROGRAMFILES(X86)", r"C:\Program Files (x86)") + r"\Google\Chrome\Application\chrome.exe",
    ]
    for p in cands:
        if Path(p).is_file():
            return p
    return ""


_PROFILE_BUSY_AT = 0.0
_PROFILE_BUSY = False


def login_window_open() -> bool:
    """登录窗口还占着 profile 吗？

    Windows 上没有 SingletonLock（那是 Linux/macOS 的东西），
    所以得看进程命令行里有没有带 browser_profile——不然窗口明明开着，
    这里也会说「没开」，无头浏览器一头撞上去，读出来是空页。
    """
    global _PROFILE_BUSY, _PROFILE_BUSY_AT
    if (BROWSER_PROFILE / "SingletonLock").exists():
        return True
    if os.name != "nt":
        return False
    if time.time() - _PROFILE_BUSY_AT < 5.0:      # 一次抓页会问好几遍，别反复问 wmic
        return _PROFILE_BUSY
    busy = False
    try:
        out = subprocess.run(
            ["wmic", "process", "where", "name='msedge.exe' or name='chrome.exe'",
             "get", "CommandLine", "/format:csv"],
            capture_output=True, timeout=10,
            creationflags=0x08000000).stdout.decode("gbk", "replace")
        busy = "browser_profile" in out.lower()
    except Exception:  # noqa: BLE001
        busy = False
    _PROFILE_BUSY, _PROFILE_BUSY_AT = busy, time.time()
    return busy


def _browser_usable() -> bool:
    """浏览器能用吗：得装得上、而且 profile 没被登录窗口占着。"""
    if not browser_exe():
        return False
    return not login_window_open()


def browser_dump(url: str, timeout: int = 60) -> str:
    """用无头浏览器把页面真跑一遍，拿渲染后的 HTML。"""
    exe = browser_exe()
    if not exe:
        return ""
    try:
        BROWSER_PROFILE.mkdir(parents=True, exist_ok=True)
        r = subprocess.run(
            [exe, "--headless=new", "--disable-gpu", "--no-first-run",
             "--disable-blink-features=AutomationControlled",
             f"--user-data-dir={BROWSER_PROFILE}",
             "--virtual-time-budget=8000", "--dump-dom", url],
            capture_output=True, timeout=timeout,
            creationflags=0x08000000 if os.name == "nt" else 0,
        )
        return r.stdout.decode("utf-8", "ignore")
    except Exception:  # noqa: BLE001
        return ""


def open_login_window(site: str) -> str:
    """开一个有界面的浏览器窗口去登录，登录态存进程序自己的 profile。

    跟主人日常浏览器完全隔离：不读他的 Cookie，也不需要他手动复制。
    """
    conf = LOGIN_SITES.get(site)
    if not conf:
        return ""
    exe = browser_exe()
    if not exe:
        return ""
    BROWSER_PROFILE.mkdir(parents=True, exist_ok=True)
    subprocess.Popen(
        [exe, f"--user-data-dir={BROWSER_PROFILE}", "--no-first-run",
         "--new-window", conf["login"]],
        close_fds=True,
        creationflags=0x00000008 if os.name == "nt" else 0,
    )
    return conf["login"]


def close_login_window() -> int:
    """登录完把占着 profile 的浏览器关掉，不然无头模式跑不起来。

    只关「命令行里带 browser_profile」的那些，主人自己开的浏览器一个都不碰。
    """
    global _PROFILE_BUSY, _PROFILE_BUSY_AT
    _PROFILE_BUSY, _PROFILE_BUSY_AT = False, 0.0   # 关完让占用状态重新问一次
    if os.name != "nt":
        return 0
    try:
        out = subprocess.run(
            ["wmic", "process", "where", "name='msedge.exe' or name='chrome.exe'",
             "get", "ProcessId,CommandLine", "/format:csv"],
            capture_output=True, timeout=20,
            creationflags=0x08000000).stdout.decode("gbk", "replace")
    except Exception:  # noqa: BLE001
        return 0
    k32 = ctypes.windll.kernel32
    killed = 0
    for line in out.splitlines():
        if "browser_profile" not in line.lower():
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


def _cookie_db_copy() -> Path | None:
    """把 Cookie 库连 -wal / -journal 一起拷到临时目录再读。

    直接拿原文件读（immutable）在浏览器开着的时候会时好时坏：一失败就
    整列显示「要登录」，看起来像登录态全丢了。拷一份再读就稳了。
    """
    db = BROWSER_PROFILE / "Default" / "Network" / "Cookies"
    if not db.is_file():
        return None
    try:
        tmpdir = Path(tempfile.mkdtemp(prefix="dfy_ck_"))
    except OSError:
        return None
    dst = tmpdir / "Cookies"
    for suffix in ("", "-wal", "-journal"):
        src = Path(str(db) + suffix)
        if not src.is_file():
            continue
        try:
            shutil.copy2(src, str(dst) + suffix)
        except OSError:
            pass
    return dst


def _host_patterns(site: str) -> list[str]:
    """这个站该去哪几个域上找 Cookie。

    父域也算：百家号自己的域上只有 bjhStoken，真正的登录令牌是
    .baidu.com 上的 BDUSS——只认子域会一直误报「要登录」。
    """
    parts = [p for p in (site or "").split(".") if p]
    pats = ["%" + site]
    for i in range(1, len(parts) - 1):
        pats.append("%." + ".".join(parts[i:]))
    return pats


def profile_login_state(site: str) -> bool | None:
    """profile 里到底有没有这个站还没过期的登录令牌。

    True 有、False 没有、None 读不到（拷不出 Cookie 库 / 库结构不对）。
    None 不能当成「没登录」用——那会让整页一起变红。
    """
    conf = LOGIN_SITES.get(site)
    if not conf:
        return None
    names = conf.get("cookies") or (conf.get("cookie"),)
    names = tuple(n for n in names if n)
    if not names:
        return None
    db = _cookie_db_copy()
    if db is None:
        return False
    try:
        # Chromium 的时间戳是「1601-01-01 起的微秒」，顺手把过期 cookie 排掉
        now_ts = int((time.time() + 11644473600) * 1_000_000)
        hosts = _host_patterns(site)
        host_clause = " or ".join("host_key like ?" for _ in hosts)
        marks = ",".join("?" * len(names))
        con = sqlite3.connect(f"file:{db}?mode=ro", uri=True, timeout=3.0)
        try:
            n = con.execute(
                f"select count(*) from cookies where ({host_clause}) "
                f"and name in ({marks}) and (expires_utc = 0 or expires_utc > ?)",
                (*hosts, *names, now_ts)).fetchone()[0]
            return bool(n)
        finally:
            con.close()
    except Exception:  # noqa: BLE001
        return None
    finally:
        shutil.rmtree(db.parent, ignore_errors=True)



CN_CODES = {
    "00": "晴", "01": "多云", "02": "阴", "03": "阵雨", "04": "雷阵雨",
    "05": "雷阵雨伴冰雹", "06": "雨夹雪", "07": "小雨", "08": "中雨",
    "09": "大雨", "10": "暴雨", "11": "大暴雨", "12": "特大暴雨",
    "13": "阵雪", "14": "小雪", "15": "中雪", "16": "大雪", "17": "暴雪",
    "18": "雾", "19": "冻雨", "20": "沙尘暴", "21": "小到中雨", "22": "中到大雨",
    "23": "大到暴雨", "24": "暴雨到大暴雨", "25": "大暴雨到特大暴雨",
    "26": "小到中雪", "27": "中到大雪", "28": "大到暴雪",
    "29": "浮尘", "30": "扬沙", "31": "强沙尘暴", "53": "霾",
}


def _pinyin(text: str) -> str:
    try:
        from pypinyin import lazy_pinyin
        return "".join(lazy_pinyin(text))
    except Exception:
        return ""


async def _search_city(query: str) -> list:
    headers = dict(UA)
    headers["Referer"] = "http://www.weather.com.cn/"
    async with httpx.AsyncClient(headers=headers, timeout=15, follow_redirects=True) as c:
        r = await c.get("http://toy1.weather.com.cn/search", params={"cityname": query})
        txt = r.text.strip()
    if txt.startswith("("):
        txt = txt[1:]
    if txt.endswith(")"):
        txt = txt[:-1]
    try:
        return json.loads(txt) or []
    except Exception:
        return []


async def _cn_city_code(city: str):
    """用中国天气网的城市库查编码。中文查询不稳定，失败时用拼音重试。"""
    candidates = [city]
    py = _pinyin(city)
    if py and py != city:
        candidates.append(py)

    for query in candidates:
        for _attempt in range(2):
            data = await _search_city(query)
            if data:
                for item in data:
                    parts = (item.get("ref") or "").split("~")
                    if len(parts) >= 3 and parts[2] == city:
                        return parts[0], parts[2]
                parts = (data[0].get("ref") or "").split("~")
                if len(parts) >= 3:
                    return parts[0], parts[2]
    return None, None


def _extract_json(text: str, marker: str) -> str | None:
    """从 JS 里抠出一个平衡的 JSON 对象（不依赖结尾分号）。"""
    i = text.find(marker)
    if i < 0:
        return None
    j = text.find("{", i)
    if j < 0:
        return None
    depth, in_str, esc = 0, False, False
    for k in range(j, len(text)):
        ch = text[k]
        if in_str:
            if esc:
                esc = False
            elif ch == "\\":
                esc = True
            elif ch == '"':
                in_str = False
            continue
        if ch == '"':
            in_str = True
        elif ch == "{":
            depth += 1
        elif ch == "}":
            depth -= 1
            if depth == 0:
                return text[j:k + 1]
    return None


async def _cn_weather(city: str, days: int) -> str | None:
    code, name = await _cn_city_code(city)
    if not code:
        return None
    headers = dict(UA)
    headers["Referer"] = f"http://www.weather.com.cn/weather/{code}.shtml"
    async with httpx.AsyncClient(headers=headers, timeout=20, follow_redirects=True) as c:
        r = await c.get(f"http://d1.weather.com.cn/weather_index/{code}.html")
        text = r.text

    fc_raw = _extract_json(text, "var fc")
    if not fc_raw:
        return None
    try:
        fc = json.loads(fc_raw).get("f", [])
    except Exception:
        return None

    sk_raw = _extract_json(text, "var dataSK")
    sk = {}
    if sk_raw:
        try:
            sk = json.loads(sk_raw)
        except Exception:
            sk = {}

    lines = []
    if sk.get("temp"):
        lines.append(
            f"{name} 现在 {sk.get('temp')}°C，{sk.get('weather', '')}，"
            f"湿度 {sk.get('SD', '')}"
        )
    lines.append(f"{name} 未来 {min(len(fc), days)} 天：")
    for d in fc[:days]:
        day = CN_CODES.get(d.get("fa"), "")
        night = CN_CODES.get(d.get("fb"), "")
        weather = day if (not night or day == night) else f"{day}转{night}"
        lines.append(
            f"- {d.get('fj')}（{d.get('fi')}）：{weather}，{d.get('fd')}~{d.get('fc')}°C"
        )
    return "\n".join(lines)


async def _open_meteo_weather(city: str, days: int) -> str:
    try:
        async with httpx.AsyncClient(timeout=20) as c:
            g = await c.get(
                "https://geocoding-api.open-meteo.com/v1/search",
                params={"name": city, "count": 1, "language": "zh", "format": "json"},
            )
            results = (g.json().get("results") or [])
    except Exception as exc:  # noqa: BLE001
        return f"定位城市失败：{exc}"
    if not results:
        return f"找不到「{city}」这个城市，换个说法试试。"

    place = results[0]
    label = "".join(filter(None, [place.get("name"), place.get("admin1")]))
    try:
        async with httpx.AsyncClient(timeout=25) as c:
            r = await c.get(
                "https://api.open-meteo.com/v1/forecast",
                params={
                    "latitude": place["latitude"],
                    "longitude": place["longitude"],
                    "current": "temperature_2m,weather_code,relative_humidity_2m",
                    "daily": "weathercode,temperature_2m_max,temperature_2m_min,"
                             "precipitation_probability_max",
                    "timezone": "Asia/Shanghai",
                    "forecast_days": days,
                },
            )
            data = r.json()
    except Exception as exc:  # noqa: BLE001
        return f"获取天气失败：{exc}"

    cur = data.get("current") or {}
    daily = data.get("daily") or {}
    lines = []
    if cur:
        lines.append(
            f"{label} 实时 {cur.get('temperature_2m')}°C，"
            f"{WMO.get(cur.get('weather_code'), '未知')}，"
            f"湿度 {cur.get('relative_humidity_2m')}%"
        )
    dates = daily.get("time") or []
    tmax = daily.get("temperature_2m_max") or []
    tmin = daily.get("temperature_2m_min") or []
    codes = daily.get("weathercode") or []
    names = {0: "今天", 1: "明天", 2: "后天"}
    today = date.today()
    lines.append(f"{label} 未来 {len(dates)} 天：")
    for i, ds in enumerate(dates):
        try:
            d = datetime.strptime(ds, "%Y-%m-%d").date()
            offset = (d - today).days
        except Exception:
            offset = i
        lines.append(
            f"- {names.get(offset, ds)}：{WMO.get(codes[i] if i < len(codes) else None, '未知')}，"
            f"{tmin[i]}~{tmax[i]}°C"
        )
    return "\n".join(lines)


async def get_weather(city: str = "", days: int = 3) -> str:
    """实时天气 + 未来几天预报。主源中国天气网，备源 open-meteo。"""
    city = (city or "").strip() or _env("WEATHER_CITY").strip()
    if not city:
        return "缺少城市信息。请先问用户是哪个城市，或者让他去设置里填默认城市。"
    days = max(1, min(int(days or 3), 5))

    try:
        text = await _cn_weather(city, days)
        if text:
            return text
    except Exception:  # noqa: BLE001
        pass

    return await _open_meteo_weather(city, days)


async def bilibili_popular(limit: int = 6) -> str:
    """B 站热门视频的标题和简介。她看不到画面，但能知道大家在聊什么。"""
    limit = max(1, min(int(limit or 6), 10))
    headers = dict(UA)
    headers["Referer"] = "https://www.bilibili.com/"
    try:
        async with httpx.AsyncClient(headers=headers, timeout=20) as c:
            r = await c.get(
                "https://api.bilibili.com/x/web-interface/popular",
                params={"ps": limit, "pn": 1},
            )
            data = r.json()
    except Exception as exc:  # noqa: BLE001
        return f"打不开 B 站：{exc}"

    items = (data.get("data") or {}).get("list") or []
    if not items:
        return "今天没刷到什么"

    lines = []
    for v in items[:limit]:
        title = (v.get("title") or "").strip()
        desc = (v.get("desc") or "").strip().replace("\n", " ")
        up = (v.get("owner") or {}).get("name") or ""
        like = v.get("stat", {}).get("like", 0)
        lines.append(f"- {title}｜UP：{up}｜点赞 {like}\n  {desc[:120]}")
    return "\n".join(lines)


async def run_tool(name: str, args: dict) -> str:
    if name == "web_search":
        return await web_search(args.get("query", ""), args.get("limit", 5))
    if name == "fetch_page":
        return await fetch_page(args.get("url", ""), args.get("max_chars", 2000))
    if name == "get_weather":
        return await get_weather(args.get("city", ""), args.get("days", 3))
    if name == "bilibili_popular":
        return await bilibili_popular(args.get("limit", 6))
    return f"未知工具：{name}"
