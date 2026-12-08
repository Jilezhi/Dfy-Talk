"""把她收到的文件读成文字。

QQ 和面板两条线共用这一份：能直读的直接读，PDF / Word / Excel / PPT
在压缩包里抽正文，压缩包列个目录，剩下的只报名字和大小。
只用标准库 —— 程序是打包好的，装不了 pypdf / openpyxl 这类第三方库。
"""

from __future__ import annotations

import io
import re
import zipfile
import zlib
from pathlib import Path

IMG_EXT = (".png", ".jpg", ".jpeg", ".webp", ".gif", ".bmp")

TEXT_EXT = (
    ".txt", ".md", ".markdown", ".rst", ".log", ".csv", ".tsv",
    ".json", ".jsonl", ".yaml", ".yml", ".toml", ".ini", ".cfg", ".conf", ".env",
    ".xml", ".html", ".htm", ".css", ".scss", ".less", ".svg",
    ".py", ".js", ".mjs", ".ts", ".tsx", ".jsx", ".vue", ".go", ".rs",
    ".java", ".kt", ".c", ".h", ".cpp", ".hpp", ".cs", ".php", ".rb",
    ".lua", ".sql", ".sh", ".bash", ".zsh", ".bat", ".cmd", ".ps1",
    ".m", ".swift", ".r", ".pl", ".scala", ".dart", ".tex", ".srt", ".ass",
)

DOC_EXT = (".pdf", ".docx", ".xlsx", ".pptx")
LEGACY_DOC_EXT = (".doc", ".xls", ".ppt")
ARCHIVE_EXT = (".zip",)
AUDIO_EXT = (".mp3", ".wav", ".m4a", ".flac", ".ogg", ".amr", ".silk", ".aac")
VIDEO_EXT = (".mp4", ".mov", ".mkv", ".avi", ".webm", ".flv")

# 面板回形针的 title 用这一句（太长反而看不完）
HINT = ("图片：png / jpg / jpeg / webp / gif / bmp\n"
        "文档：pdf / docx / xlsx / pptx / txt / md / csv\n"
        "代码与配置：py / js / ts / json / yaml / xml / html / css / sql …\n"
        "压缩包：zip（只列目录）；doc / xls / ppt 老格式只认文件名\n"
        "单个文件不超过 20MB")


def kind_of(path: str | Path) -> str:
    ext = Path(path).suffix.lower()
    if ext in IMG_EXT:
        return "image"
    if ext in TEXT_EXT:
        return "text"
    if ext in DOC_EXT or ext in LEGACY_DOC_EXT:
        return "doc"
    if ext in ARCHIVE_EXT:
        return "archive"
    if ext in AUDIO_EXT:
        return "audio"
    if ext in VIDEO_EXT:
        return "video"
    return "other"


def _decode(raw: bytes) -> str:
    for enc in ("utf-8-sig", "utf-8", "gbk", "gb18030"):
        try:
            return raw.decode(enc)
        except UnicodeDecodeError:
            continue
    try:
        from charset_normalizer import from_bytes          # noqa: PLC0415
        best = from_bytes(raw).best()
        if best is not None:
            return str(best)
    except Exception:  # noqa: BLE001
        pass
    return raw.decode("utf-8", "replace")


def _clip(text: str, limit: int) -> str:
    text = re.sub(r"\n{3,}", "\n\n", (text or "").strip())
    return text[:limit]


def _xml_text(xml: str, para_tags: tuple[str, ...] = ()) -> str:
    """粗暴但够用：把标签剥掉，段落标签换成换行。"""
    for tag in para_tags:
        xml = xml.replace(f"</{tag}>", "\n")
    xml = re.sub(r"<[^>]+>", "", xml)
    xml = (xml.replace("&amp;", "&").replace("&lt;", "<").replace("&gt;", ">")
              .replace("&quot;", '"').replace("&apos;", "'")
              .replace("&#10;", "\n").replace("&nbsp;", " "))
    return xml


def _read_docx(raw: bytes, limit: int) -> str:
    with zipfile.ZipFile(io.BytesIO(raw)) as zf:
        name = "word/document.xml"
        if name not in zf.namelist():
            return ""
        xml = zf.read(name).decode("utf-8", "replace")
    xml = xml.replace("</w:p>", "\n").replace("<w:tab/>", "\t").replace("<w:br/>", "\n")
    return _xml_text(xml)


def _read_pptx(raw: bytes, limit: int) -> str:
    out: list[str] = []
    with zipfile.ZipFile(io.BytesIO(raw)) as zf:
        slides = sorted(n for n in zf.namelist()
                        if re.match(r"ppt/slides/slide\d+\.xml$", n))
        for i, n in enumerate(slides, 1):
            xml = zf.read(n).decode("utf-8", "replace")
            body = _xml_text(xml.replace("</a:p>", "\n"), ("a:p",))
            body = "\n".join(ln.strip() for ln in body.splitlines() if ln.strip())
            if body:
                out.append(f"第 {i} 张：\n{body}")
            if sum(len(x) for x in out) > limit:
                break
    return "\n\n".join(out)


