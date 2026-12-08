# -*- coding: utf-8 -*-
"""把 dist/ 里的更新清单和补丁包传到 Cloudflare R2。

用法（在 打包 目录下）：
    python upload_r2.py                # 传 dist/ 里全部文件
    python upload_r2.py --dry-run      # 只列要传什么，不真传
    python upload_r2.py --dist dist --config keys/r2.json

凭据放 打包\\keys\\r2.json（不进仓库、不随包发）：
    {
      "account_id": "xxxxxxxxxxxxxxxx",
      "bucket": "dfy-talk",
      "access_key_id": "....",
      "secret_access_key": "....",
      "public_base": "https://pub-xxxxxxxx.r2.dev/"
    }

R2 是 S3 兼容的，endpoint 用 https://<account_id>.r2.cloudflarestorage.com。
"""
from __future__ import annotations

import argparse
import hashlib
import json
import mimetypes
import pathlib
import sys
import urllib.request

HERE = pathlib.Path(__file__).resolve().parent

# 清单必须让客户端每次都拿到最新的；补丁包内容不变，可以长缓存。
CACHE = {
    "update.json": "public, max-age=60, must-revalidate",
    "default": "public, max-age=31536000, immutable",
}


def load_cfg(path: pathlib.Path) -> dict:
    if not path.is_file():
        raise SystemExit(
            f"找不到 {path}\n"
            "先建一份，填上 R2 的 account_id / bucket / access_key_id / secret_access_key / public_base。")
    cfg = json.loads(path.read_text("utf-8"))
    need = ["account_id", "bucket", "access_key_id", "secret_access_key"]
    miss = [k for k in need if not cfg.get(k)]
    if miss:
        raise SystemExit(f"{path} 里缺字段：{', '.join(miss)}")
    return cfg


def md5_of(path: pathlib.Path) -> str:
    h = hashlib.md5()
    with path.open("rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--dist", default="dist")
    ap.add_argument("--config", default="keys/r2.json")
    ap.add_argument("--prefix", default="dist/", help="R2 里的目录前缀")
    ap.add_argument("--dry-run", action="store_true")
    args = ap.parse_args()

    dist = (HERE / args.dist).resolve()
    if not dist.is_dir():
        raise SystemExit(f"没有这个目录：{dist}（先跑 make_update.py）")
    files = sorted(p for p in dist.rglob("*") if p.is_file())
    if not files:
        raise SystemExit(f"{dist} 是空的")
    total = sum(p.stat().st_size for p in files)
    print(f"要传 {len(files)} 个文件 / {total / 1048576:.1f} MB → r2://…/{args.prefix}")
    for p in files:
        print("   ", p.relative_to(dist).as_posix(), f"{p.stat().st_size/1024:.0f} KB")
    if args.dry_run:
        return

    cfg = load_cfg((HERE / args.config).resolve())
    try:
        import boto3  # noqa: PLC0415
        from botocore.config import Config  # noqa: PLC0415
    except ImportError:
        raise SystemExit("缺 boto3：先 pip install boto3") from None

    s3 = boto3.client(
        "s3",
        endpoint_url=f"https://{cfg['account_id']}.r2.cloudflarestorage.com",
        aws_access_key_id=cfg["access_key_id"],
        aws_secret_access_key=cfg["secret_access_key"],
        region_name="auto",
        config=Config(signature_version="s3v4"),
    )

    for p in files:
        rel = p.relative_to(dist).as_posix()
        key = args.prefix.rstrip("/") + "/" + rel
        ctype = mimetypes.guess_type(rel)[0] or "application/octet-stream"
        if rel.endswith(".json"):
            ctype = "application/json; charset=utf-8"
        s3.upload_file(
            str(p), cfg["bucket"], key,
            ExtraArgs={
                "ContentType": ctype,
                "CacheControl": CACHE.get(rel, CACHE["default"]),
                "Metadata": {"md5": md5_of(p)},
            },
        )
        print("  ↑", key)

    base = (cfg.get("public_base") or "").rstrip("/") + "/"
    if not base.startswith("http"):
        print("提示：没填 public_base，跳过外网连通性检查")
        return
    url = base + args.prefix.strip("/") + "/update.json"
    import time  # noqa: PLC0415
    last = ""
    # r2.dev 会 403 掉默认的 Python-urllib UA，必须带个正经 UA 才给读。
    req_headers = {"User-Agent": "DfyTalk-Updater/1.0"}
    for i in range(6):          # r2.dev 刚打开时边缘节点要同步几秒，别一次 403 就报错
        try:
            req = urllib.request.Request(url, headers=req_headers)
            with urllib.request.urlopen(req, timeout=10) as r:
                doc = json.loads(r.read().decode("utf-8"))
            print(f"外网能取到清单：{url}\n  版本 {doc.get('version')}，包 {len(doc.get('packages') or [])} 个")
            return
        except Exception as exc:  # noqa: BLE001
            last = str(exc)
            time.sleep(2)
    print(f"[warn] 传上去了，但外网取不到 {url}（{last}）")
    print("      检查 R2 的 Public access 是否打开，或改用自定义域名填进 public_base")


if __name__ == "__main__":
    sys.exit(main())
