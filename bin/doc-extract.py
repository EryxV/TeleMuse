#!/usr/bin/env python3
"""Bounded text extraction for inbound Telegram documents.

Reads only files under the bridge media root (downloaded inbound media),
never executes anything and never extracts archives to disk. Supported:
txt/md/csv/json/log/patch/diff/rtf (plain text), pdf (pdftotext with
timeout + page cap), docx (python-docx), xlsx (openpyxl read-only).
Zip-based formats are pre-checked for entry count / uncompressed size
so a zip bomb is refused before parsing. Output is a bounded UTF-8
text file under media/extracts/ (0600) plus a JSON summary on stdout.
"""
import argparse
import hashlib
import html as _html
import json
import os
import re
import subprocess
import sys
import zipfile

DEFAULT_MEDIA_DIR = os.path.expanduser("~/workspace/telegram-bridge/media")
MAX_FILE_BYTES = 20 * 1024 * 1024
MAX_CHARS_CAP = 50000
TEXT_EXTS = {".txt", ".md", ".csv", ".json", ".log", ".patch", ".diff"}
ZIP_EXTS = {".docx", ".xlsx", ".pptx", ".odt", ".epub"}
MAX_ZIP_ENTRIES = 2000
MAX_ZIP_UNCOMPRESSED = 100 * 1024 * 1024
MAX_ZIP_MEMBER_BYTES = 5 * 1024 * 1024


def _under_root(path, root):
    real = os.path.realpath(path)
    root_real = os.path.realpath(root)
    return real.startswith(root_real + os.sep)


def _check_zip(path):
    with zipfile.ZipFile(path) as zf:
        infos = zf.infolist()
        if len(infos) > MAX_ZIP_ENTRIES:
            raise ValueError("too many zip entries")
        if sum(i.file_size for i in infos) > MAX_ZIP_UNCOMPRESSED:
            raise ValueError("uncompressed size over cap")


def _extract_text(path, max_chars):
    fd = os.open(path, os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0))
    with os.fdopen(fd, "rb") as fh:
        raw = fh.read(MAX_FILE_BYTES + 1)
    if len(raw) > MAX_FILE_BYTES:
        raise ValueError("file over 20MiB cap")
    if b"\x00" in raw[:65536]:
        raise ValueError("binary content in text file")
    try:
        return raw.decode("utf-8")[:max_chars]
    except UnicodeDecodeError:
        # Persian/Arabic Windows encoding.
        return raw.decode("cp1256", errors="replace")[:max_chars]


def _extract_rtf(path, max_chars):
    text = _extract_text(path, MAX_FILE_BYTES)
    # Minimal, safe RTF flattening: drop control words/groups, keep text.
    text = re.sub(r"\\par[d]?\b", "\n", text)
    text = re.sub(r"\\'[0-9a-fA-F]{2}", "", text)
    text = re.sub(r"\\[a-zA-Z]+-?\d* ?", "", text)
    text = text.replace("{", "").replace("}", "")
    return re.sub(r"\n{3,}", "\n\n", text).strip()[:max_chars]


def _extract_pdf(path, max_chars, runner=subprocess.run):
    proc = runner(
        ["pdftotext", "-layout", "-f", "1", "-l", "30", "-enc", "UTF-8",
         path, "-"],
        capture_output=True, timeout=25)
    if proc.returncode != 0:
        raise ValueError("pdftotext failed: "
                         + proc.stderr.decode("utf-8", "replace")[:200])
    return proc.stdout.decode("utf-8", errors="replace")[:max_chars]


def _extract_docx(path, max_chars):
    _check_zip(path)
    import docx  # python-docx
    doc = docx.Document(path)
    parts, total = [], 0
    for para in doc.paragraphs:
        if para.text.strip():
            parts.append(para.text); total += len(para.text)
        if total > max_chars:
            break
    if total <= max_chars:
        for table in doc.tables:
            for row in table.rows:
                cells = [c.text.strip() for c in row.cells]
                if any(cells):
                    line = " | ".join(cells)
                    parts.append(line); total += len(line)
                if total > max_chars:
                    break
            if total > max_chars:
                break
    return "\n".join(parts)[:max_chars]


def _extract_xlsx(path, max_chars):
    _check_zip(path)
    import openpyxl
    wb = openpyxl.load_workbook(path, read_only=True, data_only=True)
    parts = []
    total = 0
    try:
        for ws in wb.worksheets[:10]:
            parts.append(f"## {ws.title}")
            for row in ws.iter_rows(values_only=True):
                cells = ["" if c is None else str(c) for c in row]
                if any(cells):
                    line = " | ".join(cells)
                    parts.append(line)
                    total += len(line)
                    if total > max_chars:
                        break
            if total > max_chars:
                break
    finally:
        wb.close()
    return "\n".join(parts)[:max_chars]


def _xml_texts(xml_bytes, cap):
    """Text nodes from XML without a parser attack surface (regex on
    already size-capped zip members; scripts/styles dropped, entities unescaped)."""
    text = xml_bytes.decode("utf-8", errors="replace")
    text = re.sub(r"<(script|style)\b[^>]*>.*?</\1>", "\n", text,
                  flags=re.IGNORECASE | re.DOTALL)
    text = re.sub(r"<[^>]+>", "\n", text)
    text = _html.unescape(text)
    lines = [ln.strip() for ln in text.splitlines() if ln.strip()]
    return "\n".join(lines)[:cap]


