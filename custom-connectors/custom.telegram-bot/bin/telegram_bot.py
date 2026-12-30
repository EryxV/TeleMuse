#!/usr/bin/env python3
"""Telegram Bot API helper for the custom.telegram-bot connector.

The bot token never appears here. It is fetched as an hsurr: surrogate
from dynamic_credentials and placed into the /bot{}/ path segment, and
Muse swaps in the real token only on egress to api.telegram.org.
"""
import argparse
import base64
import fcntl
import html
import json
import math
import mimetypes
import os
import random
import re
import hashlib
import http.client
import secrets
import stat
import sys
import tempfile
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid
from contextlib import contextmanager

sys.path.insert(0, "/opt/muse/skills/custom-connector-setup/bin")
try:
    from dynamic_credentials import dynamic_credential_entry, read_json_response
except ImportError:
    def dynamic_credential_entry(credential):
        raise RuntimeError(
            "dynamic_credentials is only available inside the Muse VM"
        )

    def read_json_response(resp):
        raw = resp.read(MAX_RESPONSE_BYTES + 1)
        if len(raw) > MAX_RESPONSE_BYTES:
            raise RuntimeError("telegram response too large")
        return json.loads(raw.decode("utf-8"))

CREDENTIAL = "custom.telegram-bot"
ALLOWED_HOSTS = ["api.telegram.org"]
BASE = "https://api.telegram.org/bot{}/"

# Telegram rejects message texts longer than 4096 characters; keep a safety
# margin and split at 4000. Bots may upload files up to 50 MB via sendDocument;
# refuse anything over 45 MB client-side.
TEXT_LIMIT = 4000
MAX_UPLOAD_BYTES = 45 * 1024 * 1024

# Retry policy for transient network errors and HTTP 429 rate limits.
MAX_RETRIES = 3
MAX_RETRY_AFTER_SECS = 30

# Idempotent sends: a local ledger of (chat_id, idempotency_key) -> sent
# message_ids. A repeat send with the same key within 24h returns the stored
# result without calling the API, so a retry after an ambiguous failure never
# double-sends. Ledger lives outside the workspace so a workspace reset cannot
# wipe it. File is 0600; no environment override.
LEDGER_PATH = os.path.expanduser("~/.cache/telegram-send-ledger.json")
LEDGER_TTL_SECS = 24 * 3600
MAX_DOWNLOAD_BYTES = 20 * 1024 * 1024
MAX_RESPONSE_BYTES = 10 * 1024 * 1024
BRIDGE_CONFIG = os.path.expanduser("~/workspace/telegram-bridge/config.json")

# Bot API ReactionTypeEmoji: the only emoji setMessageReaction accepts
# (73 values). react refuses anything else instead of a doomed API call;
# bin/reactions.py in the bridge picks contextual reactions from this set.
ALLOWED_REACTIONS = frozenset("☃ ⚡ ✍ ❤ ❤‍🔥 🆒 🌚 🌭 🍌 🍓 🍾 🎃 🎄 🎅 🎉 🏆 🐳 👀 👌 👍 👎 👏 👨‍💻 👻 👾 💅 💊 💋 💔 💘 💩 💯 🔥 🕊 🖕 🗿 😁 😇 😈 😍 😎 😐 😘 😡 😢 😨 😭 😱 😴 🙈 🙉 🙊 🙏 🤓 🤔 🤗 🤝 🤡 🤣 🤨 🤩 🤪 🤬 🤮 🤯 🤷 🤷‍♀ 🤷‍♂ 🥰 🥱 🥴 🦄 🫡".split())
_SENSITIVE_NAME = re.compile(
    r"(^|\.)(env|pem|key|p12|pfx|kdbx|ppk|ovpn|sqlite|db)$|credential|secret|token|password|passwd|id_rsa|id_ed25519|\.ssh|\.aws|\.gnupg|^(config|auth|cookies?|session|wallet)(\.|$)",
    re.IGNORECASE,
)


def _bridge_security():
    try:
        with open(BRIDGE_CONFIG, encoding="utf-8") as fh:
            cfg = json.load(fh)
        if not isinstance(cfg, dict):
            return {}
        sec = cfg.get("security") or {}
        return sec if isinstance(sec, dict) else {}
    except (OSError, ValueError):
        return {}


def _bridge_features():
    try:
        with open(BRIDGE_CONFIG, encoding="utf-8") as fh:
            cfg = json.load(fh)
        if not isinstance(cfg, dict):
            return {}
        feats = cfg.get("features") or {}
        return feats if isinstance(feats, dict) else {}
    except (OSError, ValueError):
        return {}


def owner_id():
    oid = _bridge_security().get("owner_id")
    return oid if isinstance(oid, int) and not isinstance(oid, bool) and oid > 0 else None


def bridge_base_dir():
    return os.path.dirname(os.path.abspath(BRIDGE_CONFIG))


def _is_group_chat_id(chat_id):
    return isinstance(chat_id, int) and not isinstance(chat_id, bool) and chat_id < 0


def is_installed_group(chat_id):
    """Fail-closed check against <base_dir>/state/groups.json (enabled != False) and static config."""
    try:
        cid = int(chat_id) if not isinstance(chat_id, bool) else None
    except (TypeError, ValueError):
        return False
    if not _is_group_chat_id(cid):
        return False
    gpath = os.path.join(bridge_base_dir(), "state", "groups.json")
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)
    try:
        fd = os.open(gpath, flags)
        try:
            st = os.fstat(fd)
            if stat.S_ISREG(st.st_mode) and st.st_size <= 256 * 1024:
                raw = os.read(fd, 256 * 1024 + 1)
                if len(raw) <= 256 * 1024:
                    data = json.loads(raw.decode("utf-8"))
                    groups = data.get("groups") if isinstance(data, dict) else None
                    if isinstance(groups, dict):
                        rec = groups.get(str(cid))
                        if isinstance(rec, dict) and rec.get("chat_id") == cid:
                            # Explicit enabled=false overrides even static allowlist.
                            return rec.get("enabled", True) is not False
        finally:
            os.close(fd)
    except (OSError, ValueError):
        pass
    static = _bridge_security().get("allowed_group_ids")
    if isinstance(static, list) and cid in static and _is_group_chat_id(cid):
        return True
    return False


def is_allowed_chat(chat_id):
    """True for owner DM or installed chat-only group."""
    oid = owner_id()
    if oid is None or isinstance(chat_id, bool):
        return False
    try:
        cid = int(chat_id)
    except (TypeError, ValueError):
        return False
    return cid == oid or is_installed_group(cid)


def require_owner_chat(chat_id):
    oid = owner_id()
    if oid is None or str(chat_id) != str(oid):
        print("error: DM-only bridge: chat_id must equal configured owner_id", file=sys.stderr)
        sys.exit(2)


def require_authorized_chat(chat_id):
    if not is_allowed_chat(chat_id):
        print("error: chat_id is neither owner_id nor an installed group", file=sys.stderr)
        sys.exit(2)


def _is_allowed_update(u, oid):
    """Allow owner DM updates (messages/callbacks) or installed/installable group messages."""
    if not isinstance(u, dict) or oid is None:
        return False
    msg = u.get("message")
    if isinstance(msg, dict):
        chat = msg.get("chat") or {}
        sender = msg.get("from") or {}
        cid = chat.get("id")
        ctype = chat.get("type")
        fid = sender.get("id")
        if (
            cid == oid
            and ctype == "private"
            and fid == oid
            and not sender.get("is_bot")
        ):
            return True
        if (
            ctype in ("group", "supergroup")
            and _is_group_chat_id(cid)
            and msg.get("edit_date") is None
        ):
            # Supergroup migration service event for an already-installed group.
            mig_to = msg.get("migrate_to_chat_id")
            if _is_group_chat_id(mig_to) and is_installed_group(cid):
                return True
            if (
                not isinstance(fid, int) or isinstance(fid, bool) or fid <= 0
                or fid in (777000, 1087968824)
                or sender.get("is_bot")
            ):
                return False
            if is_installed_group(cid):
                return True
            txt = str(msg.get("text") or "").lstrip()
            if fid == oid and re.match(
                r"^/(install|uninstall|disableall|disablefor|enablefor)(?:@[A-Za-z0-9_]+)?(?:\s|$)",
                txt, re.IGNORECASE,
            ):
                return True
        return False
    # Callbacks remain strictly owner DM only.
    cb = u.get("callback_query")
    if isinstance(cb, dict):
        cmsg = cb.get("message") or {}
        return (
            (cb.get("from") or {}).get("id") == oid
            and not (cb.get("from") or {}).get("is_bot")
            and (cmsg.get("chat") or {}).get("id") == oid
            and (cmsg.get("chat") or {}).get("type") == "private"
            and cmsg.get("message_thread_id") is None
        )
    return False


def _validated_roots(key, defaults):
    roots = _bridge_security().get(key, defaults)
    if not isinstance(roots, list) or not roots or not all(isinstance(r, str) and r for r in roots):
        print(f"error: security.{key} must be a non-empty list of paths", file=sys.stderr); sys.exit(2)
    home = os.path.realpath(os.path.expanduser("~"))
    workspace = os.path.join(home, "workspace")
    out = []
    for root in roots:
        expanded = os.path.expanduser(root)
        if os.path.islink(expanded):
            print(f"error: security.{key} root is a symlink: {root}", file=sys.stderr); sys.exit(2)
        r = os.path.realpath(expanded)
        # Send/download roots must be proper subdirectories of
        # ~/workspace (never /, home, workspace itself, or outside it).
        if not r.startswith(workspace + os.sep):
            print(f"error: security.{key} root must be a ~/workspace subdir: {root}", file=sys.stderr); sys.exit(2)
        out.append(r)
    return out


def _path_under_roots(real, roots):
    return any(real == r or real.startswith(r + os.sep) for r in roots)


def validate_send_path(file_path):
    """Only regular, non-symlink, non-sensitive files under allowlisted roots."""
    if os.path.islink(file_path) or not os.path.isfile(file_path):
        print(f"error: not a regular file: {file_path}", file=sys.stderr); sys.exit(2)
    real = os.path.realpath(file_path)
    parts = real.split(os.sep)
    if any(part.startswith(".") and part not in (".", "..") for part in parts):
        print("error: dotfile/dot-directory paths are not sendable", file=sys.stderr); sys.exit(2)
    if any(_SENSITIVE_NAME.search(part) for part in parts if part):
        print("error: sensitive path is not sendable", file=sys.stderr); sys.exit(2)
    roots = _validated_roots("allowed_send_roots", [
        "~/workspace/your_files",
        "~/workspace/telegram-bridge/media",
        "~/workspace/telegram-bridge/outbox",
    ])
    if not _path_under_roots(real, roots) or real in roots:
        print("error: path is outside allowed_send_roots", file=sys.stderr); sys.exit(2)
    return real


def validate_download_path(out_path):
    """Downloads may only land under allowed_download_roots, never overwrite."""
    real = os.path.realpath(os.path.expanduser(out_path))
    parts = real.split(os.sep)
    if any(part.startswith(".") and part not in (".", "..") for part in parts):
        print("error: dotfile/dot-directory paths are not downloadable", file=sys.stderr); sys.exit(2)
    if any(_SENSITIVE_NAME.search(part) for part in parts if part):
        print("error: sensitive path is not downloadable", file=sys.stderr); sys.exit(2)
    roots = _validated_roots("allowed_download_roots", ["~/workspace/telegram-bridge/media"])
    if not _path_under_roots(real, roots) or real in roots:
        print("error: download path is outside allowed_download_roots", file=sys.stderr); sys.exit(2)
    if os.path.lexists(real):
        print("error: download destination already exists", file=sys.stderr); sys.exit(2)
    return real


LEDGER_MAX_ENTRIES = 500


@contextmanager
def _file_lock(path):
    directory = os.path.dirname(path)
    if directory:
        os.makedirs(directory, exist_ok=True)
    lock_path = path + ".lock"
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


class LedgerCorrupt(RuntimeError):
    pass


def _quarantine_corrupt(path):
    """Preserve a corrupt JSON file aside (never silently wipe it)."""
    try:
        if os.path.isfile(path) and os.path.getsize(path) > 0:
            dest = f"{path}.corrupt.{int(time.time())}.{os.getpid()}"
            os.replace(path, dest)
            os.chmod(dest, 0o600)
            return dest
    except OSError:
        pass
    return None


