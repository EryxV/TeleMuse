#!/usr/bin/env python3
"""Hardened inbound media fetcher for telegram-muse-bridge.

Security guarantees:
  - Pre-download file_size validation via get-file (default cap 20 MiB).
  - Strict extension & MIME allowlist per media_kind (blocks scripts,
    executables, archives and html). Extension comes from the file name,
    else the declared MIME type, else get-file's file_path; a document
    with no usable type is refused honestly, never guessed as .txt.
  - Magic-byte validation after download; mismatch deletes the file.
  - Isolated 0700 dated directory and 0600 downloaded file permissions.
  - media-index.json (0600, cap 200) maps message_id -> {kind, local_path}
    so reply-to / album / document-button callbacks can find the file
    again; lookups revalidate the path under the media root.
  - Every fetch outcome is appended to queue/media-events.jsonl
    (best-effort) so fetch failures are never invisible.

Lookup mode (no download):
  media-fetch.py --lookup-message-id <mid>
  media-fetch.py --lookup-name <file_name>
"""
import argparse
import fcntl
import hashlib
import json
import mimetypes
import os
import re
import subprocess
import sys
import tempfile
import time
from datetime import datetime
from zoneinfo import ZoneInfo

TEHRAN = ZoneInfo("Asia/Tehran")  # name kept for compatibility
DEFAULT_MEDIA_DIR = os.path.expanduser("~/workspace/telegram-bridge/media")


def _default_helper():
    installed = os.path.expanduser(
        "~/workspace/custom-connectors/custom.telegram-bot/bin/telegram_bot.py")
    if os.path.isfile(installed):
        return installed
    return os.path.expanduser(
        "~/workspace/telegram-bridge/custom-connectors/custom.telegram-bot/bin/telegram_bot.py")


DEFAULT_HELPER = _default_helper()
DEFAULT_MAX_BYTES = 20 * 1024 * 1024
INDEX_CAP = 200

ALLOWED_EXTS = {
    "photo": {".jpg", ".jpeg", ".png", ".webp", ".gif", ".heic"},
    "animation": {".mp4", ".gif", ".webm"},
    "video": {".mp4", ".mov", ".webm", ".mkv"},
    "video_note": {".mp4", ".mov"},
    "voice": {".ogg", ".oga", ".opus", ".mp3", ".m4a", ".wav"},
    "audio": {".mp3", ".m4a", ".wav", ".ogg", ".oga", ".opus", ".flac", ".aac"},
    "sticker": {".webp", ".webm"},
    "document": {
        ".pdf", ".txt", ".md", ".csv", ".json", ".log", ".patch", ".diff",
        ".docx", ".xlsx", ".pptx", ".doc", ".xls", ".ppt", ".odt", ".rtf",
        ".epub", ".png", ".jpg", ".jpeg", ".gif", ".webp", ".heic",
        ".mp4", ".mov", ".mp3", ".ogg", ".opus",
    },
}

# Explicitly refused even if a MIME type claims otherwise.
BLOCKED_EXTS = {
    ".zip", ".tar", ".gz", ".tgz", ".bz2", ".xz", ".7z", ".rar",
    ".exe", ".dll", ".so", ".dylib", ".sh", ".bash", ".zsh", ".bat",
    ".cmd", ".ps1", ".msi", ".dmg", ".pkg", ".deb", ".rpm", ".apk",
    ".jar", ".class", ".html", ".htm", ".xhtml", ".js", ".mjs", ".php",
    ".py", ".rb", ".pl", ".cgi", ".svg",
}

