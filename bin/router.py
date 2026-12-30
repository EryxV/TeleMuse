#!/usr/bin/env python3
"""Zero-token DM-only message router for telegram-muse-bridge.

Routes every inbound Telegram update into DROP / MECHANICAL / WAKE:
  - DROP: non-owner, group, edited, threaded, bot, poison-typed, or
    forged/expired/used callback (expired/used are reported in
    expired_callbacks so the hook can toast + remove the keyboard).
  - MECHANICAL: exact /ping /help /health /stop /status /memory and export
    callbacks, answered without waking the model. Standing rules from
    shared memory are NOT hardcoded here; they wake the worker, which
    applies them from batch_context.shared_memory.
  - WAKE: owner DM messages and validated callbacks. Callback tokens
    are validated here but consumed by the hook only after durable
    enqueue (exactly-once with queue event dedupe).

Usage:
  router.py --bot-id <bot_username> --base-dir <dir> --allowlist '<json>'
  Reads a JSON array on stdin; outputs
  {"wake": [...], "mechanical": [...], "expired_callbacks": [...],
   "drop_count": M}
"""
import argparse
import fcntl
import json
import os
import re
import sys
import tempfile
import time
from contextlib import contextmanager

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import groups as _groups

DEFAULT_BASE = os.path.expanduser("~/workspace/telegram-bridge")
DROPPED_CAP = 200
MAX_STDIN_BYTES = 2 * 1024 * 1024
# No-wake mechanical commands: answered by bin/mechanical.py in the hook
# without waking the model. Exact command token only (optional @bot
# suffix, no arguments) so "/ping please think" still wakes the worker.
MECHANICAL_COMMANDS = ("ping", "help", "health", "stop", "status", "memory",
                       "groups", "start", "lang", "decline_system",
                       "install", "uninstall", "disableall",
                       "disablefor", "enablefor")
# Callback actions handled mechanically (no model wake). A button is a
# UI choice for the owner's own session only, never authorization for
# sensitive/external actions.
# export_md:<id> / export_file:<id> re-send the owner's own archived
# reply text as a file (mechanical.py revalidates archive id + hash).
# lang:fa / lang:en switches the bridge response language.
MECHANICAL_CALLBACK_ACTIONS = ("export_md", "export_file", "lang", "approve", "deny")


def _mechanical_callback(action):
    """Base mechanical action for a callback action id, else None."""
    if not action:
        return None
    base, _, suffix = str(action).partition(":")
    if base == "lang":
        return base if suffix in ("fa", "en") else None
    if base in ("approve", "deny"):
        return base if re.fullmatch(r"ap_[0-9a-f]{16,64}", suffix) else None
    if base in MECHANICAL_CALLBACK_ACTIONS and suffix:
        return base
    return None


def annotate_albums(msgs):
    """Album grouping annotation (defense in depth; hook also annotates)."""
    groups = {}
    for m in msgs:
        gid = m.get("media_group_id") or ""
        if gid:
            groups.setdefault(gid, []).append(m)
    for m in msgs:
        gid = m.get("media_group_id") or ""
        if gid and gid in groups:
            group = groups[gid]
            m["is_album"] = True
            m["album_size"] = len(group)
            m["album_index"] = group.index(m)
            m.setdefault("album_caption", next(
                (x.get("caption") for x in group if x.get("caption")), ""))
        else:
            m.setdefault("is_album", False)
            m.setdefault("album_size", 1)
            m.setdefault("album_index", 0)
    return msgs


def _norm_intent_text(text):
    t = str(text or "").lower()
    t = t.replace("ي", "ی").replace("ك", "ک").replace("\u200c", " ")
    return re.sub(r"\s+", " ", t).strip()


