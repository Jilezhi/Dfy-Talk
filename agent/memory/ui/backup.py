"""打包 / 恢复：把她记得的一切（记忆、人格、聊天、表情、设置）装进一个 zip。

空白版把所有运行数据放在 agent/data：
  memory.db、diary、chat、history、album、stickers、state、backups……
代码、模型、人设文件不混在数据里。

包里默认放**全部设置**（`.env` 里那 40 多项，含 API key 与密码），
这样换台电脑不用再一个个重填；不想要密钥可以在面板上把「连密钥一起打包」取消。

不打包的只有这几类：
  · 浏览器登录态（browser_profile / msedge_profile / doubao_profile，几个 G，且迁移没意义）
  · **面板自己的代码**（memory/ui：app.py、index.html 等）—— 程序安装包里自带，
    打进包里一旦从旧包恢复，会把新版程序的面板代码覆盖成旧版
  · 日志、旧备份（*.bak*）、坏掉的页面（*.broken-*）、试听缓存、NapCat 本体、
    构建产物、SQLite 的 -wal/-shm 临时文件
"""

from __future__ import annotations

import json
import shutil
import sqlite3
import sys
import tempfile
import zipfile
from datetime import datetime
from pathlib import Path

PACKAGE_PREFIX = "大肥鱼 Talk记忆"
MANIFEST_NAME = "manifest.json"
FORMAT_VERSION = 3
SETTINGS_NAME = "settings/env.txt"

AGENT_FILES = ["SOUL.md", "USER.md"]

# 这些目录里的东西要么是凭据，要么几个 G，不在打包范围。
# 注意：logs 不放这里 —— 那个目录混着她的内容（想明白的事 insights.md、周报 weekly/、
# 说说 qzone.md、人格变更记录），真正的运行日志靠下面的 .log 后缀规则挡。
DATA_SKIP_DIRS = {"backups", "__pycache__", ".venv", "dist", "build",
                  "node_modules", ".git", "image_cache", "voice_preview",
                  "browser_profile", "msedge_profile", "doubao_profile"}
DATA_SKIP_FILES = {"MANIFEST.json", "memory.db-wal", "memory.db-shm",
                   "modelscope.log", "gpu_status.json",
                   # 首次配置标记（自启值、NapCat 任务都写在它之前的流程里）：
                   # 跟着包走会让新机器以为「已经配置过」，自启和开机任务都不建。
                   "setup_done.flag",
                   # 安装器勾的附加能力（豆包绘图开关）：属于这台机器的安装选择，
                   # 不该被别人的包覆盖。
                   "install.json"}
# 带密钥打包时才收的（里面是密钥清单 / 人格页密码哈希）
KEYED_FILES = {"deepseek_keys.json", "edit_lock.json"}
# ui 是面板代码，跟着程序走，不进包（旧包恢复会把新代码覆盖成旧的）
MEMORY_SKIP_DIRS = {"backups", "__pycache__", ".venv", "dist", "build",
                    "node_modules", ".git", "diary", "users", "ui"}
MEMORY_SKIP_FILES = {"MANIFEST.json"}

# 文件名里带这些的一律不打包：
#   .bak / .bak-20261117 / .bak_旧版 / .bak.json   → 旧备份
#   .broken-1516                                     → 坏掉的页面
#   .wal / .shm                                      → SQLite 临时文件
#   结尾 .log / .out                                 → 日志（data 根下也有，不光 logs/ 目录里）
_SKIP_NAME_PARTS = (".bak", ".broken-", ".wal", ".shm")
_SKIP_NAME_SUFFIXES = (".log", ".out")


def skip_file_name(name: str) -> bool:
    """这个文件名算不算垃圾（旧备份 / 坏页面 / 日志 / SQLite 临时文件）。"""
    low = (name or "").lower()
    if any(part in low for part in _SKIP_NAME_PARTS):
        return True
    return low.endswith(_SKIP_NAME_SUFFIXES)

# 名字里带这些词的一律当密钥，不写进包
SECRET_KEYS = {"DEEPSEEK_API_KEY", "VISION_API_KEY", "CLOUD_LXX_WTW", "CLOUD_API_KEY",
               "DEEPSEEK_CLOUD_API_KEY", "MS_TOKEN", "NAPCAT_QUICK_PASSWORD",
               "DRAW_EUEZQCA", "OPENAI_API_KEY", "ANTHROPIC_API_KEY"}
_SECRET_WORDS = ("API_KEY", "APIKEY", "TOKEN", "SECRET", "PASSWORD", "PASSWD",
                 "COOKIE", "SESSION", "_KEY")