def _ledger_load_unlocked():
    if not os.path.isfile(LEDGER_PATH):
        return []
    try:
        with open(LEDGER_PATH, encoding="utf-8") as fh:
            data = json.load(fh)
        if isinstance(data, dict) and isinstance(data.get("entries"), list):
            return data["entries"]
        raise ValueError("ledger shape invalid")
    except (OSError, ValueError) as exc:
        # Fail closed: quarantine the corrupt ledger and refuse new
        # idempotent sends rather than forgetting what was already sent.
        _quarantine_corrupt(LEDGER_PATH)
        raise LedgerCorrupt(f"send ledger corrupt, quarantined: {exc}") from exc


def _ledger_save_unlocked(entries):
    directory = os.path.dirname(LEDGER_PATH)
    if directory:
        os.makedirs(directory, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=directory, prefix=".ledger-", suffix=".json")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            json.dump({"entries": entries}, fh, ensure_ascii=False)
            fh.flush()
            os.fsync(fh.fileno())
        os.chmod(tmp, 0o600)
        os.replace(tmp, LEDGER_PATH)
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


def _ledger_entries_valid(entries):
    out = []
    now = time.time()
    for e in entries:
        if not isinstance(e, dict):
            continue
        ts = e.get("ts")
        if not isinstance(ts, (int, float)) or isinstance(ts, bool):
            continue
        if ts > now + 300 or now - ts > LEDGER_TTL_SECS:
            continue
        out.append(e)
    return out


def _ledger_lookup(chat_id, key):
    try:
        with _file_lock(LEDGER_PATH):
            for entry in _ledger_entries_valid(_ledger_load_unlocked()):
                if entry.get("chat_id") == str(chat_id) and entry.get("key") == key:
                    return entry
    except LedgerCorrupt:
        return {"chat_id": str(chat_id), "key": key, "status": "UNKNOWN",
                "message_ids": [], "payload_hash": "",
                "error": "send ledger corrupt (quarantined); inspect before retrying"}
    return None


def _ledger_evict_for_room(entries):
    """Make room at the cap by evicting oldest SENT, then FAILED.

    Never fail closed at the cap and never evict PENDING/UNKNOWN first:
    forgetting a completed send is far safer than refusing a new one or
    forgetting an in-flight one.
    """
    entries = list(entries)
    while len(entries) >= LEDGER_MAX_ENTRIES:
        victim = None
        for status in ("SENT", "FAILED"):
            cands = [e for e in entries if e.get("status") == status]
            if cands:
                victim = min(cands, key=lambda e: e.get("ts") or 0)
                break
        if victim is None:
            break  # all in-flight: allow temporary overflow
        entries.remove(victim)
    return entries


def _ledger_claim(chat_id, key, payload_hash=""):
    """Atomically reserve (chat_id, key). False if already claimed/sent."""
    if not key or len(str(key)) > 200:
        return False
    try:
        return _ledger_claim_inner(chat_id, key, payload_hash)
    except LedgerCorrupt:
        return False


def _ledger_claim_inner(chat_id, key, payload_hash=""):
    with _file_lock(LEDGER_PATH):
        entries = _ledger_entries_valid(_ledger_load_unlocked())
        for e in entries:
            if e.get("chat_id") == str(chat_id) and e.get("key") == key:
                if e.get("status") == "FAILED" and e.get("payload_hash", payload_hash) in ("", payload_hash):
                    entries.remove(e)
                    break
                return False
        entries = _ledger_evict_for_room(entries)
        entries.append({"chat_id": str(chat_id), "key": key, "status": "PENDING",
                        "message_ids": [], "error": "", "payload_hash": payload_hash,
                        "ts": time.time()})
        _ledger_save_unlocked(entries)
    return True


def _ledger_record(chat_id, key, message_ids, status="SENT", error="", payload_hash=""):
    with _file_lock(LEDGER_PATH):
        try:
            loaded = _ledger_entries_valid(_ledger_load_unlocked())
        except LedgerCorrupt:
            loaded = []
        entries = [
            e for e in loaded
            if not (e.get("chat_id") == str(chat_id) and e.get("key") == key)
        ]
        entries.append(
            {
                "chat_id": str(chat_id),
                "key": key,
                "status": status,
                "message_ids": list(message_ids),
                "error": _redact(error)[:200],
                "payload_hash": payload_hash,
                "ts": time.time(),
            }
        )
        _ledger_save_unlocked(_ledger_evict_for_room(entries)
                              if len(entries) >= LEDGER_MAX_ENTRIES else entries)


_TOKEN_SHAPE = re.compile(r"\b\d{5,}:[A-Za-z0-9_-]{30,}\b")
_BOT_PATH = re.compile(r"/bot[^/\s\"']+/")
_AUTH_BEARER = re.compile(r"(?i)(authorization\s*[:=]\s*bearer\s+)\S+")
_SECRET_KV = re.compile(
    r"(?i)\b(token|api[_-]?key|password|passwd|secret)\b(\s*[:=]\s*)\S+"
)
_URL_USERINFO = re.compile(r"(https?://)[^/@\s:]+:[^/@\s]+@")


def _redact(text):
    out = re.sub(r"hsurr:[^\s/\"']+", "hsurr:[redacted]", str(text))
    out = _TOKEN_SHAPE.sub("[redacted-token]", out)
    out = _BOT_PATH.sub("/bot[redacted]/", out)
    out = _AUTH_BEARER.sub(r"\1<redacted>", out)
    out = _SECRET_KV.sub(r"\1\2<redacted>", out)
    out = _URL_USERINFO.sub(r"\1<redacted>@", out)
    return out


def _payload_hash(payload):
    canon = json.dumps({k: v for k, v in payload.items() if not k.startswith("_")},
                       sort_keys=True, ensure_ascii=False, default=str)
    return hashlib.sha256(canon.encode("utf-8")).hexdigest()


def markdown_to_telegram_html(text):
    """Convert common Markdown constructs into Telegram-safe HTML.

    Preserves fenced code blocks, inline code, links, bold, italic,
    strikethrough, and simple headings while escaping all raw HTML characters.
    """
    if not text:
        return ""
    placeholders = {}
    sentinel = f"\x00PH_{secrets.token_hex(4)}_"

    def _stash(rendered):
        token = f"{sentinel}{len(placeholders)}\x00"
        placeholders[token] = rendered
        return token

    # 1. Fenced code blocks ```lang\n...\n```
    def _repl_fenced(m):
        lang = (m.group(1) or "").strip()
        code = html.escape(m.group(2))
        if lang:
            lang_safe = html.escape(lang, quote=True)
            return _stash(f'<pre><code class="language-{lang_safe}">{code}</code></pre>')
        return _stash(f"<pre><code>{code}</code></pre>")

    out = re.sub(r"```([^\n`]*)\n([\s\S]*?)```", _repl_fenced, text)

    # 2. Inline code `...`
    def _repl_inline(m):
        return _stash(f"<code>{html.escape(m.group(1))}</code>")

    out = re.sub(r"`([^`\n]+)`", _repl_inline, out)

    # 3. Escape remaining raw HTML characters
    out = html.escape(out)

    # 4. Links [label](https://...)
    def _repl_link(m):
        label = m.group(1)
        url = m.group(2)
        if not re.match(r"^https?://", url, re.IGNORECASE):
            return m.group(0)
        return _stash(f'<a href="{url}">{label}</a>')

    # Image syntax ![alt](url) degrades to a plain link (Telegram HTML
    # has no inline images); must run before the link rule.
    def _repl_image(m):
        label, url = m.group(1) or m.group(2), m.group(2)
        if not re.match(r"^https?://", url, re.IGNORECASE):
            return label
        return _stash(f'<a href="{url}">{label}</a>')
    out = re.sub(r"!\[([^\]]*)\]\(([^)\s]+)\)", _repl_image, out)
    out = re.sub(r"\[([^\]]+)\]\(([^)\s]+)\)", _repl_link, out)

    # 5. Headings (# Title -> <b>Title</b>)
    out = re.sub(r"(?m)^#{1,6}\s+(.+)$", r"<b>\1</b>", out)

    # 6. Bold+italic ***text*** first, then bold **text** / __text__.
    out = re.sub(r"\*\*\*(.+?)\*\*\*", r"<b><i>\1</i></b>", out,
                 flags=re.S)
    out = re.sub(r"\*\*(.+?)\*\*", r"<b>\1</b>", out, flags=re.S)

    def _repl_dunder_bold(m):
        inner = m.group(1)
        if re.fullmatch(r"[a-z][a-z0-9_]*", inner):
            return m.group(0)
        return f"<b>{inner}</b>"

    out = re.sub(r"(?<!\w)__(?!\s)(.+?)(?<!\s)__(?!\w)", _repl_dunder_bold, out)

    # 7. Strikethrough ~~text~~, spoiler ||text||, underline ++text++
    out = re.sub(r"~~(.+?)~~", r"<s>\1</s>", out, flags=re.S)
    out = re.sub(r"\|\|(.+?)\|\|", r"<tg-spoiler>\1</tg-spoiler>", out,
                 flags=re.S)
    out = re.sub(r"\+\+(.+?)\+\+", r"<u>\1</u>", out, flags=re.S)

    # 8. Italic *text* and _text_ (avoid intraword underscores)
    out = re.sub(r"(?<!\*)\*(?!\s)(.+?)(?<!\s)\*(?!\*)", r"<i>\1</i>", out)
    out = re.sub(r"(?<!\w)_(?!\s)(.+?)(?<!\s)_(?!\w)", r"<i>\1</i>", out)

    # 9. Blockquote lines (> text, already escaped to &gt;)
    out = re.sub(r"(?m)^&gt;\s?(.*)$", r"<blockquote>\1</blockquote>", out)
    out = re.sub(r"</blockquote>\n<blockquote>", "\n", out)

    # Restore placeholders in reverse order so nested placeholders (e.g. [`code`](url)) expand cleanly.
    for token, rendered in reversed(list(placeholders.items())):
        out = out.replace(token, rendered)
    return out


# --- Secure inline buttons -------------------------------------------------
# Buttons are created only by this helper. Each button gets an unguessable
# single-use token recorded in a local registry with expiry and the owner
# chat; callback_data carries only "cb1:<token>". The router consumes the
# registry entry atomically, so forged/duplicate/expired callbacks drop.
# A button press is a UI choice, never authorization for sensitive actions.
CALLBACK_REGISTRY = os.path.expanduser(
    "~/workspace/telegram-bridge/queue/callback-registry.json")
CALLBACK_TTL_SECS = 3600
CALLBACK_TTL_MAX_SECS = 7 * 86400  # export/doc buttons live 7 days
CALLBACK_MAX_ENTRIES = 200
MAX_BUTTON_ROWS = 8
MAX_BUTTONS_PER_ROW = 4
MAX_BUTTONS_TOTAL = 24
MAX_BUTTON_TEXT = 64
_ACTION_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.:-]{0,63}$")
_CALLBACK_DATA_RE = re.compile(r"^cb1:([A-Za-z0-9_-]{16,64})$")


def _callback_registry_load():
    if not os.path.isfile(CALLBACK_REGISTRY):
        return {}
    try:
        with open(CALLBACK_REGISTRY, encoding="utf-8") as fh:
            data = json.load(fh)
        if isinstance(data, dict) and isinstance(data.get("entries"), dict):
            return {k: v for k, v in data["entries"].items()
                    if isinstance(v, dict)}
        raise ValueError("registry shape invalid")
    except (OSError, ValueError):
        # Quarantine, never wipe: old buttons fail closed (unknown
        # token), new buttons register into a fresh registry.
        _quarantine_corrupt(CALLBACK_REGISTRY)
        return {}


def _callback_registry_save(entries):
    directory = os.path.dirname(CALLBACK_REGISTRY)
    os.makedirs(directory, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=directory, prefix=".cbreg-", suffix=".json")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            json.dump({"entries": entries}, fh, ensure_ascii=False)
            fh.flush(); os.fsync(fh.fileno())
        os.chmod(tmp, 0o600)
        os.replace(tmp, CALLBACK_REGISTRY)
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