# High-confidence imperative VPS/VM terminal, OS, package, or bridge-change
# requests arriving via Telegram. Handled mechanically (zero tokens, no worker
# wake) so they are immediately redirected to the Muse app and cannot stall a
# worker or drag co-landed healthy messages into DEAD_LETTER.
# Informational questions ("what is apt?", "چیه؟") pass through.
_INFO_QUESTION_RE = re.compile(
    r"(?:\b(?:what\s+(?:is|are|does)|how\s+(?:to|do|does)|explain|why\s+(?:is|does|did)|difference)\b|"
    r"(?:چیه|چیست|یعنی\s+چی|توضیح\s+بده|فرقش|چه\s+فرقی))"
)
_DIRECT_SYS_CMD_RE = re.compile(
    r"^\s*(?:[$#]\s+)?`?(?:"
    r"sudo\s+|su\s+|"
    r"apt(?:-get)?\s+(?:update|upgrade|full-upgrade|dist-upgrade|autoremove|install|remove|purge)\b|"
    r"dpkg\s+-|snap\s+(?:install|remove|refresh|list)\b|"
    r"(?:yum|dnf|apk|pacman)\s+(?:update|upgrade|install|remove)\b|"
    r"systemctl\s+|service\s+\S+\s+(?:start|stop|restart|reload|status)\b|"
    r"journalctl\b|dmesg\b|crontab\b|"
    r"chmod\s+|chown\s+|chgrp\s+|rm\s+-[a-zA-Z]*[rf]|"
    r"reboot\b|shutdown\b|poweroff\b|halt\b|"
    r"(?:kill|pkill|killall)\s+|"
    r"(?:mkdir|touch|rmdir)\s+\S+|"
    r"(?:mv|cp)\s+(?:-[a-zA-Z]+\s+)*(?:/|~|\./)|"
    r"(?:ls|ps|top|htop|pwd|env|printenv|whoami|uname|df|free|du|uptime)\s*(?:`|$)|"
    r"ls\s+-[a-zA-Z]+|ls\s+(?:/|~)|"
    r"ps\s+(?:aux|-ef|-a|-e)\b|"
    r"df\s+-[a-zA-Z]+|free\s+-[a-zA-Z]+|du\s+-[a-zA-Z]+|uname\s+-[a-zA-Z]+|"
    r"(?:cat|head|tail|sed|awk|tee|nano|vim|vi)\s+(?:-[a-zA-Z0-9]+\s+)*(?:/|~|\./|\$)|"
    r"(?:tail|head)\s+-[fn]\s*\d*|"
    r"grep\s+-[a-zA-Z]+\s+|"
    r"git\s+(?:status|pull|push|fetch|clone|commit|checkout|reset|log|diff|branch)\b|"
    r"(?:pip3?|uv)\s+(?:install|uninstall|freeze|list|sync)\b|"
    r"(?:npm|pnpm|yarn|npx)\s+(?:install|ci|run|update|uninstall|exec)\b|"
    r"(?:python3?|bash|sh|zsh)\s+(?:-[a-zA-Z]+\s+)*(?:/|~|\./|\S+\.(?:py|sh)\b)|"
    r"(?:docker|docker-compose|podman)\s+(?:ps|logs|exec|run|up|down|restart|stop|start|pull|build|rm|rmi)\b|"
    r"(?:curl|wget)\s+(?:-+[a-zA-Z]|https?://)|"
    r"(?:ssh|scp|rsync)\s+|"
    r"(?:ufw|iptables|netstat|lsof)\b|ss\s+-[a-zA-Z]+|"
    r"tar\s+-[a-zA-Z]+|"
    r"(?:doctor|watchdog|warm-wait|backup-restore|prune-media)\.sh\b)"
)
_SYS_TARGET_RE = re.compile(
    r"(?:\b(?:apt(?:-get)?|dpkg|sudo|systemctl|journalctl|crontab|pip3?\s+install|npm\s+install|"
    r"docker|podman|ssh|scp|rsync|rm\s+-rf|terminal|shell|console|bash|cli|vps|vm|linux|"
    r"server|container|systemd|telegram-bridge|bridge\s+config|config\.json|"
    r"doctor\.sh|watchdog\.sh|warm-wait\.sh|backup-restore\.sh|telegram_bot\.py|"
    r"environment\s+variable|env\s+var|hook\s+script)\b|"
    r"(?:ترمینال|شل|خط\s+فرمان|کنسول|کامند|vps|وی\s*پی\s*اس|ماشین\s+مجازی|سرور|لینوکس|داکر|کانتینر)|"
    r"(?:آپدیت|اپدیت|به\s*روزرسانی|بروزرسانی)\s+(?:پکیج|بسته|سیستم|سرور|پل|بریج)|"
    r"(?:پکیج|بسته)(?:\s*ها)?\s+(?:رو|را)?\s*(?:آپدیت|اپدیت|آپگرید|اپگرید|بروز|به\s+روز)|"
    r"(?:دستور\s+سیستمی|کانفیگ\s+(?:پل|تلگرام|بریج)|هوک\s+(?:تلگرام|پل)|تلگرام\s*بریج|"
    r"لاگ\s*(?:های\s*)?(?:سرور|سیستم|پل|بریج|هوک)|رم\s+سرور|دیسک\s+سرور|پروسس|متغیر\s+محیطی))"
)
_IMPERATIVE_ACTION_RE = re.compile(
    r"(?:\b(?:run|execute|exec|install|upgrade|update|restart|start|stop|modify|edit|"
    r"disable|enable|delete|remove|apply|change|check|show|read|tail|kill|deploy|pull|push|clone)\b|"
    r"(?:اجرا|بزن|ران\s*کن|انجام\s+بده|آپدیت|اپدیت|آپگرید|اپگرید|بروز|به\s+روز|نصب|"
    r"ریستارت|استارت|تغییر\s+بده|عوض\s+کن|ویرایش|حذف|پاک|غیرفعال|فعال|"
    r"چک\s*کن|بررسی\s*کن|نشون\s*بده|ببین|بخون|بگیر|بکش|ببند|بساز))"
)