MIME_EXTS = {
    "image/jpeg": ".jpg", "image/png": ".png", "image/gif": ".gif",
    "image/webp": ".webp", "image/heic": ".heic", "image/heif": ".heic",
    "video/mp4": ".mp4", "video/quicktime": ".mov", "video/webm": ".webm",
    "video/x-matroska": ".mkv",
    "audio/mpeg": ".mp3", "audio/ogg": ".ogg", "audio/opus": ".opus",
    "audio/x-opus": ".opus", "audio/mp4": ".m4a", "audio/x-m4a": ".m4a",
    "audio/wav": ".wav", "audio/x-wav": ".wav", "audio/flac": ".flac",
    "audio/aac": ".aac", "audio/x-aac": ".aac",
    "application/pdf": ".pdf", "text/plain": ".txt",
    "text/markdown": ".md", "text/csv": ".csv",
    "application/json": ".json", "text/rtf": ".rtf",
    "application/rtf": ".rtf", "application/epub+zip": ".epub",
    "application/msword": ".doc",
    "application/vnd.ms-excel": ".xls",
    "application/vnd.ms-powerpoint": ".ppt",
    "application/vnd.openxmlformats-officedocument.wordprocessingml.document": ".docx",
    "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet": ".xlsx",
    "application/vnd.openxmlformats-officedocument.presentationml.presentation": ".pptx",
    "application/vnd.oasis.opendocument.text": ".odt",
}

# Kinds whose type is unambiguous even without name/MIME. Documents and
# stickers are deliberately absent: guessing .txt/.webp for them was the
# original bug (a GIF document was saved/rejected under the wrong type).
KIND_DEFAULT_EXT = {
    "photo": ".jpg", "animation": ".mp4", "video": ".mp4",
    "video_note": ".mp4", "voice": ".ogg", "audio": ".mp3",
}

HINTS = {
    "photo": "Inspect the downloaded image directly (read local_path) before replying.",
    "animation": "GIF/animation: extract frames with bin/media-frames.py and read them; a .gif can also be read directly.",
    "voice": "Download safely if needed and reply using media_duration metadata.",
    "audio": "Download safely if needed and reply using title/duration metadata.",
    "sticker": "Read the sticker image directly; for .webm extract frames with bin/media-frames.py.",
    "document": "Extract text with bin/doc-extract.py (txt/pdf/docx/xlsx/...); read images directly; never execute or unzip it.",
    "video": "Extract up to 3 frames with bin/media-frames.py and read them.",
    "video_note": "Extract frames with bin/media-frames.py; treat as a short video message.",
}


_TOKEN_SHAPE = re.compile(r"\b\d{5,}:[A-Za-z0-9_-]{30,}\b")


def _redact(text):
    out = re.sub(r"hsurr:[^\s/\"']+", "hsurr:[redacted]", str(text))
    out = _TOKEN_SHAPE.sub("[redacted-token]", out)
    out = re.sub(r"/bot[^/\s\"']+/", "/bot[redacted]/", out)
    out = re.sub(r"(?i)(authorization\s*[:=]\s*bearer\s+)\S+", r"\1<redacted>", out)
    out = re.sub(r"(?i)\b(token|api[_-]?key|password|passwd|secret)\b(\s*[:=]\s*)\S+",
                 r"\1\2<redacted>", out)
    return re.sub(r"(https?://)[^/@\s:]+:[^/@\s]+@", r"\1<redacted>@", out)


def is_tgs_sticker(kind, file_name="", mime="", remote_path="",
                   is_animated=False):
    """Animated .tgs sticker detection from name/mime/remote ext/flag."""
    if kind != "sticker":
        return False
    if is_animated:
        return True
    if (mime or "").lower() == "application/x-tgsticker":
        return True
    for candidate in (file_name or "", remote_path or ""):
        if os.path.splitext(str(candidate).lower())[1] == ".tgs":
            return True
    return False


def _mime_ext(mime):
    mime = (mime or "").split(";")[0].strip().lower()
    return MIME_EXTS.get(mime)