def validate_buttons(rows):
    """rows: [[{"text":..,"action":..}, ...], ...] -> normalized rows or exit."""
    if not isinstance(rows, list) or not rows or len(rows) > MAX_BUTTON_ROWS:
        print("error: buttons must be 1-8 rows", file=sys.stderr); sys.exit(2)
    total = 0
    out = []
    for row in rows:
        if not isinstance(row, list) or not row or len(row) > MAX_BUTTONS_PER_ROW:
            print("error: each button row must have 1-4 buttons", file=sys.stderr); sys.exit(2)
        norm_row = []
        for btn in row:
            if not isinstance(btn, dict) or set(btn) - {"text", "action"}:
                print("error: buttons allow only text+action (no url/login/web_app)",
                      file=sys.stderr); sys.exit(2)
            text = btn.get("text"); action = btn.get("action")
            if not isinstance(text, str) or not text.strip() or len(text) > MAX_BUTTON_TEXT:
                print("error: button text must be 1-64 chars", file=sys.stderr); sys.exit(2)
            if not isinstance(action, str) or not _ACTION_RE.match(action):
                print("error: invalid button action id", file=sys.stderr); sys.exit(2)
            total += 1
            norm_row.append({"text": text.strip(), "action": action})
        out.append(norm_row)
    if total > MAX_BUTTONS_TOTAL:
        print("error: too many buttons", file=sys.stderr); sys.exit(2)
    return out


def build_inline_keyboard(chat_id, rows, ttl_secs=CALLBACK_TTL_SECS,
                          origin_message_id=None):
    """Register single-use tokens and return (reply_markup, tokens).

    origin_message_id binds the button to the owner's originating
    message so a callback answer can reply to that message instead of
    the button message. Used/expired entries are kept as tombstones
    (up to the cap) so a late press gets an honest "expired" toast
    instead of looking forged.
    """
    rows = validate_buttons(rows)
    ttl = min(max(int(ttl_secs), 60), CALLBACK_TTL_MAX_SECS)
    now = time.time()
    tokens = []
    keyboard = []
    with _file_lock(CALLBACK_REGISTRY):
        entries = {k: v for k, v in _callback_registry_load().items()
                   if isinstance(v, dict)
                   and isinstance(v.get("expires_at"), (int, float))
                   and not isinstance(v.get("expires_at"), bool)
                   and v["expires_at"] > now - CALLBACK_TTL_MAX_SECS}
        live = sum(1 for v in entries.values()
                   if not v.get("used_at") and v["expires_at"] > now)
        if live + sum(len(r) for r in rows) > CALLBACK_MAX_ENTRIES:
            print("error: callback registry full", file=sys.stderr); sys.exit(2)
        if len(entries) > CALLBACK_MAX_ENTRIES * 2:
            entries = dict(sorted(
                entries.items(),
                key=lambda kv: kv[1].get("created_at") or 0)
                [-CALLBACK_MAX_ENTRIES * 2:])
        for row in rows:
            kb_row = []
            for btn in row:
                token = secrets.token_urlsafe(18)
                entries[token] = {
                    "action": btn["action"], "chat_id": int(chat_id),
                    "message_id": None, "created_at": now,
                    "expires_at": now + ttl, "used_at": None,
                    "origin_message_id": origin_message_id,
                }
                tokens.append(token)
                kb_row.append({"text": btn["text"],
                               "callback_data": f"cb1:{token}"})
            keyboard.append(kb_row)
        _callback_registry_save(entries)
    return {"inline_keyboard": keyboard}, tokens


def consume_callbacks(tokens, now=None):
    """Mark tokens used (hook calls this only after durable enqueue).

    Shared lock file with the router (registry path + ".lock"), so a
    validate in the router and a consume here can never interleave
    with a registration. Returns True when at least one token was
    newly consumed.
    """
    now = now or time.time()
    changed = False
    with _file_lock(CALLBACK_REGISTRY):
        entries = _callback_registry_load()
        for token in tokens or []:
            entry = entries.get(str(token))
            if isinstance(entry, dict) and not entry.get("used_at"):
                entry["used_at"] = now
                changed = True
        if changed:
            _callback_registry_save(entries)
    return changed


def bind_callback_message(tokens, message_id):
    with _file_lock(CALLBACK_REGISTRY):
        entries = _callback_registry_load()
        for token in tokens:
            if token in entries:
                entries[token]["message_id"] = message_id
        _callback_registry_save(entries)


def _drop_callbacks(tokens):
    """Remove never-sent callback tokens so failed claims/fallbacks never leak."""
    if not tokens:
        return
    with _file_lock(CALLBACK_REGISTRY):
        entries = _callback_registry_load()
        removed = False
        for token in tokens:
            if token in entries and not entries[token].get("used_at") \
                    and entries[token].get("message_id") is None:
                entries.pop(token, None)
                removed = True
        if removed:
            _callback_registry_save(entries)


class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *args):
        raise RuntimeError("redirect refused, verify the endpoint")


def build_url(method):
    # Do NOT use url_with_surrogate_path_segment here. It percent-encodes
    # the surrogate colon, and then the egress swap does not match it and
    # Telegram returns 404. The raw surrogate in /bot{}/ swaps correctly.
    entry = dynamic_credential_entry(CREDENTIAL)
    surrogate = str(entry["surrogate"]).strip()
    return (BASE + method).replace("{}", surrogate, 1)


def _is_parse_error(result_or_body):
    if isinstance(result_or_body, dict):
        desc = str(result_or_body.get("description") or "").lower()
        return result_or_body.get("error_code") == 400 and (
            "parse entities" in desc or "can't find end of" in desc
            or "message is too long" in desc
        )
    text = str(result_or_body).lower()
    return "parse entities" in text or "can't find end of" in text


SAFE_METHODS = {"getMe", "getFile", "getCommands", "getMyCommands"}
KEEPALIVE_IDLE_SECS = 25.0
_TLS_LOCAL = threading.local()


def _resolve_https_proxy(target_host):
    """Return (host, port, tunnel_headers, proxy_key) or None for direct.

    Follows urllib's proxy resolution (https_proxy / HTTPS_PROXY and
    no_proxy / NO_PROXY) so Muse's egress proxy always sees the hsurr:
    surrogate token for swap. Fails closed on malformed or unsupported
    proxy URLs rather than silently connecting directly.
    """
    if urllib.request.proxy_bypass(target_host):
        return None
    proxies = urllib.request.getproxies()
    proxy_url = (proxies.get("https") or "").strip()
    if not proxy_url:
        return None
    candidate = proxy_url if "://" in proxy_url else f"http://{proxy_url}"
    parsed = urllib.parse.urlsplit(candidate)
    scheme = (parsed.scheme or "").lower()
    if scheme not in ("http", "https"):
        raise RuntimeError(f"unsupported https_proxy scheme: {scheme or 'empty'}")
    try:
        port = parsed.port
    except ValueError as exc:
        raise RuntimeError("invalid https_proxy port") from exc
    host = parsed.hostname
    if not host or any(ord(c) < 32 or ord(c) == 127 or c.isspace() for c in host):
        raise RuntimeError("invalid https_proxy host")
    if port is None:
        port = 443 if scheme == "https" else 80
    tunnel_headers = {}
    if parsed.username is not None:
        user = urllib.parse.unquote(parsed.username)
        password = urllib.parse.unquote(parsed.password or "")
        creds = base64.b64encode(f"{user}:{password}".encode("utf-8")).decode("ascii")
        tunnel_headers["Proxy-Authorization"] = f"Basic {creds}"
    # Key cached socket on normalized proxy tuple so proxy/auth rotation
    # immediately replaces the tunnel.
    proxy_key = (scheme, host, port, tunnel_headers.get("Proxy-Authorization"))
    return host, port, tunnel_headers, proxy_key


def _keepalive_conn(timeout):
    proxy = _resolve_https_proxy("api.telegram.org")
    proxy_key = proxy[3] if proxy is not None else None
    conn = getattr(_TLS_LOCAL, "conn", None)
    last_used = getattr(_TLS_LOCAL, "last_used", 0.0)
    stale = conn is not None and (time.monotonic() - last_used) > KEEPALIVE_IDLE_SECS
    changed = (
        getattr(_TLS_LOCAL, "timeout", None) != timeout
        or getattr(_TLS_LOCAL, "proxy_key", None) != proxy_key
    )
    if conn is None or stale or changed:
        if conn is not None:
            try:
                conn.close()
            except OSError:
                pass
        if proxy is not None:
            proxy_host, proxy_port, tunnel_headers, _ = proxy
            conn = http.client.HTTPSConnection(proxy_host, proxy_port, timeout=timeout)
            conn.set_tunnel("api.telegram.org", 443, headers=tunnel_headers)
        else:
            conn = http.client.HTTPSConnection("api.telegram.org", 443, timeout=timeout)
        _TLS_LOCAL.conn = conn
        _TLS_LOCAL.timeout = timeout
        _TLS_LOCAL.proxy_key = proxy_key
    _TLS_LOCAL.last_used = time.monotonic()
    return conn


def _reset_keepalive_conn():
    conn = getattr(_TLS_LOCAL, "conn", None)
    if conn is not None:
        try:
            conn.close()
        except OSError:
            pass
    _TLS_LOCAL.conn = None
    _TLS_LOCAL.last_used = 0.0
    _TLS_LOCAL.proxy_key = None


def _https_request(url, data, headers, timeout):
    """Send HTTPS request to api.telegram.org over a thread-local keep-alive socket.

    Refuses non-HTTPS schemes, foreign hosts, and any 3xx redirect (matches NoRedirect).
    Proactively replaces idle sockets (> KEEPALIVE_IDLE_SECS) and returns
    (status_code, body_bytes).
    """
    parsed = urllib.parse.urlsplit(url)
    if parsed.scheme != "https" or parsed.hostname != "api.telegram.org" or parsed.port not in (None, 443):
        raise RuntimeError("disallowed endpoint, verify host")
    target = parsed.path or "/"
    if parsed.query:
        target = f"{target}?{parsed.query}"
    req_headers = dict(headers)
    req_headers.setdefault("Connection", "keep-alive")
    method = "POST" if data is not None else "GET"
    conn = _keepalive_conn(timeout)
    try:
        conn.request(method, target, body=data, headers=req_headers)
        resp = conn.getresponse()
        body = resp.read(MAX_RESPONSE_BYTES + 1)
        if len(body) > MAX_RESPONSE_BYTES:
            _reset_keepalive_conn()
            raise RuntimeError("telegram response too large")
        status = resp.status
        _TLS_LOCAL.last_used = time.monotonic()
        if 300 <= status < 400:
            _reset_keepalive_conn()
            raise RuntimeError("redirect refused, verify the endpoint")
        if resp.will_close:
            _reset_keepalive_conn()
        return status, body
    except BaseException:
        _reset_keepalive_conn()
        raise


def _read_http_error_text(exc, limit=65536):
    raw = exc.read(limit)
    if raw is None:
        return ""
    if isinstance(raw, (bytes, bytearray)):
        return raw.decode("utf-8", errors="replace")
    if isinstance(raw, str):
        return raw
    return str(raw)


def _parse_http_error_json(exc, limit=65536):
    try:
        return json.loads(_read_http_error_text(exc, limit=limit))
    except (ValueError, TypeError):
        return None


def _parse_retry_after(body_json, default=1.0):
    """Parse Telegram 429 parameters.retry_after safely (float + ceil cushion)."""
    if not isinstance(body_json, dict) or not isinstance(body_json.get("parameters"), dict):
        return default
    raw_ra = body_json["parameters"].get("retry_after")
    if raw_ra is None or isinstance(raw_ra, bool):
        return default
    try:
        val = float(raw_ra)
        if math.isfinite(val) and val > 0:
            return float(math.ceil(val + 0.5))
    except (TypeError, ValueError):
        pass
    return default


