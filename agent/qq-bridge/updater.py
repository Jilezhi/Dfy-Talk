# -*- coding: utf-8 -*-
"""在线更新：查清单 → 下补丁 → 验签校验 → 备份 → 覆盖 → 重启。

为什么只用标准库：更新器要跑在打包后的 exe 里，不想为一个签名校验多背一个
依赖（cryptography 在冻结环境里还容易漏 DLL）。所以 Ed25519 验签在这里是
纯 Python 实现（RFC 8032），只有几十行。

几条硬规矩：
· 清单（update.json）和每个补丁包都要验，任何一个对不上就整轮放弃，不半途覆盖；
· 只碰白名单：面板代码、qq-bridge 顶层 .py、系统/资源、VERSION、exe；
  agent\\data（记忆/相册/配置）、.env、models/asr-runtime/napcat 一律不碰；
· 覆盖前把要替换的文件备份到 agent\\data\\update-backup\\<旧版本>\\，可一键回滚；
· exe 用「先改名再写新的」：运行中的 exe 不能覆盖，但可以改名。
"""
from __future__ import annotations

import base64
import hashlib
import json
import os
import shutil
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.request
import zipfile
from pathlib import Path

# DFY_UPDATE_ROOT 只给测试用：把「程序根目录」指到一个沙盒里，
# 免得联调时把真的装在用的那份给覆盖了。
_ROOT = (os.environ.get("DFY_UPDATE_ROOT") or "").strip()
AGENT = (Path(_ROOT) / "agent") if _ROOT else Path(__file__).resolve().parents[1]
EXE_DIR = Path(_ROOT) if _ROOT else AGENT.parent          # 程序根目录
DATA = AGENT / "data"
STATE = DATA / "state"
UPDATE_DIR = DATA / "update"
BACKUP_DIR = DATA / "update-backup"
INSTALLED = STATE / "installed.json"
CTRL_PORT = 8768

EXE_NAME = "大肥鱼 Talk.exe"

# 公钥（对应 打包\keys\update_ed25519.key，私钥不进仓库也不随包发）
PUBKEY_HEX = "969f62cfe815646d72d17dfbbaecfe1cce6957c6a1877b80b5cbf7ff6bc0eddd"

SOURCES = [
    {"id": "gitee", "name": "Gitee", "note": "国内直连，一般最快"},
    {"id": "r2", "name": "Cloudflare R2", "note": "备用，国内多数能通"},
    {"id": "jsdelivr", "name": "jsDelivr", "note": "GitHub 的 CDN，有缓存"},
    {"id": "github", "name": "GitHub 直连", "note": "国内常常连不上"},
]
SOURCE_URLS = {
    "gitee": "https://gitee.com/Jilezhi/Dfy-Talk/raw/main/dist/",
    "r2": "https://pub-7c898ba67dcd47faa2241048acefd6e3.r2.dev/dist/",
    "jsdelivr": "https://cdn.jsdelivr.net/gh/Jilezhi/Dfy-Talk@main/dist/",
    "github": "https://raw.githubusercontent.com/Jilezhi/Dfy-Talk/main/dist/",
}
PREF_FILE = STATE / "update_source.json"

UA = "DfyTalk-Updater/1.0"


# ---------------------------------------------------------------- 白名单

def _allowed(rel: str) -> bool:
    """能不能被更新覆盖。白名单写死，清单里出现别的路径直接拒绝。"""
    p = rel.replace("\\", "/").lstrip("/")
    if not p or p.startswith("../") or "/../" in p or ":" in p.split("/")[0]:
        return False
    low = p.lower()
    if low.startswith("agent/data/") or low.endswith(".env") or low.endswith("bridge.idle"):
        return False
    if p == EXE_NAME or p == "VERSION" or p in ("大肥鱼 Talk.ico", "隐藏启动NapCat.vbs"):
        return True
    if low.startswith("系统/") or low.startswith("资源/"):
        return True
    if low.startswith("agent/memory/"):
        return "/data/" not in low and "/__pycache__/" not in low
    if low.startswith("agent/qq-bridge/"):
        rest = p[len("agent/qq-bridge/"):]
        return "/" not in rest and rest.endswith(".py")
    return False