def _read_xlsx(raw: bytes, limit: int) -> str:
    with zipfile.ZipFile(io.BytesIO(raw)) as zf:
        names = zf.namelist()
        shared: list[str] = []
        if "xl/sharedStrings.xml" in names:
            sx = zf.read("xl/sharedStrings.xml").decode("utf-8", "replace")
            for si in re.findall(r"<si>(.*?)</si>", sx, re.S):
                shared.append(_xml_text(si).strip())
        sheets = sorted(n for n in names if re.match(r"xl/worksheets/sheet\d+\.xml$", n))
        parts: list[str] = []
        for idx, n in enumerate(sheets, 1):
            xml = zf.read(n).decode("utf-8", "replace")
            lines: list[str] = []
            for row in re.findall(r"<row[^>]*>(.*?)</row>", xml, re.S):
                cells: list[str] = []
                for cell in re.findall(r"<c[^>]*?(?:/>|>.*?</c>)", row, re.S):
                    t = re.search(r'\bt="(\w+)"', cell)
                    v = re.search(r"<v>(.*?)</v>", cell, re.S)
                    isx = re.findall(r"<is>(.*?)</is>", cell, re.S)
                    val = ""
                    if t and t.group(1) == "s" and v:
                        try:
                            val = shared[int(v.group(1))]
                        except (ValueError, IndexError):
                            val = ""
                    elif isx:
                        val = _xml_text(isx[0]).strip()
                    elif v:
                        val = _xml_text(v.group(1)).strip()
                    cells.append(val)
                while cells and not cells[-1]:
                    cells.pop()
                if any(cells):
                    lines.append("\t".join(cells))
                if sum(len(x) for x in lines) > limit:
                    break
            if lines:
                parts.append(f"[表{idx}]\n" + "\n".join(lines))
        return "\n\n".join(parts)


# ---------------------------------------------------------------- PDF
# 没有第三方库，只能自己解：找 stream、解 FlateDecode、从 BT/ET 里捞 Tj/TJ 的字符串。
# 只对「有文字层的 PDF」有效，扫描件抽不出来 —— 抽不出就直说，别编。

def _pdf_streams(raw: bytes):
    for m in re.finditer(rb"stream\r?\n", raw):
        start = m.end()
        end = raw.find(b"endstream", start)
        if end < 0:
            continue
        blob = raw[start:end]
        try:
            yield zlib.decompress(blob)
        except zlib.error:
            yield blob


def _pdf_unescape(s: bytes) -> str:
    out = bytearray()
    i = 0
    while i < len(s):
        c = s[i]
        if c == 0x5C and i + 1 < len(s):        # 反斜杠
            nxt = s[i + 1]
            mapping = {0x6E: 10, 0x72: 13, 0x74: 9, 0x62: 8, 0x66: 12,
                       0x28: 40, 0x29: 41, 0x5C: 92}
            if nxt in mapping:
                out.append(mapping[nxt])
                i += 2
                continue
            if 0x30 <= nxt <= 0x37:             # 八进制
                oct_digits = s[i + 1:i + 4]
                keep = 0
                while keep < len(oct_digits) and 0x30 <= oct_digits[keep] <= 0x37:
                    keep += 1
                out.append(int(oct_digits[:keep], 8) & 0xFF)
                i += 1 + keep
                continue
            i += 2
            continue
        out.append(c)
        i += 1
    if out[:2] == b"\xfe\xff":
        return out[2:].decode("utf-16-be", "ignore")
    raw = bytes(out)
    # 中文 PDF 常见做法：文字本身就是 UTF-16BE 的字节（没有 BOM）
    if len(raw) >= 2 and len(raw) % 2 == 0 and raw[0] == 0 and raw[1] != 0:
        try:
            return raw.decode("utf-16-be")
        except UnicodeDecodeError:
            pass
    return raw.decode("latin-1", "ignore")


def _pdf_hex(hexbytes: bytes) -> str:
    digits = re.sub(rb"[^0-9A-Fa-f]", b"", hexbytes)
    if len(digits) % 2:
        digits += b"0"
    try:
        raw = bytes.fromhex(digits.decode("ascii"))
    except ValueError:
        return ""
    return raw.decode("utf-16-be", "ignore") if len(raw) % 2 == 0 else raw.decode("latin-1", "ignore")


_PDF_TOKEN = re.compile(rb"\((?:\\.|[^\\()])*\)|<[0-9A-Fa-f\s]*>|\bT[dD]\b|\bT\*|\bTJ\b|\bTj\b")


