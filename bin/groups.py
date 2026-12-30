#!/usr/bin/env python3
"""Fail-closed registry and helpers for optional group chat mode in TeleMuse.

Storage: <base_dir>/state/groups.json (mode 0600, flock, O_NOFOLLOW, S_ISREG,
atomic temp-file + fsync + os.replace, bounded to 64 KiB and 50 groups).

Groups are chat-only on the Telegram side (no callbacks, buttons, files/media,
reactions, or mechanical DM commands) and block terminal/VPS/local-file/private
account actions. Safe internet and read-only informational tools (e.g. web
search, calculations) are allowed in groups. Shared memory is available in
installed groups with a strict no-leak policy (secret-shaped lines are scrubbed
on non-owner wakes); write authority via memory_bridge.py remember remains
mechanically locked to verified direct owner messages (numeric
from_id == owner_id). Only the configured owner may /install or /uninstall a
group.
"""
import fcntl
import json
import math
import os
import re
import stat
import tempfile
import time
from contextlib import contextmanager

MAX_GROUPS = 50
MAX_GROUPS_BYTES = 256 * 1024
MAX_BLOCKED_PER_GROUP = 200
MAX_RATELIMIT_BYTES = 128 * 1024
MAX_TITLE_LEN = 120

# Telegram system accounts that must never trigger group replies or /install.
TELEGRAM_SERVICE_UID = 777000
GROUP_ANON_BOT_UID = 1087968824
IGNORED_SENDER_UIDS = frozenset((TELEGRAM_SERVICE_UID, GROUP_ANON_BOT_UID))

DEFAULT_GROUP_LIMIT = 20
DEFAULT_USER_LIMIT = 6
DEFAULT_WINDOW_SECS = 60
MAX_RATELIMIT_KEYS = 500

MAX_AMBIENT_ITEMS = 10
MAX_AMBIENT_TEXT = 200
MAX_AMBIENT_BYTES = 32 * 1024
AMBIENT_TTL_SECS = 2 * 3600
MAX_REPLY_TO_TEXT = 500

_CTRL_AND_BIDI_RE = re.compile(
    r"[\x00-\x1f\x7f-\x9f\u200e\u200f\u202a-\u202e\u2066-\u2069\ufeff]+"
)
_BIDI_ONLY_RE = re.compile(r"[\u200e\u200f\u202a-\u202e\u2066-\u2069\ufeff]+")


def is_group_chat_id(chat_id):
    """True only for strict negative integer group/supergroup IDs (never bool)."""
    return isinstance(chat_id, int) and not isinstance(chat_id, bool) and chat_id < 0


def is_verified_owner_msg(msg, owner_id):
    """True only for a direct, unforwarded, non-bot, non-edited owner message."""
    if (
        not isinstance(msg, dict)
        or not isinstance(owner_id, int) or isinstance(owner_id, bool) or owner_id <= 0
    ):
        return False
    fid = msg.get("from_id")
    if not isinstance(fid, int) or isinstance(fid, bool) or fid != owner_id:
        return False
    if msg.get("from_is_bot") or msg.get("is_edited") or msg.get("is_forwarded"):
        return False
    if msg.get("via_bot_username"):
        return False
    if msg.get("sender_chat_id") is not None:
        return False
    return True


def is_verified_owner_turn(turn, owner_id):
    """True only for a recorded user turn explicitly attributed to owner_id."""
    if (
        not isinstance(turn, dict)
        or turn.get("role") != "user"
        or not isinstance(owner_id, int) or isinstance(owner_id, bool) or owner_id <= 0
    ):
        return False
    fid = turn.get("from_id")
    if not isinstance(fid, int) or isinstance(fid, bool) or fid != owner_id:
        return False
    origin = turn.get("origin") or {}
    if isinstance(origin, dict) and (
        origin.get("forwarded") or origin.get("via_bot") or origin.get("sender_chat_id") is not None
    ):
        return False
    return True


def sanitize_label(raw, max_len=MAX_TITLE_LEN):
    """Strip control/bidi chars and collapse whitespace for safe display/prompt use."""
    text = _CTRL_AND_BIDI_RE.sub(" ", str(raw or ""))
    text = re.sub(r"\s+", " ", text).strip()
    return text[:max_len]


def sanitize_title(raw):
    return sanitize_label(raw, max_len=MAX_TITLE_LEN)


