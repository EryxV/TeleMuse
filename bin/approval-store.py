#!/usr/bin/env python3
"""Structured, tamper-proof approval store for telegram-muse-bridge (Phase 5).

Every approval record binds:
  approval_id, user_id, chat_id, message_thread_id, bot_id, action_summary,
  payload_hash (SHA-256 of canonical JSON params), created_at, expires_at, status.

Security guarantees:
  - Default 30-minute TTL (1800s); expired approvals auto-deny (status=EXPIRED).
  - Only the authorized user_id may approve or deny.
  - verify checks BOTH status==APPROVED AND exact payload_hash match, preventing
    parameter modification after approval. --consume enforces single-use.
  - Telegram approvals NEVER bypass Meta Muse's own platform security gates.
"""
import argparse
import fcntl
import hashlib
import json
import os
import secrets
import sys
import tempfile
import time
from contextlib import contextmanager

DEFAULT_QUEUE_DIR = os.path.expanduser("~/workspace/telegram-bridge/queue")
DEFAULT_TTL_SECS = 1800
MAX_RECORDS = 500

LOW_RISK_ACTIONS = {
    "read", "read_file", "search", "summarize", "list", "status",
    "draft", "analyze", "recall", "inspect", "conclude",
}
HIGH_RISK_KEYWORDS = (
    "delete", "remove", "rm ", "drop", "publish", "post", "send_external",
    "pay", "purchase", "checkout", "transfer", "password", "logout",
    "revoke", "reset_account", "modify_config", "shell", "exec",
)