def call(method, payload=None, retries=None, http_timeout=35, rate_retries=None):
    if retries is None:
        retries = MAX_RETRIES if method in SAFE_METHODS else 0
    # 429 is definitively undelivered, so it is always safe to retry.
    if rate_retries is None:
        rate_retries = MAX_RETRIES
    url = build_url(method)
    data = None
    headers = {}
    if payload is not None:
        data = json.dumps(payload).encode("utf-8")
        headers["Content-Type"] = "application/json"

    attempt = 0
    while True:
        try:
            status, body_bytes = _https_request(url, data, headers, http_timeout)
            if 200 <= status < 300:
                return json.loads(body_bytes.decode("utf-8"))
            body_json = None
            try:
                body_json = json.loads(body_bytes[:65536].decode("utf-8", errors="replace"))
            except ValueError:
                body_json = None
            if status == 409:
                return body_json if isinstance(body_json, dict) else {
                    "ok": False, "error_code": 409, "description": "HTTP 409 Conflict"
                }
            if status == 429 and attempt < rate_retries:
                retry_after = _parse_retry_after(body_json)
                time.sleep(min(max(retry_after, 1.0), float(MAX_RETRY_AFTER_SECS)))
                attempt += 1
                continue
            if status >= 500 and attempt < retries:
                wait = min(float(2 ** attempt), 60.0)
                time.sleep(wait + random.uniform(0.0, wait * 0.25))
                attempt += 1
                continue
            if isinstance(body_json, dict):
                return body_json
            raise urllib.error.HTTPError(url, status, f"HTTP {status}", {}, None)
        except urllib.error.HTTPError:
            raise
        except (http.client.HTTPException, urllib.error.URLError, TimeoutError, OSError):
            if attempt < retries:
                wait = min(float(2 ** attempt), 60.0)
                time.sleep(wait + random.uniform(0.0, wait * 0.25))
                attempt += 1
                continue
            raise


def _call_with_parse_fallback(method, payload):
    wire_payload = {k: v for k, v in payload.items() if not k.startswith("_")}
    result = call(method, wire_payload)
    if (
        isinstance(result, dict)
        and not result.get("ok")
        and wire_payload.get("parse_mode")
        and _is_parse_error(result)
    ):
        fallback = dict(wire_payload)
        fallback.pop("parse_mode", None)
        if "_plain_text" in payload:
            fallback["text"] = payload["_plain_text"]
        result = call(method, fallback)
        if isinstance(result, dict):
            result["parse_fallback"] = True
        return result
    return result


def _is_reply_not_found(result):
    if not isinstance(result, dict) or result.get("ok"):
        return False
    desc = str(result.get("description") or result.get("error") or "").lower()
    return ("message to be replied not found" in desc
            or "reply message not found" in desc
            or "message to reply not found" in desc)


def send_message_once(chat_id, payload, idempotency_key=None, force_retry=False):
    """One sendMessage call with atomic claim + SENT/FAILED/UNKNOWN ledger.

    The key is claimed under lock before sending, so concurrent same-key
    sends cannot both reach the API. Ambiguous failures become UNKNOWN and
    block blind retries. A key reused with a different payload errors.
    """
    phash = _payload_hash(payload)
    if idempotency_key:
        hit = _ledger_lookup(chat_id, idempotency_key)
        if hit is not None and hit.get("status") != "FAILED":
            if hit.get("payload_hash") and hit["payload_hash"] != phash:
                return {"ok": False, "status": "KEY_REUSE_MISMATCH",
                        "error": "idempotency key reused with different payload"}
            st = hit.get("status", "SENT")
            if st == "SENT":
                ids = hit.get("message_ids", [])
                return {"ok": True, "duplicate": True, "status": "SENT",
                        "message_id": ids[0] if ids else None, "message_ids": ids}
            if st in ("UNKNOWN", "PENDING") and not force_retry:
                return {"ok": False, "ambiguous": True, "status": st,
                        "error": "previous send has unknown/in-flight delivery state; inspect before retrying"}
        if not _ledger_claim(chat_id, idempotency_key, phash):
            hit = _ledger_lookup(chat_id, idempotency_key)
            if hit is not None and hit.get("status") == "SENT" and hit.get("payload_hash") in ("", phash):
                ids = hit.get("message_ids", [])
                return {"ok": True, "duplicate": True, "status": "SENT",
                        "message_id": ids[0] if ids else None, "message_ids": ids}
            return {"ok": False, "ambiguous": True, "status": "PENDING",
                    "error": "idempotency key already claimed or ledger full"}
    try:
        result = _call_with_parse_fallback("sendMessage", payload)
        if _is_reply_not_found(result) and payload.get("reply_to_message_id") is not None:
            # Documented exception to reply-always: the originating
            # message is gone (deleted), so resend once without reply
            # inside the same idempotency claim instead of losing it.
            retry_payload = {k: v for k, v in payload.items()
                             if k != "reply_to_message_id"}
            result = _call_with_parse_fallback("sendMessage", retry_payload)
            if isinstance(result, dict):
                result["reply_fallback"] = True
    except Exception as exc:  # delivery state unknown: never blind-retry
        if idempotency_key:
            _ledger_record(chat_id, idempotency_key, [], status="UNKNOWN",
                           error=str(exc), payload_hash=phash)
        return {"ok": False, "ambiguous": True, "status": "UNKNOWN",
                "error": _redact(str(exc))[:200]}
    if not isinstance(result, dict) or type(result.get("ok")) is not bool:
        result = {"ok": False, "ambiguous": True, "status": "UNKNOWN",
                  "description": "malformed Telegram response"}
    if idempotency_key:
        mid = ((result.get("result") or {}).get("message_id")
               if isinstance(result.get("result"), dict) else None)
        if result.get("ok") and type(mid) is int:
            _ledger_record(chat_id, idempotency_key, [mid], status="SENT", payload_hash=phash)
        elif result.get("ok"):
            _ledger_record(chat_id, idempotency_key, [], status="UNKNOWN",
                           error="ok response without valid integer message_id", payload_hash=phash)
            result["ambiguous"] = True
            result["status"] = "UNKNOWN"
        else:
            code = result.get("error_code")
            # Only definitive 4xx (excluding 408 timeout) guarantees non-delivery;
            # 408, 5xx, missing, or malformed error codes are ambiguous (UNKNOWN).
            is_definitive_4xx = (type(code) is int and 400 <= code < 500 and code != 408)
            status = "FAILED" if is_definitive_4xx else "UNKNOWN"
            _ledger_record(chat_id, idempotency_key, [], status=status,
                           error=str(result.get("description") or result), payload_hash=phash)
            if status == "UNKNOWN":
                result["ambiguous"] = True
                result["status"] = "UNKNOWN"
    return result


def build_file_url(file_path):
    entry = dynamic_credential_entry(CREDENTIAL)
    surrogate = str(entry["surrogate"]).strip()
    return ("https://api.telegram.org/file/bot{}/" + file_path).replace(
        "{}", surrogate, 1
    )


def download_file(file_id, out_path, max_bytes=MAX_DOWNLOAD_BYTES):
    out_path = validate_download_path(out_path)
    max_bytes = min(max(int(max_bytes), 1), MAX_DOWNLOAD_BYTES)
    result = call("getFile", {"file_id": file_id})
    if not isinstance(result, dict) or not result.get("ok"):
        raise RuntimeError(f"getFile failed: {_redact(result)[:200]}")
    info = result.get("result") or {}
    declared = info.get("file_size")
    if isinstance(declared, int) and not isinstance(declared, bool) and declared > max_bytes:
        raise RuntimeError(f"file too large: {declared} > {max_bytes}")
    file_path = info.get("file_path") or ""
    if not re.fullmatch(r"[A-Za-z0-9_./-]+", file_path) or ".." in file_path.split("/") or file_path.startswith("/"):
        raise RuntimeError("unsafe file_path from Telegram")
    url = build_file_url(file_path)
    request = urllib.request.Request(url)
    out_dir = os.path.dirname(out_path)
    os.makedirs(out_dir, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=out_dir, prefix=".dl-", suffix=".tmp")
    total = 0
    deadline = time.time() + 300
    try:
        with urllib.request.build_opener(NoRedirect()).open(request, timeout=60) as resp, os.fdopen(fd, "wb") as fh:
            cl = resp.headers.get("Content-Length") if hasattr(resp, "headers") and resp.headers else None
            if cl and str(cl).isdigit() and int(cl) > max_bytes:
                raise RuntimeError(f"download Content-Length exceeds cap {max_bytes} bytes")
            while True:
                if time.time() > deadline:
                    raise RuntimeError("download deadline exceeded")
                chunk = resp.read(64 * 1024)
                if not chunk:
                    break
                total += len(chunk)
                if total > max_bytes:
                    raise RuntimeError(f"download exceeds cap {max_bytes} bytes")
                fh.write(chunk)
            fh.flush(); os.fsync(fh.fileno())
        os.chmod(tmp, 0o600)
        os.link(tmp, out_path)  # fails if destination appeared meanwhile
        os.remove(tmp)
    except BaseException:
        try: os.remove(tmp)
        except OSError: pass
        raise
    return {"ok": True, "file_path": file_path, "bytes": total, "out": out_path}


def _split_keep(text, sep):
    """Split text on sep, keeping sep attached to the end of each piece."""
    if not text:
        return []
    parts = text.split(sep)
    pieces = [p + sep for p in parts[:-1]]
    if parts[-1]:
        pieces.append(parts[-1])
    return pieces


def _update_fence_state(text, open_fence):
    """Track whether a Markdown fenced code block (```lang) is currently open."""
    fence = open_fence
    for line in text.splitlines():
        m = re.match(r"^\s*```([^`]*)$", line)
        if m:
            if fence is None:
                fence = m.group(1).strip()
            else:
                fence = None
    return fence


def _utf16_len(text):
    return len(text.encode("utf-16-le")) // 2


