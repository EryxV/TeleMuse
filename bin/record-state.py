#!/usr/bin/env python3
"""Per-chat / per-topic state bookkeeping for the Telegram bridge (worker-side).

Usage:
  record-state.py --check --chat-id <id> [--thread-id <tid>] --message-id <id>
      Exit 0 if m:<chat_id>:<message_id> is already in handled_message_ids,
      exit 1 if not.
  record-state.py --record --chat-id <id> [--thread-id <tid>] --message-id <id>
      --role user|assistant --text <text> [--from-id <id>]
      [--from-first-name <name>] [--reply-message-id <id>]
      Append the handled key (deduped, last 500 kept) and a recent_turns
      entry (last 100 kept). Uses fcntl.flock for concurrency safety and
      External post-record scripts are not executed.
"""
import argparse
import fcntl
import json
import os
import sys
import tempfile
from contextlib import contextmanager
from datetime import datetime
from zoneinfo import ZoneInfo

TEHRAN = ZoneInfo("Asia/Tehran")  # name kept for compatibility


def _normalize_chat_id(chat_id):
    s = str(chat_id).strip()
    if not s or not (s.isdigit() or (s.startswith("-") and s[1:].isdigit())):
        raise ValueError(f"invalid integer chat_id: {chat_id!r}")
    return int(s)


def _normalize_thread_id(thread_id):
    if thread_id is None:
        return None
    s = str(thread_id).strip()
    if not s or s.lower() == "null":
        return None
    return int(s)


def state_path(state_dir, chat_id, thread_id=None):
    cid = _normalize_chat_id(chat_id)
    tid = _normalize_thread_id(thread_id)
    if tid is not None:
        return os.path.join(state_dir, f"{cid}-t{tid}.json")
    return os.path.join(state_dir, f"{cid}.json")


def transcript_path(state_dir, chat_id, thread_id=None):
    cid = _normalize_chat_id(chat_id)
    tdir = os.path.join(os.path.dirname(state_dir), "transcripts")
    tid = _normalize_thread_id(thread_id)
    if tid is not None:
        return os.path.join(tdir, f"{cid}-t{tid}.md")
    return os.path.join(tdir, f"{cid}.md")


TRANSCRIPT_MAX_BYTES = 512 * 1024


def _safe_int_arg(value, name, ap):
    try:
        return int(str(value).strip())
    except (TypeError, ValueError):
        ap.error(f"invalid integer {name}: {value!r}")


def _append_transcript(tpath, entry, config_path):
    try:
        enabled = False
        if os.path.isfile(config_path):
            with open(config_path, encoding="utf-8") as fh:
                cfg = json.load(fh)
            enabled = (cfg.get("features") or {}).get("transcript_md") is True
        if not enabled:
            return
        if os.path.islink(tpath):
            return
        tdir = os.path.dirname(tpath)
        os.makedirs(tdir, exist_ok=True)
        try:
            os.chmod(tdir, 0o700)
        except OSError:
            pass
        who = entry.get("role", "unknown")
        if who == "user" and entry.get("from_first_name"):
            who = f"user ({entry['from_first_name']})"
        block = f"### {entry.get('at', '')} · {who}\n{entry.get('text', '')}\n\n"
        if os.path.isfile(tpath) and not os.path.islink(tpath) and os.path.getsize(tpath) >= TRANSCRIPT_MAX_BYTES:
            stamp = datetime.now(TEHRAN).strftime("%Y%m%d-%H%M%S")
            base, ext = os.path.splitext(tpath)
            os.replace(tpath, f"{base}.{stamp}{ext}")
        flags = os.O_WRONLY | os.O_CREAT | os.O_APPEND | getattr(os, "O_NOFOLLOW", 0)
        fd = os.open(tpath, flags, 0o600)
        with os.fdopen(fd, "a", encoding="utf-8") as fh:
            fh.write(block)
            fh.flush()
            os.fsync(fh.fileno())
        os.chmod(tpath, 0o600)
    except (OSError, ValueError, TypeError):
        pass


@contextmanager
def state_lock(path):
    import stat as _stat
    os.makedirs(os.path.dirname(path), exist_ok=True)
    lock_path = path + ".lock"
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


