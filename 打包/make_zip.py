from __future__ import annotations

import argparse
import hashlib
import pathlib
import time
import zipfile


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--dir", required=True)
    ap.add_argument("--out", required=True)
    ap.add_argument("--level", type=int, default=6)
    args = ap.parse_args()

    src = pathlib.Path(args.dir).resolve()
    out = pathlib.Path(args.out).resolve()
    if not src.is_dir():
        raise SystemExit(f"没有这个目录：{src}")
    if out.exists():
        out.unlink()

    files = [p for p in src.rglob("*") if p.is_file()]
    total = sum(p.stat().st_size for p in files)
    print(f"待压 {len(files)} 个文件 / {total/1073741824:.2f} GB -> {out.name}", flush=True)

    t0 = time.time()
    done = 0
    with zipfile.ZipFile(out, "w", zipfile.ZIP_DEFLATED, compresslevel=args.level) as z:
        for p in files:
            rel = p.relative_to(src).as_posix()
            arc = f"{src.name}/{rel}"
            z.write(p, arc)
            done += p.stat().st_size
            if done % (400 << 20) < (10 << 20):
                el = time.time() - t0
                print(f"  {done/1073741824:.2f}/{total/1073741824:.2f} GB  {el:.0f}s", flush=True)

    size = out.stat().st_size
    h = hashlib.sha256()
    with out.open("rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    print(f"完成：{out}  {size/1073741824:.2f} GB  用时 {time.time()-t0:.0f}s")
    print(f"SHA256 {h.hexdigest()}")


if __name__ == "__main__":
    main()