def split_text(text, limit=TEXT_LIMIT):
    """Split text into chunks of at most `limit` characters, keeping fenced code blocks balanced.

    If a chunk ends inside an open ```lang block, appends a closing ``` and
    reopens ```lang at the start of the next chunk so Markdown/HTML formatting
    never breaks across chunks.
    """
    if limit <= 0:
        raise ValueError("limit must be positive")
    if not text:
        return []
    if _utf16_len(text) <= limit:
        return [text]

    # Reserve headroom for closing/reopening code fence markers if needed.
    soft_limit = max(limit - 32, limit // 2)
    units = []
    for para in _split_keep(text, "\n\n"):
        if _utf16_len(para) <= soft_limit:
            units.append(para)
            continue
        for line in _split_keep(para, "\n"):
            if _utf16_len(line) <= soft_limit:
                units.append(line)
            else:
                piece = ""
                for ch in line:
                    if piece and _utf16_len(piece) + _utf16_len(ch) > soft_limit:
                        units.append(piece); piece = ch
                    else:
                        piece += ch
                if piece:
                    units.append(piece)

    chunks = []
    current = ""
    open_fence = None

    for unit in units:
        close_overhead = 5 if open_fence is not None else 0
        if current and _utf16_len(current) + _utf16_len(unit) + close_overhead > limit:
            if open_fence is not None:
                suffix = "\n```" if not current.endswith("\n") else "```"
                chunks.append(current + suffix)
                reopen = f"```{open_fence}\n" if open_fence else "```\n"
                if _utf16_len(reopen) >= limit:
                    reopen = "```\n"
                if _utf16_len(reopen) + _utf16_len(unit) + 5 > limit:
                    budget = max(1, limit - _utf16_len(reopen) - 5)
                    cut = 0; used = 0
                    for ch in unit:
                        w = _utf16_len(ch)
                        if used + w > budget:
                            break
                        used += w; cut += 1
                    piece, rest = unit[:cut], unit[cut:]
                    current = reopen + piece
                    open_fence = _update_fence_state(piece, open_fence)
                    if rest:
                        # Flush oversized tail cleanly on next iteration via strict cap
                        suffix2 = "\n```" if (open_fence is not None and not current.endswith("\n")) else ("```" if open_fence is not None else "")
                        chunks.append(current + suffix2)
                        current = (reopen + rest) if open_fence is not None else rest
                        open_fence = _update_fence_state(rest, open_fence)
                else:
                    current = reopen + unit
                    open_fence = _update_fence_state(unit, open_fence)
            else:
                chunks.append(current)
                current = unit
                open_fence = _update_fence_state(unit, None)
        else:
            current += unit
            open_fence = _update_fence_state(unit, open_fence)

    if current:
        chunks.append(current)
    # Final hard length guarantee: never emit a chunk > limit.
    bounded = []
    for ch in chunks:
        if _utf16_len(ch) <= limit:
            bounded.append(ch)
        else:
            piece = ""
            for c in ch:
                if piece and _utf16_len(piece) + _utf16_len(c) > limit:
                    bounded.append(piece); piece = c
                else:
                    piece += c
            if piece:
                bounded.append(piece)
    return bounded


def _prepare_text_payload(
    chat_id,
    plain_text,
    reply_to_message_id=None,
    message_thread_id=None,
    parse_mode=None,
    use_markdown=False,
):
    payload = {"chat_id": chat_id}
    if use_markdown:
        payload["text"] = markdown_to_telegram_html(plain_text)
        payload["parse_mode"] = "HTML"
        payload["_plain_text"] = plain_text
    else:
        payload["text"] = plain_text
        if parse_mode and parse_mode != "plain":
            payload["parse_mode"] = parse_mode
            payload["_plain_text"] = plain_text
    if reply_to_message_id is not None:
        payload["reply_to_message_id"] = reply_to_message_id
    if message_thread_id is not None:
        payload["message_thread_id"] = message_thread_id
    return payload


def send_text(
    chat_id,
    text,
    reply_to_message_id=None,
    idempotency_key=None,
    message_thread_id=None,
    parse_mode=None,
    use_markdown=False,
    prefix="",
    buttons=None,
    buttons_ttl_secs=CALLBACK_TTL_SECS,
    origin_message_id=None,
    rtl_wrap_lines=None,
):
    """Send a text message, auto-splitting overlong texts with full idempotency.

    Checks idempotency BEFORE splitting so retries of completed multi-chunk
    sends never duplicate. Multi-chunk sends also record per-part keys so a
    retry after a mid-split failure skips already-sent chunks.
    """
    if idempotency_key:
        hit = _ledger_lookup(chat_id, idempotency_key)
        if hit is not None:
            st = hit.get("status", "SENT")
            if st == "SENT":
                ids = hit.get("message_ids", [])
                return {
                    "ok": True,
                    "duplicate": True,
                    "status": "SENT",
                    "chunks": len(ids),
                    "message_id": ids[0] if ids else None,
                    "message_ids": ids,
                }
            if st in ("UNKNOWN", "PENDING"):
                return {
                    "ok": False,
                    "ambiguous": True,
                    "status": st,
                    "error": "previous send has unknown/in-flight delivery state",
                }

    if not text or not text.strip():
        return {"ok": False, "error": "empty text"}
    if prefix:
        text = f"{prefix}{text}"
    if rtl_wrap_lines is None:
        rtl_wrap_lines = bool(_bridge_features().get("rtl_wrap"))
    if rtl_wrap_lines:
        text = rtl_wrap(text)
    chunks = split_text(text, TEXT_LIMIT)
    if len(chunks) > 50:
        return {"ok": False, "error": "text too long: over 50 chunks"}
    if len(chunks) <= 1:
        payload = _prepare_text_payload(
            chat_id,
            text,
            reply_to_message_id=reply_to_message_id,
            message_thread_id=message_thread_id,
            parse_mode=parse_mode,
            use_markdown=use_markdown,
        )
        tokens = []
        if buttons:
            payload["reply_markup"], tokens = build_inline_keyboard(
                chat_id, buttons, ttl_secs=buttons_ttl_secs,
                origin_message_id=origin_message_id)
        result = send_message_once(chat_id, payload, idempotency_key)
        if tokens and result.get("ok") and not result.get("duplicate"):
            bind_callback_message(tokens, result["result"]["message_id"])
        elif tokens and not result.get("ambiguous"):
            _drop_callbacks(tokens)
        return result

    message_ids = []
    tokens = []
    for idx, chunk in enumerate(chunks):
        part_key = f"{idempotency_key}:part:{idx}" if idempotency_key else None
        payload = _prepare_text_payload(
            chat_id,
            chunk,
            reply_to_message_id=reply_to_message_id if idx == 0 else None,
            message_thread_id=message_thread_id,
            parse_mode=parse_mode,
            use_markdown=use_markdown,
        )
        if buttons and idx == len(chunks) - 1:
            # Buttons ride on the last chunk of a long reply.
            payload["reply_markup"], tokens = build_inline_keyboard(
                chat_id, buttons, ttl_secs=buttons_ttl_secs,
                origin_message_id=origin_message_id)
        result = send_message_once(chat_id, payload, part_key)
        if not result.get("ok"):
            if tokens and not result.get("ambiguous"):
                _drop_callbacks(tokens)
            raise RuntimeError(f"sendMessage chunk {idx} failed: {_redact(result)[:200]}")
        if result.get("duplicate"):
            mid = result.get("message_id")
        else:
            mid = result["result"]["message_id"]
        message_ids.append(mid)

    if tokens and message_ids:
        bind_callback_message(tokens, message_ids[-1])
    if idempotency_key:
        _ledger_record(chat_id, idempotency_key, message_ids)
    return {"ok": True, "chunks": len(chunks), "message_ids": message_ids}


# --- Rich messages (Bot API sendRichMessage) --------------------------------
# Long replies try one rich message (markdown source, is_rtl auto-detected
# from Persian/Arabic script). Any *definitive* API rejection falls back
# seamlessly to the existing HTML/chunked send_text path with the same
# idempotency key. An ambiguous network failure never falls back (the rich
# message may have landed) and is recorded UNKNOWN under the key.
_RLM = "\u200f"
_RTL_RE = re.compile(r"[\u0590-\u05FF\u0600-\u06FF\u0750-\u077F\u08A0-\u08FF\uFB50-\uFDFF\uFE70-\uFEFF]")
RICH_MIN_CHARS = 1
RICH_MAX_CHARS = 32768


def detect_rtl(text):
    """True when RTL-script letters dominate the alphabetic content."""
    rtl = len(_RTL_RE.findall(text or ""))
    if rtl == 0:
        return False
    letters = sum(1 for ch in (text or "") if ch.isalpha())
    return rtl * 2 >= max(letters, 1)


def rtl_wrap(text):
    """Prefix RTL prose lines with RLM (U+200F) so mixed Persian/Latin lines
    render right-to-left in Telegram clients. Skips fenced code blocks and
    Latin-only lines so code snippets are never altered.
    """
    if not text:
        return text
    out = []
    in_fence = False
    for line in text.split("\n"):
        stripped = line.lstrip()
        if stripped.startswith("```"):
            in_fence = not in_fence
            out.append(line)
            continue
        if not in_fence and line and not line.startswith(_RLM) and _RTL_RE.search(line):
            out.append(_RLM + line)
        else:
            out.append(line)
    return "\n".join(out)


def send_rich(chat_id, text, reply_to_message_id=None, idempotency_key=None,
              buttons=None, force_rtl=None,
              buttons_ttl_secs=CALLBACK_TTL_SECS, origin_message_id=None):
    if not text or not text.strip():
        return {"ok": False, "error": "empty text"}
    if _utf16_len(text) > RICH_MAX_CHARS:
        result = send_text(chat_id, text, reply_to_message_id=reply_to_message_id,
                           idempotency_key=idempotency_key, use_markdown=True,
                           buttons=buttons,
                           buttons_ttl_secs=buttons_ttl_secs,
                           origin_message_id=origin_message_id)
        if isinstance(result, dict):
            result.setdefault("rich", {"attempted": False, "used": False,
                                       "fallback": True, "reason": "too_long"})
        return result
    if idempotency_key:
        hit = _ledger_lookup(chat_id, idempotency_key)
        if hit is not None and hit.get("status") in ("SENT", "UNKNOWN"):
            st = hit.get("status")
            if st == "SENT":
                ids = hit.get("message_ids", [])
                return {"ok": True, "duplicate": True, "status": "SENT",
                        "message_id": ids[0] if ids else None, "message_ids": ids,
                        "rich": {"attempted": False, "used": False, "fallback": False}}
            return {"ok": False, "ambiguous": True, "status": "UNKNOWN",
                    "error": "previous send has unknown delivery state",
                    "rich": {"attempted": False, "used": False, "fallback": False}}
    is_rtl = detect_rtl(text) if force_rtl is None else bool(force_rtl)
    payload = {"chat_id": chat_id,
               "rich_message": {"markdown": text, "is_rtl": is_rtl}}
    if reply_to_message_id is not None:
        payload["reply_parameters"] = {"message_id": reply_to_message_id}
    tokens = []
    if buttons:
        payload["reply_markup"], tokens = build_inline_keyboard(
            chat_id, buttons, ttl_secs=buttons_ttl_secs,
            origin_message_id=origin_message_id)
    phash = _payload_hash(payload)
    if idempotency_key and not _ledger_claim(chat_id, idempotency_key, phash):
        _drop_callbacks(tokens)
        hit = _ledger_lookup(chat_id, idempotency_key)
        if hit is not None and hit.get("status") == "SENT":
            ids = hit.get("message_ids", [])
            return {"ok": True, "duplicate": True, "status": "SENT",
                    "message_id": ids[0] if ids else None, "message_ids": ids,
                    "rich": {"attempted": False, "used": False, "fallback": False}}
        return {"ok": False, "ambiguous": True, "status": "PENDING",
                "error": "idempotency key already claimed or ledger full",
                "rich": {"attempted": False, "used": False, "fallback": False}}
    try:
        result = call("sendRichMessage", payload, retries=0, http_timeout=20,
                      rate_retries=0)
        if _is_reply_not_found(result) and "reply_parameters" in payload:
            retry_payload = {k: v for k, v in payload.items()
                             if k != "reply_parameters"}
            result = call("sendRichMessage", retry_payload, retries=0,
                          http_timeout=20, rate_retries=0)
            if isinstance(result, dict):
                result["reply_fallback"] = True
    except Exception as exc:  # ambiguous: may have landed; never fall back
        if idempotency_key:
            _ledger_record(chat_id, idempotency_key, [], status="UNKNOWN",
                           error=str(exc), payload_hash=phash)
        return {"ok": False, "ambiguous": True, "status": "UNKNOWN",
                "error": _redact(str(exc))[:200],
                "rich": {"attempted": True, "used": False, "fallback": False,
                         "is_rtl": is_rtl}}
    if isinstance(result, dict) and result.get("ok"):
        mid = ((result.get("result") or {}).get("message_id")
               if isinstance(result.get("result"), dict) else None)
        if idempotency_key:
            _ledger_record(chat_id, idempotency_key, [mid] if mid else [],
                           status="SENT" if mid else "UNKNOWN",
                           payload_hash=phash)
        if tokens and mid:
            bind_callback_message(tokens, mid)
        result["rich"] = {"attempted": True, "used": True, "fallback": False,
                          "is_rtl": is_rtl}
        return result
    # Definitive rejection (incl. 429 with no retry): release the claim by
    # marking FAILED, then fall back to the proven HTML/chunk path. The
    # fallback re-claims the same key (FAILED entries are reclaimable only
    # with a matching payload hash, so clear it first via a fresh record
    # with the fallback hash computed inside send_message_once; to keep
    # that simple, drop the claim by recording FAILED with empty hash and
    # let _ledger_claim treat empty-hash FAILED as reclaimable).
    if idempotency_key:
        _ledger_record(chat_id, idempotency_key, [], status="FAILED",
                       error=str((result or {}).get("description") or result),
                       payload_hash="")
    # Drop the never-delivered rich-attempt button tokens before send_text
    # registers its own tokens, preventing orphaned live entries.
    _drop_callbacks(tokens)
    fallback = send_text(chat_id, text,
                         reply_to_message_id=reply_to_message_id,
                         idempotency_key=idempotency_key, use_markdown=True,
                         buttons=buttons,
                         buttons_ttl_secs=buttons_ttl_secs,
                         origin_message_id=origin_message_id)
    if isinstance(fallback, dict):
        fallback["rich"] = {"attempted": True, "used": False, "fallback": True,
                            "is_rtl": is_rtl,
                            "rich_error": _redact(
                                str((result or {}).get("description")
                                    or "rich rejected"))[:200]}
    return fallback



def call_multipart(method, fields, file_field, file_path, file_bytes=None):
    """POST a multipart/form-data request with one file part and retry support."""
    boundary = "----muse-tg-" + uuid.uuid4().hex
    body = bytearray()
    for name, value in fields.items():
        if value is None:
            continue
        body += f"--{boundary}\r\n".encode("utf-8")
        body += f'Content-Disposition: form-data; name="{name}"\r\n\r\n'.encode(
            "utf-8"
        )
        body += str(value).encode("utf-8") + b"\r\n"
    filename = re.sub(r"[^A-Za-z0-9._-]+", "_", os.path.basename(file_path)) or "file"
    content_type = (
        mimetypes.guess_type(filename)[0] or "application/octet-stream"
    )
    body += f"--{boundary}\r\n".encode("utf-8")
    body += (
        f'Content-Disposition: form-data; name="{file_field}"; '
        f'filename="{filename}"\r\n'
    ).encode("utf-8")
    body += f"Content-Type: {content_type}\r\n\r\n".encode("utf-8")
    if file_bytes is None:
        with open(file_path, "rb") as fh:
            body += fh.read(MAX_UPLOAD_BYTES + 1)
    else:
        body += file_bytes
    if len(body) > MAX_UPLOAD_BYTES + 65536:
        raise RuntimeError("upload exceeds size cap")
    body += b"\r\n"
    body += f"--{boundary}--\r\n".encode("utf-8")
    url = build_url(method)
    headers = {"Content-Type": f"multipart/form-data; boundary={boundary}"}
    raw_body = bytes(body)

    attempt = 0
    while True:
        request = urllib.request.Request(url, data=raw_body, headers=headers)
        try:
            with urllib.request.build_opener(NoRedirect()).open(
                request, timeout=180
            ) as resp:
                return read_json_response(resp)
        except urllib.error.HTTPError as exc:
            body_json = _parse_http_error_json(exc, limit=65536)
            if exc.code == 429 and attempt < MAX_RETRIES:
                retry_after = _parse_retry_after(body_json)
                time.sleep(min(max(retry_after, 1.0), float(MAX_RETRY_AFTER_SECS)))
                attempt += 1
                continue
            if isinstance(body_json, dict):
                return body_json
            raise
        except (urllib.error.URLError, TimeoutError, OSError):
            # Never blind-retry ambiguous multipart uploads; delivery state may
            # already be committed server-side.
            raise


# Typed outbound media: extension allowlist + magic bytes per kind, on
# top of validate_send_path (allowed roots, owner DM, non-sensitive).
OUTBOUND_KINDS = {
    "animation": {".gif", ".mp4", ".webm"},
    "sticker": {".webp", ".webm", ".tgs"},
    "voice": {".ogg", ".opus"},
    "audio": {".mp3", ".m4a", ".ogg", ".oga", ".opus", ".flac", ".wav", ".aac"},
    "photo": {".jpg", ".jpeg", ".png", ".webp", ".gif"},
    "video": {".mp4", ".mov", ".webm", ".mkv"},
}


def _outbound_magic_ok(head, ext):
    if ext in (".jpg", ".jpeg"):
        return head[:3] == b"\xff\xd8\xff"
    if ext == ".png":
        return head[:8] == b"\x89PNG\r\n\x1a\n"
    if ext == ".gif":
        return head[:6] in (b"GIF87a", b"GIF89a")
    if ext == ".webp":
        return head[:4] == b"RIFF" and head[8:12] == b"WEBP"
    if ext == ".tgs":
        return head[:2] == b"\x1f\x8b"  # gzipped Lottie
    if ext in (".ogg", ".oga", ".opus"):
        return head[:4] == b"OggS"
    if ext == ".mp3":
        return head[:3] == b"ID3" or head[:2] in (b"\xff\xfb", b"\xff\xf3", b"\xff\xf2")
    if ext == ".wav":
        return head[:4] == b"RIFF" and head[8:12] == b"WAVE"
    if ext == ".flac":
        return head[:4] == b"fLaC"
    if ext in (".mp4", ".mov", ".m4a"):
        return head[4:8] == b"ftyp"
    if ext == ".aac":
        return head[4:8] == b"ftyp" or head[:2] in (b"\xff\xf1", b"\xff\xf9")
    if ext in (".webm", ".mkv"):
        return head[:4] == b"\x1aE\xdf\xa3"
    return False


def validate_outbound_kind(file_path, kind, head=None):
    """Refuse (exit 2) unless ext is allowlisted for kind and magic matches."""
    ext = os.path.splitext(str(file_path))[1].lower()
    if kind not in OUTBOUND_KINDS or ext not in OUTBOUND_KINDS[kind]:
        print(f"error: {ext or '(no extension)'} not allowed for send-{kind}-file",
              file=sys.stderr); sys.exit(2)
    if head is None:
        with open(file_path, "rb") as fh:
            head = fh.read(16)
    if not _outbound_magic_ok(head, ext):
        print(f"error: magic bytes do not match {ext} for send-{kind}-file",
              file=sys.stderr); sys.exit(2)
    return ext


def _read_validated_bytes(file_path, max_bytes):
    """Open once with O_NOFOLLOW, verify regular file via fstat, read bounded."""
    fd = os.open(file_path, os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0))
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode) or st.st_size > max_bytes:
            print(f"error: file too large or not regular: {st.st_size} bytes", file=sys.stderr)
            sys.exit(2)
        buf = bytearray()
        while len(buf) <= max_bytes:
            chunk = os.read(fd, 1024 * 1024)
            if not chunk:
                break
            buf.extend(chunk)
        if len(buf) > max_bytes:
            print("error: file grew past upload cap", file=sys.stderr); sys.exit(2)
        return bytes(buf)
    finally:
        os.close(fd)