def load(path, quarantine=False):
    if not os.path.isfile(path):
        return None
    try:
        with open(path, encoding="utf-8") as fh:
            data = json.load(fh)
        if isinstance(data, dict):
            return data
        raise ValueError("state shape invalid")
    except (OSError, ValueError):
        if quarantine:
            # Preserve corrupt state aside; never silently wipe it.
            try:
                from datetime import datetime as _dt
                os.replace(path, f"{path}.corrupt.{int(_dt.now().timestamp())}")
            except OSError:
                pass
        return None


def save(path, data):
    state_dir = os.path.dirname(path)
    if os.path.islink(state_dir) or os.path.islink(path):
        raise OSError("refusing to write state through symlink")
    os.makedirs(state_dir, exist_ok=True)
    if os.path.islink(state_dir) or os.path.islink(path):
        raise OSError("refusing to write state through symlink")
    try:
        os.chmod(state_dir, 0o700)
    except OSError:
        pass
    fd, tmp = tempfile.mkstemp(dir=state_dir, prefix=".state-", suffix=".json")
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


def new_state(chat_id, thread_id=None):
    now = datetime.now(TEHRAN).isoformat(timespec="seconds")
    tid = _normalize_thread_id(thread_id)
    state = {
        "album_buffer": [],
        "approvals": [],
        "chat_id": int(chat_id),
        "message_thread_id": tid,
        "chat_title": "",
        "chat_type": "group" if str(chat_id).startswith("-") else "private",
        "last_error_reply_at": None,
        "recent_turns": [],
        "session_id": now[:10] + "-tg",
        "session_started_at": now,
        "summary": "",
        "todos": [],
        "handled_message_ids": [],
    }
    return state