def groups_path(base_dir):
    return os.path.join(base_dir, "state", "groups.json")


def ratelimit_path(base_dir):
    return os.path.join(base_dir, "state", "group-ratelimit.json")


def ambient_path(base_dir, chat_id):
    if not is_group_chat_id(chat_id):
        raise ValueError("ambient context is restricted to negative group chat IDs")
    return os.path.join(base_dir, "state", f"group-ambient-{chat_id}.json")


def _read_json_nofollow(path, max_bytes=MAX_GROUPS_BYTES):
    flags = (
        os.O_RDONLY
        | getattr(os, "O_NOFOLLOW", 0)
        | getattr(os, "O_NONBLOCK", 0)
    )
    try:
        fd = os.open(path, flags)
    except OSError:
        return None
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode) or st.st_size > max_bytes:
            return None
        chunks = []
        total = 0
        while total <= max_bytes:
            chunk = os.read(fd, 4096)
            if not chunk:
                break
            chunks.append(chunk)
            total += len(chunk)
        if total > max_bytes:
            return None
        obj = json.loads(b"".join(chunks).decode("utf-8"))
        return obj if isinstance(obj, dict) else None
    except (OSError, ValueError):
        return None
    finally:
        os.close(fd)


@contextmanager
def _file_lock(lock_path):
    parent = os.path.dirname(os.path.abspath(lock_path)) or "."
    os.makedirs(parent, exist_ok=True)
    flags = os.O_CREAT | os.O_RDWR | getattr(os, "O_NOFOLLOW", 0)
    fd = os.open(lock_path, flags, 0o600)
    try:
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            raise OSError("lock path is not a regular file")
        fcntl.flock(fd, fcntl.LOCK_EX)
        try:
            yield
        finally:
            fcntl.flock(fd, fcntl.LOCK_UN)
    finally:
        os.close(fd)


def _fsync_dir(dir_path):
    try:
        fd = os.open(dir_path, os.O_RDONLY)
        try:
            os.fsync(fd)
        finally:
            os.close(fd)
    except OSError:
        pass


def _atomic_write_json(path, obj):
    parent = os.path.dirname(os.path.abspath(path))
    if os.path.islink(parent) or os.path.islink(path):
        raise OSError("refusing to write through symlink")
    os.makedirs(parent, exist_ok=True)
    if os.path.islink(parent) or os.path.islink(path):
        raise OSError("refusing to write through symlink")
    try:
        os.chmod(parent, 0o700)
    except OSError:
        pass
    fd, tmp = tempfile.mkstemp(dir=parent, prefix=".grp-", suffix=".json")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            json.dump(obj, fh, ensure_ascii=False, indent=2)
            fh.flush()
            os.fsync(fh.fileno())
        os.chmod(tmp, 0o600)
        os.replace(tmp, path)
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise
    _fsync_dir(parent)


def _static_allowed_groups(base_dir):
    cfg = _read_json_nofollow(os.path.join(base_dir, "config.json"), max_bytes=64 * 1024)
    if not isinstance(cfg, dict):
        return set()
    sec = cfg.get("security")
    if not isinstance(sec, dict):
        return set()
    raw = sec.get("allowed_group_ids")
    if not isinstance(raw, list):
        return set()
    return {x for x in raw if is_group_chat_id(x)}


def load_groups(base_dir):
    """Return validated mapping of str(chat_id) -> group metadata dict."""
    data = _read_json_nofollow(groups_path(base_dir))
    raw_groups = data.get("groups") if isinstance(data, dict) else None
    if not isinstance(raw_groups, dict):
        return {}
    out = {}
    for k, rec in raw_groups.items():
        if not isinstance(rec, dict):
            continue
        cid = rec.get("chat_id")
        if not is_group_chat_id(cid) or str(cid) != str(k):
            continue
        out[str(cid)] = rec
    return out


def is_rec_active(rec):
    return isinstance(rec, dict) and rec.get("enabled", True) is not False


def is_rec_user_blocked(rec, user_id, username=None):
    if not isinstance(rec, dict):
        return False
    if isinstance(user_id, int) and not isinstance(user_id, bool) and user_id > 0:
        if user_id in _clean_blocked_ids(rec.get("blocked_users")):
            return True
    if isinstance(username, str) and username.strip():
        u = username.lstrip("@").strip().lower()
        if u and u in _clean_blocked_usernames(rec.get("blocked_usernames")):
            return True
    return False


