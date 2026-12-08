from __future__ import annotations

import argparse
import json
import pathlib
import time

import requests
import urllib3

urllib3.disable_warnings()

HERE = pathlib.Path(__file__).resolve().parent
CFG = HERE / "keys" / "github.json"
API = "https://api.github.com"
UPLOADS = "https://uploads.github.com"

STATE = {"verify": True}


def cfg() -> dict:
    doc = json.loads(CFG.read_text("utf-8"))
    if not doc.get("token"):
        raise SystemExit("keys/github.json 里 token 没填")
    doc.setdefault("branch", "main")
    return doc


def headers(c: dict) -> dict:
    return {
        "Authorization": "Bearer " + c["token"],
        "Accept": "application/vnd.github+json",
        "User-Agent": "DfyTalk-Publish/1.0",
        "X-GitHub-Api-Version": "2022-11-28",
    }


def call(method: str, url: str, timeout=40, **kw):
    kw.setdefault("headers", {})
    try:
        return requests.request(method, url, timeout=timeout, verify=STATE["verify"], **kw)
    except requests.exceptions.SSLError:
        if not STATE["verify"]:
            raise
        STATE["verify"] = False
        print("  [warn] 本机证书链不全，改用不校验证书重试（只影响这一次）")
        return requests.request(method, url, timeout=timeout, verify=False, **kw)


def find_release(c: dict, tag: str):
    r = call("GET", f"{API}/repos/{c['owner']}/{c['repo']}/releases/tags/{tag}", headers=headers(c))
    if r.status_code == 200:
        return r.json()
    r = call("GET", f"{API}/repos/{c['owner']}/{c['repo']}/releases",
             params={"per_page": 30}, headers=headers(c))
    if r.status_code == 200:
        for x in r.json():
            if x.get("tag_name") == tag:
                return x
    return None


def create_release(c: dict, tag: str, name: str, body: str, draft: bool, target: str) -> dict:
    payload = {"tag_name": tag, "name": name, "body": body,
               "draft": draft, "prerelease": False, "target_commitish": target}
    r = call("POST", f"{API}/repos/{c['owner']}/{c['repo']}/releases",
             headers={**headers(c), "Content-Type": "application/json"}, json=payload)
    if r.status_code not in (200, 201):
        raise SystemExit(f"建 Release 失败 {r.status_code} {r.text[:300]}")
    return r.json()


def patch_release(c: dict, rid: int, **kw) -> dict:
    r = call("PATCH", f"{API}/repos/{c['owner']}/{c['repo']}/releases/{rid}",
             headers={**headers(c), "Content-Type": "application/json"}, json=kw)
    if r.status_code != 200:
        raise SystemExit(f"改 Release 失败 {r.status_code} {r.text[:300]}")
    return r.json()


def existing_assets(rel: dict) -> dict:
    return {a["name"]: a for a in rel.get("assets") or []}


def upload(c: dict, rid: int, path: pathlib.Path) -> None:
    size = path.stat().st_size
    url = f"{UPLOADS}/repos/{c['owner']}/{c['repo']}/releases/{rid}/assets"
    print(f"  {path.name}  {size/1048576:.1f} MB 上传中…", flush=True)
    t0 = time.time()
    with path.open("rb") as f:
        r = call("POST", url, timeout=(30, 1800), params={"name": path.name},
                 headers={**headers(c), "Content-Type": "application/zip"}, data=f)
    if r.status_code not in (200, 201):
        print(f"  [warn] 失败 {r.status_code} {r.text[:200]}")
        return
    d = r.json()
    print(f"  ok {d['name']} {d['size']/1048576:.1f} MB  用时 {time.time()-t0:.0f}s")


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--tag", required=True)
    ap.add_argument("--name", required=True)
    ap.add_argument("--body-file", required=True)
    ap.add_argument("--asset", action="append", default=[])
    ap.add_argument("--draft", action="store_true")
    ap.add_argument("--publish", action="store_true")
    ap.add_argument("--update-body", action="store_true")
    ap.add_argument("--replace-asset", action="store_true",
                    help="同名附件先删再传（覆盖发布用）")
    args = ap.parse_args()

    c = cfg()
    body = pathlib.Path(args.body_file).read_text("utf-8")
    rel = find_release(c, args.tag)

    if rel is None:
        rel = create_release(c, args.tag, args.name, body,
                             args.draft or not args.publish, c["branch"])
        print(f"新建 Release {rel['tag_name']} id={rel['id']} draft={rel['draft']}")
    else:
        print(f"Release 已存在 {rel['tag_name']} id={rel['id']} draft={rel['draft']}")
        if args.update_body:
            rel = patch_release(c, rel["id"], body=body, name=args.name)
            print("正文已更新")

    have = existing_assets(rel)
    for p in args.asset:
        path = pathlib.Path(p)
        if not path.is_file():
            print(f"  跳过 {path.name}（文件不存在）")
            continue
        if path.name in have:
            if not args.replace_asset:
                print(f"  {path.name} 已在 Release 里（{have[path.name]['size']/1048576:.1f} MB），跳过")
                continue
            r = call("DELETE", f"{API}/repos/{c['owner']}/{c['repo']}/releases/assets/{have[path.name]['id']}",
                     headers=headers(c))
            print(f"  删掉旧附件 {path.name}（{have[path.name]['size']/1048576:.1f} MB）-> {r.status_code}")
        upload(c, rel["id"], path)

    if args.publish:
        rel = patch_release(c, rel["id"], draft=False)
        print(f"已发布：{rel['html_url']}")
    else:
        print(f"仍是草稿：{rel['html_url']}")


if __name__ == "__main__":
    main()