def _safe_filename(name, kind, message_id, extra_exts=None, mime="",
                   remote_path=""):
    """Return (safe_name, ext) or (None, ext_or_error_tag)."""
    base = os.path.basename((name or "").replace("\\", "/")).strip()
    cleaned = re.sub(r"[^A-Za-z0-9._-]+", "_", base).lstrip(".")
    if len(cleaned) > 80:
        stem, dot, ext0 = cleaned.rpartition(".")
        cleaned = (stem[:80 - len(ext0) - 1] + "." + ext0) if dot and stem else cleaned[:80]
    _, ext = os.path.splitext(cleaned.lower())
    if ext in BLOCKED_EXTS:
        return None, ext
    # Telegram's declared MIME beats a misleading name: a GIF animation
    # is often named .gif while the bytes are mp4 (mime video/mp4).
    # Magic-byte validation after download remains the final gate.
    mime_ext = _mime_ext(mime)
    if ext and mime_ext and mime_ext != ext and mime_ext in ALLOWED_EXTS[kind]:
        cleaned = cleaned[: -len(ext)] + mime_ext
        ext = mime_ext
    if not ext:
        ext = _mime_ext(mime)
        if not ext and remote_path:
            _, rext = os.path.splitext(str(remote_path).lower())
            if rext in ALLOWED_EXTS[kind]:
                ext = rext
        if not ext:
            ext = KIND_DEFAULT_EXT.get(kind)
        if not ext:
            # document/sticker without name, MIME or remote extension:
            # refuse honestly instead of inventing .txt/.webp.
            return None, "unknown_type"
        cleaned = (cleaned or f"{kind}_{message_id}") + ext
    allowed = set(ALLOWED_EXTS[kind])  # config cannot widen the allowlist
    if ext not in allowed:
        return None, ext
    safe_mid = re.sub(r"[^0-9A-Za-z_-]+", "", str(message_id)) or "0"
    return f"{safe_mid}_{cleaned}", ext


def _magic_ok(path, ext):
    with open(path, "rb") as fh:
        head = fh.read(16)
    if ext in (".jpg", ".jpeg"):
        return head[:3] == b"\xff\xd8\xff"
    if ext == ".png":
        return head[:8] == b"\x89PNG\r\n\x1a\n"
    if ext == ".gif":
        return head[:6] in (b"GIF87a", b"GIF89a")
    if ext == ".webp":
        return head[:4] == b"RIFF" and head[8:12] == b"WEBP"
    if ext == ".heic":
        return head[4:8] == b"ftyp" and head[8:12] in (
            b"heic", b"heix", b"hevc", b"mif1", b"msf1", b"heim", b"heis")
    if ext == ".pdf":
        return head[:5] == b"%PDF-"
    if ext in (".docx", ".xlsx", ".pptx", ".epub", ".odt"):
        return head[:4] == b"PK\x03\x04"
    if ext in (".doc", ".xls", ".ppt"):
        return head[:8] == b"\xd0\xcf\x11\xe0\xa1\xb1\x1a\xe1"
    if ext == ".rtf":
        return head[:5] == b"{\\rtf"
    if ext in (".ogg", ".oga", ".opus"):
        return head[:4] == b"OggS"
    if ext == ".mp3":
        return head[:3] == b"ID3" or head[:2] in (b"\xff\xfb", b"\xff\xf3", b"\xff\xf2")
    if ext == ".wav":
        return head[:4] == b"RIFF" and head[8:12] == b"WAVE"
    if ext == ".flac":
        return head[:4] == b"fLaC"
    if ext in (".mp4", ".mov", ".m4a", ".aac"):
        return head[4:8] == b"ftyp" or (ext == ".aac" and head[:2] in (b"\xff\xf1", b"\xff\xf9"))
    if ext in (".webm", ".mkv"):
        return head[:4] == b"\x1aE\xdf\xa3"
    if ext in (".txt", ".md", ".csv", ".json", ".log", ".patch", ".diff"):
        with open(path, "rb") as fh:
            sample = fh.read(DEFAULT_MAX_BYTES + 1)
        if len(sample) > DEFAULT_MAX_BYTES or b"\x00" in sample:
            return False
        try:
            sample.decode("utf-8")
        except UnicodeDecodeError:
            if ext == ".json":
                return False
            # Persian/Arabic Windows text (cp1256) is legitimate.
            try:
                text = sample.decode("cp1256")
            except UnicodeDecodeError:
                return False
            printable = sum(1 for ch in text
                            if ch.isprintable() or ch in "\r\n\t")
            if not text or printable / len(text) < 0.95:
                return False
        if ext == ".json":
            try:
                with open(path, encoding="utf-8") as fh:
                    json.load(fh)
            except (OSError, ValueError):
                return False
        return True
    return False