def is_installed_group(base_dir, chat_id):
    """True when chat_id is active (enabled != False) in groups.json or static config."""
    if not is_group_chat_id(chat_id):
        return False
    rec = load_groups(base_dir).get(str(chat_id))
    if rec is not None:
        return is_rec_active(rec)
    return chat_id in _static_allowed_groups(base_dir)


def is_group_paused(base_dir, chat_id):
    """True when chat_id is registered in groups.json with enabled == False."""
    if not is_group_chat_id(chat_id):
        return False
    rec = load_groups(base_dir).get(str(chat_id))
    return rec is not None and not is_rec_active(rec)


def _clean_blocked_ids(raw):
    if not isinstance(raw, list):
        return []
    out = []
    seen = set()
    for x in raw:
        if isinstance(x, int) and not isinstance(x, bool) and x > 0 and x not in seen:
            seen.add(x)
            out.append(x)
    return out[:MAX_BLOCKED_PER_GROUP]


def _clean_blocked_usernames(raw):
    if not isinstance(raw, list):
        return []
    out = []
    seen = set()
    for x in raw:
        if not isinstance(x, str):
            continue
        u = x.lstrip("@").strip().lower()
        if re.fullmatch(r"[a-z][a-z0-9_]{3,31}", u) and u not in seen:
            seen.add(u)
            out.append(u)
    return out[:MAX_BLOCKED_PER_GROUP]


def parse_user_target(raw):
    """Parse numeric Telegram user ID or @username. Returns ('id', int) | ('username', str) | None."""
    s = _BIDI_ONLY_RE.sub("", str(raw or "")).strip()
    if re.fullmatch(r"[1-9][0-9]{0,19}", s):
        return "id", int(s)
    m = re.fullmatch(r"@([A-Za-z][A-Za-z0-9_]{3,31})", s)
    if m:
        return "username", m.group(1).lower()
    return None


def is_user_blocked(base_dir, chat_id, user_id, username=None):
    """True if user_id or username is muted via /disablefor in this group."""
    if not is_group_chat_id(chat_id):
        return False
    return is_rec_user_blocked(load_groups(base_dir).get(str(chat_id)), user_id, username)


def disable_group_temporarily(base_dir, chat_id, title="", chat_type="group",
                              installed_by=None, now=None):
    """Pause bot responses in an installed/static group until /install is run again.

    Returns (status, rec_or_error) where status in
    ('disabled', 'already_disabled', 'not_installed', 'error').
    Preserves existing blocked_users/blocked_usernames and chat history.
    """
    if not is_group_chat_id(chat_id):
        return "error", {"error": "invalid_group_chat_id"}
    if not isinstance(installed_by, int) or isinstance(installed_by, bool) or installed_by <= 0:
        return "error", {"error": "invalid_installed_by"}
    path = groups_path(base_dir)
    if os.path.islink(path):
        return "error", {"error": "symlink_refused"}
    ts = int(now if now is not None else time.time())
    with _file_lock(path + ".lock"):
        if os.path.islink(path):
            return "error", {"error": "symlink_refused"}
        groups = load_groups(base_dir)
        key = str(chat_id)
        if key not in groups and chat_id not in _static_allowed_groups(base_dir):
            return "not_installed", {"error": "group_not_installed"}
        rec = dict(groups.get(key) or {})
        if rec and not is_rec_active(rec):
            return "already_disabled", rec
        if not rec and len(groups) >= MAX_GROUPS:
            return "error", {"error": "max_groups_reached"}
        rec.setdefault("chat_id", chat_id)
        rec.setdefault("title", sanitize_title(title))
        rec.setdefault("chat_type", chat_type if chat_type in ("group", "supergroup") else "group")
        rec.setdefault("installed_by", installed_by)
        rec.setdefault("installed_at", ts)
        rec["enabled"] = False
        rec["disabled_at"] = ts
        groups[key] = rec
        _atomic_write_json(path, {"groups": groups})
        return "disabled", rec