def _is_system_command_request(text):
    """True only for high-confidence requests to run VPS/VM terminal or bridge commands."""
    norm = _norm_intent_text(text)
    if not norm or len(norm) > 4000:
        return False
    if _INFO_QUESTION_RE.search(norm):
        return False
    if _DIRECT_SYS_CMD_RE.search(norm):
        return True
    return bool(_SYS_TARGET_RE.search(norm) and _IMPERATIVE_ACTION_RE.search(norm))

def _mechanical_command(text, bot_id):
    raw = (text or "").strip()
    m = re.fullmatch(r"/(ping|help|health|stop|status|memory|groups|start)(?:@([A-Za-z0-9_]+))?",
                     raw)
    if m:
        if m.group(2) and m.group(2).lower() != bot_id.lower():
            return None
        return m.group(1)
    ml = re.fullmatch(r"/lang(?:@([A-Za-z0-9_]+))?(?:\s+[A-Za-z\u0600-\u06FF_-]{1,16})?",
                      raw)
    if ml:
        if ml.group(1) and ml.group(1).lower() != bot_id.lower():
            return None
        return "lang"
    mu = re.fullmatch(r"/uninstall(?:@([A-Za-z0-9_]+))?\s+-[0-9]{1,20}", raw, re.IGNORECASE)
    if mu:
        if mu.group(1) and mu.group(1).lower() != bot_id.lower():
            return None
        return "uninstall"
    return None




def _write_stop_marker(base_dir, msg, now):
    """Synchronously record /stop so an in-flight reply.py sees it.

    stopped_at is the command's tg_date (falling back to poll time):
    messages sent after the /stop resume normally.
    """
    qdir = os.path.join(base_dir, "queue")
    os.makedirs(qdir, exist_ok=True)
    stopped_at = msg.get("tg_date")
    if not isinstance(stopped_at, (int, float)) or isinstance(stopped_at, bool):
        stopped_at = now
    marker = {"stopped_at": stopped_at, "chat_id": msg.get("chat_id"),
              "message_id": msg.get("message_id"),
              # Landing sequence for callback suppression in reply.py.
              "landed_at": now}
    path = os.path.join(qdir, "stop.json")
    with _lock(path + ".lock"):
        try:
            with open(path, encoding="utf-8") as _fh:
                existing = json.load(_fh)
            if isinstance(existing, dict) and isinstance(
                    existing.get("stopped_at"), (int, float)) \
                    and not isinstance(existing.get("stopped_at"), bool) \
                    and existing["stopped_at"] >= stopped_at:
                return
        except (OSError, ValueError):
            pass
        _atomic_write_json(path, marker)


