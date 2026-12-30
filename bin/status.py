#!/usr/bin/env python3
"""Seen-ack for the DM-only Telegram bridge: contextual reaction + typing.

the owner's model: NO placeholder/status text messages at all (no queue,
working, or media ack text). A varied reaction matching the message
(bin/reactions.py, not only 👀) says "seen"; typing says "working";
the final answer arrives as a reply to the user's message.

  status.py ack   --chat-id <owner> --message-id <mid> [--callback-id <id>]
  status.py spawn --chat-id <owner> --batch-ids <b1,b2>
      Ack every message/callback in the batches and start a typing
      keeper per batch (typing until handled, capped).
"""
import argparse
import fcntl
import json
import os
import subprocess
import sys
import tempfile
import threading
import time

BASE_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import groups as _groups
import reactions as _reactions


def owner_id(base_dir):
    try:
        with open(os.path.join(base_dir, "config.json"), encoding="utf-8") as fh:
            cfg = json.load(fh)
        oid = (cfg.get("security") or {}).get("owner_id")
    except (OSError, ValueError, AttributeError):
        return None
    return oid if isinstance(oid, int) and not isinstance(oid, bool) and oid > 0 else None


def helper_path(base_dir):
    installed = os.path.expanduser(
        "~/workspace/custom-connectors/custom.telegram-bot/bin/telegram_bot.py")
    if os.path.isfile(installed):
        return installed
    return os.path.join(base_dir, "custom-connectors", "custom.telegram-bot",
                        "bin", "telegram_bot.py")


def run_helper(base_dir, argv, timeout=15):
    try:
        proc = subprocess.run(
            [sys.executable, "-S", helper_path(base_dir)] + argv,
            capture_output=True, text=True, timeout=timeout)
    except (subprocess.TimeoutExpired, OSError):
        return None
    for line in reversed((proc.stdout or "").strip().splitlines()):
        if line.strip().startswith("{"):
            try:
                return json.loads(line)
            except ValueError:
                continue
    return None


def _locked_json_update(path, mutate):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    import stat as _stat
    _lfd = os.open(path + ".lock", os.O_CREAT | os.O_RDWR | getattr(os, "O_NOFOLLOW", 0), 0o600)
    if not _stat.S_ISREG(os.fstat(_lfd).st_mode):
        os.close(_lfd)
        raise OSError("lock path is not a regular file")
    with os.fdopen(_lfd, "r+", encoding="utf-8") as lock_fh:
        fcntl.flock(lock_fh.fileno(), fcntl.LOCK_EX)
        try:
            try:
                with open(path, encoding="utf-8") as fh:
                    data = json.load(fh)
                if not isinstance(data, dict):
                    raise ValueError("shape")
            except (OSError, ValueError):
                # Quarantine corrupt acks instead of wiping them.
                try:
                    if os.path.isfile(path) and os.path.getsize(path) > 0:
                        os.replace(path, f"{path}.corrupt.{int(time.time())}")
                except OSError:
                    pass
                data = {}
            result = mutate(data)
            cutoff = time.time() - 86400
            for key in list(data):
                val = data[key]
                if not isinstance(val, dict):
                    del data[key]
                    continue
                ts = val.get("ts")
                if isinstance(ts, (int, float)) and not isinstance(ts, bool) and ts < cutoff:
                    del data[key]
            fd, tmp = tempfile.mkstemp(dir=os.path.dirname(path),
                                       prefix=".status-", suffix=".json")
            try:
                with os.fdopen(fd, "w", encoding="utf-8") as fh:
                    json.dump(data, fh, ensure_ascii=False)
                    fh.flush(); os.fsync(fh.fileno())
                os.chmod(tmp, 0o600)
                os.replace(tmp, path)
            except BaseException:
                try:
                    os.unlink(tmp)
                except OSError:
                    pass
                raise
            return result
        finally:
            fcntl.flock(lock_fh.fileno(), fcntl.LOCK_UN)


def record_ack(base_dir, key, ack_at=None):
    """First-write wins: ack_at is when the owner first saw 👀."""
    ack_at = ack_at or time.time()
    path = os.path.join(base_dir, "queue", "acks.json")
    def _set(d):
        existing = d.get(key)
        if isinstance(existing, dict) and isinstance(
                existing.get("ack_at"), (int, float)):
            return float(existing["ack_at"])
        d[key] = {"ack_at": round(ack_at, 3), "ts": time.time()}
        return ack_at
    return _locked_json_update(path, _set)