def upload_file(
    method,
    file_field,
    chat_id,
    file_path,
    caption,
    reply_to_message_id=None,
    message_thread_id=None,
    extra_fields=None,
    buttons=None,
    kind=None,
    idempotency_key=None,
    buttons_ttl_secs=CALLBACK_TTL_SECS,
    origin_message_id=None,
    auto_idempotency=False,
):
    require_owner_chat(chat_id)
    file_path = validate_send_path(file_path)
    if caption and _utf16_len(caption) > 1024:
        print("error: caption over 1024 characters", file=sys.stderr); sys.exit(2)
    # Open once, no-follow, and read with a hard cap: closes the TOCTOU gap
    # between path validation, magic-byte inspection, hashing, and upload.
    data = _read_validated_bytes(file_path, MAX_UPLOAD_BYTES)
    if kind:
        validate_outbound_kind(file_path, kind, head=data[:16])
    fields = {"chat_id": chat_id}
    if caption:
        fields["caption"] = caption
    if reply_to_message_id is not None:
        fields["reply_to_message_id"] = reply_to_message_id
    if message_thread_id is not None:
        fields["message_thread_id"] = message_thread_id
    if extra_fields:
        fields.update(extra_fields)
    # Multipart idempotency: caller key, or (when auto_idempotency=True) a
    # hash of validated file bytes + caption + reply + buttons + method.
    phash = hashlib.sha256(json.dumps({
        "method": method, "chat_id": str(chat_id),
        "file_sha256": hashlib.sha256(data).hexdigest(),
        "caption": caption or "", "reply": reply_to_message_id,
        "buttons": buttons or [],
    }, sort_keys=True, ensure_ascii=False).encode()).hexdigest()
    if not idempotency_key and auto_idempotency:
        idempotency_key = "upload:" + phash
    if idempotency_key:
        hit = _ledger_lookup(chat_id, idempotency_key)
        if hit is not None and hit.get("status") != "FAILED":
            if hit.get("payload_hash") and hit["payload_hash"] != phash:
                return {"ok": False, "status": "KEY_REUSE_MISMATCH",
                        "error": "idempotency key reused with different payload"}
            if hit.get("status") == "SENT":
                ids = hit.get("message_ids", [])
                return {"ok": True, "duplicate": True, "status": "SENT",
                        "message_id": ids[0] if ids else None,
                        "message_ids": ids}
            return {"ok": False, "ambiguous": True,
                    "status": hit.get("status", "UNKNOWN"),
                    "error": "previous upload has unknown/in-flight delivery state"}
        if not _ledger_claim(chat_id, idempotency_key, phash):
            hit = _ledger_lookup(chat_id, idempotency_key)
            if hit is not None and hit.get("status") == "SENT":
                ids = hit.get("message_ids", [])
                return {"ok": True, "duplicate": True, "status": "SENT",
                        "message_id": ids[0] if ids else None,
                        "message_ids": ids}
            return {"ok": False, "ambiguous": True, "status": "PENDING",
                    "error": "idempotency key already claimed or ledger corrupt"}
    tokens = []
    if buttons is not None:
        markup, tokens = build_inline_keyboard(
            chat_id, buttons, ttl_secs=buttons_ttl_secs,
            origin_message_id=origin_message_id)
        fields["reply_markup"] = json.dumps(markup)
    try:
        result = call_multipart(method, fields, file_field, file_path,
                                file_bytes=data)
        if _is_reply_not_found(result) and "reply_to_message_id" in fields:
            retry_fields = {k: v for k, v in fields.items()
                            if k != "reply_to_message_id"}
            result = call_multipart(method, retry_fields, file_field,
                                    file_path, file_bytes=data)
            if isinstance(result, dict):
                result["reply_fallback"] = True
    except Exception as exc:
        if idempotency_key:
            _ledger_record(chat_id, idempotency_key, [], status="UNKNOWN",
                           error=str(exc), payload_hash=phash)
        return {"ok": False, "ambiguous": True, "status": "UNKNOWN",
                "error": _redact(str(exc))[:200]}
    if not isinstance(result, dict) or type(result.get("ok")) is not bool:
        result = {"ok": False, "ambiguous": True, "status": "UNKNOWN",
                  "description": "malformed Telegram response"}
    mid = ((result.get("result") or {}).get("message_id")
           if isinstance(result.get("result"), dict) else None)
    if idempotency_key:
        if result.get("ok") and type(mid) is int:
            _ledger_record(chat_id, idempotency_key, [mid], status="SENT",
                           payload_hash=phash)
        elif result.get("ok"):
            _ledger_record(chat_id, idempotency_key, [], status="UNKNOWN",
                           error="ok response without valid integer message_id",
                           payload_hash=phash)
            result["ambiguous"] = True
            result["status"] = "UNKNOWN"
        else:
            code = result.get("error_code")
            is_definitive_4xx = (type(code) is int and 400 <= code < 500 and code != 408)
            status = "FAILED" if is_definitive_4xx else "UNKNOWN"
            _ledger_record(chat_id, idempotency_key, [], status=status,
                           error=str(result.get("description") or result),
                           payload_hash=phash)
            if status == "UNKNOWN":
                result["ambiguous"] = True
                result["status"] = "UNKNOWN"
    if tokens and result.get("ok") and mid:
        bind_callback_message(tokens, mid)
    elif tokens and not result.get("ambiguous"):
        _drop_callbacks(tokens)
    return result