# ------------------------------------------------------------------ 工具

def is_secret(name: str) -> bool:
    """这个配置项算不算密钥（算的话不打包）。"""
    n = (name or "").strip().upper()
    if not n:
        return False
    if n in SECRET_KEYS:
        return True
    return any(w in n for w in _SECRET_WORDS)


def env_path_of(agent: Path) -> Path:
    return Path(agent) / "qq-bridge" / ".env"


def read_env_pairs(path: Path) -> list[tuple[str, str]]:
    """把 .env 读成 [(键, 值)]，保持原顺序；注释和空行不要。"""
    if not Path(path).is_file():
        return []
    out: list[tuple[str, str]] = []
    for line in Path(path).read_text("utf-8", errors="ignore").splitlines():
        s = line.strip()
        if not s or s.startswith("#") or "=" not in s:
            continue
        k, v = s.split("=", 1)
        k = k.strip()
        if k:
            out.append((k, v.strip()))
    return out


def _merge_env(path: Path, pairs: list[tuple[str, str]], allow_secrets: bool = False) -> tuple[int, int]:
    """把设置写回 .env：已有的就地改，没有的追加。

    返回 (写了几项, 其中密钥几项)。allow_secrets=False 时密钥一律跳过，
    既不写入也不覆盖本机已有的。
    """
    path = Path(path)
    if not path.parent.is_dir():
        return 0, 0
    raw = path.read_bytes().decode("utf-8", errors="ignore") if path.exists() else ""
    nl = "\r\n" if "\r\n" in raw else "\n"
    lines = raw.replace("\r\n", "\n").split("\n") if raw else []

    index: dict[str, int] = {}
    for i, ln in enumerate(lines):
        s = ln.strip()
        if s and not s.startswith("#") and "=" in s:
            index.setdefault(s.split("=", 1)[0].strip(), i)

    applied = secret_applied = 0
    for k, v in pairs:
        k = (k or "").strip()
        if not k:
            continue
        secret = is_secret(k)
        if secret and not allow_secrets:
            continue
        row = f"{k}={v}"
        if k in index:
            if lines[index[k]] == row:
                continue
            lines[index[k]] = row
        else:
            lines.append(row)
            index[k] = len(lines) - 1
        applied += 1
        if secret:
            secret_applied += 1
    if not applied:
        return 0, 0
    text = nl.join(lines)
    if not text.endswith(nl):
        text += nl
    path.write_bytes(text.encode("utf-8"))
    return applied, secret_applied


def _db_count(db: Path) -> int:
    if not db.exists():
        return 0
    try:
        conn = sqlite3.connect(f"file:{db}?mode=ro", uri=True)
        try:
            return int(conn.execute("SELECT COUNT(*) FROM memories").fetchone()[0])
        finally:
            conn.close()
    except Exception:  # noqa: BLE001
        return 0


def _iter_data(data: Path, with_keys: bool = False):
    if not data.is_dir():
        return
    for p in data.rglob("*"):
        if not p.is_file():
            continue
        rel = p.relative_to(data)
        parts = rel.parts
        if any(part in DATA_SKIP_DIRS for part in parts[:-1]):
            continue
        if p.name in DATA_SKIP_FILES or skip_file_name(p.name):
            continue
        if p.name in KEYED_FILES and not with_keys:
            continue
        yield p, rel


def _iter_memory(mem: Path, with_models: bool):
    if not mem.is_dir():
        return
    for p in mem.rglob("*"):
        if not p.is_file():
            continue
        parts = p.relative_to(mem).parts
        if parts[:2] == ("vector", "models"):
            if with_models:
                yield p
            continue
        if parts[0] == "vector":
            continue
        if any(part in MEMORY_SKIP_DIRS for part in parts[:-1]):
            continue
        if p.name in MEMORY_SKIP_FILES or skip_file_name(p.name):
            continue
        yield p


def _safe_members(zf: zipfile.ZipFile, allow_keys: bool = False):
    for info in zf.infolist():
        name = info.filename.replace("\\", "/")
        if name.startswith("/") or ".." in Path(name).parts:
            continue
        low = name.lower()
        # 老包（2.1.41 之前）里带着面板代码，恢复时一律丢掉：
        # 程序安装包里已经有新版 app.py / index.html，不能拿旧的盖上去
        if low.startswith("memory/ui/"):
            continue
        # 没说要密钥的包，恢复时也不落地凭据
        if not allow_keys:
            if low.endswith("qq-bridge/.env") or low.endswith("state/deepseek_keys.json"):
                continue
        else:
            # .env 永远不直接覆盖，设置走 settings/env.txt 合并
            if low.endswith("qq-bridge/.env"):
                continue
        yield info