def _safe_bot_id(raw):
    s = re.sub(r"[^A-Za-z0-9_.-]+", "_", (raw or "default").lstrip("@").strip())
    return s or "default"


def _norm_tid(tid):
    if tid is None:
        return None
    if isinstance(tid, bool):
        return "invalid"
    s = str(tid).strip()
    if not s or s.lower() == "null":
        return None
    try:
        return int(s)
    except ValueError:
        return "invalid"


@contextmanager
def _lock(lock_path):
    import stat as _stat
    os.makedirs(os.path.dirname(lock_path), exist_ok=True)
    flags = os.O_CREAT | os.O_RDWR | getattr(os, "O_NOFOLLOW", 0)
    fd = os.open(lock_path, flags, 0o600)
    try:
        if not _stat.S_ISREG(os.fstat(fd).st_mode):
            raise OSError("lock path is not a regular file")
        fcntl.flock(fd, fcntl.LOCK_EX)
        try:
            yield
        finally:
            fcntl.flock(fd, fcntl.LOCK_UN)
    finally:
        os.close(fd)


def _atomic_write_json(path, obj):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=os.path.dirname(path), prefix=".tmp-", suffix=".json")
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


def _record_unknown_senders(base_dir, msgs, reason, now, lock_path):
    """Aggregate unknown DM senders under one lock and one atomic fsync."""
    if not msgs:
        return
    u_path = os.path.join(base_dir, "queue", "unknown_senders.json")
    with _lock(lock_path):
        if os.path.islink(u_path):
            return
        data = {}
        if os.path.isfile(u_path):
            try:
                with open(u_path, encoding="utf-8") as _fh:
                    data = json.load(_fh)
                if not isinstance(data, dict):
                    raise ValueError("shape")
            except (OSError, ValueError):
                try:
                    os.replace(u_path, f"{u_path}.corrupt.{int(time.time())}")
                except OSError:
                    pass
                data = {}
        for msg in msgs:
            key = f"{msg.get('chat_id')}:{msg.get('from_id')}"
            rec = data.get(key)
            if not isinstance(rec, dict):
                rec = {
                    "chat_id": msg.get("chat_id"),
                    "from_id": msg.get("from_id"),
                    "from_username": msg.get("from_username", ""),
                    "from_first_name": msg.get("from_first_name", ""),
                    "reason": reason,
                    "count": 0,
                    "first_seen": now,
                }
            try:
                rec["count"] = int(rec.get("count") or 0) + 1
            except (TypeError, ValueError):
                rec["count"] = 1
            rec["last_seen"] = now
            rec["reason"] = reason
            data[key] = rec
        if len(data) > DROPPED_CAP:
            def _seen(kv):
                v = kv[1].get("last_seen", 0) if isinstance(kv[1], dict) else 0
                return v if isinstance(v, (int, float)) and not isinstance(v, bool) else 0
            data = dict(sorted(data.items(), key=_seen)[-DROPPED_CAP:])
        _atomic_write_json(u_path, data)


def _record_unknown_sender(base_dir, msg, reason, now, lock_path):
    _record_unknown_senders(base_dir, [msg], reason, now, lock_path)