def set_user_blocked(base_dir, chat_id, target_kind, target_value, blocked,
                     owner_id=None, owner_username=None, now=None):
    """Add or remove a user ID/username from a group's /disablefor list.

    Returns (status, rec_or_error) where status is one of:
      'updated', 'unchanged', 'not_installed', 'cannot_disable_owner', 'limit_reached', 'error'
    """
    if not is_group_chat_id(chat_id):
        return "error", {"error": "invalid_group_chat_id"}
    if target_kind == "id":
        if not isinstance(target_value, int) or isinstance(target_value, bool) or target_value <= 0:
            return "error", {"error": "invalid_target"}
        if blocked and isinstance(owner_id, int) and not isinstance(owner_id, bool) and target_value == owner_id:
            return "cannot_disable_owner", {"error": "cannot_disable_owner"}
        field = "blocked_users"
        norm_val = target_value
    elif target_kind == "username":
        norm_val = str(target_value or "").lstrip("@").strip().lower()
        if not re.fullmatch(r"[a-z][a-z0-9_]{3,31}", norm_val):
            return "error", {"error": "invalid_target"}
        owner_uname = str(owner_username or "").lstrip("@").strip().lower()
        if blocked and owner_uname and norm_val == owner_uname:
            return "cannot_disable_owner", {"error": "cannot_disable_owner"}
        field = "blocked_usernames"
    else:
        return "error", {"error": "invalid_target"}
    path = groups_path(base_dir)
    if os.path.islink(path):
        return "error", {"error": "symlink_refused"}
    ts = int(now if now is not None else time.time())
    with _file_lock(path + ".lock"):
        if os.path.islink(path):
            return "error", {"error": "symlink_refused"}
        groups = load_groups(base_dir)
        key = str(chat_id)
        if key not in groups:
            if chat_id not in _static_allowed_groups(base_dir):
                return "not_installed", {"error": "group_not_installed"}
            if not blocked:
                return "unchanged", {"chat_id": chat_id}
            if len(groups) >= MAX_GROUPS:
                return "limit_reached", {"error": "max_groups_reached"}
            groups[key] = {
                "chat_id": chat_id,
                "title": "",
                "chat_type": "supergroup",
                "installed_by": owner_id if isinstance(owner_id, int) and not isinstance(owner_id, bool) else 0,
                "installed_at": ts,
                "enabled": True,
            }
        rec = dict(groups[key])
        ids = _clean_blocked_ids(rec.get("blocked_users"))
        unames = _clean_blocked_usernames(rec.get("blocked_usernames"))
        lst = ids if field == "blocked_users" else unames
        if blocked:
            if norm_val in lst:
                return "unchanged", rec
            if len(ids) + len(unames) >= MAX_BLOCKED_PER_GROUP:
                return "limit_reached", {"error": "blocklist_full"}
            lst.append(norm_val)
        else:
            if norm_val not in lst:
                return "unchanged", rec
            lst = [x for x in lst if x != norm_val]
        rec[field] = lst
        rec["updated_at"] = ts
        groups[key] = rec
        _atomic_write_json(path, {"groups": groups})
        return "updated", rec


def install_group(base_dir, chat_id, title="", chat_type="group",
                  installed_by=None, now=None):
    """Register or re-enable a group atomically. Returns (status_added_or_bool, record_or_error).

    Sets rec['reenabled'] = True when re-enabling a previously /disableall'd group.
    """
    if not is_group_chat_id(chat_id):
        return False, {"error": "invalid_group_chat_id"}
    if not isinstance(installed_by, int) or isinstance(installed_by, bool) or installed_by <= 0:
        return False, {"error": "invalid_installed_by"}
    ctype = chat_type if chat_type in ("group", "supergroup") else "group"
    ts = int(now if now is not None else time.time())
    path = groups_path(base_dir)
    if os.path.islink(path):
        return False, {"error": "symlink_refused"}
    with _file_lock(path + ".lock"):
        if os.path.islink(path):
            return False, {"error": "symlink_refused"}
        groups = load_groups(base_dir)
        key = str(chat_id)
        if key in groups:
            existing = dict(groups[key])
            if existing.get("enabled", True) is False:
                existing["enabled"] = True
                existing.pop("disabled_at", None)
                existing["updated_at"] = ts
                if title:
                    existing["title"] = sanitize_title(title)
                groups[key] = existing
                _atomic_write_json(path, {"groups": groups})
                out = dict(existing)
                out["_reenabled"] = True
                return True, out
            return False, existing
        if len(groups) >= MAX_GROUPS:
            return False, {"error": "max_groups_reached"}
        rec = {
            "chat_id": chat_id,
            "title": sanitize_title(title),
            "chat_type": ctype,
            "installed_by": installed_by,
            "installed_at": ts,
            "enabled": True,
        }
        groups[key] = rec
        _atomic_write_json(path, {"groups": groups})
        return True, rec