def _natural_key(name):
    return [int(p) if p.isdigit() else p.lower() for p in re.split(r"(\d+)", name)]


def _extract_zip_xml(path, max_chars, member_pred):
    _check_zip(path)
    parts, total, read_total = [], 0, 0
    with zipfile.ZipFile(path) as zf:
        for info in sorted(zf.infolist(), key=lambda i: _natural_key(i.filename)):
            if not member_pred(info.filename) or info.file_size > MAX_ZIP_MEMBER_BYTES:
                continue
            # Bound actual decompressed bytes in case the zip header lies.
            with zf.open(info) as zfh:
                raw = zfh.read(MAX_ZIP_MEMBER_BYTES + 1)
            if len(raw) > MAX_ZIP_MEMBER_BYTES:
                raise ValueError("zip member uncompressed size over cap")
            read_total += len(raw)
            if read_total > MAX_ZIP_UNCOMPRESSED:
                raise ValueError("uncompressed size over cap")
            chunk = _xml_texts(raw, max_chars)
            if chunk:
                parts.append(chunk)
                total += len(chunk)
            if total > max_chars:
                break
    return "\n".join(parts)[:max_chars]


def _extract_pptx(path, max_chars):
    return _extract_zip_xml(
        path, max_chars,
        lambda n: re.fullmatch(r"ppt/slides/slide\d+\.xml", n) is not None)


def _extract_odt(path, max_chars):
    return _extract_zip_xml(path, max_chars, lambda n: n == "content.xml")


def _extract_epub(path, max_chars):
    return _extract_zip_xml(
        path, max_chars,
        lambda n: n.lower().endswith((".xhtml", ".html", ".htm")))


EXTRACTORS = {
    ".pdf": _extract_pdf, ".docx": _extract_docx, ".xlsx": _extract_xlsx,
    ".rtf": _extract_rtf, ".pptx": _extract_pptx, ".odt": _extract_odt,
    ".epub": _extract_epub,
}
PARSER_TIMEOUT_SECS = 25


def extract(path, media_dir=DEFAULT_MEDIA_DIR, max_chars=20000,
            out_dir=None):
    """Return dict result; raises ValueError with an honest reason."""
    max_chars = min(max(int(max_chars), 100), MAX_CHARS_CAP)
    if os.path.islink(path) or not os.path.isfile(path):
        raise ValueError("not a regular file")
    real = os.path.realpath(path)
    if not _under_root(real, media_dir):
        raise ValueError("path outside media root")
    if os.path.getsize(real) > MAX_FILE_BYTES:
        raise ValueError("file over 20MiB cap")
    ext = os.path.splitext(real)[1].lower()
    if ext in TEXT_EXTS:
        text = _extract_text(real, max_chars + 1)
    elif ext in EXTRACTORS:
        import signal
        def _timeout(signum, frame):
            raise ValueError("document parser timed out")
        old_handler = signal.signal(signal.SIGALRM, _timeout)
        signal.setitimer(signal.ITIMER_REAL, PARSER_TIMEOUT_SECS)
        try:
            text = EXTRACTORS[ext](real, max_chars + 1)
        finally:
            signal.setitimer(signal.ITIMER_REAL, 0)
            signal.signal(signal.SIGALRM, old_handler)
    else:
        raise ValueError(f"unsupported document type: {ext or '(none)'}")
    truncated = len(text) > max_chars
    text = text[:max_chars]
    out_dir = out_dir or os.path.join(media_dir, "extracts")
    os.makedirs(out_dir, exist_ok=True)
    try:
        os.chmod(out_dir, 0o700)
    except OSError:
        pass
    digest = hashlib.sha256(real.encode()).hexdigest()[:12]
    stem = re.sub(r"[^A-Za-z0-9._-]+", "_",
                  os.path.splitext(os.path.basename(real))[0])[:60]
    out_path = os.path.join(out_dir, f"{stem}-{digest}.txt")
    if os.path.islink(out_path):
        raise ValueError("extract output target is a symlink")
    fd = os.open(out_path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC
                 | getattr(os, "O_NOFOLLOW", 0), 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as fh:
        fh.write(text)
    os.chmod(out_path, 0o600)
    result = {"ok": True, "format": ext.lstrip("."), "text_path": out_path,
              "chars": len(text), "truncated": truncated,
              "preview": text[:500]}
    if not text.strip():
        result["empty_text"] = True
        result["hint"] = ("No extractable text (scanned PDF/image-only "
                          "document?). Say so honestly; ask the owner to "
                          "resend as a photo if they want it read.")
    return result


def main(argv=None):
    ap = argparse.ArgumentParser(description="Bounded document text extraction")
    ap.add_argument("--path", required=True)
    ap.add_argument("--media-dir", default=DEFAULT_MEDIA_DIR)
    ap.add_argument("--max-chars", type=int, default=20000)
    ap.add_argument("--out-dir", default=None)
    args = ap.parse_args(argv)
    try:
        out = extract(args.path, media_dir=args.media_dir,
                      max_chars=args.max_chars, out_dir=args.out_dir)
    except Exception as exc:  # honest error, never a stack trace to user
        print(json.dumps({"ok": False, "error": str(exc)[:300]},
                         ensure_ascii=False))
        return 2
    print(json.dumps(out, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    sys.exit(main())