# --- media index + event log -------------------------------------------

def _index_path(media_dir):
    return os.path.join(media_dir, "media-index.json")


def _parse_last_json(stdout):
    for line in reversed((stdout or "").strip().splitlines()):
        stripped = line.strip()
        if stripped.startswith("{") and stripped.endswith("}"):
            try:
                return json.loads(stripped)
            except ValueError:
                continue
    return None


def _under_root(path, root):
    real = os.path.realpath(path)
    root_real = os.path.realpath(root)
    return real == root_real or real.startswith(root_real + os.sep)


def _load_index(media_dir, quarantine=False):
    path = _index_path(media_dir)
    if not os.path.isfile(path):
        return {}
    try:
        with open(path, encoding="utf-8") as fh:
            data = json.load(fh)
        if isinstance(data, dict) and isinstance(data.get("entries"), dict):
            return {k: v for k, v in data["entries"].items()
                    if isinstance(v, dict)
                    and isinstance(v.get("local_path"), str)}
        raise ValueError("index shape invalid")
    except (OSError, ValueError):
        if quarantine:
            try:
                os.replace(path, f"{path}.corrupt.{int(time.time())}")
            except OSError:
                pass
        return {}


def record_index(media_dir, message_id, kind, local_path, file_name="",
                 file_id="", file_size=None, sha256=""):
    """Record message_id -> entry bound to file_id/size/hash."""
    if os.path.islink(local_path) or not _under_root(local_path, media_dir):
        return False
    os.makedirs(media_dir, exist_ok=True)
    path = _index_path(media_dir)
    try:
        import stat as _stat
        _lfd = os.open(path + ".lock", os.O_CREAT | os.O_RDWR | getattr(os, "O_NOFOLLOW", 0), 0o600)
        if not _stat.S_ISREG(os.fstat(_lfd).st_mode):
            os.close(_lfd)
            raise OSError("lock path is not a regular file")
        with os.fdopen(_lfd, "r+", encoding="utf-8") as lock_fh:
            fcntl.flock(lock_fh.fileno(), fcntl.LOCK_EX)
            entries = _load_index(media_dir, quarantine=True)
            entries[str(message_id)] = {
                "kind": kind, "local_path": os.path.realpath(local_path),
                "file_name": file_name or os.path.basename(local_path),
                "file_id": file_id or "",
                "file_size": file_size,
                "sha256": sha256 or "",
                "ts": time.time(),
            }
            if len(entries) > INDEX_CAP:
                def _ts(kv):
                    v = kv[1].get("ts")
                    return v if isinstance(v, (int, float)) and not isinstance(v, bool) else 0
                entries = dict(sorted(entries.items(), key=_ts)[-INDEX_CAP:])
            fd, tmp = tempfile.mkstemp(dir=media_dir, prefix=".idx-",
                                       suffix=".json")
            try:
                with os.fdopen(fd, "w", encoding="utf-8") as fh:
                    json.dump({"entries": entries}, fh, ensure_ascii=False)
                    fh.flush(); os.fsync(fh.fileno())
                os.chmod(tmp, 0o600)
                os.replace(tmp, path)
            except BaseException:
                try:
                    os.unlink(tmp)
                except OSError:
                    pass
                raise
        return True
    except OSError:
        return False