def purge_group_data(base_dir, chat_id):
    """Delete ephemeral per-group state, ambient buffer, and rate-limit buckets."""
    if not is_group_chat_id(chat_id):
        return False
    state_dir = os.path.join(base_dir, "state")
    if os.path.islink(state_dir):
        return False
    targets = (
        os.path.join(state_dir, f"{chat_id}.json"),
        os.path.join(state_dir, f"{chat_id}.json.lock"),
        os.path.join(state_dir, f"group-ambient-{chat_id}.json"),
        os.path.join(state_dir, f"group-ambient-{chat_id}.json.lock"),
    )
    for t in targets:
        try:
            if not os.path.islink(t) and os.path.isfile(t):
                os.unlink(t)
        except OSError:
            pass
    rl_path = ratelimit_path(base_dir)
    if not os.path.islink(rl_path) and os.path.isfile(rl_path):
        try:
            with _file_lock(rl_path + ".lock"):
                data = _read_json_nofollow(rl_path, max_bytes=MAX_RATELIMIT_BYTES)
                if isinstance(data, dict):
                    g_map = data.get("groups") if isinstance(data.get("groups"), dict) else {}
                    u_map = data.get("users") if isinstance(data.get("users"), dict) else {}
                    g_key = str(chat_id)
                    prefix = f"{chat_id}:"
                    changed = g_map.pop(g_key, None) is not None
                    for k in [k for k in u_map if k.startswith(prefix)]:
                        del u_map[k]
                        changed = True
                    if changed:
                        _atomic_write_json(rl_path, {"groups": g_map, "users": u_map})
        except OSError:
            pass
    return True


def uninstall_group(base_dir, chat_id, purge=True):
    """Remove a group atomically (and optionally purge its local data)."""
    if not is_group_chat_id(chat_id):
        return False
    path = groups_path(base_dir)
    if os.path.islink(path):
        return False
    removed = False
    with _file_lock(path + ".lock"):
        if os.path.islink(path):
            return False
        groups = load_groups(base_dir)
        key = str(chat_id)
        if key not in groups:
            return False
        del groups[key]
        _atomic_write_json(path, {"groups": groups})
        removed = True
    if removed and purge:
        purge_group_data(base_dir, chat_id)
    return removed


def migrate_group(base_dir, old_chat_id, new_chat_id, now=None):
    """Move an installed group entry on group -> supergroup migration."""
    if not is_group_chat_id(old_chat_id) or not is_group_chat_id(new_chat_id):
        return False
    if old_chat_id == new_chat_id:
        return False
    path = groups_path(base_dir)
    if os.path.islink(path):
        return False
    ts = int(now if now is not None else time.time())
    with _file_lock(path + ".lock"):
        if os.path.islink(path):
            return False
        groups = load_groups(base_dir)
        old_key = str(old_chat_id)
        if old_key not in groups:
            return False
        rec = dict(groups.pop(old_key))
        rec["chat_id"] = new_chat_id
        rec["chat_type"] = "supergroup"
        rec["migrated_from"] = old_chat_id
        rec["migrated_at"] = ts
        groups[str(new_chat_id)] = rec
        _atomic_write_json(path, {"groups": groups})
        return True


def extract_group_command(text, bot_id):
    """Return ('install'|'uninstall'|'disableall'|'disablefor'|'enablefor', arg) or (None, None)."""
    raw = _BIDI_ONLY_RE.sub("", str(text or "")).strip()
    m = re.fullmatch(
        r"/(install|uninstall|disableall)(?:@([A-Za-z0-9_]+))?",
        raw, re.IGNORECASE,
    )
    if m:
        target = m.group(2)
        if target and bot_id and target.lower() != str(bot_id).lstrip("@").lower():
            return None, None
        return m.group(1).lower(), ""
    m2 = re.fullmatch(
        r"/(disablefor|enablefor)(?:@([A-Za-z0-9_]+))?(?:\s+([^\s]{1,40}))?",
        raw, re.IGNORECASE,
    )
    if m2:
        target = m2.group(2)
        if target and bot_id and target.lower() != str(bot_id).lstrip("@").lower():
            return None, None
        return m2.group(1).lower(), (m2.group(3) or "").strip()
    return None, None