def _copytree(src: Path, dst: Path) -> int:
    n = 0
    if not src.is_dir():
        return 0
    for p in src.rglob("*"):
        if not p.is_file():
            continue
        target = dst / p.relative_to(src)
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(p, target)
        n += 1
    return n


# ------------------------------------------------------------------ 打包

def export_package(agent: Path, target_dir: Path, with_models: bool = False,
                   with_settings: bool = True, with_keys: bool = True) -> dict:
    agent = Path(agent)
    data = agent / "data"
    mem = agent / "memory"
    db = data / "memory.db"
    env = env_path_of(agent)

    target_dir = Path(target_dir)
    target_dir.mkdir(parents=True, exist_ok=True)
    stamp = datetime.now().strftime("%Y%m%d-%H%M")
    out = target_dir / f"{PACKAGE_PREFIX}-{stamp}.zip"
    if out.exists():
        out = target_dir / f"{PACKAGE_PREFIX}-{stamp}-{datetime.now():%S}.zip"

    files: list[str] = []
    all_pairs = read_env_pairs(env)
    secrets = [k for k, _ in all_pairs if is_secret(k)]
    if with_settings:
        # 连密钥一起带，换电脑就不用重填；不带就只留普通设置
        settings = all_pairs if with_keys else [(k, v) for k, v in all_pairs if not is_secret(k)]
    else:
        settings = []

    with zipfile.ZipFile(out, "w", zipfile.ZIP_DEFLATED, compresslevel=6) as zf:
        for name in AGENT_FILES:
            p = agent / name
            if p.is_file():
                zf.write(p, f"agent/{name}")
                files.append(f"agent/{name}")

        for p, rel in _iter_data(data, with_keys=with_keys):
            arc = f"data/{rel.as_posix()}"
            zf.write(p, arc)
            files.append(arc)

        for p in _iter_memory(mem, with_models):
            rel = p.relative_to(mem)
            arc = f"memory/{rel.as_posix()}"
            zf.write(p, arc)
            files.append(arc)

        if settings:
            head = ("# 大肥鱼 Talk · 设置备份（含 API key，别外传）" if with_keys
                    else "# 大肥鱼 Talk · 设置备份（密钥已剔除）")
            body = [
                head,
                f"# 生成于 {datetime.now():%Y-%m-%d %H:%M}",
                "# 覆盖模型、语音、阈值、QQ 号等人格之外的全部设置。",
                "",
            ]
            body += [f"{k}={v}" for k, v in settings]
            zf.writestr(SETTINGS_NAME, "\n".join(body) + "\n")
            files.append(SETTINGS_NAME)

        manifest = {
            "name": "xiaofeiyu",
            "format": FORMAT_VERSION,
            "exported_at": datetime.now().astimezone().isoformat(timespec="seconds"),
            "source": sys.platform,
            "memories": _db_count(db),
            "with_models": bool(with_models),
            "with_settings": bool(settings),
            "with_keys": bool(with_keys and with_settings),
            "settings": len(settings),
            "secrets": len(secrets) if (with_settings and with_keys) else 0,
            "secrets_skipped": 0 if (with_settings and with_keys) else len(secrets),
            "files": len(files),
        }
        zf.writestr(MANIFEST_NAME, json.dumps(manifest, ensure_ascii=False, indent=2))

    return {
        "path": str(out),
        "size_mb": round(out.stat().st_size / 1024 / 1024, 2),
        "files": len(files),
        "memories": manifest["memories"],
        "settings": manifest["settings"],
        "secrets": manifest["secrets"],
        "secrets_skipped": manifest["secrets_skipped"],
        "with_keys": manifest["with_keys"],
    }


# ------------------------------------------------------------------ 恢复

