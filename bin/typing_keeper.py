#!/usr/bin/env python3
"""Zero-token continuous Telegram 'typing...' keeper (Phase 3).

Inspired by twiceyuan/muse-telegram-connector's typing_keeper.py, upgraded for
telegram-muse-bridge with:
  - Full Forum Topic support (--thread-id -> --message-thread-id)
  - Reads per-chat/topic state/<chat_id>[-t<tid>].json handled_message_ids
  - Exclusive fcntl.flock per-message guard in queue/keepers/ (0700)
  - Best-effort only: never raises, exits immediately once handled or timed out.
"""
import argparse
import fcntl
import json
import os
import subprocess
import sys
import time

DEFAULT_BASE = os.path.expanduser("~/workspace/telegram-bridge")
def _default_helper():
    installed = os.path.expanduser(
        "~/workspace/custom-connectors/custom.telegram-bot/bin/telegram_bot.py")
    if os.path.isfile(installed):
        return installed
    return os.path.expanduser(
        "~/workspace/telegram-bridge/custom-connectors/custom.telegram-bot/bin/telegram_bot.py")


DEFAULT_HELPER = _default_helper()


def _state_file(base_dir, chat_id, thread_id):
    sdir = os.path.join(base_dir, "state")
    if thread_id is not None and str(thread_id).strip() not in ("", "null"):
        return os.path.join(sdir, f"{chat_id}-t{int(thread_id)}.json")
    return os.path.join(sdir, f"{chat_id}.json")


def is_handled(state_path, key):
    try:
        with open(state_path, encoding="utf-8") as fh:
            data = json.load(fh)
        return key in (data.get("handled_message_ids") or [])
    except Exception:
        return False


def main():
    ap = argparse.ArgumentParser(description="Continuous Telegram typing keeper")
    ap.add_argument("--chat-id", required=True)
    ap.add_argument("--message-id", required=True)
    ap.add_argument("--thread-id", default=None)
    ap.add_argument("--handled-key", default=None,
                    help="state handled key (cb:<id> for callbacks)")
    ap.add_argument("--batch-id", default=None,
                    help="stop when this batch leaves pending (done/dead)")
    ap.add_argument("--interval", type=float, default=4.0)
    ap.add_argument("--initial-delay", type=float, default=0.0,
                    help="sleep before first typing tick (avoid duplicate ack)")
    ap.add_argument("--max-secs", type=float, default=300.0)
    ap.add_argument("--base-dir", default=os.environ.get("TELEGRAM_BRIDGE_DIR", DEFAULT_BASE))
    ap.add_argument("--helper", default=os.environ.get("TELEGRAM_BOT_HELPER", DEFAULT_HELPER))
    args = ap.parse_args()

    try:
        args.chat_id = str(int(args.chat_id))
        args.message_id = str(int(args.message_id))
    except (TypeError, ValueError):
        return 2
    tid = None
    if args.thread_id is not None and str(args.thread_id).strip() not in ("", "null"):
        try:
            tid = int(args.thread_id)
        except (TypeError, ValueError):
            return 2

    key = args.handled_key or f"m:{args.chat_id}:{args.message_id}"
    state_path = _state_file(args.base_dir, args.chat_id, tid)

    keeper_dir = os.path.join(args.base_dir, "queue", "keepers")
    os.makedirs(keeper_dir, exist_ok=True)
    try:
        os.chmod(keeper_dir, 0o700)
    except OSError:
        pass
    try:
        for _old in os.listdir(keeper_dir):
            _p = os.path.join(keeper_dir, _old)
            if _old.endswith(".lock") and os.path.getmtime(_p) < time.time() - 86400:
                os.remove(_p)
    except OSError:
        pass
    safe_key = f"typing_{args.chat_id}_{tid or 'main'}_{args.message_id}".replace("-", "m")
    lock_path = os.path.join(keeper_dir, f"{safe_key}.lock")

    import stat as _stat
    _lfd = os.open(lock_path, os.O_CREAT | os.O_RDWR | getattr(os, "O_NOFOLLOW", 0), 0o600)
    if not _stat.S_ISREG(os.fstat(_lfd).st_mode):
        os.close(_lfd)
        return 0
    with os.fdopen(_lfd, "r+", encoding="utf-8") as lfh:
        try:
            fcntl.flock(lfh.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            return 0  # another keeper already active for this message

        cmd = [sys.executable, "-S", args.helper, "send-chat-action", "--chat-id", str(args.chat_id), "--action", "typing"]
        if tid is not None:
            cmd += ["--message-thread-id", str(tid)]

        # Prefer in-process helper call when using the real helper so typing
        # reuses a single warm TLS socket with zero subprocess spawn per tick.
        inproc_call = None
        if os.path.realpath(args.helper) == os.path.realpath(DEFAULT_HELPER):
            try:
                import importlib.util
                spec = importlib.util.spec_from_file_location("_tg_keeper_helper", args.helper)
                if spec and spec.loader:
                    mod = importlib.util.module_from_spec(spec)
                    spec.loader.exec_module(mod)
                    allowed = (
                        mod.is_allowed_chat(int(args.chat_id))
                        if hasattr(mod, "is_allowed_chat")
                        else (mod.owner_id() == int(args.chat_id))
                    )
                    if allowed and tid is None:
                        inproc_call = mod.call
            except Exception:
                inproc_call = None

        args.interval = min(max(args.interval, 1.0), 30.0)
        deadline = time.time() + min(max(args.max_secs, 0.0), 3600.0)
        pending_path = os.path.join(args.base_dir, "queue", "pending.json")
        pending_cache = {"sig": None, "gone": False}

        def batch_gone():
            if not args.batch_id:
                return False
            try:
                st = os.stat(pending_path)
                sig = (st.st_mtime_ns, st.st_size)
                if sig == pending_cache["sig"]:
                    return pending_cache["gone"]
                with open(pending_path, encoding="utf-8") as fh:
                    items = json.load(fh)
                gone = not any(isinstance(b, dict)
                               and b.get("batch_id") == args.batch_id
                               and b.get("status") in (
                                   "PROCESSING", "PENDING",
                                   "inflight", "queued")
                               for b in items if isinstance(items, list))
                pending_cache["sig"] = sig
                pending_cache["gone"] = gone
                return gone
            except (OSError, ValueError):
                return False

        def _sleep_until(end):
            while time.time() < end:
                if is_handled(state_path, key) or batch_gone():
                    return False
                time.sleep(min(0.4, max(0.05, end - time.time())))
            return True

        init_delay = min(max(args.initial_delay, 0.0), 30.0)
        if init_delay > 0 and not _sleep_until(min(deadline, time.time() + init_delay)):
            return 0

        while time.time() < deadline:
            if is_handled(state_path, key) or batch_gone():
                break
            try:
                if inproc_call is not None:
                    inproc_call("sendChatAction",
                                {"chat_id": str(args.chat_id), "action": "typing"},
                                retries=0, http_timeout=5, rate_retries=0)
                else:
                    subprocess.run(cmd, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=10)
            except (OSError, subprocess.SubprocessError, RuntimeError, ValueError):
                pass
            if not _sleep_until(min(deadline, time.time() + args.interval)):
                return 0
    return 0


if __name__ == "__main__":
    sys.exit(main())