def _utf16_slice(text, offset, length):
    """Slice Python str using Telegram Bot API UTF-16 code-unit offsets."""
    if not isinstance(offset, int) or isinstance(offset, bool) or offset < 0:
        return ""
    if not isinstance(length, int) or isinstance(length, bool) or length <= 0:
        return ""
    try:
        encoded = text.encode("utf-16-le")
    except UnicodeError:
        return ""
    start = offset * 2
    end = (offset + length) * 2
    if start >= len(encoded) or end > len(encoded):
        return ""
    try:
        return encoded[start:end].decode("utf-16-le")
    except UnicodeError:
        return ""


def mentions_bot_in_text(text, bot_id, entities=None):
    """True when text mentions @bot_id via UTF-16 mention entity or word-bounded regex."""
    bot = str(bot_id or "").lstrip("@").strip().lower()
    if not bot or not isinstance(text, str) or not text:
        return False
    expected = "@" + bot
    if isinstance(entities, list):
        for ent in entities[:50]:
            if not isinstance(ent, dict) or ent.get("type") != "mention":
                continue
            seg = _utf16_slice(text, ent.get("offset"), ent.get("length"))
            if seg.lower() == expected:
                return True
    pattern = rf"(?<![A-Za-z0-9_/])@{re.escape(bot)}(?![A-Za-z0-9_])"
    return re.search(pattern, text, re.IGNORECASE) is not None


def record_ambient(base_dir, chat_id, msg, now=None):
    """Append a short sanitized unmentioned text message to a per-group ring buffer."""
    if not is_installed_group(base_dir, chat_id) or not isinstance(msg, dict):
        return False
    fid = msg.get("from_id")
    mid = msg.get("message_id")
    if (
        not isinstance(fid, int) or isinstance(fid, bool) or fid <= 0
        or fid in IGNORED_SENDER_UIDS
        or not isinstance(mid, int) or isinstance(mid, bool)
        or msg.get("from_is_bot")
        or msg.get("is_edited")
        or msg.get("is_forwarded")
        or msg.get("via_bot_username")
        or msg.get("sender_chat_id") is not None
        or (msg.get("media_kind") or "text") != "text"
    ):
        return False
    raw_text = str(msg.get("text") or "").strip()
    if not raw_text or raw_text.startswith("/"):
        return False
    clean_text = sanitize_label(raw_text, max_len=MAX_AMBIENT_TEXT)
    if not clean_text:
        return False
    clean_name = sanitize_label(msg.get("from_first_name") or "", max_len=64)
    ts = int(now if now is not None else time.time())
    cutoff = ts - AMBIENT_TTL_SECS
    path = ambient_path(base_dir, chat_id)
    if os.path.islink(path) or os.path.islink(os.path.dirname(path)):
        return False
    try:
        with _file_lock(path + ".lock"):
            data = _read_json_nofollow(path, max_bytes=MAX_AMBIENT_BYTES) or {}
            items = data.get("items") if isinstance(data.get("items"), list) else []
            kept = []
            seen_mids = set()
            for it in items:
                if not isinstance(it, dict):
                    continue
                it_ts = it.get("ts")
                it_mid = it.get("message_id")
                if (
                    isinstance(it_ts, (int, float)) and not isinstance(it_ts, bool)
                    and math.isfinite(it_ts) and it_ts > cutoff and it_ts <= ts + 5
                    and isinstance(it_mid, int) and not isinstance(it_mid, bool)
                    and it_mid not in seen_mids
                ):
                    seen_mids.add(it_mid)
                    kept.append(it)
            if mid in seen_mids:
                return False
            entry = {
                "message_id": mid,
                "from_id": fid,
                "text": clean_text,
                "ts": ts,
                "untrusted": True,
            }
            if clean_name:
                entry["from_first_name"] = clean_name
            kept.append(entry)
            kept = kept[-MAX_AMBIENT_ITEMS:]
            _atomic_write_json(path, {"items": kept})
            return True
    except OSError:
        return False