def lookup_index(media_dir, message_id=None, file_name=None):
    """Return the validated entry or None (path must stay in media root)."""
    entries = _load_index(media_dir)
    entry = None
    if message_id is not None:
        entry = entries.get(str(message_id))
    elif file_name:
        matches = [e for e in entries.values()
                   if isinstance(e, dict) and e.get("file_name") == file_name]
        if matches:
            entry = max(matches, key=lambda e: e.get("ts", 0))
    if not isinstance(entry, dict):
        return None
    local = entry.get("local_path") or ""
    if os.path.islink(local) or not _under_root(local, media_dir) \
            or not os.path.isfile(local):
        return None
    return entry


def cache_valid(entry, file_id, media_dir):
    """Cached copy is reusable only bound to same file_id/size/hash."""
    if not isinstance(entry, dict) or not file_id:
        return False
    if entry.get("file_id") != file_id:
        return False
    local = entry.get("local_path") or ""
    if os.path.islink(local) or not _under_root(local, media_dir) \
            or not os.path.isfile(local):
        return False
    size = entry.get("file_size")
    if isinstance(size, int) and not isinstance(size, bool) and os.path.getsize(local) != size:
        return False
    digest = entry.get("sha256")
    if digest:
        h = hashlib.sha256()
        with open(local, "rb") as fh:
            for chunk in iter(lambda: fh.read(1024 * 1024), b""):
                h.update(chunk)
        if h.hexdigest() != digest:
            return False
    return True


def log_event(media_dir, event):
    """Append one outcome row to queue/media-events.jsonl (best-effort)."""
    try:
        qdir = os.path.join(os.path.dirname(os.path.realpath(media_dir)),
                            "queue")
        if not os.path.isdir(qdir):
            qdir = media_dir
        path = os.path.join(qdir, "media-events.jsonl")
        row = {"ts": round(time.time(), 2)}
        row.update(event)
        import stat as _stat
        _lfd = os.open(path + ".lock", os.O_CREAT | os.O_RDWR | getattr(os, "O_NOFOLLOW", 0), 0o600)
        if not _stat.S_ISREG(os.fstat(_lfd).st_mode):
            os.close(_lfd)
            raise OSError("lock path is not a regular file")
        with os.fdopen(_lfd, "r+", encoding="utf-8") as lock_fh:
            fcntl.flock(lock_fh.fileno(), fcntl.LOCK_EX)
            lines = []
            if os.path.isfile(path):
                with open(path, encoding="utf-8") as fh:
                    lines = [ln for ln in fh.read().splitlines() if ln.strip()]
            lines.append(json.dumps(row, ensure_ascii=False))
            lines = lines[-500:]
            fd, tmp = tempfile.mkstemp(dir=qdir, prefix=".mev-",
                                       suffix=".jsonl")
            try:
                with os.fdopen(fd, "w", encoding="utf-8") as fh:
                    fh.write("\n".join(lines) + "\n")
                    fh.flush(); os.fsync(fh.fileno())
                os.chmod(tmp, 0o600)
                os.replace(tmp, path)
            except BaseException:
                try:
                    os.unlink(tmp)
                except OSError:
                    pass
                raise
    except OSError:
        pass


def _fail(media_dir, kind, message_id, error, code=2, **extra):
    error = _redact(error)[:300]
    out = {"ok": False, "error": error, "kind": kind}
    out.update(extra)
    log_event(media_dir, {"event": "media_fetch", "ok": False,
                          "kind": kind, "message_id": str(message_id),
                          "error": error})
    print(json.dumps(out, ensure_ascii=False))
    return code