def _read_pdf(raw: bytes, limit: int) -> str:
    chunks: list[str] = []
    for data in _pdf_streams(raw):
        if b"BT" not in data:
            continue
        for block in re.findall(rb"BT(.*?)ET", data, re.S):
            line: list[str] = []
            for m in _PDF_TOKEN.finditer(block):
                tok = m.group(0)
                if tok in (b"Td", b"TD", b"T*"):
                    line.append("\n")
                elif tok.startswith(b"("):
                    line.append(_pdf_unescape(tok[1:-1]))
                elif tok.startswith(b"<"):
                    line.append(_pdf_hex(tok[1:-1]))
            text = "".join(line).strip()
            if text:
                chunks.append(text)
        if sum(len(c) for c in chunks) > limit:
            break
    text = "\n".join(chunks)
    text = re.sub(r"[ \t]{2,}", " ", text)
    return text


def _read_legacy(raw: bytes, limit: int) -> str:
    """老格式 doc / xls / ppt：没有结构化解析，就把里面成段的文字捞出来。

    OLE 里正文多以 UTF-16LE 存，也有 ASCII。做法是整块按两种编码各解一遍，
    挑出连续可读的片段，去掉填充用的同一字符。抽得不全，但比只有文件名强 ——
    调用方会说明这是粗略抽的。
    """
    keep = re.compile(r"[\u4e00-\u9fff\u3040-\u30ffa-zA-Z0-9"
                      r"，。、；：！？（）《》“”‘’—…·\-\s]{6,}")
    runs: list[str] = []
    for enc in ("utf-16-le", "latin-1"):
        try:
            text = raw.decode(enc, "ignore")
        except Exception:  # noqa: BLE001
            continue
        runs.extend(m.group(0) for m in keep.finditer(text))
    seen: set[str] = set()
    out: list[str] = []
    total = 0
    for t in runs:
        t = re.sub(r"\s+", " ", t).strip()
        if len(t) < 6:
            continue
        # 填充值、乱码：同一个字符占了一大半的直接丢
        head = t[:48]
        if head.count(max(set(head), key=head.count)) > len(head) * 0.6:
            continue
        if head in seen:
            continue
        seen.add(head)
        out.append(t)
        total += len(t)
        if total > limit:
            break
    return "\n".join(out)


def _read_zip(raw: bytes, limit: int) -> str:
    try:
        with zipfile.ZipFile(io.BytesIO(raw)) as zf:
            rows = [f"{i.filename}  ({max(1, i.file_size // 1024)}KB)"
                    for i in zf.infolist() if not i.is_dir()]
    except Exception:  # noqa: BLE001
        return ""
    head = rows[:60]
    more = f"\n…还有 {len(rows) - len(head)} 个文件" if len(rows) > len(head) else ""
    return "压缩包里的文件：\n" + "\n".join(head) + more


def read_file(path: str | Path, limit: int = 6000) -> tuple[str, str]:
    """读一个文件，返回 (kind, 文字)。

    kind: image / text / doc / archive / audio / video / other
    图片不读内容（交给视觉），把 kind 交给调用方处理。
    """
    p = Path(path)
    kind = kind_of(p)
    if kind == "image":
        return kind, ""
    try:
        raw = p.read_bytes()
    except OSError:
        return kind, ""
    try:
        if kind == "text":
            return kind, _clip(_decode(raw), limit)
        if p.suffix.lower() == ".pdf":
            return kind, _clip(_read_pdf(raw, limit), limit)
        if p.suffix.lower() == ".docx":
            return kind, _clip(_read_docx(raw, limit), limit)
        if p.suffix.lower() == ".xlsx":
            return kind, _clip(_read_xlsx(raw, limit), limit)
        if p.suffix.lower() == ".pptx":
            return kind, _clip(_read_pptx(raw, limit), limit)
        if kind == "archive":
            return kind, _clip(_read_zip(raw, limit), limit)
        if p.suffix.lower() in LEGACY_DOC_EXT:
            body = _clip(_read_legacy(raw, limit), limit)
            if body:
                return kind, "（老格式，粗抽出来的文字，可能不全）\n" + body
            return kind, ""
    except Exception:  # noqa: BLE001
        return kind, ""
    return kind, ""


def describe(path: str | Path) -> str:
    """给一句「这个文件是什么、多大、读没读出来」。"""
    p = Path(path)
    try:
        kb = max(1, p.stat().st_size // 1024)
    except OSError:
        kb = 0
    kind = kind_of(p)
    label = {"image": "图片", "text": "文本", "doc": "文档",
             "archive": "压缩包", "audio": "语音", "video": "视频"}.get(kind, "文件")
    return f"{label} · {kb}KB"