def canonical_payload_hash(payload_str):
    try:
        parsed = json.loads(payload_str)
        canon = json.dumps(parsed, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
    except ValueError:
        canon = str(payload_str)
    return hashlib.sha256(canon.encode("utf-8")).hexdigest()


@contextmanager
def _lock(queue_dir):
    os.makedirs(queue_dir, exist_ok=True)
    try:
        os.chmod(queue_dir, 0o700)
    except OSError:
        pass
    lpath = os.path.join(queue_dir, ".approvals.lock")
    with open(lpath, "a+", encoding="utf-8") as fh:
        fcntl.flock(fh.fileno(), fcntl.LOCK_EX)
        try:
            yield
        finally:
            fcntl.flock(fh.fileno(), fcntl.LOCK_UN)


class StoreCorrupt(RuntimeError):
    pass


def _load(path):
    if not os.path.isfile(path):
        return {}
    try:
        with open(path, encoding="utf-8") as fh:
            data = json.load(fh)
    except (OSError, ValueError) as exc:
        raise StoreCorrupt(str(exc)) from exc
    if not isinstance(data, dict):
        raise StoreCorrupt("approvals store is not a JSON object")
    return {k: v for k, v in data.items() if isinstance(v, dict)}


def _configured_owner(config_path):
    try:
        with open(config_path, encoding="utf-8") as fh:
            cfg = json.load(fh)
        oid = (cfg.get("security") or {}).get("owner_id")
    except (OSError, ValueError, AttributeError):
        return None
    return oid if isinstance(oid, int) and not isinstance(oid, bool) and oid > 0 else None


def _save(path, data):
    if os.path.islink(path):
        raise StoreCorrupt("refusing to overwrite symlink store")
    # Trim oldest records if over cap
    if len(data) > MAX_RECORDS:
        def _created(kv):
            v = kv[1].get("created_at", 0) if isinstance(kv[1], dict) else 0
            return v if isinstance(v, (int, float)) and not isinstance(v, bool) else 0
        ordered = sorted(data.items(), key=_created)
        data = dict(ordered[-MAX_RECORDS:])
    fd, tmp = tempfile.mkstemp(dir=os.path.dirname(path) or ".", prefix=".tmp-", suffix=".json")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            json.dump(data, fh, ensure_ascii=False, indent=2)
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


def main():
    ap = argparse.ArgumentParser(description="Tamper-proof Telegram approval store")
    ap.add_argument("--queue-dir", default=os.environ.get("TELEGRAM_BRIDGE_QUEUE_DIR", DEFAULT_QUEUE_DIR))
    ap.add_argument("--config", default=os.path.expanduser("~/workspace/telegram-bridge/config.json"))
    sub = ap.add_subparsers(dest="cmd", required=True)

    p_c = sub.add_parser("create")
    p_c.add_argument("--user-id", type=int, required=True)
    p_c.add_argument("--chat-id", required=True)
    p_c.add_argument("--thread-id", type=int, default=None)
    p_c.add_argument("--bot-id", required=True)
    p_c.add_argument("--summary", required=True)
    p_c.add_argument("--payload", required=True)
    p_c.add_argument("--ttl", type=int, default=DEFAULT_TTL_SECS)

    p_d = sub.add_parser("decide")
    p_d.add_argument("--approval-id", required=True)
    p_d.add_argument("--decision", choices=["approve", "deny"], required=True)
    p_d.add_argument("--actor-id", type=int, required=True)
    p_d.add_argument("--chat-id", required=True)
    p_d.add_argument("--thread-id", type=int, default=None)
    p_d.add_argument("--bot-id", required=True)

    p_cl = sub.add_parser("classify")
    p_cl.add_argument("--action", required=True)
    p_cl.add_argument("--summary", default="")

    p_v = sub.add_parser("verify")
    p_v.add_argument("--approval-id", required=True)
    p_v.add_argument("--payload", required=True)
    p_v.add_argument("--actor-id", type=int, required=True)
    p_v.add_argument("--chat-id", required=True)
    p_v.add_argument("--thread-id", type=int, default=None)
    p_v.add_argument("--bot-id", required=True)
    p_v.add_argument("--consume", action="store_true", default=True)
    p_v.add_argument("--no-consume", dest="consume", action="store_false")

    args = ap.parse_args()
    now = int(time.time())
    try:
        return _run(args, now)
    except StoreCorrupt as exc:
        print(json.dumps({"ok": False, "error": f"approval store corrupt: {exc}"}))
        return 3


def _run(args, now):
    store_path = os.path.join(args.queue_dir, "approvals.json")

    if args.cmd == "classify":
        act = args.action.strip().lower()
        combined = f"{act} {args.summary}".lower()
        is_high = any(k in combined for k in HIGH_RISK_KEYWORDS) or (act not in LOW_RISK_ACTIONS)
        risk = "high" if is_high else "low"
        out = {
            "action": act,
            "risk": risk,
            "require_approval": is_high,
            "ts": now,
        }
        audit_path = os.path.join(args.queue_dir, "approval_audit.jsonl")
        with _lock(args.queue_dir):
            if os.path.islink(audit_path):
                raise StoreCorrupt("refusing to overwrite symlink audit log")
            lines = []
            if os.path.isfile(audit_path):
                with open(audit_path, encoding="utf-8") as afh:
                    lines = [ln for ln in afh.read(2 * 1024 * 1024).splitlines() if ln.strip()]
            lines.append(json.dumps(out, ensure_ascii=False))
            fd, tmp = tempfile.mkstemp(dir=os.path.dirname(audit_path) or ".", prefix=".audit-", suffix=".jsonl")
            try:
                with os.fdopen(fd, "w", encoding="utf-8") as afh:
                    afh.write("\n".join(lines[-500:]) + "\n")
                    afh.flush()
                    os.fsync(afh.fileno())
                os.chmod(tmp, 0o600)
                os.replace(tmp, audit_path)
            except BaseException:
                try:
                    os.unlink(tmp)
                except OSError:
                    pass
                raise
        print(json.dumps(out, ensure_ascii=False))
        return 0

    if args.cmd == "create":
        owner = _configured_owner(args.config)
        if owner is None or args.user_id != owner:
            print(json.dumps({"ok": False, "error": "not_configured_owner"}))
            return 1
        if len(args.summary) > 500 or len(args.payload) > 10000:
            print(json.dumps({"ok": False, "error": "summary_or_payload_too_large"}))
            return 1
        args.ttl = min(max(args.ttl, 60), 1800)
        if str(args.chat_id) != str(args.user_id) or args.thread_id is not None:
            print(json.dumps({"ok": False, "error": "dm_only"}))
            return 1
        aid = f"ap_{secrets.token_hex(16)}"
        phash = canonical_payload_hash(args.payload)
        rec = {
            "approval_id": aid,
            "user_id": args.user_id,
            "chat_id": str(args.chat_id),
            "message_thread_id": args.thread_id,
            "bot_id": args.bot_id,
            "action_summary": args.summary,
            "payload_hash": phash,
            "created_at": now,
            "expires_at": now + args.ttl,
            "status": "PENDING",
        }
        with _lock(args.queue_dir):
            data = _load(store_path)
            data[aid] = rec
            _save(store_path, data)
        print(json.dumps(rec, ensure_ascii=False))
        return 0

    if args.cmd == "decide":
        owner = _configured_owner(args.config)
        if owner is None or args.actor_id != owner:
            print(json.dumps({"ok": False, "error": "not_configured_owner"}))
            return 1
        with _lock(args.queue_dir):
            data = _load(store_path)
            rec = data.get(args.approval_id)
            if not rec:
                print(json.dumps({"ok": False, "error": "approval_not_found"}))
                return 1
            rec_uid = rec.get("user_id")
            if isinstance(rec_uid, bool) or not isinstance(rec_uid, int) \
                    or rec_uid != args.actor_id or str(rec.get("chat_id")) != str(args.chat_id) \
                    or rec.get("message_thread_id") != args.thread_id \
                    or str(rec.get("bot_id")) != str(args.bot_id) \
                    or str(args.chat_id) != str(args.actor_id):
                print(json.dumps({"ok": False, "error": "unauthorized_actor_or_chat"}))
                return 1
            if rec["status"] != "PENDING":
                print(json.dumps({"ok": False, "error": f"already_{rec['status'].lower()}", "status": rec["status"]}))
                return 1
            exp = rec.get("expires_at")
            if isinstance(exp, bool) or not isinstance(exp, (int, float)) or now > int(exp):
                rec["status"] = "EXPIRED"
                rec["decided_at"] = now
                _save(store_path, data)
                print(json.dumps({"ok": False, "error": "approval_expired", "status": "EXPIRED"}))
                return 1
            rec["status"] = "APPROVED" if args.decision == "approve" else "DENIED"
            rec["decided_at"] = now
            _save(store_path, data)
        print(json.dumps({"ok": True, "approval_id": args.approval_id, "status": rec["status"]}))
        return 0

    if args.cmd == "verify":
        owner = _configured_owner(args.config)
        if owner is None or args.actor_id != owner:
            print(json.dumps({"ok": False, "error": "not_configured_owner"}))
            return 1
        req_hash = canonical_payload_hash(args.payload)
        with _lock(args.queue_dir):
            data = _load(store_path)
            rec = data.get(args.approval_id)
            if not rec:
                print(json.dumps({"ok": False, "error": "approval_not_found"}))
                return 1
            exp = rec.get("expires_at")
            if (isinstance(exp, bool) or not isinstance(exp, (int, float)) or now > int(exp)) \
                    and rec.get("status") in ("PENDING", "APPROVED"):
                rec["status"] = "EXPIRED"
                _save(store_path, data)
                print(json.dumps({"ok": False, "error": "approval_expired", "status": "EXPIRED"}))
                return 1
            if rec.get("status") != "APPROVED":
                print(json.dumps({"ok": False, "error": f"invalid_status:{rec.get('status')}", "status": rec.get("status")}))
                return 1
            rec_uid = rec.get("user_id")
            if isinstance(rec_uid, bool) or not isinstance(rec_uid, int) \
                    or rec_uid != args.actor_id or str(rec.get("chat_id")) != str(args.chat_id) \
                    or rec.get("message_thread_id") != args.thread_id \
                    or str(rec.get("bot_id")) != str(args.bot_id) \
                    or str(args.chat_id) != str(args.actor_id):
                print(json.dumps({"ok": False, "error": "unauthorized_actor_or_chat"}))
                return 1
            if rec["payload_hash"] != req_hash:
                print(json.dumps({"ok": False, "error": "payload_hash_mismatch"}))
                return 1
            if args.consume:
                rec["status"] = "CONSUMED"
                rec["consumed_at"] = now
                _save(store_path, data)
        print(json.dumps({"ok": True, "approval_id": args.approval_id, "status": rec["status"]}))
        return 0

    return 2


if __name__ == "__main__":
    sys.exit(main())