def _fetch_thumbnail(args, reason):
    """Oversize/tgs fallback: download the thumbnail honestly labeled."""
    thumb = args.thumbnail_file_id
    if not thumb:
        return None
    day = datetime.now(TEHRAN).strftime("%Y-%m-%d")
    day_dir = os.path.join(args.media_dir, day)
    os.makedirs(day_dir, exist_ok=True)
    try:
        os.chmod(day_dir, 0o700)
    except OSError:
        pass
    safe_mid = re.sub(r"[^0-9A-Za-z_-]+", "", str(args.message_id)) or "0"
    out_path = os.path.join(day_dir, f"{safe_mid}_thumbnail.jpg")
    if os.path.islink(out_path):
        return None
    if os.path.isfile(out_path):
        if _magic_ok(out_path, ".jpg"):
            return out_path
        os.remove(out_path)
    proc = subprocess.run(
        [sys.executable, "-S", args.helper, "download-file", "--file-id", thumb,
         "--out", out_path, "--max-bytes", str(DEFAULT_MAX_BYTES)],
        capture_output=True, text=True, timeout=120)
    if proc.returncode != 0 or not os.path.isfile(out_path) \
            or not _magic_ok(out_path, ".jpg"):
        try:
            os.remove(out_path)
        except OSError:
            pass
        return None
    try:
        os.chmod(out_path, 0o600)
    except OSError:
        pass
    digest = hashlib.sha256()
    with open(out_path, "rb") as fh:
        for chunk in iter(lambda: fh.read(1024 * 1024), b""):
            digest.update(chunk)
    record_index(args.media_dir, args.message_id, args.kind, out_path,
                 file_name=args.file_name or "thumbnail.jpg",
                 file_id=args.file_id,
                 file_size=os.path.getsize(out_path),
                 sha256=digest.hexdigest())
    log_event(args.media_dir, {"event": "media_fetch", "ok": True,
                               "kind": args.kind, "thumbnail": True,
                               "reason": reason,
                               "message_id": str(args.message_id)})
    return out_path


def _thumbnail_result(args, reason, **extra):
    path = _fetch_thumbnail(args, reason)
    if not path:
        return None
    out = {"ok": True, "kind": args.kind, "thumbnail": True,
           "thumbnail_reason": reason, "local_path": path,
           "extension": ".jpg", "mime_type": "image/jpeg",
           "hint": ("Original media could not be fetched (" + reason +
                    "); this is only its thumbnail image — say so honestly.")}
    out.update(extra)
    print(json.dumps(out, ensure_ascii=False))
    return 0