def main():
    ap = argparse.ArgumentParser(description="DM-only message router (DROP/MECHANICAL/WAKE)")
    ap.add_argument("--bot-id", required=True)
    ap.add_argument("--base-dir", default=DEFAULT_BASE)
    ap.add_argument("--config", default=None)
    ap.add_argument("--allowlist", default="[]")
    ap.add_argument("--now", type=int, default=None)
    ap.add_argument("--dry-run", action="store_true")
    args = ap.parse_args()

    now = args.now if args.now is not None else int(time.time())
    bot_id = _safe_bot_id(args.bot_id)
    cfg_path = args.config or os.path.join(args.base_dir, "config.json")
    cfg = {}
    if os.path.isfile(cfg_path):
        try:
            with open(cfg_path, encoding="utf-8") as _fh:
                cfg = json.load(_fh)
        except (OSError, ValueError):
            cfg = {}

    raw_in = sys.stdin.read(MAX_STDIN_BYTES + 1)
    if len(raw_in) > MAX_STDIN_BYTES:
        print(json.dumps({"ok": False, "error": "stdin_too_large"}), file=sys.stderr)
        return 2
    raw_in = raw_in.strip()
    try:
        msgs = json.loads(raw_in) if raw_in else []
    except ValueError:
        print(json.dumps({"ok": False, "error": "invalid_json_input"}), file=sys.stderr)
        return 2
    if not isinstance(msgs, list):
        print(json.dumps({"ok": False, "error": "input_must_be_json_array"}), file=sys.stderr)
        return 2

    if not isinstance(cfg, dict):
        cfg = {}
    sec = cfg.get("security") if isinstance(cfg.get("security"), dict) else {}
    _owner_cfg = sec.get("owner_id")
    owner_id = int(_owner_cfg) if isinstance(_owner_cfg, int) and not isinstance(_owner_cfg, bool) and _owner_cfg > 0 else None

    # DM-only: no groups, no ambient buffer, no activation toggle.
    lock_path = os.path.join(args.base_dir, "queue", ".queue.lock")

    wake_msgs = []
    mechanical_msgs = []
    expired_callbacks = []
    drop_count = 0
    unknown_batch = []

    for msg in msgs:
        if not isinstance(msg, dict):
            drop_count += 1
            continue
        # Handle Telegram group -> supergroup migration even if from_id is absent.
        if (
            isinstance(msg.get("chat_id"), int)
            and not isinstance(msg.get("chat_id"), bool)
            and msg.get("chat_id") < 0
            and msg.get("chat_type") in ("group", "supergroup")
            and msg.get("migrate_to_chat_id") is not None
            and not msg.get("is_edited")
            and not msg.get("is_forwarded")
        ):
            mig_to = msg.get("migrate_to_chat_id")
            if _groups.is_group_chat_id(mig_to) and not args.dry_run:
                _groups.migrate_group(args.base_dir, msg["chat_id"], mig_to, now=now)
            drop_count += 1
            continue
        # Poison JSON type validation: wrong-typed fields drop the
        # message instead of crashing the whole poll.
        if not isinstance(msg.get("chat_id"), int) \
                or isinstance(msg.get("chat_id"), bool) \
                or not isinstance(msg.get("from_id"), int) \
                or isinstance(msg.get("from_id"), bool) \
                or not isinstance(msg.get("message_id"), int) \
                or isinstance(msg.get("message_id"), bool) \
                or not isinstance(msg.get("text") or "", str) \
                or not isinstance(msg.get("media_kind") or "text", str) \
                or (msg.get("callback_data") is not None
                    and not isinstance(msg.get("callback_data"), str)) \
                or (msg.get("callback_id") is not None
                    and not isinstance(msg.get("callback_id"), str)):
            drop_count += 1
            continue
        for _k in ("from_username", "via_bot_username", "caption",
                   "media_group_id", "chat_type", "chat_title",
                   "from_first_name", "reply_to_from_username"):
            if msg.get(_k) is not None and not isinstance(msg.get(_k), str):
                msg[_k] = ""
        cid = msg.get("chat_id")
        cid_s = str(cid)
        fid = msg.get("from_id")
        fname = (msg.get("from_username") or "").lstrip("@").lower()
        is_group = cid_s.startswith("-")
        text = msg.get("text") or ""
        m_kind = msg.get("media_kind") or "text"

        # 1. Always DROP self messages
        if fname and fname == bot_id.lower():
            drop_count += 1
            continue

        # 2. Routing: Owner DM OR installed chat-only groups (owner /install, /uninstall).
        chat_type = msg.get("chat_type")
        if msg.get("callback_id"):
            # Inline-button callback: owner DM only + single-use registry
            # token (forged/duplicate/expired/mismatched callbacks drop).
            ok_cb = (
                owner_id is not None and not is_group and cid == owner_id
                and fid == owner_id and chat_type == "private"
                and not msg.get("from_is_bot") and not msg.get("is_edited")
                and msg.get("message_thread_id") is None
            )
            action = None
            cb_token = None
            origin_mid = None
            if ok_cb:
                m = re.fullmatch(r"cb1:([A-Za-z0-9_-]{16,64})",
                                 str(msg.get("callback_data") or ""))
                if m:
                    cb_token = m.group(1)
                    reg_path = os.path.join(
                        args.base_dir, "queue", "callback-registry.json")
                    # Shared lock file with the helper registry
                    # (registry path + ".lock").
                    with _lock(reg_path + ".lock"):
                        entries = {}
                        if os.path.isfile(reg_path):
                            try:
                                with open(reg_path, encoding="utf-8") as _fh:
                                    data = json.load(_fh)
                                if isinstance(data, dict) and isinstance(
                                        data.get("entries"), dict):
                                    entries = data["entries"]
                                else:
                                    raise ValueError("shape")
                            except (OSError, ValueError):
                                # Corrupt registry: quarantine, fail closed.
                                try:
                                    os.replace(
                                        reg_path,
                                        f"{reg_path}.corrupt.{now}")
                                except OSError:
                                    pass
                                entries = {}
                        entry = entries.get(cb_token)
                        if isinstance(entry, dict) \
                                and entry.get("chat_id") == owner_id \
                                and entry.get("message_id") in (
                                    None, msg.get("message_id")) \
                                and isinstance(entry.get("action"), str):
                            expires = entry.get("expires_at")
                            if entry.get("used_at"):
                                expired_callbacks.append({
                                    "callback_id": msg.get("callback_id"),
                                    "message_id": msg.get("message_id"),
                                    "chat_id": owner_id, "reason": "used",
                                    "remove_keyboard": True})
                            elif not isinstance(expires, (int, float)) \
                                    or isinstance(expires, bool) \
                                    or expires <= now:
                                expired_callbacks.append({
                                    "callback_id": msg.get("callback_id"),
                                    "message_id": msg.get("message_id"),
                                    "chat_id": owner_id, "reason": "expired",
                                    "remove_keyboard": True})
                            else:
                                # Validate only: consumption happens in
                                # the hook AFTER durable enqueue, so a
                                # crash/redelivery is exactly-once via
                                # queue event dedupe + consume.
                                action = entry["action"]
                                origin_mid = entry.get("origin_message_id")
            if action:
                # A callback has no tg_date of its own; the button
                # message date must never become its timestamp (that
                # produced a fake 304.8s e2e). Landed time is `now`.
                msg["tg_date"] = None
                msg["callback_at"] = now
                msg["callback_action"] = action
                msg["callback_token"] = cb_token
                if isinstance(origin_mid, int) and not isinstance(origin_mid, bool):
                    msg["origin_message_id"] = origin_mid
                mech_cb = _mechanical_callback(action)
                if mech_cb:
                    msg["route"] = "MECHANICAL"
                    msg["mechanical_command"] = mech_cb
                    mechanical_msgs.append(msg)
                else:
                    msg["route"] = "WAKE"
                    wake_msgs.append(msg)
            else:
                drop_count += 1
            continue
        # Group / supergroup handling: strictly opt-in via owner /install, chat-only.
        if is_group and chat_type in ("group", "supergroup"):
            if (
                msg.get("from_is_bot")
                or fid <= 0
                or fid in _groups.IGNORED_SENDER_UIDS
                or msg.get("is_edited")
                or m_kind != "text"
            ):
                drop_count += 1
                continue
            # Owner-only group management commands (never forwarded, via_bot, or anonymous admin).
            if (
                not msg.get("is_forwarded")
                and not msg.get("via_bot_username")
                and msg.get("sender_chat_id") is None
            ):
                gcmd, _garg = _groups.extract_group_command(text, bot_id)
                if gcmd in ("install", "uninstall", "disableall", "disablefor", "enablefor"):
                    if owner_id is not None and fid == owner_id:
                        msg["route"] = "MECHANICAL"
                        msg["mechanical_command"] = gcmd
                        msg["is_group"] = True
                        mechanical_msgs.append(msg)
                    else:
                        drop_count += 1
                    continue
            # Chat-only responses in installed (non-paused) groups: read groups.json once per msg.
            if not text.strip():
                drop_count += 1
                continue
            g_rec = _groups.load_groups(args.base_dir).get(cid_s)
            is_active_group = (
                _groups.is_rec_active(g_rec)
                if g_rec is not None
                else (cid in _groups._static_allowed_groups(args.base_dir))
            )
            if not is_active_group:
                drop_count += 1
                continue
            # Never reply to anonymous/channel-posted messages or users muted via /disablefor.
            if msg.get("sender_chat_id") is not None:
                drop_count += 1
                continue
            if _groups.is_rec_user_blocked(g_rec, fid, msg.get("from_username")):
                drop_count += 1
                continue
            reply_uname = (msg.get("reply_to_from_username") or "").lstrip("@").lower()
            is_reply_to_bot = (
                bool(msg.get("reply_to_bot"))
                or (
                    bool(reply_uname)
                    and reply_uname == bot_id.lower()
                    and msg.get("reply_to_is_bot") is not False
                )
            )
            is_mention = (
                not msg.get("is_forwarded")
                and not msg.get("via_bot_username")
                and _groups.mentions_bot_in_text(text, bot_id, msg.get("entities"))
            )
            if not (is_reply_to_bot or is_mention):
                # Store short sanitized unmentioned chatter for conversational context.
                if not args.dry_run:
                    _groups.record_ambient(args.base_dir, cid, msg, now=now)
                drop_count += 1
                continue
            # Bound and sanitize reply_to context before waking the worker.
            if msg.get("reply_to_text"):
                msg["reply_to_text"] = _groups.sanitize_label(
                    msg["reply_to_text"], max_len=_groups.MAX_REPLY_TO_TEXT
                )
            if msg.get("reply_to_from_first_name"):
                msg["reply_to_from_first_name"] = _groups.sanitize_label(
                    msg["reply_to_from_first_name"], max_len=64
                )
            # Rate-limit BEFORE mechanical decline_system too so spammers cannot
            # flood the group with refusal replies or trigger Telegram 429s.
            if not args.dry_run and not _groups.check_rate_limit(
                args.base_dir, cid, fid, now=now, owner_id=owner_id
            ):
                drop_count += 1
                continue
            if _is_system_command_request(text):
                msg["route"] = "MECHANICAL"
                msg["mechanical_command"] = "decline_system"
                msg["is_group"] = True
                mechanical_msgs.append(msg)
                continue
            msg["route"] = "WAKE"
            msg["is_group"] = True
            msg["chat_only"] = True
            msg["is_owner"] = _groups.is_verified_owner_msg(msg, owner_id)
            msg["untrusted"] = True
            wake_msgs.append(msg)
            continue

        if (
            owner_id is None
            or is_group
            or cid != owner_id
            or fid != owner_id
            or (chat_type is not None and chat_type != "private")
            or msg.get("from_is_bot")
            or msg.get("is_edited")
            or msg.get("message_thread_id") is not None
        ):
            drop_count += 1
            # Only record genuinely unknown DM senders, aggregated once per
            # poll; owner group/edited/service drops are not evidence.
            if not args.dry_run and fid != owner_id and not is_group:
                unknown_batch.append(msg)
            continue
        # Owner DM passed every DM-only gate above; mechanical commands
        # are diverted before enqueue/wake. Media/captions never qualify.
        mech = None
        if m_kind == "text" and not msg.get("is_forwarded") \
                and not msg.get("via_bot_username"):
            mech = _mechanical_command(text, bot_id)
            if not mech and _is_system_command_request(text):
                mech = "decline_system"
        if mech:
            msg["route"] = "MECHANICAL"
            msg["mechanical_command"] = mech
            if mech == "stop" and not args.dry_run:
                _write_stop_marker(args.base_dir, msg, now)
            mechanical_msgs.append(msg)
            continue
        msg["route"] = "WAKE"
        wake_msgs.append(msg)

    _record_unknown_senders(args.base_dir, unknown_batch, "dm_only_rejected", now, lock_path)
    annotate_albums(wake_msgs)
    print(json.dumps({
        "wake": wake_msgs,
        "mechanical": mechanical_msgs,
        "expired_callbacks": expired_callbacks,
        "drop_count": drop_count,
    }, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    sys.exit(main())