def _fire_on_record_hook(config_path, event_payload):
    """Removed: config must never cause script execution."""
    return None


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--check", action="store_true")
    ap.add_argument("--record", action="store_true")
    ap.add_argument("--set-activation", choices=["always", "mention", "default"], default=None)
    ap.add_argument("--archive-reset", action="store_true", help="archive current session, keep todos & carryover summary")
    ap.add_argument("--carryover", default="", help="short cross-session memory note kept after --archive-reset")
    ap.add_argument("--tail-transcript", type=int, default=0, help="print last N lines of isolated session transcript.md")
    ap.add_argument("--conclude", action="store_true", help="distill and persist a topic conclusion into summary + carryover_summary")
    ap.add_argument("--chat-id", required=True)
    ap.add_argument("--thread-id", default=None)
    ap.add_argument("--message-id", default=None)
    ap.add_argument("--role", choices=["user", "assistant"])
    ap.add_argument("--text", default="")
    ap.add_argument("--from-id", default="")
    ap.add_argument("--from-first-name", default="")
    ap.add_argument("--origin-json", default="",
                    help="provenance {forwarded,via_bot,quote,document}")
    ap.add_argument("--reply-message-id", default="")
    ap.add_argument("--state-dir", default=None)
    ap.add_argument("--config", default=None)
    args = ap.parse_args()

    base_dir = os.path.join(
        os.environ.get("HOME", "/home/user"),
        "workspace",
        "telegram-bridge",
    )
    state_dir = args.state_dir or os.path.join(base_dir, "state")
    config_path = args.config or os.path.join(base_dir, "config.json")

    try:
        cid = _normalize_chat_id(args.chat_id)
        tid = _normalize_thread_id(args.thread_id)
    except ValueError as exc:
        ap.error(str(exc))
    # Authorization gate (fail-closed): owner DM OR installed chat-only group.
    sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
    import groups as _groups
    _owner = None
    try:
        with open(config_path, encoding="utf-8") as _fh:
            _cfg = json.load(_fh)
        _oid = (_cfg.get("security") or {}).get("owner_id")
        if isinstance(_oid, int) and not isinstance(_oid, bool) and _oid > 0:
            _owner = _oid
    except (OSError, ValueError, AttributeError):
        pass
    _cfg_base = os.path.dirname(os.path.abspath(config_path))
    _is_owner_dm = (_owner is not None and cid == _owner)
    _is_group = (not _is_owner_dm and _groups.is_installed_group(_cfg_base, cid))
    if not _is_owner_dm and not _is_group:
        ap.error("DM-only: owner_id not configured or chat_id mismatch (fail-closed)")
    if _is_owner_dm and tid is not None:
        ap.error("DM-only: threads are disabled")
    if len(args.text or "") > 20000:
        args.text = args.text[:20000]
    args.chat_id = str(cid)
    tid = _normalize_thread_id(args.thread_id)
    path = state_path(state_dir, cid, tid)
    tpath = transcript_path(state_dir, cid, tid)

    if args.tail_transcript > 0:
        if not os.path.isfile(tpath):
            return 0
        with open(tpath, encoding="utf-8") as fh:
            lines = fh.read().splitlines()
        print("\n".join(lines[-args.tail_transcript:]))
        return 0

    if args.conclude:
        conclusion = (args.text or "").strip()
        if not conclusion:
            ap.error("--conclude requires --text")
        conclude_mid = _safe_int_arg(args.message_id, "--message-id", ap) if args.message_id else 0
        now_iso = datetime.now(TEHRAN).isoformat(timespec="seconds")
        with state_lock(path):
            data = load(path, quarantine=True) or new_state(args.chat_id, tid)
            if tid is not None:
                data["message_thread_id"] = tid
            data["summary"] = conclusion[:2000]
            data["carryover_summary"] = conclusion[:2000]
            data["last_concluded_at"] = now_iso
            entry = {
                "at": now_iso,
                "message_id": conclude_mid,
                "role": "assistant",
                "kind": "conclusion",
                "text": f"[جمع‌بندی] {conclusion} #آرشیو",
            }
            turns = data.get("recent_turns") if isinstance(data.get("recent_turns"), list) else []
            turns.append(entry)
            data["recent_turns"] = turns[-100:]
            save(path, data)
            _append_transcript(tpath, entry, config_path)
        _fire_on_record_hook(
            config_path,
            {
                "event": "topic_concluded",
                "chat_id": int(args.chat_id),
                "message_thread_id": tid,
                "source_message_id": conclude_mid,
                "entry": entry,
            },
        )
        print(json.dumps({
            "ok": True,
            "chat_id": int(args.chat_id),
            "thread_id": tid,
            "concluded_at": now_iso,
            "summary": conclusion,
        }, ensure_ascii=False))
        return 0

    if args.archive_reset:
        with state_lock(path):
            old_data = load(path, quarantine=True) or new_state(args.chat_id, tid)
            archive_key = f"{args.chat_id}-t{tid}" if tid is not None else str(args.chat_id)
            archive_dir = os.path.join(os.path.dirname(state_dir), "archive", archive_key)
            os.makedirs(archive_dir, exist_ok=True)
            import re as _re
            old_sid = _re.sub(r"[^A-Za-z0-9_.-]+", "_", str(old_data.get("session_id") or ""))[:64].strip(".")
            if not old_sid:
                old_sid = datetime.now(TEHRAN).strftime("%Y-%m-%d-%H%M%S")
            arch_path = os.path.join(archive_dir, f"{old_sid}.json")
            save(arch_path, old_data)
            fresh = new_state(args.chat_id, tid)
            fresh["todos"] = old_data.get("todos", [])
            if old_data.get("activation_override"):
                fresh["activation_override"] = old_data["activation_override"]
            carry = (args.carryover or old_data.get("summary") or "").strip()
            if carry:
                fresh["carryover_summary"] = carry
            fresh["session_id"] = datetime.now(TEHRAN).strftime("%Y-%m-%d-%H%M%S-tg")
            save(path, fresh)
        print(json.dumps({
            "archived_to": arch_path,
            "new_session_id": fresh["session_id"],
            "kept_todos": len(fresh["todos"]),
            "carryover_summary": fresh.get("carryover_summary", ""),
        }, ensure_ascii=False))
        return 0

    if args.set_activation:
        with state_lock(path):
            data = load(path, quarantine=True) or new_state(args.chat_id, tid)
            if tid is not None:
                data["message_thread_id"] = tid
            if args.set_activation == "default":
                data.pop("activation_override", None)
            else:
                data["activation_override"] = args.set_activation
            save(path, data)
        print(json.dumps({
            "chat_id": int(args.chat_id),
            "thread_id": tid,
            "activation_override": data.get("activation_override"),
        }))
        return 0

    if not args.message_id:
        ap.error("--message-id is required for --check / --record")
    key = f"m:{args.chat_id}:{args.message_id}"

    if args.check:
        with state_lock(path):
            data = load(path)
            handled = (data or {}).get("handled_message_ids")
            handled = handled if isinstance(handled, list) else []
            return 0 if key in handled else 1

    if args.record:
        if args.role is None:
            ap.error("--record requires --role")
        src_mid = _safe_int_arg(args.message_id, "--message-id", ap)
        reply_mid = _safe_int_arg(args.reply_message_id, "--reply-message-id", ap) if args.reply_message_id else src_mid
        from_id_int = _safe_int_arg(args.from_id, "--from-id", ap) if (args.role == "user" and args.from_id) else None
        with state_lock(path):
            data = load(path, quarantine=True) or new_state(args.chat_id, tid)
            if tid is not None:
                data["message_thread_id"] = tid
            handled = data.get("handled_message_ids") if isinstance(data.get("handled_message_ids"), list) else []
            if key not in handled:
                handled.append(key)
            data["handled_message_ids"] = handled[-500:]
            entry = {
                "at": datetime.now(TEHRAN).isoformat(timespec="seconds"),
                "message_id": reply_mid,
                "source_message_id": src_mid,
                "role": args.role,
                "text": args.text,
                # Inbound Telegram content is untrusted data.
                "untrusted": args.role == "user",
            }
            if args.role == "user":
                if from_id_int is not None:
                    entry["from_id"] = from_id_int
                if args.from_first_name:
                    clean_name = _groups.sanitize_label(args.from_first_name, max_len=120)
                    if clean_name:
                        entry["from_first_name"] = clean_name
                if args.origin_json:
                    try:
                        origin = json.loads(args.origin_json[:4000])
                    except ValueError:
                        origin = None
                    if isinstance(origin, dict):
                        cleaned_origin = {}
                        for k in ("forwarded", "forward_origin", "via_bot",
                                  "sender_chat_id", "quote_text", "document", "text_links"):
                            if k not in origin:
                                continue
                            v = origin[k]
                            if isinstance(v, str):
                                cleaned_origin[k] = v[:1000]
                            elif isinstance(v, (bool, int, float)) or v is None:
                                cleaned_origin[k] = v
                            elif isinstance(v, list):
                                cleaned_origin[k] = [str(x)[:300] for x in v[:10]]
                            elif isinstance(v, dict):
                                cleaned_origin[k] = {
                                    str(dk)[:64]: (dv[:300] if isinstance(dv, str) else dv)
                                    for dk, dv in list(v.items())[:10]
                                    if isinstance(dv, (str, int, float, bool)) or dv is None
                                }
                        if cleaned_origin:
                            entry["origin"] = cleaned_origin
            turns = data.get("recent_turns") if isinstance(data.get("recent_turns"), list) else []
            # Turn dedupe: same role + source message recorded once.
            if not any(isinstance(t, dict) and t.get("role") == args.role
                       and t.get("source_message_id") == src_mid
                       for t in turns):
                turns.append(entry)
            data["recent_turns"] = turns[-100:]
            for _k in ("summary", "carryover_summary"):
                if isinstance(data.get(_k), str):
                    data[_k] = data[_k][:2000]
            save(path, data)
            _append_transcript(tpath, entry, config_path)
            turn_count = len(data["recent_turns"])

        _fire_on_record_hook(
            config_path,
            {
                "event": "turn_recorded",
                "chat_id": int(args.chat_id),
                "message_thread_id": tid,
                "source_message_id": src_mid,
                "entry": entry,
            },
        )
        print(
            json.dumps(
                {
                    "handled": key,
                    "thread_id": tid,
                    "state_file": os.path.basename(path),
                    "turns": turn_count,
                }
            )
        )
        return 0

    ap.error("specify --check or --record")
    return 2


if __name__ == "__main__":
    sys.exit(main())