# ---------------------------------------------------------------- Ed25519

_P = 2 ** 255 - 19
_L = 2 ** 252 + 27742317777372353535851937790883648493
_D = -121665 * pow(121666, _P - 2, _P) % _P
_I = pow(2, (_P - 1) // 4, _P)


def _dec(s: bytes):
    y = int.from_bytes(s, "little") & ((1 << 255) - 1)
    x2 = (y * y - 1) * pow(_D * y * y + 1, _P - 2, _P) % _P
    x = pow(x2, (_P + 3) // 8, _P)
    if (x * x - x2) % _P:
        x = x * _I % _P
    if (x * x - x2) % _P:
        return None
    if x == 0 and (s[31] >> 7):
        return None
    if (x & 1) != (s[31] >> 7):
        x = _P - x
    return (x, y)


def _add(a, b):
    x1, y1 = a
    x2, y2 = b
    t = _D * x1 * x2 * y1 * y2 % _P
    return ((x1 * y2 + x2 * y1) * pow(1 + t, _P - 2, _P) % _P,
            (y1 * y2 + x1 * x2) * pow(1 - t, _P - 2, _P) % _P)


def _mul(s: int, pt):
    q = (0, 1)
    while s:
        if s & 1:
            q = _add(q, pt)
        pt = _add(pt, pt)
        s >>= 1
    return q


_B = _dec(bytes.fromhex("58" + "66" * 31))


def ed25519_verify(pub: bytes, msg: bytes, sig: bytes) -> bool:
    if len(pub) != 32 or len(sig) != 64:
        return False
    a = _dec(pub)
    r = _dec(sig[:32])
    if a is None or r is None:
        return False
    s = int.from_bytes(sig[32:], "little")
    if s >= _L:
        return False
    h = int.from_bytes(hashlib.sha512(sig[:32] + pub + msg).digest(), "little") % _L
    return _mul(s, _B) == _add(r, _mul(h, a))


def _canonical(doc: dict) -> bytes:
    body = {k: v for k, v in doc.items() if k != "sig"}
    return json.dumps(body, sort_keys=True, separators=(",", ":"),
                      ensure_ascii=False).encode("utf-8")


def verify_manifest(doc: dict) -> str:
    """验清单签名，返回空串表示通过，否则是失败原因。"""
    if not isinstance(doc, dict) or doc.get("schema") != 1:
        return "清单格式不对"
    sig = doc.get("sig")
    if not sig:
        return "清单没有签名"
    try:
        ok = ed25519_verify(bytes.fromhex(PUBKEY_HEX), _canonical(doc), base64.b64decode(sig))
    except Exception as exc:  # noqa: BLE001
        return f"签名校验出错：{exc}"
    return "" if ok else "签名对不上（可能被人改过）"


# ---------------------------------------------------------------- 环境 / 源

def _read_env() -> dict:
    p = AGENT / "qq-bridge" / ".env"
    env = {}
    try:
        for ln in p.read_text("utf-8").splitlines():
            ln = ln.strip()
            if not ln or ln.startswith("#") or "=" not in ln:
                continue
            k, v = ln.split("=", 1)
            env[k.strip()] = v.strip().strip('"').strip("'")
    except OSError:
        pass
    return env


def load_pref() -> str:
    try:
        doc = json.loads(PREF_FILE.read_text("utf-8"))
        sid = (doc.get("id") or "auto").strip()
    except (OSError, ValueError):
        return "auto"
    return sid if sid in SOURCE_URLS else "auto"


def save_pref(sid: str) -> bool:
    sid = (sid or "auto").strip()
    if sid != "auto" and sid not in SOURCE_URLS:
        return False
    try:
        STATE.mkdir(parents=True, exist_ok=True)
        PREF_FILE.write_text(json.dumps({"id": sid}, ensure_ascii=False), "utf-8")
        return True
    except OSError:
        return False


def ordered_ids() -> list:
    ids = [s["id"] for s in SOURCES]
    pref = load_pref()
    if pref in ids:
        ids.remove(pref)
        ids.insert(0, pref)
    return ids


def catalog() -> list:
    pref = load_pref()
    return [{**s, "url": SOURCE_URLS[s["id"]], "preferred": s["id"] == pref}
            for s in SOURCES]


def sources() -> list:
    raw = (os.environ.get("UPDATE_SOURCES") or "").strip() \
        or (_read_env().get("UPDATE_SOURCES") or "").strip()
    if raw:
        got = [s.strip() for s in raw.replace("\n", ",").split(",") if s.strip()]
        if got:
            return [s if s.endswith("/") else s + "/" for s in got]
    return [SOURCE_URLS[i] for i in ordered_ids()]


def local_version() -> str:
    for base in (EXE_DIR, AGENT):
        try:
            p = base / "VERSION"
            if p.is_file():
                lines = p.read_text("utf-8").strip().splitlines()
                if lines and lines[0].strip():
                    return lines[0].strip()
        except OSError:
            pass
    return "0.0.0"


def ver_key(v: str) -> tuple:
    parts = []
    for seg in (v or "0").split("."):
        num = "".join(c for c in seg if c.isdigit())
        parts.append(int(num) if num else 0)
    while len(parts) < 3:
        parts.append(0)
    return tuple(parts[:3])


# ---------------------------------------------------------------- 网络

def _open(url: str, timeout: float):
    req = urllib.request.Request(url, headers={"User-Agent": UA})
    return urllib.request.urlopen(req, timeout=timeout)


def http_get(url: str, timeout: float = 8.0) -> bytes:
    with _open(url, timeout) as r:
        return r.read()


def download(url: str, dest: Path, on_progress=None, timeout: float = 30.0) -> None:
    dest.parent.mkdir(parents=True, exist_ok=True)
    tmp = dest.with_suffix(dest.suffix + ".part")
    with _open(url, timeout) as r, tmp.open("wb") as f:
        total = int(r.headers.get("Content-Length") or 0)
        got = 0
        while True:
            chunk = r.read(1 << 16)
            if not chunk:
                break
            f.write(chunk)
            got += len(chunk)
            if on_progress:
                on_progress(got, total)
    os.replace(tmp, dest)


def fetch_manifest(on_try=None) -> tuple:
    """并发问所有源，返回 (doc, base_url, 错误说明)。

    两条规则，缺一不可：
    1. **版本优先**：谁有比本地更新的清单就用谁。这条是为了防 Gitee 同步延迟 ——
       Gitee 还是 2.3.6、R2 已经是 2.3.7 时，不能因为 Gitee 排第一就拿旧的，
       那样用户会一直收不到更新。
    2. **同版本看源序**：都一样新就用靠前的那个，正常时走 Gitee。
    """
    all_sources = sources()
    cands = [b for b in all_sources if "REPLACE-ME" not in b]
    skipped = [b for b in all_sources if "REPLACE-ME" in b]
    if not cands:
        return None, "", "更新源还没配置"

    local_k = ver_key(local_version())
    rank = {b: i for i, b in enumerate(cands)}
    pref = load_pref()
    pref_base = SOURCE_URLS.get(pref, "") if pref != "auto" else ""
    errs: list[str] = []
    import concurrent.futures as cf

    def one(base: str):
        raw = http_get(base + "update.json", timeout=4.0)
        doc = json.loads(raw.decode("utf-8"))
        bad = verify_manifest(doc)
        if bad:
            raise RuntimeError(bad)
        return doc, base

    pool = cf.ThreadPoolExecutor(max_workers=len(cands))
    best = None            # (版本key, rank, doc, base)
    deadline = 0.0
    try:
        futs = {pool.submit(one, b): b for b in cands}
        pending = set(futs)
        while pending:
            if best is None:
                wait = 4.6
            else:
                wait = max(0.0, deadline - time.time())
                if wait <= 0:
                    break
            done, pending = cf.wait(pending, timeout=wait,
                                    return_when=cf.FIRST_COMPLETED)
            if not done:
                if best is None:
                    errs.append("全部更新源都超时")
                break
            for fut in done:
                base = futs[fut]
                try:
                    doc, ok_base = fut.result()
                except Exception as exc:  # noqa: BLE001
                    msg = f"{type(exc).__name__}: {exc}"
                    errs.append(f"{base} {msg}")
                    if on_try:
                        on_try(base, msg)
                    continue
                k = ver_key(doc.get("version", "0"))
                r = rank.get(ok_base, 99)
                if on_try:
                    on_try(ok_base, "")
                if best is None:
                    best = (k, r, doc, ok_base)
                    pref_wait = bool(pref_base) and any(futs[f] == pref_base for f in pending)
                    if k > local_k and not pref_wait:
                        pending = set()
                        break
                    deadline = time.time() + (3.6 if pref_wait else 1.2)
                elif (k, -r) > (best[0], -best[1]):
                    best = (k, r, doc, ok_base)
    finally:
        pool.shutdown(wait=False, cancel_futures=True)

    if best is not None:
        return best[2], best[3], ""
    if skipped:
        errs.append(f"{len(skipped)} 个源是占位地址")
    return None, "", "；".join(errs[-3:]) or "没有可用的更新源"


# ---------------------------------------------------------------- 本地状态

def _sha(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def load_installed() -> dict:
    try:
        return json.loads(INSTALLED.read_text("utf-8"))
    except Exception:  # noqa: BLE001
        return {}


def save_installed(doc: dict) -> None:
    STATE.mkdir(parents=True, exist_ok=True)
    INSTALLED.write_text(json.dumps(doc, ensure_ascii=False), "utf-8")


def plan(manifest: dict) -> dict:
    """算出本地还差哪些文件、该下哪个包。"""
    files = manifest.get("files") or {}
    need = []
    for rel, meta in files.items():
        if not _allowed(rel):
            continue
        local = EXE_DIR / rel
        if not local.is_file() or local.stat().st_size != meta.get("size") \
                or _sha(local) != meta.get("sha256"):
            need.append(rel)
    want = set(need)
    pkgs = manifest.get("packages") or []
    chosen = []
    delta = next((p for p in pkgs if p.get("kind") == "delta"), None)
    full = next((p for p in pkgs if p.get("kind") == "full"), None)
    exe_pkg = next((p for p in pkgs if p.get("kind") == "exe"), None)

    if delta and want and want <= set(delta.get("paths") or []):
        chosen.append(delta)                     # 只差这几个文件，增量包就够
    elif full:
        chosen.append(full)                      # 跨版本 / 本地被改过，走全量代码包
    if exe_pkg and any(p == EXE_NAME for p in want):
        chosen.append(exe_pkg)
    return {"need": sorted(need), "packages": chosen,
            "up_to_date": not need, "size": sum(p.get("size", 0) for p in chosen)}


# ---------------------------------------------------------------- 执行

PROGRESS = {"phase": "idle", "pct": 0, "text": "", "error": "", "version": ""}
_LOCK = threading.Lock()


def _set(**kw) -> None:
    with _LOCK:
        PROGRESS.update(kw)


def progress() -> dict:
    with _LOCK:
        return dict(PROGRESS)


def _extract(zpath: Path, stage: Path) -> list:
    """解压到 stage，顺手把越界路径挡掉。返回解出来的相对路径列表。"""
    got = []
    with zipfile.ZipFile(zpath) as z:
        for info in z.infolist():
            if info.is_dir():
                continue
            rel = info.filename.replace("\\", "/")
            if not _allowed(rel):
                raise RuntimeError(f"包里有个不该出现的路径：{rel}")
            dest = stage / rel
            dest.parent.mkdir(parents=True, exist_ok=True)
            with z.open(info) as src, dest.open("wb") as out:
                shutil.copyfileobj(src, out)
            got.append(rel)
    return got


def _backup(rels: list, old_ver: str) -> Path:
    root = BACKUP_DIR / (old_ver or "unknown")
    for rel in rels:
        src = EXE_DIR / rel
        if not src.is_file():
            continue
        dst = root / rel
        dst.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(src, dst)
    return root


def _apply_exe(staged: Path) -> None:
    """运行中的 exe 不能覆盖，但可以改名，再写新的进来。"""
    target = EXE_DIR / EXE_NAME
    old = EXE_DIR / (EXE_NAME + ".old")
    try:
        if old.exists():
            old.unlink()
    except OSError:
        pass
    os.replace(target, old)          # 旧的一定先让位
    try:
        shutil.copy2(staged, target)
    except Exception:
        os.replace(old, target)      # 写失败就还原，别把程序弄没了
        raise


def restart_later(seconds: int = 3) -> None:
    """退出后由一个小 vbs 把程序重新拉起来（不弹黑框）。"""
    exe = EXE_DIR / EXE_NAME
    vbs = Path(os.environ.get("TEMP", ".")) / "dfy-restart.vbs"
    body = (
        'WScript.Sleep %d\n'
        'CreateObject("WScript.Shell").Run """%s""", 1, False\n'
        'CreateObject("Scripting.FileSystemObject").DeleteFile WScript.ScriptFullName\n'
    ) % (int(seconds) * 1000, exe)
    vbs.write_text(body, "utf-16")     # WSH 认带 BOM 的 UTF-16，中文路径不会乱
    subprocess.Popen(["wscript.exe", str(vbs)], close_fds=True,
                     creationflags=0x00000008)   # DETACHED_PROCESS


def prepare_import(zpath, cached: dict | None = None) -> tuple:
    """看拖进来的 zip 能不能用来更新，返回 (清单, {包名: 本地 zip}, 错误说明)。

    认两种东西：
    1) 整包（make_update.py --bundle 出的 dfy-update-x.y.z.zip，里面有 update.json）
       —— 自己带清单，验签通过就按里面的包装；
    2) 单个补丁包（core-*.zip / corefull-*.zip）—— 没有清单，就拿面板上已验签的
       清单去对 sha256，对得上才认，免得随便一个 zip 都被当补丁。
    """
    zpath = Path(zpath)
    if not zpath.is_file():
        return None, {}, "文件不见了"
    try:
        z = zipfile.ZipFile(zpath)
    except Exception:  # noqa: BLE001
        return None, {}, "这不是有效的 zip（rar/7z 先解压，再压成 zip）"
    names = set(z.namelist())

    # 1) 整包：里面有 update.json
    if "update.json" in names:
        try:
            doc = json.loads(z.read("update.json").decode("utf-8"))
        except Exception as exc:  # noqa: BLE001
            return None, {}, f"包里的 update.json 读不出来：{exc}"
        bad = verify_manifest(doc)
        if bad:
            return None, {}, f"包里的清单{bad}"
        stage = UPDATE_DIR / "import" / (zpath.stem + "-pkgs")
        shutil.rmtree(stage, ignore_errors=True)
        stage.mkdir(parents=True, exist_ok=True)
        local = {}
        for pkg in doc.get("packages") or []:
            name = pkg.get("url") or pkg.get("id")
            hit = next((c for c in (name, "dist/" + str(name)) if c in names), None)
            if not hit:
                continue
            out = stage / str(name)
            with z.open(hit) as src, out.open("wb") as dst:
                shutil.copyfileobj(src, dst)
            local[str(name)] = str(out)
        if not local:
            return None, {}, "包里只有清单，没有补丁文件"
        return doc, local, ""

    # 2) 单个补丁包：跟已验签的清单对 sha256
    if not cached:
        return None, {}, "手边还没有可用的清单，先在面板点一次「检查更新」，再拖这个包进来"
    h = _sha(zpath)
    for pkg in cached.get("packages") or []:
        if pkg.get("sha256") == h:
            return cached, {str(pkg.get("url") or pkg.get("id")): str(zpath)}, ""
    return None, {}, "这个文件对不上任何官方补丁（版本不对，或者内容被改过）"


def run_update(manifest: dict, base: str, auto_restart: bool = False,
               local_files: dict | None = None) -> dict:
    """下载 → 校验 → 备份 → 覆盖。整个过程的状态在 PROGRESS 里。

    local_files: {包名: 本地 zip 路径}。给了就不下载，直接拿本地文件当包，
    但 sha256 照样要跟清单对上 —— 来源可以是网盘、QQ 群、U 盘，内容必须是官方的。
    """
    local_files = local_files or {}
    p = plan(manifest)
    if p["up_to_date"]:
        _set(phase="done", pct=100, text="已经是最新版", error="")
        return {"ok": True, "up_to_date": True}
    if not p["packages"]:
        _set(phase="error", error="清单里没有能用的包")
        return {"ok": False, "error": "清单里没有能用的包"}

    ver = manifest.get("version", "")
    old = local_version()
    work = UPDATE_DIR / ver

    # 本地导入时，清单里可能需要多个包，缺的那几个还是得联网拿
    missing = [pkg.get("url") or pkg.get("id") for pkg in p["packages"]
               if (pkg.get("url") or pkg.get("id")) not in local_files]
    if missing and not base:
        msg = f"还需要联网拿 {', '.join(missing)}；这个补丁包不完整，换 corefull 那种整包再试"
        _set(phase="error", error=msg)
        return {"ok": False, "error": msg}
    stage = work / "stage"
    if work.exists():
        shutil.rmtree(work, ignore_errors=True)
    stage.mkdir(parents=True, exist_ok=True)

    total = max(1, sum(int(pkg.get("size") or 0) for pkg in p["packages"]))
    done = 0
    try:
        _set(phase="download", pct=1, text=f"正在下载 v{ver}", version=ver, error="")
        for pkg in p["packages"]:
            name = pkg.get("url") or pkg.get("id")
            dest = work / name
            base_size = done

            def cb(got, size, _b=base_size, _n=name):
                pct = min(96, int((_b + got) / total * 92) + 2)
                _set(pct=pct, text=f"正在下载 {_n}（{got/1048576:.1f} MB）")

            given = local_files.get(name)
            if given:
                _set(text=f"正在导入 {name}（{Path(given).stat().st_size/1048576:.1f} MB）")
                shutil.copy2(given, dest)
            else:
                # 清单里带 url_full 就直接用那个绝对地址：Gitee 免费版单文件 50 MB，
                # 主程序包 60~70 MB 传不上去，只能从 R2 拿。其余包照旧跟着 base 走。
                download(pkg.get("url_full") or (base + name), dest, on_progress=cb)
            if _sha(dest) != pkg.get("sha256"):
                raise RuntimeError(f"{name} 校验对不上，已放弃（这个包不是官方的，或下坏了）")
            done += int(pkg.get("size") or 0)

        _set(phase="extract", pct=96, text="正在解包并校验文件")
        staged = []
        for pkg in p["packages"]:
            staged += _extract(work / (pkg.get("url") or pkg.get("id")), stage)

        need = [r for r in p["need"] if r != EXE_NAME]
        _set(phase="apply", pct=97, text="正在备份并覆盖")
        _backup(sorted(set(staged) | set(need)), old)

        for rel in staged:
            if rel == EXE_NAME:
                continue
            dst = EXE_DIR / rel
            dst.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(stage / rel, dst)

        for rel in manifest.get("removed") or []:
            if not _allowed(rel):
                continue
            victim = EXE_DIR / rel
            if victim.is_file():
                try:
                    victim.unlink()
                except OSError:
                    pass

        exe_needed = any(pkg.get("kind") == "exe" for pkg in p["packages"])
        if exe_needed:
            _set(pct=98, text="正在替换主程序")
            _apply_exe(stage / EXE_NAME)

        save_installed({"version": ver, "build": manifest.get("build", ""),
                        "files": manifest.get("files") or {},
                        "at": time.strftime("%Y-%m-%d %H:%M:%S"),
                        "prev": old})
        shutil.rmtree(work, ignore_errors=True)

        if auto_restart:
            restart_later()
        _set(phase="done", pct=100, text=f"已更新到 v{ver}", error="")
        return {"ok": True, "version": ver, "old": old, "restart": bool(auto_restart),
                "removed": len(manifest.get("removed") or [])}
    except Exception as exc:  # noqa: BLE001
        _set(phase="error", error=str(exc)[:300])
        try:
            shutil.rmtree(work, ignore_errors=True)
        except Exception:  # noqa: BLE001
            pass
        return {"ok": False, "error": str(exc)[:300]}


# ---------------------------------------------------------------- 回滚

def backups() -> list:
    if not BACKUP_DIR.is_dir():
        return []
    return sorted((d.name for d in BACKUP_DIR.iterdir() if d.is_dir()), reverse=True)


def rollback(label: str = "") -> dict:
    """把备份目录里的文件覆盖回去。label 空就取最近一份。"""
    got = backups()
    if not got:
        return {"ok": False, "error": "还没有备份可以回滚"}
    which = label or got[0]
    root = BACKUP_DIR / which
    if not root.is_dir():
        return {"ok": False, "error": f"备份 {which} 不在"}
    n = 0
    for src in root.rglob("*"):
        if not src.is_file():
            continue
        rel = src.relative_to(root).as_posix()
        if not _allowed(rel):
            continue
        dst = EXE_DIR / rel
        dst.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(src, dst)
        n += 1
    try:
        INSTALLED.unlink()
    except OSError:
        pass
    return {"ok": True, "restored": n, "from": which}


def cleanup() -> None:
    """启动时清掉上次换 exe 留下的 .old。"""
    try:
        old = EXE_DIR / (EXE_NAME + ".old")
        if old.exists():
            old.unlink()
    except OSError:
        pass


def discard_backups(keep: int = 3) -> None:
    """只留最近几份备份，别把磁盘撑满。"""
    for name in backups()[keep:]:
        shutil.rmtree(BACKUP_DIR / name, ignore_errors=True)


def check() -> dict:
    """面板调这个：查一次，返回远端信息 + 要不要更新。"""
    doc, base, err = fetch_manifest()
    if not doc:
        return {"ok": False, "error": err, "local": local_version(),
                "sources": sources()}
    remote = doc.get("version", "")
    newer = ver_key(remote) > ver_key(local_version())
    p = plan(doc) if newer else {"need": [], "packages": [], "up_to_date": True, "size": 0}
    exe_pkg = any(pkg.get("kind") == "exe" for pkg in (doc.get("packages") or []))
    return {
        "ok": True,
        "local": local_version(),
        "remote": remote,
        "build": doc.get("build", ""),
        "notes": doc.get("notes", ""),
        "published": doc.get("published", ""),
        "newer": newer,
        "size": p.get("size", 0),
        "files": len(p.get("need") or []),
        "need_exe": bool(exe_pkg and not p.get("up_to_date")),
        "base": base,
        "up_to_date": not newer or p.get("up_to_date", False),
        "_manifest": doc,
    }


if __name__ == "__main__":
    # 手工排错用：python updater.py check
    if len(sys.argv) > 1 and sys.argv[1] == "check":
        r = check()
        r.pop("_manifest", None)
        print(json.dumps(r, ensure_ascii=False, indent=1))
