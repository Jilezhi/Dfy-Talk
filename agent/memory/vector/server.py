"""大肥鱼 Talk · 本地语义记忆库 (MCP server)

设计原则：
  1. 原文是本体，向量只是索引 —— 换模型可以重建索引，原文永远不丢。
  2. 宁可不记得，也不要记错 —— 置信度低于阈值时明确返回 confident=false。
  3. 写入即去重 —— 精确重复直接拒绝，高度相似标记待审计。
  4. 数据自包含 —— agent/data 可整体迁移到另一台机器。

启动：<本目录>/.venv/Scripts/python.exe <本目录>/server.py
环境变量：
  MEMORY_DB         自定义数据库路径（默认 agent/data/memory.db）
  MEMORY_MODEL      指定嵌入模型（默认 BAAI/bge-small-zh-v1.5）
  MEMORY_THRESHOLD  置信阈值（默认 0.40）
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import sqlite3
import sys
import threading
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path

os.environ.setdefault("HF_ENDPOINT", "https://hf-mirror.com")
os.environ.setdefault("HF_HUB_DISABLE_SYMLINKS_WARNING", "1")

import numpy as np  # noqa: E402
from fastembed import TextEmbedding  # noqa: E402
from mcp.server.fastmcp import FastMCP  # noqa: E402

SCHEMA_VERSION = "4"

BASE_DIR = Path(__file__).resolve().parent


def _resolve_db_path() -> Path:
    data_dir = os.environ.get("AGENT_DATA_DIR")
    if data_dir:
        return Path(data_dir) / "memory.db"
    env = os.environ.get("MEMORY_DB")
    if env:
        p = Path(env)
        # 旧桌面壳把路径写死成 memory/vector/memory.db；空白版统一到 agent/data。
        if (p.name == "memory.db" and p.parent.name == "vector"
                and p.parent.parent.name == "memory"):
            return p.parent.parent.parent / "data" / "memory.db"
        return p
    return BASE_DIR.parent.parent / "data" / "memory.db"


DB_PATH = _resolve_db_path()
DB_PATH.parent.mkdir(parents=True, exist_ok=True)
MODEL_DIR = Path(os.environ.get("MEMORY_MODEL_DIR") or (BASE_DIR / "models"))

MODEL_CANDIDATES = [
    os.environ.get("MEMORY_MODEL") or "BAAI/bge-small-zh-v1.5",
    "sentence-transformers/all-MiniLM-L6-v2",
]
MODEL_CANDIDATES = [m for m in MODEL_CANDIDATES if m]

CONFIDENT_THRESHOLD = float(os.environ.get("MEMORY_THRESHOLD") or 0.40)
NEAR_DUP_THRESHOLD = 0.95   # 高于此值视为重复，拒绝写入
RELATED_THRESHOLD = 0.85    # 高于此值写入但打上「待审计」标记

_model: TextEmbedding | None = None
_model_name: str = ""


# ---------------------------------------------------------------- 模型

def get_model() -> TextEmbedding:
    global _model, _model_name
    if _model is not None:
        return _model
    errors = []
    MODEL_DIR.mkdir(parents=True, exist_ok=True)
    for name in MODEL_CANDIDATES:
        try:
            _model = TextEmbedding(model_name=name, cache_dir=str(MODEL_DIR))
            _model_name = name
            return _model
        except Exception as exc:  # noqa: BLE001
            errors.append(f"{name}: {exc}")
    raise RuntimeError("no embedding model could be loaded:\n" + "\n".join(errors))


def encode_documents(texts: list[str]) -> np.ndarray:
    return _normalize(np.asarray(list(get_model().embed(texts)), dtype=np.float32))


def encode_query(text: str) -> np.ndarray:
    model = get_model()
    try:
        vec = np.asarray(list(model.query_embed([text])), dtype=np.float32)
    except Exception:
        vec = np.asarray(list(model.embed([text])), dtype=np.float32)
    return _normalize(vec)


def _normalize(matrix: np.ndarray) -> np.ndarray:
    matrix = np.atleast_2d(matrix)
    norms = np.linalg.norm(matrix, axis=1, keepdims=True)
    norms[norms == 0] = 1.0
    return matrix / norms


# ---------------------------------------------------------------- 存储

def _now() -> str:
    return datetime.now(timezone.utc).astimezone().isoformat(timespec="seconds")


def _person_aliases(raw: str) -> list[str]:
    return [x.strip() for x in str(raw or "").split(",") if x.strip()]


def person_upsert(qq: int | str, name: str = "", relation: str = "",
                  trust: int = 1, alias: str = "", note: str = "",
                  authoritative: bool = False, data: dict | None = None) -> int:
    """按 QQ 建/更新一个人。群名片只当别名，私聊名字才当正名。"""
    q = str(qq or "").strip()
    if not q:
        return 0
    now = _now()
    name = (name or "").strip()[:40]
    relation = (relation or "").strip()[:40]
    alias = (alias or "").strip()[:40]
    with connection() as conn:
        row = conn.execute(
            "SELECT id, name, relation, trust, aliases, note, data FROM people WHERE qq = ?",
            (q,),
        ).fetchone()
        if not row:
            aliases = [x for x in (name, alias) if x]
            payload = dict(data or {})
            cur = conn.execute(
                "INSERT INTO people (qq, name, relation, trust, aliases, note,"
                " first_seen, last_seen, data) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (q, name or alias or f"朋友{q[-4:]}", relation or "朋友", int(trust),
                 ",".join(dict.fromkeys(aliases)), note, now, now,
                 json.dumps(payload, ensure_ascii=False)),
            )
            return int(cur.lastrowid)
        pid, old_name, old_rel, old_trust, aliases_raw, old_note, data_raw = row
        aliases = _person_aliases(aliases_raw)
        for item in (name, alias):
            if item and item != old_name and item not in aliases:
                aliases.append(item)
        new_name = old_name
        if name and (authoritative or not old_name):
            new_name = name
        new_rel = old_rel
        if relation and (authoritative or not old_rel):
            new_rel = relation
        try:
            payload = json.loads(data_raw or "{}")
            if not isinstance(payload, dict):
                payload = {}
        except Exception:
            payload = {}
        if data:
            payload.update(data)
        conn.execute(
            "UPDATE people SET name=?, relation=?, trust=?, aliases=?, note=?,"
            " last_seen=?, data=? WHERE id=?",
            (new_name or f"朋友{q[-4:]}", new_rel or "朋友",
             min(int(old_trust if old_trust is not None else trust), int(trust)),
             ",".join(aliases[:20]),
             (note or old_note or "")[:200], now,
             json.dumps(payload, ensure_ascii=False), pid),
        )
        return int(pid)


def person_for_qq(qq: int | str) -> dict | None:
    with connection() as conn:
        row = conn.execute(
            "SELECT id, qq, name, relation, trust, aliases, note, first_seen, last_seen, data "
            "FROM people WHERE qq = ?", (str(qq),)
        ).fetchone()
    if not row:
        return None
    return {
        "id": row[0], "qq": row[1], "name": row[2], "relation": row[3],
        "trust": row[4], "aliases": _person_aliases(row[5]), "note": row[6],
        "first_seen": row[7], "last_seen": row[8],
        "data": json.loads(row[9] or "{}") if row[9] else {},
    }


REL_MAX = 100.0          # 亲近度/熟悉度按百分制封顶
REL_DECAY_FROM = 130.0   # 越往上加得越慢：到 100 时只剩 23% 的速度


def _rel_read(value, default: float) -> float:
    """读出关系值。老数据是 0~1，乘 100 换成百分制，别让老号一进来就是 1 分。"""
    try:
        v = float(value)
    except (TypeError, ValueError):
        return float(default)
    if v <= 1.0:
        v *= 100.0
    return max(0.0, min(REL_MAX, v))


def _rel_gain(cur: float, delta: float) -> float:
    """实际加到多少：越亲近越难加（边际递减），但不会停在半路。"""
    if delta <= 0:
        return delta
    damp = max(0.15, 1.0 - cur / REL_DECAY_FROM)
    return delta * damp


def person_relationship_update(qq: int | str, familiarity_delta: float = 0.03,
                               closeness_delta: float = 0.0,
                               impression: str | None = None,
                               tags: list[str] | str | None = None,
                               care: bool | None = None) -> dict:
    """更新关系层的软指标，只影响语气，不影响检索权限。

    百分制（0~100），老数据自动换算。涨得比原来慢、越近越慢：
    天天聊也要好几个月才满，急着刷分反而刷不上去。
    """
    q = str(qq or "").strip()
    if not q:
        return {}
    if person_for_qq(q) is None:
        person_upsert(q, trust=1)
    with connection() as conn:
        row = conn.execute("SELECT data FROM people WHERE qq=?", (q,)).fetchone()
        if not row:
            return {}
        try:
            data = json.loads(row[0] or "{}")
            if not isinstance(data, dict):
                data = {}
        except Exception:  # noqa: BLE001
            data = {}
        closeness = _rel_read(data.get("closeness"), 30.0)
        familiarity = _rel_read(data.get("familiarity"), 0.0)
        closeness = max(0.0, min(REL_MAX, closeness + _rel_gain(closeness, float(closeness_delta))))
        familiarity = max(0.0, min(REL_MAX,
                                    familiarity + _rel_gain(familiarity, float(familiarity_delta))))
        data["closeness"] = round(closeness, 2)
        data["familiarity"] = round(familiarity, 2)
        data["rel_scale"] = 100
        data["last_interaction"] = _now()
        if impression is not None:
            data["impression"] = str(impression).strip()[:200]
        if tags is not None:
            if isinstance(tags, str):
                tags = [x.strip() for x in tags.split(",") if x.strip()]
            data["tags"] = list(dict.fromkeys([str(x).strip() for x in tags if str(x).strip()]))[:20]
        if care is not None:
            data["care"] = bool(care)
        conn.execute(
            "UPDATE people SET last_seen=?, data=? WHERE qq=?",
            (_now(), json.dumps(data, ensure_ascii=False), q),
        )
    return data


def person_list() -> list[dict]:
    with connection() as conn:
        rows = conn.execute(
            "SELECT p.id, p.qq, p.name, p.relation, p.trust, p.aliases, p.note,"
            " p.first_seen, p.last_seen, p.data,"
            " (SELECT COUNT(*) FROM memories m WHERE m.person_id=p.id) AS facts,"
            " (SELECT COUNT(*) FROM episodes e WHERE e.person_id=p.id) AS episodes"
            " FROM people p ORDER BY p.trust ASC, p.last_seen DESC"
        ).fetchall()
    return [{
        "id": r[0], "qq": r[1], "name": r[2], "relation": r[3], "trust": r[4],
        "aliases": _person_aliases(r[5]), "note": r[6],
        "first_seen": r[7], "last_seen": r[8],
        "data": json.loads(r[9] or "{}") if r[9] else {},
        "facts": r[10], "episodes": r[11],
    } for r in rows]


def person_detail(person_id: int) -> dict | None:
    with connection() as conn:
        p = conn.execute(
            "SELECT id, qq, name, relation, trust, aliases, note, first_seen, last_seen, data "
            "FROM people WHERE id=?", (int(person_id),)
        ).fetchone()
        if not p:
            return None
        facts = conn.execute(
            "SELECT id, ts, last_seen, text, tags, source, importance, kind, scope, scope_id"
            " FROM memories WHERE person_id=? AND COALESCE(status,'active')='active'"
            " ORDER BY COALESCE(last_seen, ts) DESC LIMIT 100", (int(person_id),)
        ).fetchall()
        episodes = conn.execute(
            "SELECT id, ts, text, source, scope, scope_id FROM episodes"
            " WHERE person_id=? ORDER BY ts DESC LIMIT 30", (int(person_id),)
        ).fetchall()
    return {
        "person": {
            "id": p[0], "qq": p[1], "name": p[2], "relation": p[3], "trust": p[4],
            "aliases": _person_aliases(p[5]), "note": p[6],
            "first_seen": p[7], "last_seen": p[8],
            "data": json.loads(p[9] or "{}") if p[9] else {},
        },
        "facts": [{
            "id": r[0], "ts": r[1], "last_seen": r[2], "text": r[3],
            "tags": r[4], "source": r[5], "importance": r[6],
            "kind": r[7], "scope": r[8], "scope_id": r[9],
        } for r in facts],
        "episodes": [{
            "id": r[0], "ts": r[1], "text": r[2], "source": r[3],
            "scope": r[4], "scope_id": r[5],
        } for r in episodes],
    }


def monologue_add(text: str, kind: str = "碎碎念", mood: str = "",
                  person_id: int | None = None, source: str = "自言自语") -> dict:
    """记一条心里话。它不进事实召回，只给主人在面板里看。"""
    text = (text or "").strip()
    if len(text) < 2:
        return {"ok": False, "error": "太短"}
    if len(text) > 800:
        text = text[:800]
    with connection() as conn:
        cur = conn.execute(
            "INSERT INTO monologues (ts, text, kind, mood, person_id, source)"
            " VALUES (?, ?, ?, ?, ?, ?)",
            (_now(), text, (kind or "碎碎念").strip(), (mood or "").strip(),
             int(person_id) if person_id else None, (source or "").strip()),
        )
        return {"ok": True, "id": cur.lastrowid}


def monologue_list(limit: int = 200, person_id: int | None = None) -> list[dict]:
    limit = max(1, min(int(limit), 500))
    with connection() as conn:
        if person_id:
            rows = conn.execute(
                "SELECT id, ts, text, kind, mood, person_id, source FROM monologues"
                " WHERE person_id=? ORDER BY id DESC LIMIT ?",
                (int(person_id), limit),
            ).fetchall()
        else:
            rows = conn.execute(
                "SELECT id, ts, text, kind, mood, person_id, source FROM monologues"
                " ORDER BY id DESC LIMIT ?", (limit,)
            ).fetchall()
    return [{
        "id": r[0], "ts": r[1], "text": r[2], "kind": r[3], "mood": r[4],
        "person_id": r[5], "source": r[6],
    } for r in rows]


def monologue_delete(monologue_id: int) -> dict:
    with connection() as conn:
        conn.execute("DELETE FROM monologues WHERE id=?", (int(monologue_id),))
    return {"ok": True}


def _norm_hash(text: str) -> str:
    cleaned = re.sub(r"\s+", "", text).lower()
    return hashlib.sha1(cleaned.encode("utf-8")).hexdigest()


@contextmanager
def connection():
    conn = sqlite3.connect(DB_PATH)
    try:
        conn.execute("""
            CREATE TABLE IF NOT EXISTS memories (
                id        INTEGER PRIMARY KEY AUTOINCREMENT,
                ts        TEXT NOT NULL,
                text      TEXT NOT NULL,
                tags      TEXT NOT NULL DEFAULT '',
                source    TEXT NOT NULL DEFAULT '',
                norm_hash TEXT,
                embedding BLOB NOT NULL
            )
        """)
        cols = {r[1] for r in conn.execute("PRAGMA table_info(memories)").fetchall()}
        if "norm_hash" not in cols:
            conn.execute("ALTER TABLE memories ADD COLUMN norm_hash TEXT")
        # v3：重要度 / 时间锚 / 情绪 / 类别 / 状态
        for col, ddl in (
            ("importance", "ALTER TABLE memories ADD COLUMN importance REAL DEFAULT 0.5"),
            ("first_seen", "ALTER TABLE memories ADD COLUMN first_seen TEXT"),
            ("last_seen", "ALTER TABLE memories ADD COLUMN last_seen TEXT"),
            ("emotion", "ALTER TABLE memories ADD COLUMN emotion TEXT DEFAULT ''"),
            ("kind", "ALTER TABLE memories ADD COLUMN kind TEXT DEFAULT 'fact'"),
            ("status", "ALTER TABLE memories ADD COLUMN status TEXT DEFAULT 'active'"),
            ("person_id", "ALTER TABLE memories ADD COLUMN person_id INTEGER"),
            ("scope", "ALTER TABLE memories ADD COLUMN scope TEXT DEFAULT 'owner'"),
            ("scope_id", "ALTER TABLE memories ADD COLUMN scope_id TEXT DEFAULT ''"),
            ("confidence", "ALTER TABLE memories ADD COLUMN confidence REAL DEFAULT 0.7"),
        ):
            if col not in cols:
                conn.execute(ddl)
        conn.execute("UPDATE memories SET first_seen = ts WHERE first_seen IS NULL")
        conn.execute("UPDATE memories SET last_seen = ts WHERE last_seen IS NULL")
        conn.execute("UPDATE memories SET importance = 0.5 WHERE importance IS NULL")
        conn.execute("CREATE INDEX IF NOT EXISTS idx_status ON memories(status)")
        conn.execute("CREATE INDEX IF NOT EXISTS idx_ts ON memories(ts)")
        conn.execute("CREATE INDEX IF NOT EXISTS idx_hash ON memories(norm_hash)")
        conn.execute("CREATE TABLE IF NOT EXISTS meta (key TEXT PRIMARY KEY, value TEXT)")

        # v4：原文片段（聊天记录）也可以被检索
        conn.execute("""
            CREATE TABLE IF NOT EXISTS episodes (
                id        INTEGER PRIMARY KEY AUTOINCREMENT,
                ts        TEXT NOT NULL,
                text      TEXT NOT NULL,
                source    TEXT NOT NULL DEFAULT '',
                session   TEXT NOT NULL DEFAULT '',
                norm_hash TEXT,
                embedding BLOB NOT NULL
            )
        """)
        conn.execute("CREATE INDEX IF NOT EXISTS idx_ep_ts ON episodes(ts)")
        conn.execute("CREATE INDEX IF NOT EXISTS idx_ep_hash ON episodes(norm_hash)")

        # v5：所有聊天原文的一份底账（不参与向量召回，只备查、可审计）
        conn.execute("""
            CREATE TABLE IF NOT EXISTS messages (
                id         INTEGER PRIMARY KEY AUTOINCREMENT,
                ts         TEXT NOT NULL,
                scope      TEXT NOT NULL DEFAULT 'owner',
                scope_id   TEXT NOT NULL DEFAULT '',
                conv_uid   INTEGER,
                person_id  INTEGER,
                speaker    TEXT NOT NULL DEFAULT '',
                direction  TEXT NOT NULL DEFAULT 'in',
                text       TEXT NOT NULL,
                message_id TEXT,
                source     TEXT NOT NULL DEFAULT ''
            )
        """)
        conn.execute("CREATE INDEX IF NOT EXISTS idx_msg_scope ON messages(scope, scope_id, id)")
        conn.execute("CREATE INDEX IF NOT EXISTS idx_msg_ts ON messages(ts)")
        conn.execute(
            "CREATE UNIQUE INDEX IF NOT EXISTS idx_msg_mid "
            "ON messages(scope, scope_id, message_id, direction) "
            "WHERE message_id IS NOT NULL AND message_id != ''"
        )
        epi_cols = {r[1] for r in conn.execute("PRAGMA table_info(episodes)").fetchall()}
        for col, ddl in (
            ("person_id", "ALTER TABLE episodes ADD COLUMN person_id INTEGER"),
            ("scope", "ALTER TABLE episodes ADD COLUMN scope TEXT DEFAULT 'owner'"),
            ("scope_id", "ALTER TABLE episodes ADD COLUMN scope_id TEXT DEFAULT ''"),
        ):
            if col not in epi_cols:
                conn.execute(ddl)

        # v5：人物 / 关系记忆。一个 QQ 一个人，群名片和私聊名字都只是别名。
        conn.execute("""
            CREATE TABLE IF NOT EXISTS people (
                id        INTEGER PRIMARY KEY AUTOINCREMENT,
                qq        TEXT NOT NULL UNIQUE,
                name      TEXT NOT NULL DEFAULT '',
                relation  TEXT NOT NULL DEFAULT '',
                trust     INTEGER NOT NULL DEFAULT 1,
                aliases   TEXT NOT NULL DEFAULT '',
                note      TEXT NOT NULL DEFAULT '',
                first_seen TEXT,
                last_seen  TEXT,
                data      TEXT NOT NULL DEFAULT '{}'
            )
        """)
        conn.execute("CREATE INDEX IF NOT EXISTS idx_people_last ON people(last_seen)")

        # v5：自言自语（只给主人看，不进事实召回）
        conn.execute("""
            CREATE TABLE IF NOT EXISTS monologues (
                id        INTEGER PRIMARY KEY AUTOINCREMENT,
                ts        TEXT NOT NULL,
                text      TEXT NOT NULL,
                kind      TEXT NOT NULL DEFAULT '碎碎念',
                mood      TEXT NOT NULL DEFAULT '',
                person_id INTEGER,
                source    TEXT NOT NULL DEFAULT '自言自语'
            )
        """)
        conn.execute("CREATE INDEX IF NOT EXISTS idx_mono_ts ON monologues(ts)")
        # 中文按二字切片的全文索引
        conn.execute("CREATE VIRTUAL TABLE IF NOT EXISTS mem_fts USING fts5(seg, tokenize='unicode61')")
        conn.execute("CREATE VIRTUAL TABLE IF NOT EXISTS epi_fts USING fts5(seg, tokenize='unicode61')")
        # 实体：人、地方、事
        conn.execute("""
            CREATE TABLE IF NOT EXISTS entities (
                entity TEXT PRIMARY KEY,
                count INTEGER NOT NULL DEFAULT 0,
                last_seen TEXT
            )
        """)
        conn.execute("""
            CREATE TABLE IF NOT EXISTS memory_entities (
                memory_id INTEGER NOT NULL,
                entity TEXT NOT NULL,
                PRIMARY KEY (memory_id, entity)
            )
        """)
        conn.execute(
            "INSERT OR REPLACE INTO meta (key, value) VALUES ('schema_version', ?)",
            (SCHEMA_VERSION,),
        )
        # 全文索引升级后重建一次（原文不动）
        row = conn.execute("SELECT value FROM meta WHERE key='fts_version'").fetchone()
        if not row or row[0] != "4":
            try:
                conn.execute("DELETE FROM mem_fts")
                conn.execute("DELETE FROM epi_fts")
                for rid, text in conn.execute("SELECT id, text FROM memories").fetchall():
                    _fts_insert(conn, "mem_fts", rid, text)
                for rid, text in conn.execute("SELECT id, text FROM episodes").fetchall():
                    _fts_insert(conn, "epi_fts", rid, text)
                conn.execute(
                    "INSERT OR REPLACE INTO meta (key, value) VALUES ('fts_version', '4')")
            except Exception as exc:  # noqa: BLE001
                print(f"[fts] 重建失败: {exc}", file=sys.stderr)
        conn.commit()
        yield conn
        conn.commit()
    finally:
        conn.close()


def _all_rows(conn) -> list[tuple]:
    return conn.execute(
        "SELECT id, ts, text, tags, source, embedding, importance, last_seen, emotion, kind, "
        "scope, scope_id, person_id "
        "FROM memories WHERE COALESCE(status, 'active') = 'active'"
    ).fetchall()


def _cosine_matrix(query_vec: np.ndarray, rows: list[tuple]) -> dict[int, float]:
    if not rows:
        return {}
    dim = query_vec.shape[0]
    ids, vecs = [], []
    for row in rows:
        rid, blob = row[0], row[5]
        v = np.frombuffer(blob, dtype=np.float32)
        if v.shape[0] != dim:
            continue  # 换过模型，维度不一致的旧数据跳过（用 memory_reindex 重建）
        ids.append(rid)
        vecs.append(v)
    if not ids:
        return {}
    sims = _normalize(np.asarray(vecs, dtype=np.float32)) @ query_vec
    return {rid: float(s) for rid, s in zip(ids, sims)}


def _keyword_scores(query: str, texts: dict[int, str]) -> dict[int, float]:
    """基于两字切片的朴素关键词重合度，对中文友好，不依赖分词器。"""
    q = re.sub(r"\s+", "", query)
    if not q:
        return {rid: 0.0 for rid in texts}
    grams = {q[i:i + 2] for i in range(len(q) - 1)} if len(q) > 1 else {q}
    out = {}
    for rid, blob in texts.items():
        if not blob:
            out[rid] = 0.0
            continue
        hits = sum(1 for g in grams if g in blob)
        out[rid] = hits / len(grams)
    return out


def _recency_score(ts: str) -> float:
    try:
        dt = datetime.fromisoformat(ts)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        age_days = max((datetime.now(timezone.utc) - dt).total_seconds() / 86400.0, 0.0)
        return float(np.exp(-age_days / 365.0))
    except Exception:
        return 0.0


def _age_days(ts: str) -> float:
    try:
        dt = datetime.fromisoformat(ts)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return max((datetime.now(timezone.utc) - dt).total_seconds() / 86400.0, 0.0)
    except Exception:  # noqa: BLE001
        return 0.0


def _retention(ts: str, importance: float, kind: str = "fact") -> float:
    """艾宾浩斯式保持率（0~1）：越久越淡，重要/偏好/反思撑得更久。

    半衰期按 importance 算：
      0.2 → 约 4 天    0.3 → 约 5 天
      0.5 → 约 14 天   0.8 → 约 38 天   0.95 → 约 55 天
    被重新提起（last_seen 刷新）就等于复习一次，重新变新。
    """
    age = _age_days(ts)
    if kind == "core":
        half = 3650.0
    elif kind in ("pref", "insight", "update"):
        half = 540.0
    elif kind == "diary":
        half = 365.0
    else:
        imp = max(0.0, min(float(importance or 0.5), 1.0))
        half = 1.0 + 60.0 * (imp ** 2.2)
    try:
        return float(0.5 ** (age / half))
    except Exception:  # noqa: BLE001
        return 0.0


def memory_decay(threshold: float = 0.06, min_age_days: float = 30.0) -> dict:
    """把太久没被提起、又确实不重要的日常记忆归档（只归档，不删原文）。

    大事和主要记忆不动：重要度 >= 0.45、带情绪的、偏好/反思/日记一律跳过。
    """
    archived = 0
    with connection() as conn:
        rows = conn.execute(
            "SELECT id, ts, last_seen, importance, kind, emotion FROM memories "
            "WHERE COALESCE(status,'active') = 'active'"
        ).fetchall()
        for rid, ts, last_seen, imp, kind, emotion in rows:
            kind = kind or "fact"
            if kind in ("pref", "insight", "update", "diary"):
                continue
            if (emotion or "").strip():
                continue
            imp = float(imp or 0.5)
            if imp >= 0.45:
                continue
            stamp = last_seen or ts
            if _age_days(stamp) < min_age_days:
                continue
            if _retention(stamp, imp, kind) < threshold:
                conn.execute("UPDATE memories SET status='archived' WHERE id=?", (rid,))
                archived += 1
    return {"ok": True, "archived": archived, "threshold": threshold}


# ---------------------------------------------------------------- 原文片段 / 全文 / 重排

def _bigrams(text: str) -> str:
    t = re.sub(r"\s+", "", text or "")
    if len(t) < 2:
        return t
    return " ".join(t[i:i + 2] for i in range(len(t) - 1))


def _fts_insert(conn, table: str, rowid: int, text: str) -> None:
    try:
        conn.execute(f"INSERT INTO {table}(rowid, seg) VALUES (?, ?)", (rowid, _bigrams(text)))
    except Exception:  # noqa: BLE001
        pass


def _fts_replace(conn, table: str, rowid: int, text: str) -> None:
    try:
        conn.execute(f"DELETE FROM {table} WHERE rowid = ?", (rowid,))
        _fts_insert(conn, table, rowid, text)
    except Exception:  # noqa: BLE001
        pass


def _fts_delete(conn, table: str, rowid: int) -> None:
    try:
        conn.execute(f"DELETE FROM {table} WHERE rowid = ?", (rowid,))
    except Exception:  # noqa: BLE001
        pass


def _fts_search(conn, table: str, query: str, limit: int = 30) -> list[int]:
    grams = _bigrams(query).split()
    if not grams:
        return []
    expr = " OR ".join(f'"{g}"' for g in grams[:24])
    try:
        rows = conn.execute(
            f"SELECT rowid FROM {table} WHERE {table} MATCH ? ORDER BY rank LIMIT ?",
            (expr, limit),
        ).fetchall()
        return [int(r[0]) for r in rows]
    except Exception:  # noqa: BLE001
        return []


def _episode_rows(conn, limit: int = 8000) -> list[tuple]:
    return conn.execute(
        "SELECT id, ts, text, source, embedding, scope, scope_id, person_id "
        "FROM episodes ORDER BY id DESC LIMIT ?",
        (limit,)
    ).fetchall()


def _cosine_episodes(query_vec: np.ndarray, rows: list[tuple]) -> dict[int, float]:
    if not rows:
        return {}
    dim = query_vec.shape[0]
    ids, vecs = [], []
    for row in rows:
        rid, blob = row[0], row[4]
        v = np.frombuffer(blob, dtype=np.float32)
        if v.shape[0] != dim:
            continue
        ids.append(rid)
        vecs.append(v)
    if not ids:
        return {}
    sims = _normalize(np.asarray(vecs, dtype=np.float32)) @ query_vec
    return {rid: float(s) for rid, s in zip(ids, sims)}


def episode_add(text: str, ts: str = "", source: str = "", session: str = "",
                person_id: int | None = None, scope: str = "owner",
                scope_id: str = "") -> dict:
    """把一段原始对话存进 episodes，能被语义检索到（原文不改，只加索引）。"""
    text = (text or "").strip()
    if len(text) < 8:
        return {"ok": False, "error": "太短，不收"}
    h = _norm_hash(text)
    scope = (scope or "owner").strip()
    scope_id = str(scope_id or "")
    with connection() as conn:
        dup = conn.execute(
            "SELECT id FROM episodes WHERE norm_hash = ? AND scope = ? AND scope_id = ?",
            (h, scope, scope_id),
        ).fetchone()
        if dup:
            if person_id:
                conn.execute(
                    "UPDATE episodes SET person_id=COALESCE(person_id, ?) WHERE id=?",
                    (int(person_id), dup[0]),
                )
            return {"ok": True, "action": "duplicate", "id": dup[0]}
        vec = encode_documents([text])[0]
        cur = conn.execute(
            "INSERT INTO episodes (ts, text, source, session, norm_hash, embedding,"
            " person_id, scope, scope_id) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (ts or _now(), text, source.strip(), session.strip(), h, vec.tobytes(),
             int(person_id) if person_id else None,
             (scope or "owner").strip(), str(scope_id or "")),
        )
        _fts_insert(conn, "epi_fts", cur.lastrowid, text)
        return {"ok": True, "action": "inserted", "id": cur.lastrowid}


def message_add(text: str, scope: str = "owner", scope_id: str = "",
                conv_uid: int | None = None, person_id: int | None = None,
                speaker: str = "", direction: str = "in", message_id: str = "",
                source: str = "", ts: str = "") -> dict:
    """把每一条聊天原文记进底账；不建向量，不占召回名额。"""
    text = (text or "").strip()
    if not text:
        return {"ok": False, "error": "text 不能为空"}
    scope = (scope or "owner").strip()
    scope_id = str(scope_id or "")
    direction = "out" if direction == "out" else "in"
    mid = str(message_id or "").strip()
    with connection() as conn:
        if mid:
            dup = conn.execute(
                "SELECT id FROM messages WHERE scope=? AND scope_id=? AND message_id=?"
                " AND direction=?", (scope, scope_id, mid, direction),
            ).fetchone()
            if dup:
                return {"ok": True, "action": "duplicate", "id": dup[0]}
        cur = conn.execute(
            "INSERT INTO messages (ts, scope, scope_id, conv_uid, person_id, speaker,"
            " direction, text, message_id, source) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (ts or _now(), scope, scope_id, int(conv_uid) if conv_uid else None,
             int(person_id) if person_id else None, (speaker or "").strip(),
             direction, text, mid or None, (source or "").strip()),
        )
        return {"ok": True, "action": "inserted", "id": cur.lastrowid}


def message_list(scope: str = "", scope_id: str = "", limit: int = 200,
                 before_id: int = 0) -> dict:
    """按作用域翻聊天底账，时间正序返回最后 N 条。"""
    limit = max(1, min(int(limit), 1000))
    sql = "SELECT id, ts, scope, scope_id, conv_uid, person_id, speaker, direction, text, source" \
          " FROM messages WHERE 1=1"
    params: list = []
    if scope:
        sql += " AND scope=?"
        params.append(scope.strip())
    if scope_id:
        sql += " AND scope_id=?"
        params.append(str(scope_id).strip())
    if before_id:
        sql += " AND id<?"
        params.append(int(before_id))
    sql += " ORDER BY id DESC LIMIT ?"
    params.append(limit)
    with connection() as conn:
        rows = conn.execute(sql, params).fetchall()
    items = [{
        "id": r[0], "ts": r[1], "scope": r[2], "scope_id": r[3],
        "conv_uid": r[4], "person_id": r[5], "speaker": r[6],
        "direction": r[7], "text": r[8], "source": r[9],
    } for r in rows]
    items.reverse()
    return {"ok": True, "items": items, "total": len(items)}


_reranker = None
_rerank_failed = False
_rerank_lock = threading.Lock()      # 检索已经挪到线程里，这里防并发重复加载模型


def get_reranker():
    global _reranker, _rerank_failed
    with _rerank_lock:
        if _reranker is not None or _rerank_failed:
            return _reranker
        try:
            from fastembed.rerank.cross_encoder import TextCrossEncoder
            _reranker = TextCrossEncoder("BAAI/bge-reranker-v2-m3-int8",
                                         cache_dir=str(MODEL_DIR / "rerank"))
        except Exception as exc:  # noqa: BLE001
            _rerank_failed = True
            print(f"[rerank] 不可用，跳过: {exc}", file=sys.stderr)
    return _reranker


def rerank_docs(query: str, docs: list[str], top_n: int) -> list[int] | None:
    model = get_reranker()
    if not model or not docs:
        return None
    try:
        scores = [float(s) for s in model.rerank(query, docs)]
    except Exception as exc:  # noqa: BLE001
        print(f"[rerank] 打分失败: {exc}", file=sys.stderr)
        return None
    return sorted(range(len(docs)), key=lambda i: scores[i], reverse=True)[:top_n]


def _scope_rule(context_scope: str, context_scope_id: str):
    """返回 (允许的 scope 集合, scope 权重, 是否需要限流群记忆)。

    这里的规则是硬边界，不靠提示词：群里拿不到私聊，朋友拿不到主人的私事。
    """
    ctx = (context_scope or "").strip()
    sid = str(context_scope_id or "").strip()
    if ctx == "group":
        return {"group", "public"}, {"group": 1.0, "public": 0.9}, False
    if ctx == "friend":
        return {"friend", "public"}, {"friend": 1.0, "public": 0.9}, False
    if ctx == "owner":
        return ({"owner", "self", "friend", "legacy", "public", "group"},
                {"owner": 1.0, "self": 0.9, "friend": 0.68,
                 "legacy": 0.55, "public": 0.95, "group": 0.42}, True)
    if ctx == "self":
        return ({"self", "owner", "friend", "legacy", "public", "group"},
                {"self": 1.0, "owner": 0.9, "friend": 0.6,
                 "legacy": 0.55, "public": 0.9, "group": 0.35}, True)
    return None, {}, False


def _scope_allowed(scope: str, scope_id: str, allowed, ctx_scope: str,
                   ctx_id: str) -> bool:
    scope = (scope or "legacy").strip()
    sid = str(scope_id or "").strip()
    if scope not in allowed:
        return False
    if scope == "group":
        return ctx_scope == "group" and sid == ctx_id
    if scope == "friend":
        return ctx_scope != "friend" or sid == ctx_id
    return True


def memory_search_plus(query: str, limit: int = 6, use_rerank: bool = True,
                       include_faded: bool = False, context_scope: str = "",
                       context_scope_id: str = "",
                       context_person_id: int = 0) -> dict:
    """多路召回：事实向量 + 原文向量 + 事实全文 + 原文全文，融合后重排。

    context_scope 是硬隔离边界：
    - group：只召回本群 + 公开内容，绝不碰私聊/主人的事
    - friend：只召回这个朋友 + 公开内容，不碰主人和其他人
    - owner：都能看，但群记忆降权，最多占 1 条
    """
    query = (query or "").strip()
    if not query:
        return {"ok": False, "error": "query 不能为空", "results": [], "confident": False}
    limit = max(1, min(int(limit), 20))

    ctx_scope = (context_scope or "").strip()
    ctx_id = str(context_scope_id or "").strip()
    allowed, weights, cap_groups = _scope_rule(ctx_scope, ctx_id)

    with connection() as conn:
        mem_rows = conn.execute(
            "SELECT id, ts, text, tags, source, embedding, importance, last_seen, emotion, kind, "
            "scope, scope_id, person_id "
            "FROM memories WHERE COALESCE(status, 'active') = 'active' "
            "ORDER BY id DESC LIMIT 8000"
        ).fetchall()
        epi_rows = _episode_rows(conn)
        mem_fts = _fts_search(conn, "mem_fts", query, 30)
        epi_fts = _fts_search(conn, "epi_fts", query, 30)
        ent_rows = conn.execute(
            "SELECT entity FROM entities WHERE ? LIKE '%' || entity || '%' "
            "ORDER BY count DESC LIMIT 5", (query,)
        ).fetchall()
    entities = [r[0] for r in ent_rows]

    def ok_mem(r) -> bool:
        return allowed is None or _scope_allowed(
            r[10] or "legacy", r[11] or "", allowed, ctx_scope, ctx_id)

    def ok_epi(r) -> bool:
        return allowed is None or _scope_allowed(
            r[5] or "legacy", r[6] or "", allowed, ctx_scope, ctx_id)

    mem_rows = [r for r in mem_rows if ok_mem(r)]
    epi_rows = [r for r in epi_rows if ok_epi(r)]
    mem_ok = {r[0] for r in mem_rows}
    epi_ok = {r[0] for r in epi_rows}
    mem_fts = [rid for rid in mem_fts if rid in mem_ok]
    epi_fts = [rid for rid in epi_fts if rid in epi_ok]

    qvec = encode_query(query)[0]
    vmem = _cosine_matrix(qvec, mem_rows)
    vepi = _cosine_episodes(qvec, epi_rows)

    fused: dict[tuple[str, int], float] = {}

    def add_scores(kind: str, ids: list[int], weight: float = 1.0) -> None:
        for rank, rid in enumerate(ids):
            fused[(kind, rid)] = fused.get((kind, rid), 0.0) + weight / (60 + rank + 1)

    add_scores("mem", sorted(vmem, key=lambda k: vmem[k], reverse=True)[:30], 1.0)
    add_scores("epi", sorted(vepi, key=lambda k: vepi[k], reverse=True)[:30], 1.15)
    add_scores("mem", mem_fts, 0.85)
    add_scores("epi", epi_fts, 1.05)

    mem_meta = {
        r[0]: {"ts": r[1], "text": r[2], "tags": r[3], "importance": float(r[6] or 0.5),
               "last_seen": r[7] or r[1], "emotion": r[8] or "", "kind": r[9] or "fact",
               "scope": (r[10] or "legacy"), "scope_id": str(r[11] or ""),
               "person_id": int(r[12] or 0)}
        for r in mem_rows
    }
    epi_meta = {r[0]: {"ts": r[1], "text": r[2], "source": r[3],
                       "scope": (r[5] or "legacy"), "scope_id": str(r[6] or ""),
                       "person_id": int(r[7] or 0)} for r in epi_rows}

    items = []
    for (kind, rid), base in fused.items():
        if kind == "mem" and rid in mem_meta:
            m = mem_meta[rid]
            if m["kind"] == "diary":
                continue          # 日记是叙事，不进事实召回，避免整段日记挤掉细节
            ret = _retention(m["last_seen"], m["importance"], m["kind"])
            if not include_faded and ret < 0.05 and m["importance"] < 0.45:
                continue          # 太久没提的日常小事，正常聊天里想不起来了
            factor = 1.0 if include_faded else (0.55 + 0.45 * ret)
            relevance = vmem.get(rid, 0.0)
            if rid in mem_fts:
                relevance = max(relevance, 0.55)
            score = base * factor * weights.get(m["scope"], 1.0) + 0.02 * m["importance"]
            if entities and any(e in m["text"] for e in entities):
                score += 0.01
            if context_person_id and m["person_id"] == int(context_person_id):
                score += 0.02
            items.append({"type": "fact", "id": rid, "score": score, "ts": m["ts"],
                          "relevance": round(relevance, 4),
                          "text": m["text"], "importance": m["importance"],
                          "emotion": m["emotion"], "kind": m["kind"],
                          "scope": m["scope"], "scope_id": m["scope_id"],
                          "last_seen": m["last_seen"], "retention": round(ret, 3)})
        elif kind == "epi" and rid in epi_meta:
            e = epi_meta[rid]
            ret = _retention(e["ts"], 0.4, "episode")
            if not include_faded and ret < 0.05:
                continue
            factor = 1.0 if include_faded else (0.55 + 0.45 * ret)
            relevance = vepi.get(rid, 0.0)
            if rid in epi_fts:
                relevance = max(relevance, 0.55)
            score = base * factor * weights.get(e["scope"], 1.0)
            if context_person_id and e["person_id"] == int(context_person_id):
                score += 0.02
            items.append({"type": "episode", "id": rid,
                          "score": score, "ts": e["ts"],
                          "relevance": round(relevance, 4),
                          "text": e["text"], "importance": 0.4, "emotion": "",
                          "kind": "episode", "scope": e["scope"],
                          "scope_id": e["scope_id"], "last_seen": e["ts"],
                          "retention": round(ret, 3)})

    items.sort(key=lambda x: x["score"], reverse=True)
    pool = items[:20]

    if use_rerank and len(pool) > 1:
        order = rerank_docs(query, [x["text"] for x in pool], len(pool))
        if order:
            pool = [pool[i] for i in order]
            if not include_faded:
                # 重排之后再按保持率轻微打折：相关但很久没被提起的旧细节，往后放
                for rank, x in enumerate(pool):
                    x["score"] = round(
                        (1.0 / (rank + 1)) * (0.55 + 0.45 * x.get("retention", 1.0)), 5)
                pool.sort(key=lambda x: x["score"], reverse=True)

    if cap_groups:
        # 群聊只是生活的一部分，不能挤掉和主人、和朋友的事
        kept, group_n = [], 0
        for x in pool:
            if x.get("scope") == "group":
                if group_n >= 1:
                    continue
                group_n += 1
            kept.append(x)
        pool = kept

    if not include_faded:
        # 分数高不代表相关：重排只决定顺序，这里用原始向量/全文分数兜底，
        # 避免「冰美式」也把整段群聊翻出来。
        top_rel = max([x.get("relevance", 0.0) for x in pool] + [0.0])
        floor = max(0.36, top_rel * 0.62)
        pool = [x for x in pool if x.get("relevance", 0.0) >= floor]

    best_vec = max([vmem.get(x["id"], 0.0) for x in items if x["type"] == "fact"] + [0.0])
    best_epi = max([vepi.get(x["id"], 0.0) for x in items if x["type"] == "episode"] + [0.0])
    best = max(best_vec, best_epi)

    now = datetime.now(timezone.utc)

    def age_days(ts: str) -> float:
        try:
            dt = datetime.fromisoformat(ts)
            if dt.tzinfo is None:
                dt = dt.replace(tzinfo=timezone.utc)
            return round(max((now - dt).total_seconds() / 86400.0, 0.0), 1)
        except Exception:  # noqa: BLE001
            return -1.0

    results = [{
        "type": x["type"], "id": x["id"], "score": round(x["score"], 4),
        "ts": x["ts"], "age_days": age_days(x["last_seen"]),
        "text": x["text"], "importance": x["importance"],
        "emotion": x["emotion"], "kind": x["kind"],
        "scope": x.get("scope", ""), "scope_id": x.get("scope_id", ""),
        "relevance": x.get("relevance", 0.0),
        "retention": x.get("retention", 1.0),
    } for x in pool[:limit]]

    return {
        "ok": True, "confident": best >= CONFIDENT_THRESHOLD,
        "best_score": round(best, 4), "threshold": CONFIDENT_THRESHOLD,
        "total_memories": len(mem_rows), "total_episodes": len(epi_rows),
        "entities": entities, "results": results, "model": _model_name,
    }


# ---------------------------------------------------------------- MCP

app = FastMCP("local-memory")


@app.tool()
def memory_add(text: str, tags: str = "", source: str = "", force: bool = False,
               importance: float = 0.5, emotion: str = "", kind: str = "fact",
               person_id: int | None = None, scope: str = "owner",
               scope_id: str = "", confidence: float = 0.7) -> dict:
    """把一条值得长期记住的内容写进本地语义记忆库。

    Args:
        text: 要记住的内容。必须原子化——一条只装一个事实，自包含，脱离上下文也能读懂。
        tags: 逗号分隔的标签，例如 "偏好,饮食"。
        source: 来源说明，例如 "QQ 对话 2026-10-25"。
        force: 为 True 时跳过去重检查（一般不需要）。
        importance: 0~1，越重要越容易被想起来。随口一句 0.2，他的重要的事 0.8~0.9。
        emotion: 这条记忆当时的情绪，例如 "开心" / "难过" / "吵架"。
        kind: fact（事实）/ pref（偏好）/ insight（对他的认识）/ update（修正）/ diary（完整日记，允许长文）。
    """
    importance = max(0.0, min(float(importance), 1.0))
    text = (text or "").strip()
    if not text:
        return {"ok": False, "error": "text 不能为空"}
    # 日记是完整正文，不受“单条事实 800 字”的限制。
    limit = 20000 if (kind or "").strip().lower() == "diary" else 800
    if len(text) > limit:
        return {
            "ok": False,
            "error": f"单条记忆超过 {limit} 字，请拆成多条原子事实",
            "hint": "长内容写进 notes/ 目录，记忆库只存结论",
        }

    h = _norm_hash(text)
    scope = (scope or "owner").strip()
    scope_id = str(scope_id or "")
    with connection() as conn:
        existing = conn.execute(
            "SELECT id FROM memories WHERE norm_hash = ? AND scope = ? AND scope_id = ?",
            (h, scope, scope_id),
        ).fetchone()
        if existing and not force:
            conn.execute(
                "UPDATE memories SET last_seen = ?, importance = MAX(COALESCE(importance, 0.5), ?),"
                " person_id=COALESCE(person_id, ?), scope=?, scope_id=?,"
                " confidence=MAX(COALESCE(confidence, 0.5), ?) WHERE id = ?",
                (_now(), importance, int(person_id) if person_id else None,
                 (scope or "owner").strip(), str(scope_id or ""),
                 max(0.0, min(float(confidence), 1.0)), existing[0]),
            )
            return {"ok": True, "action": "duplicate", "id": existing[0],
                    "note": "完全相同的记忆已存在，只更新了最近提起时间"}

        rows = [r for r in _all_rows(conn)
                if (r[10] or "legacy") == scope and str(r[11] or "") == scope_id]
        if rows and not force:
            sims = _cosine_matrix(encode_documents([text])[0], rows)
            if sims:
                best_id, best_sim = max(sims.items(), key=lambda kv: kv[1])
                if best_sim >= NEAR_DUP_THRESHOLD:
                    conn.execute(
                        "UPDATE memories SET last_seen = ?, "
                        "importance = MAX(COALESCE(importance, 0.5), ?),"
                        " person_id=COALESCE(person_id, ?), scope=?, scope_id=?,"
                        " confidence=MAX(COALESCE(confidence, 0.5), ?) WHERE id = ?",
                        (_now(), importance, int(person_id) if person_id else None,
                         (scope or "owner").strip(), str(scope_id or ""),
                         max(0.0, min(float(confidence), 1.0)), best_id),
                    )
                    return {
                        "ok": True,
                        "action": "duplicate",
                        "id": best_id,
                        "similarity": round(best_sim, 4),
                        "note": "与已有记忆高度相似，只更新了最近提起时间；如需覆盖请用 memory_update",
                    }
                if best_sim >= RELATED_THRESHOLD:
                    tags = (tags + ("," if tags else "") + "待审计").strip(",")
                    source = (source + f" | 与#{best_id}相似{best_sim:.2f}").strip(" |")

        vec = encode_documents([text])[0]
        now = _now()
        cur = conn.execute(
            "INSERT INTO memories (ts, text, tags, source, norm_hash, embedding,"
            " importance, first_seen, last_seen, emotion, kind, status,"
            " person_id, scope, scope_id, confidence) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'active', ?, ?, ?, ?)",
            (now, text, tags.strip(), source.strip(), h, vec.tobytes(),
             importance, now, now, (emotion or "").strip(), (kind or "fact").strip(),
             int(person_id) if person_id else None, (scope or "owner").strip(),
             str(scope_id or ""), max(0.0, min(float(confidence), 1.0))),
        )
        _fts_insert(conn, "mem_fts", cur.lastrowid, text)
        return {"ok": True, "action": "inserted", "id": cur.lastrowid,
                "importance": importance, "model": _model_name}


@app.tool()
def memory_update(memory_id: int, text: str = "", tags: str = "", source: str = "") -> dict:
    """校正一条已有记忆。改了 text 会自动重算向量。

    Args:
        memory_id: 要修改的记忆 id。
        text: 新的正文；留空表示不改。
        tags: 新的标签；留空表示不改。
        source: 新的来源；留空表示不改。
    """
    with connection() as conn:
        row = conn.execute(
            "SELECT id, text, tags, source FROM memories WHERE id = ?", (int(memory_id),)
        ).fetchone()
        if not row:
            return {"ok": False, "error": f"没有 id={memory_id} 的记忆"}
        new_text = text.strip() or row[1]
        new_tags = tags.strip() or row[2]
        new_source = source.strip() or row[3]
        if new_text != row[1]:
            vec = encode_documents([new_text])[0]
            conn.execute(
                "UPDATE memories SET text=?, tags=?, source=?, norm_hash=?, embedding=?,"
                " last_seen=?, status='active' WHERE id=?",
                (new_text, new_tags, new_source, _norm_hash(new_text), vec.tobytes(),
                 _now(), int(memory_id)),
            )
            _fts_replace(conn, "mem_fts", int(memory_id), new_text)
        else:
            conn.execute(
                "UPDATE memories SET tags=?, source=?, last_seen=? WHERE id=?",
                (new_tags, new_source, _now(), int(memory_id)),
            )
        return {"ok": True, "id": int(memory_id), "reembedded": new_text != row[1]}


@app.tool()
def memory_search(query: str, limit: int = 5, context_scope: str = "",
                  context_scope_id: str = "") -> dict:
    """按语义 + 关键词混合检索本地记忆库。

    返回的 confident 字段表示是否达到置信阈值。
    confident=false 时，应当明确告诉用户「我不记得」，不要拿低分结果硬编。

    Args:
        query: 用自然语言描述你要找什么。
        limit: 返回条数，默认 5，最大 30。
    """
    query = (query or "").strip()
    if not query:
        return {"ok": False, "error": "query 不能为空", "results": [], "confident": False}
    limit = max(1, min(int(limit), 30))

    with connection() as conn:
        rows = _all_rows(conn)
    allowed, _weights, _cap = _scope_rule(
        context_scope, str(context_scope_id or ""))
    if allowed is not None:
        ctx = (context_scope or "").strip()
        sid = str(context_scope_id or "").strip()
        rows = [r for r in rows if _scope_allowed(
            r[10] or "legacy", r[11] or "", allowed, ctx, sid)]
    if not rows:
        return {"ok": True, "total": 0, "results": [], "confident": False,
                "best_vector_score": 0.0, "threshold": CONFIDENT_THRESHOLD,
                "note": "记忆库为空", "model": _model_name}

    qvec = encode_query(query)[0]
    vec_scores = _cosine_matrix(qvec, rows)
    best_vec = max(vec_scores.values()) if vec_scores else 0.0

    meta = {
        r[0]: {
            "ts": r[1], "text": r[2], "tags": r[3], "source": r[4],
            "importance": float(r[6]) if r[6] is not None else 0.5,
            "last_seen": r[7] or r[1], "emotion": r[8] or "", "kind": r[9] or "fact",
            "scope": r[10] or "legacy", "scope_id": str(r[11] or ""),
        }
        for r in rows
    }

    # 候选集：向量前 200
    candidates = set(sorted(vec_scores, key=lambda k: vec_scores[k], reverse=True)[:200])
    kw_probe = {rid: meta[rid]["text"] + " " + meta[rid]["tags"] for rid in candidates}
    kw_scores = _keyword_scores(query, kw_probe)

    combined = []
    for rid in candidates:
        v = vec_scores.get(rid, 0.0)
        k = kw_scores.get(rid, 0.0)
        r = _recency_score(meta[rid]["last_seen"])
        imp = meta[rid]["importance"]
        hybrid = 0.58 * v + 0.16 * k + 0.08 * r + 0.18 * imp
        combined.append((hybrid, v, k, imp, rid))

    combined.sort(reverse=True)
    now = datetime.now(timezone.utc)

    def _age_days(ts: str) -> float:
        try:
            dt = datetime.fromisoformat(ts)
            if dt.tzinfo is None:
                dt = dt.replace(tzinfo=timezone.utc)
            return round(max((now - dt).total_seconds() / 86400.0, 0.0), 1)
        except Exception:  # noqa: BLE001
            return -1.0

    results = [
        {
            "id": rid,
            "score": round(hybrid, 4),
            "vector_score": round(v, 4),
            "keyword_score": round(k, 4),
            "importance": round(imp, 2),
            "ts": meta[rid]["ts"],
            "last_seen": meta[rid]["last_seen"],
            "age_days": _age_days(meta[rid]["last_seen"]),
            "emotion": meta[rid]["emotion"],
            "kind": meta[rid]["kind"],
            "scope": meta[rid]["scope"],
            "scope_id": meta[rid]["scope_id"],
            "text": meta[rid]["text"],
            "tags": meta[rid]["tags"],
            "source": meta[rid]["source"],
        }
        for hybrid, v, k, imp, rid in combined[:limit]
    ]

    confident = best_vec >= CONFIDENT_THRESHOLD
    return {
        "ok": True,
        "total": len(rows),
        "confident": confident,
        "best_vector_score": round(best_vec, 4),
        "threshold": CONFIDENT_THRESHOLD,
        "advice": None if confident else "没有足够相关的记忆，应当明确说「我不记得」，不要根据低分结果编造",
        "model": _model_name,
        "results": results,
    }


@app.tool()
def memory_add_episode(text: str, ts: str = "", source: str = "", session: str = "",
                       person_id: int | None = None, scope: str = "owner",
                       scope_id: str = "") -> dict:
    """把一段原始对话存进 episodes（原文索引，不会被改写）。

    Args:
        text: 一问一答的原文片段，建议一次 1~3 轮。
        ts: 发生时间，ISO 格式；留空用现在。
        source: 来源，例如 "QQ 对话"。
        session: 会话标识，例如日期。
        person_id: 这段对话主要关于/来自谁（people.id）。
        scope: owner / friend / group / legacy。
        scope_id: 对方 QQ 或群号。
    """
    return episode_add(text, ts, source, session, person_id, scope, scope_id)


@app.tool()
def memory_random_old(days: int = 7, min_importance: float = 0.6,
                      exclude: list[int] | None = None, limit: int = 5) -> dict:
    """随便挑几条“以前的事”，用于主动想起。"""
    days = max(1, int(days))
    cutoff = (datetime.now(timezone.utc).timestamp() - days * 86400)
    cutoff_iso = datetime.fromtimestamp(cutoff, timezone.utc).isoformat()
    exclude = [int(x) for x in (exclude or [])]
    sql = ("SELECT id, ts, text, importance, kind FROM memories "
           "WHERE COALESCE(status,'active')='active' AND COALESCE(kind,'fact') != 'diary' "
           "AND last_seen <= ? AND COALESCE(importance,0.5) >= ?")
    params: list = [cutoff_iso, float(min_importance)]
    if exclude:
        sql += f" AND id NOT IN ({','.join('?' * len(exclude))})"
        params.extend(exclude)
    sql += " ORDER BY RANDOM() LIMIT ?"
    params.append(max(1, min(int(limit), 20)))
    with connection() as conn:
        rows = conn.execute(sql, params).fetchall()
    return {"ok": True, "items": [
        {"id": r[0], "ts": r[1], "text": r[2], "importance": r[3], "kind": r[4] or "fact"}
        for r in rows
    ]}


@app.tool()
def memory_recall(query: str, limit: int = 6, use_rerank: bool = True) -> dict:
    """多路召回：事实 + 原文片段 + 全文匹配，融合后重排。"""
    return memory_search_plus(query, limit, use_rerank)


@app.tool()
def memory_insights(limit: int = 50) -> dict:
    """她对用户的“理解”（kind=insight，写日记时反思出来的）。"""
    limit = max(1, min(int(limit), 200))
    with connection() as conn:
        rows = conn.execute(
            "SELECT id, ts, text, importance, emotion FROM memories "
            "WHERE kind='insight' AND COALESCE(status,'active')='active' "
            "ORDER BY id DESC LIMIT ?", (limit,)
        ).fetchall()
    return {"ok": True, "total": len(rows), "results": [
        {"id": r[0], "ts": r[1], "text": r[2],
         "importance": r[3], "emotion": r[4] or ""} for r in rows
    ]}


def memory_core_list(limit: int = 3, scope: str = "owner") -> list[dict]:
    """长期核心记忆：默认只给 owner，朋友/群聊不会拿到。"""
    limit = max(1, min(int(limit), 8))
    with connection() as conn:
        rows = conn.execute(
            "SELECT id, ts, text, importance FROM memories "
            "WHERE kind='core' AND COALESCE(status,'active')='active' "
            "AND scope=? ORDER BY importance DESC, id DESC LIMIT ?",
            ((scope or "owner").strip(), limit),
        ).fetchall()
    return [{"id": r[0], "ts": r[1], "text": r[2], "importance": r[3]} for r in rows]


def memory_insights_brief(limit: int = 3, scan: int = 40) -> list[str]:
    """挑最新、彼此不重复的几条反思，放进提示词，避免同义反复。"""
    limit = max(1, min(int(limit), 6))
    with connection() as conn:
        rows = conn.execute(
            "SELECT text FROM memories WHERE kind='insight' AND COALESCE(status,'active')='active' "
            "ORDER BY id DESC LIMIT ?", (max(1, min(int(scan), 200)),)
        ).fetchall()
    picked: list[str] = []
    grams: list[set[str]] = []
    for (text,) in rows:
        t = (text or "").strip()
        if not t:
            continue
        g = set(_bigrams(t).split())
        if not g:
            continue
        if any(len(g & x) / max(1, len(g | x)) >= 0.45 for x in grams):
            continue
        picked.append(t)
        grams.append(g)
        if len(picked) >= limit:
            break
    return picked


def insight_near_duplicate(text: str, threshold: float = 0.88) -> dict | None:
    """写新反思前查一下，别让意思一样的话反复堆。"""
    try:
        r = memory_search(text, 6)
    except Exception:  # noqa: BLE001
        return None
    for x in r.get("results", []):
        if x.get("kind") == "insight" and float(x.get("vector_score") or 0) >= threshold:
            return x
    return None


@app.tool()
def memory_timeline(limit: int = 300) -> dict:
    """按时间倒序列出记忆，用于时间线视图。"""
    limit = max(1, min(int(limit), 1000))
    with connection() as conn:
        rows = conn.execute(
            "SELECT id, ts, text, tags, importance, kind, emotion, status FROM memories "
            "WHERE COALESCE(status,'active')='active' ORDER BY id DESC LIMIT ?", (limit,)
        ).fetchall()
    return {"ok": True, "results": [
        {"id": r[0], "ts": r[1], "text": r[2], "tags": r[3],
         "importance": r[4], "kind": r[5] or "fact", "emotion": r[6] or ""} for r in rows
    ]}


@app.tool()
def memory_recent(limit: int = 10) -> dict:
    """列出最近写入的记忆，按时间倒序。"""
    limit = max(1, min(int(limit), 100))
    with connection() as conn:
        rows = conn.execute(
            "SELECT id, ts, text, tags, source FROM memories ORDER BY id DESC LIMIT ?",
            (limit,),
        ).fetchall()
    return {"ok": True, "results": [
        {"id": r[0], "ts": r[1], "text": r[2], "tags": r[3], "source": r[4]} for r in rows
    ]}


@app.tool()
def memory_stats() -> dict:
    """查看记忆库规模、模型与迁移信息。"""
    with connection() as conn:
        total = conn.execute("SELECT COUNT(*) FROM memories").fetchone()[0]
        first, last = conn.execute("SELECT MIN(ts), MAX(ts) FROM memories").fetchone()
        pending = conn.execute(
            "SELECT COUNT(*) FROM memories WHERE tags LIKE '%待审计%'"
        ).fetchone()[0]
        start = conn.execute(
            "SELECT value FROM meta WHERE key='schema_version'"
        ).fetchone()
    return {
        "ok": True,
        "entries": total,
        "oldest": first,
        "newest": last,
        "pending_review": pending,
        "schema_version": start[0] if start else "?",
        "model": _model_name or "(首次调用时加载)",
        "db": str(DB_PATH),
        "db_size_kb": round(DB_PATH.stat().st_size / 1024, 1) if DB_PATH.exists() else 0,
    }


@app.tool()
def memory_audit() -> dict:
    """记忆体检：重复、待审计、标签分布、按月增长。"""
    with connection() as conn:
        rows = conn.execute(
            "SELECT id, ts, text, tags, norm_hash, scope, scope_id, person_id "
            "FROM memories ORDER BY id"
        ).fetchall()
        msg_count = conn.execute("SELECT COUNT(*) FROM messages").fetchone()[0]
        epi_scope = dict(conn.execute(
            "SELECT COALESCE(scope, 'legacy'), COUNT(*) FROM episodes GROUP BY scope"
        ).fetchall())
    if not rows:
        return {"ok": True, "entries": 0, "messages": msg_count,
                "episodes_by_scope": epi_scope, "note": "记忆库为空"}

    by_hash: dict[str, list[int]] = {}
    by_month: dict[str, int] = {}
    by_scope: dict[str, int] = {}
    tag_counter: dict[str, int] = {}
    for rid, ts, _text, tags, h, scope, _sid, _pid in rows:
        by_hash.setdefault(h or f"__{rid}", []).append(rid)
        by_month[ts[:7]] = by_month.get(ts[:7], 0) + 1
        by_scope[scope or "legacy"] = by_scope.get(scope or "legacy", 0) + 1
        for t in (tags or "").split(","):
            t = t.strip()
            if t:
                tag_counter[t] = tag_counter.get(t, 0) + 1

    dup_groups = [ids for ids in by_hash.values() if len(ids) > 1]
    return {
        "ok": True,
        "entries": len(rows),
        "messages": msg_count,
        "by_month": dict(sorted(by_month.items())),
        "by_scope": by_scope,
        "episodes_by_scope": epi_scope,
        "top_tags": dict(sorted(tag_counter.items(), key=lambda kv: kv[1], reverse=True)[:10]),
        "exact_duplicates": dup_groups,
        "pending_review": [rid for rid, _ts, _t, tags, _h, _s, _sid, _p in rows
                           if "待审计" in (tags or "")],
        "group_facts": [rid for rid, _ts, _t, _tag, _h, scope, _sid, _pid in rows
                        if (scope or "legacy") == "group"],
    }


@app.tool()
def memory_delete(memory_id: int) -> dict:
    """按 id 删除一条记忆。"""
    with connection() as conn:
        _fts_delete(conn, "mem_fts", int(memory_id))
        cur = conn.execute("DELETE FROM memories WHERE id = ?", (int(memory_id),))
        return {"ok": cur.rowcount > 0, "deleted": cur.rowcount}


@app.tool()
def fts_rebuild() -> dict:
    """重建全文索引（升级后执行一次；原文不动）。"""
    with connection() as conn:
        conn.execute("DELETE FROM mem_fts")
        conn.execute("DELETE FROM epi_fts")
        mem = conn.execute("SELECT id, text FROM memories").fetchall()
        for rid, text in mem:
            _fts_insert(conn, "mem_fts", rid, text)
        epi = conn.execute("SELECT id, text FROM episodes").fetchall()
        for rid, text in epi:
            _fts_insert(conn, "epi_fts", rid, text)
    return {"ok": True, "memories": len(mem), "episodes": len(epi)}


@app.tool()
def memory_reindex() -> dict:
    """用当前模型重算全部向量（换模型后使用，原文不动）。"""
    with connection() as conn:
        rows = conn.execute("SELECT id, text FROM memories").fetchall()
        if not rows:
            return {"ok": True, "reindexed": 0}
        vecs = encode_documents([t for _i, t in rows])
        for (rid, _t), vec in zip(rows, vecs):
            conn.execute("UPDATE memories SET embedding=? WHERE id=?", (vec.tobytes(), rid))
        return {"ok": True, "reindexed": len(rows), "model": _model_name}


if __name__ == "__main__":
    app.run()