def read_ack(base_dir, key):
    try:
        with open(os.path.join(base_dir, "queue", "acks.json"),
                  encoding="utf-8") as fh:
            entry = (json.load(fh) or {}).get(key)
        if isinstance(entry, dict) and isinstance(entry.get("ack_at"), (int, float)) \
                and not isinstance(entry.get("ack_at"), bool):
            return float(entry["ack_at"])
    except (OSError, ValueError, AttributeError):
        pass
    return None


_INPROC_CACHE = {"loaded": False, "mod": None}


def _inproc_helper(base_dir):
    if _INPROC_CACHE["loaded"]:
        return _INPROC_CACHE["mod"]
    _INPROC_CACHE["loaded"] = True
    try:
        import importlib.util
        hp = helper_path(base_dir)
        spec = importlib.util.spec_from_file_location("_tg_status_helper", hp)
        if spec and spec.loader:
            mod = importlib.util.module_from_spec(spec)
            spec.loader.exec_module(mod)
            _INPROC_CACHE["mod"] = mod
    except Exception:
        _INPROC_CACHE["mod"] = None
    return _INPROC_CACHE["mod"]


def _run_inproc_or_sub(base_dir, argv, timeout=6):
    mod = _inproc_helper(base_dir)
    if mod is not None and argv and argv[0] in ("react", "send-chat-action"):
        try:
            cid = argv[argv.index("--chat-id") + 1]
            cid_int = int(cid)
            allowed = (
                mod.is_allowed_chat(cid_int)
                if hasattr(mod, "is_allowed_chat")
                else (mod.owner_id() is not None and str(cid) == str(mod.owner_id()))
            )
            if allowed:
                if argv[0] == "react":
                    mid = int(argv[argv.index("--message-id") + 1])
                    if "--clear" in argv:
                        return mod.call("setMessageReaction", {
                            "chat_id": cid, "message_id": mid,
                            "reaction": [],
                        }, retries=0, http_timeout=5, rate_retries=0)
                    emoji = argv[argv.index("--emoji") + 1]
                    if emoji in mod.ALLOWED_REACTIONS:
                        return mod.call("setMessageReaction", {
                            "chat_id": cid, "message_id": mid,
                            "reaction": [{"type": "emoji", "emoji": emoji}],
                        }, retries=0, http_timeout=5, rate_retries=0)
                else:
                    action = argv[argv.index("--action") + 1]
                    return mod.call("sendChatAction", {
                        "chat_id": cid, "action": action,
                    }, retries=0, http_timeout=5, rate_retries=0)
        except (ImportError, OSError, RuntimeError, ValueError, TypeError, KeyError, IndexError):
            pass
    return run_helper(base_dir, argv, timeout=timeout)


def do_ack(base_dir, chat_id, message_id, callback_id=None, runner=None,
           react=True, msg=None, emoji=None):
    """Contextual reaction + typing in parallel; ack_at on success.

    The reaction matches the message content (bin/reactions.py), not
    always 👀. For callbacks message_id is the button message, so the
    reaction lands there.
    """
    run = runner or (lambda argv: _run_inproc_or_sub(base_dir, argv, timeout=6))
    jobs = []
    if message_id and react:
        chosen = (_reactions.valid_reaction(emoji)
                  or _reactions.choose_reaction(msg or {}))
        jobs.append(["react", "--chat-id", str(chat_id),
                     "--message-id", str(message_id), "--emoji", chosen])
    jobs.append(["send-chat-action", "--chat-id", str(chat_id),
                 "--action", "typing"])
    results = []
    def _job(argv):
        try:
            results.append(run(argv))
        except Exception:
            results.append(None)
    threads = [threading.Thread(target=_job, args=(argv,), daemon=True)
               for argv in jobs]
    fired_at = time.time()
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=7)
    key = f"cb:{callback_id}" if callback_id else f"m:{chat_id}:{message_id}"
    if any(isinstance(r, dict) and r.get("ok") for r in results):
        try:
            return record_ack(base_dir, key, fired_at)
        except OSError:
            return fired_at
    return None