def main():
    parser = argparse.ArgumentParser(description="Telegram Bot API helper")
    sub = parser.add_subparsers(dest="command", required=True)

    sub.add_parser("get-me")

    p_updates = sub.add_parser("get-updates")
    p_updates.add_argument("--offset", type=int, default=None)
    p_updates.add_argument("--timeout", type=int, default=0)
    p_updates.add_argument(
        "--allowed-updates",
        default="message",
        help="comma-separated Telegram update types to poll",
    )

    p_send = sub.add_parser("send-message")
    p_send.add_argument("--chat-id", required=True)
    p_send.add_argument("--text", required=True)
    p_send.add_argument("--reply-to-message-id", type=int, default=None)
    p_send.add_argument("--message-thread-id", type=int, default=None)
    p_send.add_argument(
        "--parse-mode", choices=["plain", "HTML", "MarkdownV2"], default="plain"
    )
    p_send.add_argument(
        "--markdown",
        action="store_true",
        help="convert common Markdown to Telegram HTML with plain-text fallback",
    )
    p_send.add_argument(
        "--prefix",
        default="",
        help="optional response prefix prepended to the message text",
    )
    p_send.add_argument(
        "--idempotency-key",
        default=None,
        help="repeat sends with the same key return the stored result instead of re-sending (24h)",
    )
    p_send.add_argument(
        "--buttons-json", default=None,
        help='inline buttons: [[{"text":"..","action":"id"}]] (callback only)',
    )
    p_send.add_argument("--buttons-ttl-secs", type=int, default=CALLBACK_TTL_SECS)
    p_send.add_argument("--origin-message-id", type=int, default=None)
    p_send.add_argument("--rtl-wrap", action="store_true",
                        help="prefix RTL lines (outside code fences) with RLM U+200F")

    p_rich = sub.add_parser("send-rich")
    p_rich.add_argument("--chat-id", required=True)
    p_rich.add_argument("--text", required=True)
    p_rich.add_argument("--reply-to-message-id", type=int, default=None)
    p_rich.add_argument("--idempotency-key", default=None)
    p_rich.add_argument("--buttons-json", default=None)
    p_rich.add_argument("--buttons-ttl-secs", type=int, default=CALLBACK_TTL_SECS)
    p_rich.add_argument("--origin-message-id", type=int, default=None)
    p_rich.add_argument("--rtl", choices=["auto", "true", "false"], default="auto")

    p_draft = sub.add_parser("send-draft",
                             help="ephemeral streaming preview via sendMessageDraft (Bot API 9.3+)")
    p_draft.add_argument("--chat-id", required=True)
    p_draft.add_argument("--draft-id", required=True, type=int)
    p_draft.add_argument("--text", required=True)
    p_draft.add_argument("--markdown", action="store_true")
    p_draft.add_argument("--can-stop", action="store_true")

    p_rdraft = sub.add_parser("send-rich-draft",
                              help="ephemeral rich preview via sendRichMessageDraft (Bot API 10.1+)")
    p_rdraft.add_argument("--chat-id", required=True)
    p_rdraft.add_argument("--draft-id", required=True, type=int)
    p_rdraft.add_argument("--text", required=True)
    p_rdraft.add_argument("--rtl", choices=["auto", "true", "false"], default="auto")
    p_rdraft.add_argument("--can-stop", action="store_true")

    p_quote = sub.add_parser("send-quote")
    p_quote.add_argument("--chat-id", required=True)
    p_quote.add_argument("--text", required=True)
    p_quote.add_argument("--header", default="", help="optional bold header above the blockquote")
    p_quote.add_argument("--reply-to-message-id", type=int, default=None)
    p_quote.add_argument("--message-thread-id", type=int, default=None)
    p_quote.add_argument("--idempotency-key", default=None)

    p_action = sub.add_parser("send-chat-action")
    p_action.add_argument("--chat-id", required=True)
    p_action.add_argument("--action", default="typing")
    p_action.add_argument("--message-thread-id", type=int, default=None)

    p_edit = sub.add_parser("edit-message")
    p_edit.add_argument("--chat-id", required=True)
    p_edit.add_argument("--message-id", required=True, type=int)
    p_edit.add_argument("--text", required=True)
    p_edit.add_argument(
        "--parse-mode", choices=["plain", "HTML", "MarkdownV2"], default="plain"
    )
    p_edit.add_argument("--markdown", action="store_true")
    p_edit.add_argument("--buttons-json", default=None,
                        help='inline buttons: [[{"text":"..","action":"id"}]] (callback only)')
    p_edit.add_argument("--buttons-ttl-secs", type=int, default=CALLBACK_TTL_SECS)
    p_edit.add_argument("--origin-message-id", type=int, default=None)

    p_delete = sub.add_parser("delete-message")
    p_delete.add_argument("--chat-id", required=True)
    p_delete.add_argument("--message-id", required=True, type=int)

    p_sendfile = sub.add_parser("send-file")
    p_sendfile.add_argument("--chat-id", required=True)
    p_sendfile.add_argument("--path", required=True)
    p_sendfile.add_argument("--caption", default=None)
    p_sendfile.add_argument("--reply-to-message-id", type=int, default=None)
    p_sendfile.add_argument("--message-thread-id", type=int, default=None)
    p_sendfile.add_argument("--buttons-json", default=None)
    p_sendfile.add_argument("--idempotency-key", default=None)
    p_sendfile.add_argument("--buttons-ttl-secs", type=int, default=CALLBACK_TTL_SECS)
    p_sendfile.add_argument("--origin-message-id", type=int, default=None)

    p_sendphoto = sub.add_parser("send-photo-file")
    p_sendphoto.add_argument("--chat-id", required=True)
    p_sendphoto.add_argument("--path", required=True)
    p_sendphoto.add_argument("--caption", default=None)
    p_sendphoto.add_argument("--reply-to-message-id", type=int, default=None)
    p_sendphoto.add_argument("--message-thread-id", type=int, default=None)
    p_sendphoto.add_argument("--buttons-json", default=None)
    p_sendphoto.add_argument("--idempotency-key", default=None)
    p_sendphoto.add_argument("--buttons-ttl-secs", type=int, default=CALLBACK_TTL_SECS)
    p_sendphoto.add_argument("--origin-message-id", type=int, default=None)

    p_sendvideo = sub.add_parser("send-video-file")
    p_sendvideo.add_argument("--chat-id", required=True)
    p_sendvideo.add_argument("--path", required=True)
    p_sendvideo.add_argument("--caption", default=None)
    p_sendvideo.add_argument("--reply-to-message-id", type=int, default=None)
    p_sendvideo.add_argument("--message-thread-id", type=int, default=None)
    p_sendvideo.add_argument("--buttons-json", default=None)
    p_sendvideo.add_argument("--idempotency-key", default=None)
    p_sendvideo.add_argument("--buttons-ttl-secs", type=int, default=CALLBACK_TTL_SECS)
    p_sendvideo.add_argument("--origin-message-id", type=int, default=None)

    for _name in ("send-animation-file", "send-sticker-file",
                  "send-voice-file", "send-audio-file"):
        _p = sub.add_parser(_name)
        _p.add_argument("--chat-id", required=True)
        _p.add_argument("--path", required=True)
        if _name != "send-sticker-file":
            _p.add_argument("--caption", default=None)
        _p.add_argument("--reply-to-message-id", type=int, default=None)
        _p.add_argument("--message-thread-id", type=int, default=None)
        _p.add_argument("--buttons-json", default=None)
        _p.add_argument("--idempotency-key", default=None)
        _p.add_argument("--buttons-ttl-secs", type=int, default=CALLBACK_TTL_SECS)
        _p.add_argument("--origin-message-id", type=int, default=None)
    p_approval = sub.add_parser("send-approval")
    p_approval.add_argument("--chat-id", required=True)
    p_approval.add_argument("--text", required=True)
    p_approval.add_argument("--approval-id", required=True)
    p_approval.add_argument("--reply-to-message-id", type=int, default=None)
    p_approval.add_argument("--message-thread-id", type=int, default=None)
    p_approval.add_argument("--idempotency-key", default=None)

    p_react = sub.add_parser("react")
    p_react.add_argument("--chat-id", required=True)
    p_react.add_argument("--message-id", required=True, type=int)
    p_react.add_argument("--emoji", default="👍")
    p_react.add_argument("--clear", action="store_true",
                         help="remove the bot's reaction on this message")

    p_answer = sub.add_parser("answer-callback")
    p_answer.add_argument("--callback-query-id", required=True)
    p_answer.add_argument("--text", default=None)

    p_remove = sub.add_parser("remove-keyboard")
    p_remove.add_argument("--chat-id", required=True)
    p_remove.add_argument("--message-id", required=True, type=int)

    p_getfile = sub.add_parser("get-file")
    p_getfile.add_argument("--file-id", required=True)

    p_download = sub.add_parser("download-file")
    p_download.add_argument("--file-id", required=True)
    p_download.add_argument("--out", required=True)
    p_download.add_argument("--max-bytes", type=int, default=MAX_DOWNLOAD_BYTES)

    p_setcmds = sub.add_parser("set-commands")
    p_setcmds.add_argument("--lang", choices=["fa", "en"], default="fa")
    sub.add_parser("get-commands")

    p_profile = sub.add_parser("set-profile-photo")
    p_profile.add_argument("--path", required=True)

    sub.add_parser("consume-callbacks",
                   help="mark callback tokens used; JSON list on stdin "
                        "(hook only, after durable enqueue)")
    p_adm = sub.add_parser("is-group-admin")
    p_adm.add_argument("--chat-id", required=True)
    p_adm.add_argument("--user-id", type=int, required=True)

    args = parser.parse_args()
    if args.command in ("send-approval", "is-group-admin"):
        print("error: disabled in DM-only mode", file=sys.stderr); sys.exit(2)
    if owner_id() is None:
        # Every operational command requires a configured owner.
        print("error: owner_id not configured (fail-closed)", file=sys.stderr); sys.exit(2)
    GROUP_CHAT_COMMANDS = ("send-message", "send-rich", "send-chat-action", "react")
    if hasattr(args, "chat_id"):
        if args.command in GROUP_CHAT_COMMANDS:
            require_authorized_chat(args.chat_id)
        else:
            require_owner_chat(args.chat_id)
    _target_is_group = (
        hasattr(args, "chat_id")
        and str(args.chat_id) != str(owner_id())
        and is_installed_group(args.chat_id)
    )
    if _target_is_group and args.command in ("send-message", "send-rich") and getattr(args, "buttons_json", None):
        print("error: inline buttons are disabled in group mode", file=sys.stderr); sys.exit(2)
    if getattr(args, "message_thread_id", None) is not None and not _target_is_group:
        print("error: threads are disabled in DM-only mode", file=sys.stderr); sys.exit(2)

    if args.command == "get-me":
        result = call("getMe")
    elif args.command == "get-updates":
        allowed = ["message", "callback_query"]  # DM-only; edited stays disabled
        payload = {
            "timeout": min(max(args.timeout, 0), 50),
            "allowed_updates": allowed,
            "limit": 100,
        }
        if args.offset is not None:
            if args.offset < 0:
                print("error: offset must be non-negative", file=sys.stderr); sys.exit(2)
            payload["offset"] = args.offset
        result = call("getUpdates", payload, retries=0, http_timeout=payload["timeout"] + 15)
        if isinstance(result, dict) and result.get("ok") and isinstance(result.get("result"), list):
            oid = owner_id()
            updates = result["result"]
            result["raw_count"] = len(updates)
            result["max_update_id"] = max(
                (u.get("update_id") for u in updates if isinstance(u, dict)
                 and isinstance(u.get("update_id"), int)
                 and not isinstance(u.get("update_id"), bool)), default=None)
            # Only owner DM messages/callbacks and installed/installable group messages leave the helper.
            result["result"] = [u for u in updates if _is_allowed_update(u, oid)]
    elif args.command == "send-message":
        result = send_text(
            args.chat_id,
            args.text,
            reply_to_message_id=args.reply_to_message_id,
            idempotency_key=args.idempotency_key,
            message_thread_id=args.message_thread_id,
            parse_mode=args.parse_mode,
            use_markdown=args.markdown,
            prefix=args.prefix,
            buttons=json.loads(args.buttons_json) if args.buttons_json else None,
            buttons_ttl_secs=args.buttons_ttl_secs,
            origin_message_id=args.origin_message_id,
            rtl_wrap_lines=True if args.rtl_wrap else None,
        )
    elif args.command == "send-rich":
        result = send_rich(
            args.chat_id, args.text,
            reply_to_message_id=args.reply_to_message_id,
            idempotency_key=args.idempotency_key,
            buttons=json.loads(args.buttons_json) if args.buttons_json else None,
            force_rtl=None if args.rtl == "auto" else args.rtl == "true",
            buttons_ttl_secs=args.buttons_ttl_secs,
            origin_message_id=args.origin_message_id,
        )
    elif args.command == "send-quote":
        if _utf16_len(args.text) > TEXT_LIMIT - 64:
            print("error: quote text too long", file=sys.stderr); sys.exit(2)
        quoted = f"<blockquote>{html.escape(args.text)}</blockquote>"
        if args.header:
            quoted = f"<b>{html.escape(args.header)}</b>\n{quoted}"
        q_payload = {
            "chat_id": args.chat_id,
            "text": quoted,
            "parse_mode": "HTML",
            "_plain_text": f"{args.header}\n> {args.text}" if args.header else f"> {args.text}",
        }
        if args.reply_to_message_id is not None:
            q_payload["reply_to_message_id"] = args.reply_to_message_id
        if args.message_thread_id is not None:
            q_payload["message_thread_id"] = args.message_thread_id
        result = send_message_once(args.chat_id, q_payload, args.idempotency_key)
    elif args.command == "send-chat-action":
        action_payload = {"chat_id": args.chat_id, "action": args.action}
        if args.message_thread_id is not None:
            action_payload["message_thread_id"] = args.message_thread_id
        result = call("sendChatAction", action_payload, retries=0, http_timeout=5, rate_retries=0)
    elif args.command == "edit-message":
        if _utf16_len(args.text) > TEXT_LIMIT:
            print(
                f"error: edit text exceeds {TEXT_LIMIT} UTF-16 units; "
                f"send a new message instead",
                file=sys.stderr,
            )
            sys.exit(2)
        edit_payload = _prepare_text_payload(
            args.chat_id,
            args.text,
            parse_mode=args.parse_mode,
            use_markdown=args.markdown,
        )
        edit_payload["message_id"] = args.message_id
        tokens = []
        if args.buttons_json:
            edit_payload["reply_markup"], tokens = build_inline_keyboard(
                args.chat_id, json.loads(args.buttons_json),
                ttl_secs=args.buttons_ttl_secs,
                origin_message_id=args.origin_message_id)
        result = _call_with_parse_fallback("editMessageText", edit_payload)
        if tokens and isinstance(result, dict) and result.get("ok"):
            bind_callback_message(tokens, args.message_id)
        elif tokens:
            _drop_callbacks(tokens)
    elif args.command == "delete-message":
        result = call("deleteMessage",
                      {"chat_id": args.chat_id, "message_id": args.message_id},
                      retries=0, http_timeout=10, rate_retries=0)
    elif args.command == "send-file":
        result = upload_file(
            "sendDocument",
            "document",
            args.chat_id,
            args.path,
            args.caption,
            args.reply_to_message_id,
            args.message_thread_id,
            buttons=json.loads(args.buttons_json) if args.buttons_json else None,
            idempotency_key=args.idempotency_key,
            auto_idempotency=True,
            buttons_ttl_secs=args.buttons_ttl_secs,
            origin_message_id=args.origin_message_id,
        )
    elif args.command == "send-photo-file":
        result = upload_file(
            "sendPhoto",
            "photo",
            args.chat_id,
            args.path,
            args.caption,
            args.reply_to_message_id,
            args.message_thread_id,
            buttons=json.loads(args.buttons_json) if args.buttons_json else None,
            kind="photo",
            idempotency_key=args.idempotency_key,
            auto_idempotency=True,
            buttons_ttl_secs=args.buttons_ttl_secs,
            origin_message_id=args.origin_message_id,
        )
    elif args.command == "send-video-file":
        result = upload_file(
            "sendVideo",
            "video",
            args.chat_id,
            args.path,
            args.caption,
            args.reply_to_message_id,
            args.message_thread_id,
            extra_fields={"supports_streaming": "true"},
            buttons=json.loads(args.buttons_json) if args.buttons_json else None,
            kind="video",
            idempotency_key=args.idempotency_key,
            auto_idempotency=True,
            buttons_ttl_secs=args.buttons_ttl_secs,
            origin_message_id=args.origin_message_id,
        )
    elif args.command in ("send-animation-file", "send-sticker-file",
                          "send-voice-file", "send-audio-file"):
        _kind = args.command.split("-")[1]
        _method, _field = {
            "animation": ("sendAnimation", "animation"),
            "sticker": ("sendSticker", "sticker"),
            "voice": ("sendVoice", "voice"),
            "audio": ("sendAudio", "audio"),
        }[_kind]
        result = upload_file(
            _method, _field, args.chat_id, args.path,
            getattr(args, "caption", None),
            args.reply_to_message_id, args.message_thread_id,
            buttons=json.loads(args.buttons_json) if args.buttons_json else None,
            kind=_kind,
            idempotency_key=args.idempotency_key,
            auto_idempotency=True,
            buttons_ttl_secs=args.buttons_ttl_secs,
            origin_message_id=args.origin_message_id,
        )
    elif args.command == "consume-callbacks":
        raw_cb = sys.stdin.read(1024 * 1024 + 1)
        if len(raw_cb) > 1024 * 1024:
            print("error: callback token list too large", file=sys.stderr); sys.exit(2)
        try:
            tokens = json.loads(raw_cb or "[]")
        except ValueError:
            print("error: stdin must be a JSON list of tokens", file=sys.stderr); sys.exit(2)
        if not isinstance(tokens, list) or not all(
                isinstance(t, str) and re.fullmatch(r"[A-Za-z0-9_-]{16,64}", t)
                for t in tokens):
            print("error: invalid callback token list", file=sys.stderr); sys.exit(2)
        result = {"ok": True, "consumed": consume_callbacks(tokens)}
    elif args.command == "send-approval":
        print("error: disabled in DM-only mode", file=sys.stderr); sys.exit(2)
    elif args.command == "react":
        if args.clear:
            reaction_list = []
        else:
            if args.emoji not in ALLOWED_REACTIONS:
                print("error: reaction emoji not in Bot API allowed set",
                      file=sys.stderr); sys.exit(2)
            reaction_list = [{"type": "emoji", "emoji": args.emoji}]
        result = call(
            "setMessageReaction",
            {
                "chat_id": args.chat_id,
                "message_id": args.message_id,
                "reaction": reaction_list,
            },
            retries=0, http_timeout=5, rate_retries=0,
        )
    elif args.command == "answer-callback":
        if not re.fullmatch(r"[A-Za-z0-9_-]{1,64}", args.callback_query_id):
            print("error: invalid callback_query_id", file=sys.stderr); sys.exit(2)
        payload = {"callback_query_id": args.callback_query_id}
        if args.text:
            payload["text"] = args.text[:200]
        result = call("answerCallbackQuery", payload, retries=0, http_timeout=4, rate_retries=0)
    elif args.command == "set-profile-photo":
        # Only the bot's own avatar images under ~/workspace/avatars.
        expanded = os.path.expanduser(args.path)
        real = os.path.realpath(expanded)
        avatars = os.path.realpath(os.path.expanduser("~/workspace/avatars"))
        parts = real.split(os.sep)
        if (os.path.islink(expanded) or not real.startswith(avatars + os.sep)
                or any(p.startswith(".") and p not in (".", "..") for p in parts)
                or any(_SENSITIVE_NAME.search(p) for p in parts if p)
                or os.path.splitext(real)[1].lower() not in (".jpg", ".jpeg", ".png")):
            print("error: profile photo must be a jpg/png under ~/workspace/avatars",
                  file=sys.stderr); sys.exit(2)
        data = _read_validated_bytes(real, 10 * 1024 * 1024)
        if not (data.startswith(b"\xff\xd8\xff") or data.startswith(b"\x89PNG\r\n\x1a\n")):
            print("error: profile photo must be a real jpg/png under 10MiB",
                  file=sys.stderr); sys.exit(2)
        result = call_multipart(
            "setMyProfilePhoto",
            {"photo": json.dumps({"type": "static",
                                  "photo": "attach://profile_photo"})},
            "profile_photo", real, file_bytes=data)
    elif args.command == "remove-keyboard":
        result = call(
            "editMessageReplyMarkup",
            {
                "chat_id": args.chat_id,
                "message_id": args.message_id,
                "reply_markup": {"inline_keyboard": []},
            },
            retries=0, http_timeout=5, rate_retries=0,
        )
    elif args.command == "get-file":
        result = call("getFile", {"file_id": args.file_id})
    elif args.command == "download-file":
        result = download_file(args.file_id, args.out, max_bytes=args.max_bytes)
    elif args.command == "send-draft":
        if args.draft_id == 0:
            print("error: draft_id must be non-zero", file=sys.stderr); sys.exit(2)
        if not args.text or not args.text.strip():
            print("error: empty draft text", file=sys.stderr); sys.exit(2)
        text_val = split_text(args.text, TEXT_LIMIT)[0] if _utf16_len(args.text) > TEXT_LIMIT else args.text
        d_payload = {"chat_id": args.chat_id, "draft_id": args.draft_id}
        if args.markdown:
            d_payload["text"] = markdown_to_telegram_html(text_val)
            d_payload["parse_mode"] = "HTML"
            d_payload["_plain_text"] = text_val
        else:
            d_payload["text"] = text_val
        if args.can_stop:
            d_payload["can_stop"] = True
        wire = {k: v for k, v in d_payload.items() if not k.startswith("_")}
        result = call("sendMessageDraft", wire, retries=0, http_timeout=10, rate_retries=0)
        if (isinstance(result, dict) and not result.get("ok")
                and wire.get("parse_mode") and _is_parse_error(result)):
            fb = dict(wire)
            fb.pop("parse_mode", None)
            fb["text"] = d_payload.get("_plain_text", text_val)
            result = call("sendMessageDraft", fb, retries=0, http_timeout=10, rate_retries=0)
    elif args.command == "send-rich-draft":
        if args.draft_id == 0:
            print("error: draft_id must be non-zero", file=sys.stderr); sys.exit(2)
        if not args.text or not args.text.strip():
            print("error: empty draft text", file=sys.stderr); sys.exit(2)
        is_rtl = detect_rtl(args.text) if args.rtl == "auto" else args.rtl == "true"
        rd_payload = {
            "chat_id": args.chat_id,
            "draft_id": args.draft_id,
            "rich_message": {"markdown": args.text[:RICH_MAX_CHARS], "is_rtl": is_rtl},
        }
        if args.can_stop:
            rd_payload["can_stop"] = True
        result = call("sendRichMessageDraft", rd_payload, retries=0, http_timeout=10, rate_retries=0)
    elif args.command == "set-commands":
        lang = getattr(args, "lang", "fa") or "fa"
        if lang == "en":
            cmds = [
                {"command": "start", "description": "Welcome & choose language"},
                {"command": "lang", "description": "Switch language (English / فارسی)"},
                {"command": "ping", "description": "Check bridge liveness & speed"},
                {"command": "status", "description": "Queue & conversation status"},
                {"command": "health", "description": "Bridge health & watchdog"},
                {"command": "memory", "description": "Learned Telegram rules"},
                {"command": "groups", "description": "Installed chat-only groups"},
                {"command": "stop", "description": "Cancel current reply"},
                {"command": "help", "description": "Show command help"},
            ]
        else:
            cmds = [
                {"command": "start", "description": "شروع و انتخاب زبان"},
                {"command": "lang", "description": "تغییر زبان (فارسی / English)"},
                {"command": "ping", "description": "بررسی سرعت و زنده بودن پل"},
                {"command": "status", "description": "وضعیت صف و گفتگو"},
                {"command": "health", "description": "سلامت پل و صف"},
                {"command": "memory", "description": "قانون‌های یادگرفته‌شده از تلگرام"},
                {"command": "groups", "description": "گروه‌های نصب‌شده"},
                {"command": "stop", "description": "توقف پاسخ در حال آماده‌سازی"},
                {"command": "help", "description": "راهنمای دستورها"},
            ]
        # Clear ALL non-owner scopes so system commands (/memory, /status, etc.)
        # only ever appear in the owner's private DM menu.
        for _scope in (
            {"type": "default"},
            {"type": "all_private_chats"},
            {"type": "all_group_chats"},
            {"type": "all_chat_administrators"},
        ):
            call("deleteMyCommands", {"scope": _scope})
        result = call("setMyCommands", {
            "commands": cmds,
            "scope": {"type": "chat", "chat_id": owner_id()},
        })
    elif args.command == "get-commands":
        result = call("getMyCommands", {
            "scope": {"type": "chat", "chat_id": owner_id()},
        })
    elif args.command == "is-group-admin":
        print("error: disabled in DM-only mode", file=sys.stderr); sys.exit(2)
    else:
        parser.error("unknown command")

    print(json.dumps(result, ensure_ascii=False))
    if not (isinstance(result, dict) and result.get("ok") is True):
        sys.exit(1)


if __name__ == "__main__":
    try:
        main()
    except SystemExit:
        raise
    except Exception as exc:
        print(json.dumps({"ok": False, "error": _redact(str(exc))[:300]}), file=sys.stderr)
        sys.exit(1)