def main():
    ap = argparse.ArgumentParser(description="Hardened Telegram inbound media fetcher")
    ap.add_argument("--file-id", default="")
    ap.add_argument("--kind", choices=list(HINTS.keys()), default="document")
    ap.add_argument("--message-id", default="0")
    ap.add_argument("--file-name", default="")
    ap.add_argument("--mime", default="")
    ap.add_argument("--thumbnail-file-id", default="",
                    help="for .tgs stickers: suggest fetching this instead")
    ap.add_argument("--max-bytes", type=int, default=DEFAULT_MAX_BYTES)
    ap.add_argument("--media-dir", default=DEFAULT_MEDIA_DIR)
    ap.add_argument("--helper", default=DEFAULT_HELPER)
    ap.add_argument("--config", default=os.path.expanduser("~/workspace/telegram-bridge/config.json"))
    ap.add_argument("--lookup-message-id", default=None)
    ap.add_argument("--lookup-name", default=None)
    ap.add_argument("--is-animated", action="store_true",
                    help="sticker is_animated from payload")
    ap.add_argument("--stdin-json", action="store_true",
                    help="read {kind,file_id,message_id,file_name,mime,"
                         "thumbnail_file_id,is_animated} JSON from stdin "
                         "(filenames never interpolated into shell)")
    args = ap.parse_args()
    if args.stdin_json:
        raw_in = sys.stdin.read(65536 + 1)
        if len(raw_in) > 65536:
            print(json.dumps({"ok": False, "error": "stdin_json_too_large"}))
            return 2
        try:
            spec = json.loads(raw_in or "{}")
        except ValueError:
            print(json.dumps({"ok": False, "error": "stdin_json_invalid"}))
            return 2
        if not isinstance(spec, dict):
            print(json.dumps({"ok": False, "error": "stdin_json_not_object"}))
            return 2
        args.kind = spec.get("kind") or args.kind
        if args.kind not in HINTS:
            print(json.dumps({"ok": False, "error": "unknown_kind"}))
            return 2
        args.file_id = str(spec.get("file_id") or "")
        args.message_id = str(spec.get("message_id") or "0")
        args.file_name = str(spec.get("file_name") or "")
        args.mime = str(spec.get("mime") or "")
        args.thumbnail_file_id = str(spec.get("thumbnail_file_id") or "")
        args.is_animated = bool(spec.get("is_animated"))
        if spec.get("lookup_message_id") is not None:
            args.lookup_message_id = str(spec["lookup_message_id"])
    args.max_bytes = min(max(args.max_bytes, 1), DEFAULT_MAX_BYTES)

    if args.lookup_message_id is not None or args.lookup_name:
        entry = lookup_index(args.media_dir,
                             message_id=args.lookup_message_id,
                             file_name=args.lookup_name)
        if entry:
            print(json.dumps({"ok": True, **entry}, ensure_ascii=False))
            return 0
        print(json.dumps({"ok": False, "error": "not_in_media_index"}))
        return 2
    if not args.file_id:
        print(json.dumps({"ok": False, "error": "missing_file_id"}))
        return 2

    # Animated (.tgs) stickers are Lottie JSON gzipped: we cannot render
    # them, so say so honestly and point at the thumbnail instead of
    # saving a mystery file.
    if is_tgs_sticker(args.kind, args.file_name, args.mime,
                      is_animated=args.is_animated):
        got = _thumbnail_result(args, "tgs_sticker")
        if got is not None:
            return got
        return _fail(
            args.media_dir, args.kind, args.message_id,
            "tgs_sticker_not_renderable", code=2,
            hint="Fetch thumbnail_file_id as --kind photo instead.",
            thumbnail_file_id=args.thumbnail_file_id or None)

    if args.config and os.path.isfile(args.config):
        try:
            with open(args.config, encoding="utf-8") as fh:
                _c = json.load(fh)
            cfg_cap = (_c.get("media") or {}).get("max_download_bytes")
            if isinstance(cfg_cap, int) and not isinstance(cfg_cap, bool) and cfg_cap > 0:
                args.max_bytes = min(args.max_bytes, cfg_cap)
        except (OSError, ValueError, TypeError):
            pass

    # get-file first: size cap + remote file_path extension as a type
    # fallback for nameless documents.
    remote_path = ""
    gf = subprocess.run(
        [sys.executable, "-S", args.helper, "get-file", "--file-id", args.file_id],
        capture_output=True, text=True, timeout=30)
    if gf.returncode == 0 and gf.stdout.strip():
        gdata = _parse_last_json(gf.stdout)
        if isinstance(gdata, dict):
            result = gdata.get("result") or {}
            fsize = result.get("file_size")
            remote_path = result.get("file_path") or ""
            if is_tgs_sticker(args.kind, args.file_name, args.mime,
                              remote_path=remote_path,
                              is_animated=args.is_animated):
                got = _thumbnail_result(args, "tgs_sticker")
                if got is not None:
                    return got
                return _fail(
                    args.media_dir, args.kind, args.message_id,
                    "tgs_sticker_not_renderable", code=2,
                    hint="Fetch thumbnail_file_id as --kind photo instead.",
                    thumbnail_file_id=args.thumbnail_file_id or None)
            if isinstance(fsize, int) and not isinstance(fsize, bool) and fsize > args.max_bytes:
                got = _thumbnail_result(args, "oversize", file_size=fsize)
                if got is not None:
                    return got
                return _fail(args.media_dir, args.kind, args.message_id,
                             f"file_too_large:{fsize}>{args.max_bytes}",
                             file_size=fsize,
                             hint="Too large and no thumbnail available; "
                                  "ask the owner to resend smaller.")

    safe_name, ext = _safe_filename(args.file_name, args.kind,
                                    args.message_id, mime=args.mime,
                                    remote_path=remote_path)
    if safe_name is None:
        if ext == "unknown_type":
            return _fail(args.media_dir, args.kind, args.message_id,
                         "unknown_document_type:no name/mime/remote extension",
                         hint="Ask the owner to resend with a file name, "
                              "or pass --mime from the payload.")
        return _fail(args.media_dir, args.kind, args.message_id,
                     f"disallowed_extension:{ext}")

    day = datetime.now(TEHRAN).strftime("%Y-%m-%d")
    day_dir = os.path.join(args.media_dir, day)
    os.makedirs(day_dir, exist_ok=True)
    try:
        os.chmod(day_dir, 0o700)
    except OSError:
        pass
    out_path = os.path.join(day_dir, safe_name)
    if not _under_root(out_path, args.media_dir):
        return _fail(args.media_dir, args.kind, args.message_id,
                     "output_path_outside_media_root")

    # Redelivery: reuse only a copy bound to this file_id/size/hash.
    # A stale or symlinked file at the target path is moved aside.
    existing_entry = lookup_index(args.media_dir,
                                  message_id=args.message_id)
    if os.path.islink(out_path):
        os.remove(out_path)
    elif os.path.isfile(out_path):
        if cache_valid(existing_entry, args.file_id, args.media_dir) \
                and os.path.realpath(existing_entry["local_path"]) == \
                os.path.realpath(out_path) and _magic_ok(out_path, ext):
            log_event(args.media_dir, {"event": "media_fetch", "ok": True,
                                       "kind": args.kind, "cached": True,
                                       "message_id": str(args.message_id)})
            print(json.dumps({
                "ok": True, "cached": True, "kind": args.kind,
                "extension": ext,
                "mime_type": mimetypes.guess_type(safe_name)[0]
                or "application/octet-stream",
                "local_path": out_path, "hint": HINTS[args.kind],
            }, ensure_ascii=False))
            return 0
        os.replace(out_path, f"{out_path}.stale.{int(time.time())}")

    proc = subprocess.run(
        [sys.executable, "-S", args.helper, "download-file", "--file-id", args.file_id,
         "--out", out_path, "--max-bytes", str(args.max_bytes)],
        capture_output=True, text=True, timeout=360)
    if proc.returncode != 0:
        return _fail(args.media_dir, args.kind, args.message_id,
                     (proc.stderr.strip() or proc.stdout.strip())[:300],
                     code=1)
    if not os.path.isfile(out_path):
        return _fail(args.media_dir, args.kind, args.message_id,
                     "helper reported success but no file was downloaded",
                     code=1)
    actual_sz = os.path.getsize(out_path)
    if actual_sz > args.max_bytes:
        os.remove(out_path)
        return _fail(args.media_dir, args.kind, args.message_id,
                     f"file_too_large:{actual_sz}>{args.max_bytes}")
    if not _magic_ok(out_path, ext):
        os.remove(out_path)
        return _fail(args.media_dir, args.kind, args.message_id,
                     f"magic_byte_mismatch:{ext}")
    try:
        os.chmod(out_path, 0o600)
    except OSError:
        pass

    res = _parse_last_json(proc.stdout)
    if not isinstance(res, dict):
        try:
            os.remove(out_path)
        except OSError:
            pass
        return _fail(args.media_dir, args.kind, args.message_id,
                     "helper returned non-JSON output", code=1)
    digest = hashlib.sha256()
    with open(out_path, "rb") as fh:
        for chunk in iter(lambda: fh.read(1024 * 1024), b""):
            digest.update(chunk)
    record_index(args.media_dir, args.message_id, args.kind, out_path,
                 file_name=args.file_name or safe_name,
                 file_id=args.file_id, file_size=actual_sz,
                 sha256=digest.hexdigest())
    log_event(args.media_dir, {"event": "media_fetch", "ok": True,
                               "kind": args.kind,
                               "message_id": str(args.message_id),
                               "bytes": actual_sz})
    res.update({
        "kind": args.kind,
        "extension": ext,
        "mime_type": (args.mime or mimetypes.guess_type(safe_name)[0]
                      or "application/octet-stream"),
        "local_path": out_path,
        "hint": HINTS[args.kind],
    })
    print(json.dumps(res, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    sys.exit(main())
