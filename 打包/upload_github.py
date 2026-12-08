from __future__ import annotations

import argparse
import base64
import hashlib
import json
import pathlib
import sys
import time
import urllib.error
import urllib.request

HERE = pathlib.Path(__file__).resolve().parent
CFG = HERE / "keys" / "github.json"
API = "https://api.github.com"


def load_cfg(need_token: bool = True) -> dict:
    if not CFG.is_file():
        raise SystemExit(f"缺少 {CFG}，先按说明填 token / owner / repo")
    doc = json.loads(CFG.read_text("utf-8"))
    for k in ("owner", "repo"):
        if not (doc.get(k) or "").strip():
            raise SystemExit(f"{CFG} 里的 {k} 没填")
    if need_token and not (doc.get("token") or "").strip():
        raise SystemExit(f"{CFG} 里的 token 没填")
    doc.setdefault("branch", "main")
    return doc


def req(cfg: dict, url: str, method: str = "GET", body: dict | None = None):
    data = json.dumps(body).encode("utf-8") if body is not None else None
    r = urllib.request.Request(url, data=data, method=method, headers={
        "Authorization": "Bearer " + cfg["token"],
        "Accept": "application/vnd.github+json",
        "User-Agent": "DfyTalk-Publish/1.0",
        "X-GitHub-Api-Version": "2022-11-28",
        "Content-Type": "application/json",
    })
    try:
        with urllib.request.urlopen(r, timeout=40) as resp:
            return resp.status, json.loads(resp.read() or b"{}")
    except urllib.error.HTTPError as exc:
        raw = exc.read().decode("utf-8", "replace")
        try:
            msg = json.loads(raw).get("message", raw)
        except ValueError:
            msg = raw
        return exc.code, {"message": msg}


def remote_sha(cfg: dict, path: str) -> str:
    url = f"{API}/repos/{cfg['owner']}/{cfg['repo']}/contents/{path}?ref={cfg['branch']}"
    code, doc = req(cfg, url)
    if code == 200 and isinstance(doc, dict):
        return doc.get("sha") or ""
    return ""


def put_file(cfg: dict, local: pathlib.Path, remote: str) -> str:
    raw = local.read_bytes()
    body = {
        "message": f"release: {remote}",
        "content": base64.b64encode(raw).decode("ascii"),
        "branch": cfg["branch"],
    }
    sha = remote_sha(cfg, remote)
    if sha:
        body["sha"] = sha
    url = f"{API}/repos/{cfg['owner']}/{cfg['repo']}/contents/{remote}"
    for i in range(3):
        code, doc = req(cfg, url, "PUT", body)
        if code in (200, 201):
            return "updated" if sha else "created"
        if code in (409, 422) and i < 2:
            body.pop("sha", None)
            sha = remote_sha(cfg, remote)
            if sha:
                body["sha"] = sha
            time.sleep(1.5)
            continue
        return f"失败 {code} {doc.get('message', '')}"[:120]
    return "失败"


def sha256_of(p: pathlib.Path) -> str:
    h = hashlib.sha256()
    with p.open("rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--dist", default="dist")
    ap.add_argument("--prefix", default="dist")
    ap.add_argument("--dry-run", action="store_true")
    ap.add_argument("--manifest", default="")
    args = ap.parse_args()

    cfg = load_cfg(need_token=not args.dry_run)
    dist = (HERE / args.dist).resolve()
    names: list[str] = []
    if args.manifest:
        doc = json.loads((dist / args.manifest).read_text("utf-8"))
        names = ["update.json", args.manifest] + [p["url"] for p in doc.get("packages", [])]
    else:
        names = ["update.json"] + sorted(
            p.name for p in dist.iterdir()
            if p.suffix in (".zip", ".json") and p.name != "update.json"
        )

    print(f"仓库 {cfg['owner']}/{cfg['repo']}@{cfg['branch']}，待传 {len(names)} 个文件")
    bad = 0
    for name in names:
        local = dist / name
        if not local.is_file():
            print(f"  跳过 {name}（本地没有）")
            continue
        remote = f"{args.prefix.strip('/')}/{name}"
        size = local.stat().st_size / 1048576
        if args.dry_run:
            print(f"  [演练] {name}  {size:.2f} MB  sha256={sha256_of(local)[:12]}")
            continue
        r = put_file(cfg, local, remote)
        print(f"  {name}  {size:.2f} MB  -> {r}")
        if r.startswith("失败"):
            bad += 1

    if not args.dry_run:
        host = f"https://raw.githubusercontent.com/{cfg['owner']}/{cfg['repo']}/{cfg['branch']}/{args.prefix.strip('/')}/update.json"
        print(f"\n验证清单：{host}")
        try:
            rq = urllib.request.Request(host, headers={"User-Agent": "DfyTalk-Publish/1.0"})
            with urllib.request.urlopen(rq, timeout=20) as resp:
                doc = json.loads(resp.read().decode("utf-8"))
            print(f"  版本 {doc.get('version')}，包 {len(doc.get('packages') or [])} 个")
        except Exception as exc:
            print(f"  [warn] 取不到（{exc}）；cdn.jsdelivr 那边可能有缓存，去 purge 一下")
        print(f"  清理缓存：https://purge.jsdelivr.net/gh/{cfg['owner']}/{cfg['repo']}@{cfg['branch']}/{args.prefix.strip('/')}/")
    if bad:
        sys.exit(1)


if __name__ == "__main__":
    main()
