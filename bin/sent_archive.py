#!/usr/bin/env python3
"""Archive of sent reply texts for mechanical export buttons.

reply.py --export-buttons stores the exact reply text here (0600,
cap 200, 7-day TTL) before sending, and the one-time buttons carry
only an opaque entry id (export_md:<id> / export_file:<id>). When the
owner presses one, mechanical.py revalidates the entry (exists, not
expired, owner chat, sha256 of text matches) and writes the export
file under outbox/exports/ — the button itself authorizes nothing
beyond re-sending the owner's own already-delivered text as a file.
"""
import fcntl
import hashlib
import json
import os
import secrets
import tempfile
import time

CAP = 200
TTL_SECS = 7 * 86400
MAX_TEXT = 100000


def archive_path(base_dir):
    return os.path.join(base_dir, "queue", "sent-archive.json")


def _load(base_dir, quarantine=False):
    path = archive_path(base_dir)
    if not os.path.isfile(path):
        return {}
    try:
        with open(path, encoding="utf-8") as fh:
            data = json.load(fh)
        if isinstance(data, dict) and isinstance(data.get("entries"), dict):
            return {k: v for k, v in data["entries"].items()
                    if isinstance(v, dict)}
        raise ValueError("archive shape invalid")
    except (OSError, ValueError):
        if quarantine:
            try:
                os.replace(path, f"{path}.corrupt.{int(time.time())}")
            except OSError:
                pass
        return {}


def _save(base_dir, entries):
    path = archive_path(base_dir)
    if os.path.islink(path):
        raise ValueError("archive target is a symlink")
    os.makedirs(os.path.dirname(path), exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=os.path.dirname(path), prefix=".arch-",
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


def _num(v):
    return v if isinstance(v, (int, float)) and not isinstance(v, bool) else 0


def _prune(entries, now):
    entries = {k: v for k, v in entries.items()
               if isinstance(v, dict) and _num(v.get("expires_at")) > now}
    if len(entries) > CAP:
        entries = dict(sorted(entries.items(),
                              key=lambda kv: _num(kv[1].get("ts")))[-CAP:])
    return entries


def _locked(base_dir, fn):
    path = archive_path(base_dir)
    os.makedirs(os.path.dirname(path), exist_ok=True)
    import stat as _stat
    _lfd = os.open(path + ".lock", os.O_CREAT | os.O_RDWR | getattr(os, "O_NOFOLLOW", 0), 0o600)
    if not _stat.S_ISREG(os.fstat(_lfd).st_mode):
        os.close(_lfd)
        raise OSError("lock path is not a regular file")
    with os.fdopen(_lfd, "r+", encoding="utf-8") as lock_fh:
        fcntl.flock(lock_fh.fileno(), fcntl.LOCK_EX)
        try:
            entries = _prune(_load(base_dir, quarantine=True), time.time())
            result = fn(entries)
            _save(base_dir, _prune(entries, time.time()))
            return result
        finally:
            fcntl.flock(lock_fh.fileno(), fcntl.LOCK_UN)


def create(base_dir, chat_id, text):
    """Store text, return opaque entry id (button action suffix)."""
    text = str(text)[:MAX_TEXT]
    entry_id = secrets.token_urlsafe(12)
    now = time.time()
    def _add(entries):
        entries[entry_id] = {
            "chat_id": int(chat_id), "text": text,
            "sha256": hashlib.sha256(text.encode()).hexdigest(),
            "ts": now, "expires_at": now + TTL_SECS, "message_ids": [],
        }
        return entry_id
    return _locked(base_dir, _add)


def finalize(base_dir, entry_id, message_ids):
    def _fin(entries):
        if entry_id in entries:
            entries[entry_id]["message_ids"] = list(message_ids or [])
        return entry_id in entries
    return _locked(base_dir, _fin)


def remove(base_dir, entry_id):
    def _rm(entries):
        return entries.pop(entry_id, None) is not None
    return _locked(base_dir, _rm)


def load_valid(base_dir, entry_id, chat_id, now=None):
    """Entry only if unexpired, owner chat, and text hash revalidates."""
    now = now or time.time()
    entry = _load(base_dir).get(entry_id)
    if not isinstance(entry, dict):
        return None
    if _num(entry.get("expires_at")) <= now:
        return None
    if isinstance(entry.get("chat_id"), bool) \
            or entry.get("chat_id") != int(chat_id) \
            or not isinstance(entry.get("sha256"), str):
        return None
    text = entry.get("text")
    if not isinstance(text, str) or not text:
        return None
    if hashlib.sha256(text.encode()).hexdigest() != entry.get("sha256"):
        return None
    return entry


def export_buttons(entry_id):
    return [[{"text": "📄 فایل متن", "action": f"export_file:{entry_id}"},
             {"text": "📝 مارک‌داون", "action": f"export_md:{entry_id}"}]]