def _pre_restore_copy(agent: Path) -> Path | None:
    """动别人记忆前，先把现在的存一份，后悔了能退。"""
    agent = Path(agent)
    data = agent / "data"
    db = data / "memory.db"
    env = env_path_of(agent)
    souls = [agent / n for n in AGENT_FILES if (agent / n).exists()]
    if not db.exists() and not souls and not env.exists():
        return None
    dest = data / "backups" / f"pre-restore-{datetime.now():%Y%m%d-%H%M%S}"
    dest.mkdir(parents=True, exist_ok=True)
    for p in souls:
        shutil.copy2(p, dest / p.name)
    for name in ("agent_profile.json", "public_profile.json",
                 "deepseek_keys.json", "edit_lock.json"):
        profile = data / "state" / name
        if profile.exists():
            (dest / "state").mkdir(exist_ok=True)
            shutil.copy2(profile, dest / "state" / name)
    if db.exists():
        shutil.copy2(db, dest / "memory.db")
    if env.exists():
        shutil.copy2(env, dest / "env.bak")
    return dest


def restore_package(zip_path: Path, agent: Path) -> dict:
    zip_path = Path(zip_path)
    agent = Path(agent)
    if not zip_path.is_file():
        raise FileNotFoundError(f"找不到备份文件：{zip_path}")

    with zipfile.ZipFile(zip_path) as zf:
        try:
            manifest = json.loads(zf.read(MANIFEST_NAME).decode("utf-8"))
        except KeyError:
            raise ValueError("这不是大肥鱼 Talk的记忆包（缺少 manifest.json）") from None
        if manifest.get("name") != "xiaofeiyu":
            raise ValueError("这个包不是大肥鱼 Talk的记忆包")

        # 包里带了密钥，恢复时也把密钥一起还原（并覆盖本机那几把）
        keyed = bool(manifest.get("with_keys"))
        safety = _pre_restore_copy(agent)
        n_settings = n_keys = 0
        tmp = Path(tempfile.mkdtemp(prefix="xfy-restore-"))
        try:
            zf.extractall(tmp, members=_safe_members(zf, allow_keys=keyed))
            n_agent = _copytree(tmp / "agent", agent) if (tmp / "agent").is_dir() else 0
            n_data = _copytree(tmp / "data", agent / "data") if (tmp / "data").is_dir() else 0
            n_mem = _copytree(tmp / "memory", agent / "memory") if (tmp / "memory").is_dir() else 0
            env_dump = tmp / "settings" / "env.txt"
            if env_dump.is_file():
                n_settings, n_keys = _merge_env(env_path_of(agent), read_env_pairs(env_dump),
                                                allow_secrets=keyed)
        finally:
            shutil.rmtree(tmp, ignore_errors=True)

    return {
        "memories": manifest.get("memories", 0),
        "exported_at": manifest.get("exported_at", ""),
        "agent_files": n_agent,
        "data_files": n_data,
        "memory_files": n_mem,
        "settings": n_settings,
        "keys": n_keys,
        "has_settings": bool(manifest.get("with_settings") or manifest.get("settings")),
        "has_keys": keyed,
        "safety_copy": str(safety) if safety else "",
    }


def models_size_mb(agent: Path) -> float:
    """记忆检索模型（memory/vector/models）现在的体积，给面板报准数。

    以前面板写死「+91MB」，那是只有一个 bge-small 时的老数字；
    后来加了 bge-reranker，实际 600 多 MB，勾之前得让人知道要等多久。
    """
    root = Path(agent) / "memory" / "vector" / "models"
    total = 0
    if root.is_dir():
        for p in root.rglob("*"):
            try:
                if p.is_file():
                    total += p.stat().st_size
            except OSError:
                continue
    return round(total / 1024 / 1024, 1)


def find_packages(dirs: list[Path]) -> list[Path]:
    found: list[Path] = []
    for d in dirs:
        try:
            if not d or not d.is_dir():
                continue
            found.extend(p for p in d.glob(f"{PACKAGE_PREFIX}-*.zip") if p.is_file())
        except OSError:
            continue
    return sorted(set(found), key=lambda p: p.stat().st_mtime, reverse=True)


def auto_restore_if_empty(agent: Path, extra_dirs: list[Path] | None = None) -> str:
    """新机器第一次启动：本地没记忆，但旁边有包，就自动接上。"""
    agent = Path(agent)
    db = agent / "data" / "memory.db"
    if _db_count(db) > 0:
        return ""

    dirs: list[Path] = []
    if getattr(sys, "frozen", False):
        dirs.append(Path(sys.executable).resolve().parent)
    dirs.append(agent)
    dirs.append(agent.parent)
    dirs.extend(extra_dirs or [])

    for pkg in find_packages(dirs):
        try:
            info = restore_package(pkg, agent)
            return f"已从 {pkg.name} 恢复 {info['memories']} 条记忆"
        except Exception as exc:  # noqa: BLE001
            print(f"[restore] {pkg} 失败: {exc}", file=sys.stderr)
    return ""