def read_ambient(base_dir, chat_id, now=None, exclude_mids=()):
    """Read fresh sanitized ambient group lines, excluding any already-tracked message IDs."""
    if not is_installed_group(base_dir, chat_id):
        return []
    ts = int(now if now is not None else time.time())
    cutoff = ts - AMBIENT_TTL_SECS
    try:
        path = ambient_path(base_dir, chat_id)
    except ValueError:
        return []
    data = _read_json_nofollow(path, max_bytes=MAX_AMBIENT_BYTES)
    items = data.get("items") if isinstance(data, dict) else None
    if not isinstance(items, list):
        return []
    excluded = {m for m in exclude_mids if isinstance(m, int) and not isinstance(m, bool)}
    out = []
    for it in items:
        if not isinstance(it, dict):
            continue
        it_ts = it.get("ts")
        it_mid = it.get("message_id")
        if (
            not isinstance(it_ts, (int, float)) or isinstance(it_ts, bool)
            or not math.isfinite(it_ts) or it_ts <= cutoff or it_ts > ts + 5
            or not isinstance(it_mid, int) or isinstance(it_mid, bool)
            or it_mid in excluded
        ):
            continue
        rec = {
            "message_id": it_mid,
            "text": sanitize_label(it.get("text") or "", max_len=MAX_AMBIENT_TEXT),
            "ts": int(it_ts),
            "untrusted": True,
        }
        if isinstance(it.get("from_id"), int) and not isinstance(it.get("from_id"), bool):
            rec["from_id"] = it["from_id"]
        if it.get("from_first_name"):
            cname = sanitize_label(it["from_first_name"], max_len=64)
            if cname:
                rec["from_first_name"] = cname
        if rec["text"]:
            out.append(rec)
    return out[-MAX_AMBIENT_ITEMS:]


def check_rate_limit(base_dir, chat_id, user_id, now=None,
                     group_limit=DEFAULT_GROUP_LIMIT,
                     user_limit=DEFAULT_USER_LIMIT,
                     window_secs=DEFAULT_WINDOW_SECS,
                     owner_id=None):
    """Sliding-window rate limiter for installed groups. Returns True if allowed.

    The configured owner is exempt from the per-user cap so rapid testing in
    their own group works smoothly, while remaining bounded by group_limit.
    """
    if not is_group_chat_id(chat_id):
        return False
    if not isinstance(user_id, int) or isinstance(user_id, bool) or user_id <= 0:
        return False
    is_owner = (
        isinstance(owner_id, int) and not isinstance(owner_id, bool)
        and owner_id > 0 and user_id == owner_id
    )
    ts = int(now if now is not None else time.time())
    cutoff = ts - window_secs
    path = ratelimit_path(base_dir)
    if os.path.islink(path):
        return False
    with _file_lock(path + ".lock"):
        if os.path.islink(path):
            return False
        data = _read_json_nofollow(path, max_bytes=MAX_RATELIMIT_BYTES) or {}
        g_map = data.get("groups") if isinstance(data.get("groups"), dict) else {}
        u_map = data.get("users") if isinstance(data.get("users"), dict) else {}

        def _prune(lst):
            if not isinstance(lst, list):
                return []
            return [
                int(t) for t in lst
                if isinstance(t, (int, float)) and not isinstance(t, bool)
                and math.isfinite(t) and t > cutoff and t <= ts + 5
            ]

        g_key = str(chat_id)
        u_key = f"{chat_id}:{user_id}"
        g_hits = _prune(g_map.get(g_key))
        u_hits = _prune(u_map.get(u_key))
        if len(g_hits) >= group_limit or (not is_owner and len(u_hits) >= user_limit):
            return False

        g_hits.append(ts)
        u_hits.append(ts)
        g_map[g_key] = g_hits[-max(group_limit, 1):]
        u_map[u_key] = u_hits[-max(user_limit, 1):]

        # Drop stale buckets and cap total keys to bound file size.
        for mp in (g_map, u_map):
            for k in list(mp):
                pruned = _prune(mp[k])
                if pruned:
                    mp[k] = pruned
                else:
                    del mp[k]
            if len(mp) > MAX_RATELIMIT_KEYS:
                keep = sorted(mp.items(), key=lambda kv: max(kv[1]))[-MAX_RATELIMIT_KEYS:]
                mp.clear()
                mp.update(keep)

        _atomic_write_json(path, {"groups": g_map, "users": u_map})
        return True
