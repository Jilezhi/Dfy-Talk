# -*- coding: utf-8 -*-
"""把 dist/ 里的更新文件推到 Gitee（走 OpenAPI v5，用私人令牌）。

用法（在 打包 目录下）：
    python upload_gitee.py                 # 传 dist/ 里除整包外的文件
    python upload_gitee.py --all           # 连整包 dfy-update-*.zip 也一起传
    python upload_gitee.py --dry-run

凭据在 keys/gitee.json：
    {"owner":"Jilezhi","repo":"Dfy-Talk","branch":"main","access_token":"..."}

内容没变就跳过（不制造空提交）。Gitee 的 raw 地址会 302 到 raw.giteeusercontent.com，
客户端跟得动，不用管。
"""
from __future__ import annotations

import argparse
import base64
import hashlib
import json
import pathlib
import sys
import urllib.error
import urllib.parse
import urllib.request

HERE = pathlib.Path(__file__).resolve().parent
API = "https://gitee.com/api/v5/repos/{owner}/{repo}/contents/{path}"
UA = "DfyTalk-Publish/1.0"
MAX_API = 20 * 1024 * 1024        # OpenAPI 单文件上限，超了就只能网页传


def load_cfg(p: pathlib.Path) -> dict:
    if not p.is_file():
        raise SystemExit(f"找不到 {p}；先建一份，填 owner/repo/branch/access_token")
    cfg = json.loads(p.read_text("utf-8"))
    for k in ("owner", "repo", "branch", "access_token"):
        if not cfg.get(k):
            raise SystemExit(f"{p} 缺字段 {k}")
    return cfg


def _req(url: str, method="GET", data: dict | None = None, timeout=30):
    body = None
    headers = {"User-Agent": UA}
    if data is not None:
        body = urllib.parse.urlencode(data).encode("utf-8")
        headers["Content-Type"] = "application/x-www-form-urlencoded"
    req = urllib.request.Request(url, data=body, headers=headers, method=method)
    return urllib.request.urlopen(req, timeout=timeout)


def remote_sha(cfg: dict, path: str) -> str:
    """Gitee 上这个文件的 blob sha；不存在返回空串。"""
    url = API.format(owner=cfg["owner"], repo=cfg["repo"],
                     path=urllib.parse.quote(path))
    url += "?" + urllib.parse.urlencode({"ref": cfg["branch"],
                                         "access_token": cfg["access_token"]})
    try:
        with _req(url) as r:
            return (json.loads(r.read().decode("utf-8")) or {}).get("sha", "")
    except urllib.error.HTTPError as e:
        if e.code == 404:
            return ""
        raise


def remote_md5(cfg: dict, path: str) -> str:
    """公开仓库直接拉 raw 比 md5，比 API 稳（API 大文件不给 content）。"""
    url = f"https://gitee.com/{cfg['owner']}/{cfg['repo']}/raw/{cfg['branch']}/{path}"
    try:
        with _req(url) as r:
            return hashlib.md5(r.read()).hexdigest()
    except Exception:  # noqa: BLE001
        return ""


def put_file(cfg: dict, path: str, data: bytes, sha: str, msg: str) -> None:
    url = API.format(owner=cfg["owner"], repo=cfg["repo"],
                     path=urllib.parse.quote(path))
    form = {
        "access_token": cfg["access_token"],
        "content": base64.b64encode(data).decode("ascii"),
        "message": msg,
        "branch": cfg["branch"],
    }
    if sha:
        form["sha"] = sha
    method = "PUT" if sha else "POST"
    with _req(url, method=method, data=form) as r:
        r.read()


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--dist", default="dist")
    ap.add_argument("--config", default="keys/gitee.json")
    ap.add_argument("--prefix", default="dist")
    ap.add_argument("--all", action="store_true", help="连整包也传")
    ap.add_argument("--dry-run", action="store_true")
    args = ap.parse_args()

    dist = (HERE / args.dist).resolve()
    if not dist.is_dir():
        raise SystemExit(f"没有这个目录：{dist}")
    cfg = load_cfg((HERE / args.config).resolve())

    files = sorted(p for p in dist.rglob("*") if p.is_file())
    if not args.all:
        files = [p for p in files if not p.name.startswith("dfy-update-")]
    if not files:
        raise SystemExit("dist/ 里没东西可传，先跑 make_update.py")

    up = skip = 0
    for p in files:
        rel = f"{args.prefix}/{p.relative_to(dist).as_posix()}"
        data = p.read_bytes()
        if len(data) > MAX_API:
            print(f"  跳过 {rel}：{len(data)/1048576:.1f} MB 超过 OpenAPI 上限，得网页传")
            continue
        local_md5 = hashlib.md5(data).hexdigest()
        if args.dry_run:
            print(f"  会传 {rel}（{len(data)/1024:.0f} KB）")
            continue
        sha = remote_sha(cfg, rel)
        if sha and remote_md5(cfg, rel) == local_md5:
            print(f"  没变 {rel}")
            skip += 1
            continue
        put_file(cfg, rel, data, sha, f"update: {p.name}")
        print(f"  {'改' if sha else '增'} {rel}（{len(data)/1024:.0f} KB）")
        up += 1

    if args.dry_run:
        return
    print(f"\nGitee 完成：上传/更新 {up} 个，跳过 {skip} 个")
    raw = f"https://gitee.com/{cfg['owner']}/{cfg['repo']}/raw/{cfg['branch']}/{args.prefix}/update.json"
    print(f"清单地址：{raw}")
    try:
        with _req(raw) as r:
            doc = json.loads(r.read().decode("utf-8"))
        print(f"外网能取到：版本 {doc.get('version')}，包 {len(doc.get('packages') or [])} 个")
    except Exception as exc:  # noqa: BLE001
        print(f"[warn] 外网取不到清单：{exc}")


if __name__ == "__main__":
    sys.exit(main())