def do_spawn(base_dir, chat_id, batch_ids, react=True, keeper=True,
             typing_max_secs=1200):
    """Hook entry: contextual reaction+typing per message/callback,
    plus one typing keeper per batch. No status text is ever sent."""
    try:
        with open(os.path.join(base_dir, "queue", "pending.json"),
                  encoding="utf-8") as fh:
            items = json.load(fh)
    except (OSError, ValueError):
        items = []
    by_id = {b.get("batch_id"): b for b in items if isinstance(b, dict)}
    ack_jobs = []
    seen_jobs = set()
    seen_batches = set()
    for batch_id in batch_ids:
        if batch_id in seen_batches:
            continue  # dedupe spawn: one ack/keeper per batch
        seen_batches.add(batch_id)
        batch = by_id.get(batch_id)
        if not batch or batch.get("chat_id") != chat_id:
            continue
        msgs = [m for m in batch.get("messages") or []
                if isinstance(m, dict)]
        cbs = [c for c in batch.get("callbacks") or []
               if isinstance(c, dict)]
        # Single 👀 per album: only its last message (the reply target).
        album_last = {}
        for m in msgs:
            gid = m.get("media_group_id") or ""
            if gid and m.get("is_album"):
                album_last[gid] = m.get("message_id")
        for m in msgs:
            gid = m.get("media_group_id") or ""
            if gid and m.get("is_album") and album_last.get(gid) != m.get("message_id"):
                continue  # single reaction per album (last message)
            job = (m.get("message_id"), None)
            if job not in seen_jobs and job[0]:
                seen_jobs.add(job); ack_jobs.append((job[0], None, m))
        for c in cbs:
            # Contextual reaction on the button message + typing.
            job = (c.get("message_id"), c.get("callback_id"))
            if job not in seen_jobs and job[1]:
                seen_jobs.add(job); ack_jobs.append((job[0], job[1], c))
        last_mid = (msgs[-1].get("message_id") if msgs
                    else (cbs[-1].get("message_id") if cbs else None))
        if not last_mid or not keeper:
            continue
        handled_key = (f"cb:{cbs[-1].get('callback_id')}"
                       if cbs and not msgs
                       else f"m:{chat_id}:{last_mid}")
        keeper_argv = [sys.executable, "-S",
                       os.path.join(base_dir, "bin", "typing_keeper.py"),
                       "--chat-id", str(chat_id),
                       "--message-id", str(last_mid),
                       "--handled-key", handled_key,
                       "--batch-id", str(batch_id),
                       "--initial-delay", "4",
                       "--max-secs", str(typing_max_secs)]
        try:
            subprocess.Popen(keeper_argv, stdout=subprocess.DEVNULL,
                             stderr=subprocess.DEVNULL,
                             stdin=subprocess.DEVNULL,
                             start_new_session=True)
        except OSError:
            pass
    threads = [threading.Thread(
        target=do_ack, args=(base_dir, chat_id, mid, cb),
        kwargs={"react": react, "msg": m}, daemon=True)
        for mid, cb, m in ack_jobs]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=8)
    return len(ack_jobs)


def main(argv=None):
    ap = argparse.ArgumentParser(description="Telegram seen-ack (contextual reaction+typing)")
    ap.add_argument("--base-dir", default=BASE_DIR)
    sub = ap.add_subparsers(dest="cmd", required=True)
    for name in ("ack", "spawn"):
        p = sub.add_parser(name)
        p.add_argument("--chat-id", required=True, type=int)
        p.add_argument("--message-id", type=int, default=None)
        p.add_argument("--callback-id", default=None)
        p.add_argument("--batch-ids", default="")
        p.add_argument("--no-react", action="store_true")
        p.add_argument("--text", default="")
        p.add_argument("--media-kind", default="text")
        p.add_argument("--mechanical-command", default="")
        p.add_argument("--callback-action", default="")
        p.add_argument("--sticker-emoji", default="")
        p.add_argument("--no-keeper", action="store_true")
        p.add_argument("--typing-max-secs", type=int, default=1200)
    args = ap.parse_args(argv)
    oid = owner_id(args.base_dir)
    is_owner_dm = (oid is not None and args.chat_id == oid)
    is_group = (not is_owner_dm and oid is not None and _groups.is_installed_group(args.base_dir, args.chat_id))
    if not is_owner_dm and not is_group:
        print(json.dumps({"ok": False, "error": "DM-only fail-closed"}))
        return 2
    target_cid = args.chat_id
    if args.cmd == "spawn":
        ids = [b for b in (args.batch_ids or "").split(",") if b]
        n = do_spawn(args.base_dir, target_cid, ids, react=not args.no_react,
                     keeper=not args.no_keeper,
                     typing_max_secs=args.typing_max_secs)
        print(json.dumps({"ok": True, "acked": n}))
        return 0
    ack_at = do_ack(args.base_dir, target_cid, args.message_id, args.callback_id,
                    react=not args.no_react,
                    msg={"text": args.text, "media_kind": args.media_kind,
                         "mechanical_command": args.mechanical_command,
                         "callback_action": args.callback_action,
                         "sticker_emoji": args.sticker_emoji})
    print(json.dumps({"ok": True, "ack_at": ack_at}))
    return 0


if __name__ == "__main__":
    sys.exit(main())
