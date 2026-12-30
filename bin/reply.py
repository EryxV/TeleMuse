#!/usr/bin/env python3
"""One-step reply for the DM-only Telegram bridge worker.

A single command replaces the old multi-round dance (handled-check ->
answer-callback -> remove-keyboard -> send-message -> record user ->
record assistant -> metrics -> ack-batch), which cost a fresh worker
several model/tool rounds per message. The worker composes the reply
text and calls exactly this once:

  reply.py --chat-id <owner> --message-id <mid> --batch-ids <b1,b2> \
      --user-text '<owner text>' --text '<reply>' \
      [--buttons-json '[[{"text":"..","action":"id"}]]'] \
      [--tg-date <ts> --landed-at <ts> --woken-at <ts>] \
      [--callback-id <id> --callback-message-id <mid>]

Guarantees (unchanged from the multi-step path):
  - DM-only: chat_id must equal config security.owner_id; empty owner
    fails closed. No environment overrides for paths or credentials.
  - Duplicate guard: an already-handled message/callback is acked
    without re-sending.
  - /stop marker (queue/stop.json, written by the router) is checked
    before sending; a stop newer than the message suppresses the reply,
    records only the user turn, and acks the batch.
  - Callback answer/remove-keyboard are best-effort with short helper
    timeouts, run in parallel with the send, and never block or fail it.
  - Long replies (>3500 chars) or --rich go through helper send-rich
    (sendRichMessage, is_rtl auto) which falls back seamlessly to the
    HTML/chunked path on any definitive API rejection.
  - Idempotency key reply:<chat>:<mid> (reply:cb:<callback_id> for
    callbacks); ambiguous sends are reported, never blindly retried,
    and the batch is left un-acked for reclaim.
  - --animation-file <path>: generic media-only reply for standing
    shared-memory rules that demand an animation with no caption and
    no extra text. --text is then only the internal recorded-turn
    label, never sent. Helper still enforces allowed send roots.

Exit codes: 0 sent/duplicate, 1 definitive send failure (batch kept),
2 usage/security refusal, 3 suppressed by /stop (batch acked),
4 ambiguous delivery (batch kept, do not retry blindly).
"""
import argparse
import json
import os
import re
import subprocess
import sys
import threading
import time

BASE_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
RICH_THRESHOLD = 3500
MAX_STDIN_BYTES = 2 * 1024 * 1024
_BATCH_RE = re.compile(r"^[A-Za-z0-9_.-]+$")
_CALLBACK_RE = re.compile(r"^[A-Za-z0-9_-]{1,64}$")
_TOKEN_SHAPE = re.compile(r"\b\d{5,}:[A-Za-z0-9_-]{30,}\b")
_AUTH_BEARER = re.compile(r"(?i)(authorization\s*[:=]\s*bearer\s+)\S+")
_SECRET_KV = re.compile(
    r"(?i)\b(token|api[_-]?key|password|passwd|secret)\b(\s*[:=]\s*)\S+"
)
_URL_USERINFO = re.compile(r"(https?://)[^/@\s:]+:[^/@\s]+@")


def _redact(text):
    out = re.sub(r"hsurr:[^\s/\"']+", "hsurr:[redacted]", str(text))
    out = _TOKEN_SHAPE.sub("[redacted-token]", out)
    out = re.sub(r"/bot[^/\s\"']+/", "/bot[redacted]/", out)
    out = _AUTH_BEARER.sub(r"\1<redacted>", out)
    out = _SECRET_KV.sub(r"\1\2<redacted>", out)
    return _URL_USERINFO.sub(r"\1<redacted>@", out)


def helper_path(base_dir):
    installed = os.path.expanduser(
        "~/workspace/custom-connectors/custom.telegram-bot/bin/telegram_bot.py")
    if os.path.isfile(installed):
        return installed
    return os.path.join(base_dir, "custom-connectors", "custom.telegram-bot",
                        "bin", "telegram_bot.py")


def owner_id(base_dir):
    try:
        with open(os.path.join(base_dir, "config.json"), encoding="utf-8") as fh:
            cfg = json.load(fh)
        oid = (cfg.get("security") or {}).get("owner_id")
    except (OSError, ValueError, AttributeError):
        return None
    return oid if isinstance(oid, int) and not isinstance(oid, bool) and oid > 0 else None


def run_cmd(argv, timeout=120):
    """Run a bridge subprocess; return (rc, parsed_json_or_None, stderr)."""
    try:
        proc = subprocess.run(argv, capture_output=True, text=True,
                              timeout=timeout)
    except subprocess.TimeoutExpired:
        return 124, None, "timeout"
    except OSError as exc:
        return 127, None, _redact(str(exc))[:200]
    parsed = None
    for line in reversed((proc.stdout or "").strip().splitlines()):
        line = line.strip()
        if line.startswith("{"):
            try:
                parsed = json.loads(line)
                break
            except ValueError:
                continue
    return proc.returncode, parsed, _redact(proc.stderr or "")[:300]


def load_state(base_dir, chat_id):
    path = os.path.join(base_dir, "state", f"{chat_id}.json")
    try:
        with open(path, encoding="utf-8") as fh:
            data = json.load(fh)
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


def stop_marker(base_dir):
    path = os.path.join(base_dir, "queue", "stop.json")
    try:
        with open(path, encoding="utf-8") as fh:
            data = json.load(fh)
        if isinstance(data, dict) and isinstance(data.get("stopped_at"), (int, float)) \
                and not isinstance(data.get("stopped_at"), bool):
            return data
    except (OSError, ValueError):
        pass
    return None


def clear_stop_marker(base_dir, expected=None):
    """Locked compare-delete: only clear the exact marker we read, so a
    newer /stop landing in between is never erased by an older reply."""
    import fcntl
    path = os.path.join(base_dir, "queue", "stop.json")
    try:
        os.makedirs(os.path.dirname(path), exist_ok=True)
        import stat as _stat
        _lfd = os.open(path + ".lock", os.O_CREAT | os.O_RDWR | getattr(os, "O_NOFOLLOW", 0), 0o600)
        if not _stat.S_ISREG(os.fstat(_lfd).st_mode):
            os.close(_lfd)
            raise OSError("lock path is not a regular file")
        with os.fdopen(_lfd, "r+", encoding="utf-8") as lock_fh:
            fcntl.flock(lock_fh.fileno(), fcntl.LOCK_EX)
            try:
                current = stop_marker(base_dir)
                if current is None:
                    return True
                if expected is not None and (
                        current.get("stopped_at") != expected.get("stopped_at")
                        or current.get("message_id") != expected.get("message_id")):
                    return False
                os.remove(path)
                return True
            finally:
                fcntl.flock(lock_fh.fileno(), fcntl.LOCK_UN)
    except OSError:
        return False


def _load_pending_group_meta_map(base_dir, chat_id):
    """Load authoritative sender/origin metadata map from queue/pending.json once per reply."""
    p_path = os.path.join(base_dir, "queue", "pending.json")
    try:
        sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
        import memory_bridge
        batches = memory_bridge._read_json_nofollow(p_path)
    except (ImportError, OSError, ValueError):
        return {}
    if not isinstance(batches, list):
        return {}
    out = {}
    for b in batches:
        if not isinstance(b, dict) or b.get("chat_id") != chat_id:
            continue
        for m in b.get("messages") or []:
            mid = m.get("message_id") if isinstance(m, dict) else None
            if (
                not isinstance(m, dict)
                or m.get("chat_id") != chat_id
                or isinstance(mid, bool)
                or not isinstance(mid, int)
            ):
                continue
            origin = {}
            if m.get("is_forwarded"):
                origin["forwarded"] = True
            if m.get("via_bot_username"):
                origin["via_bot"] = str(m["via_bot_username"])[:120]
            if m.get("sender_chat_id") is not None:
                origin["sender_chat_id"] = m["sender_chat_id"]
            out[mid] = {
                "from_id": m.get("from_id"),
                "from_first_name": m.get("from_first_name"),
                "origin": origin or None,
            }
    return out


def _lookup_pending_group_meta(base_dir, chat_id, message_id):
    """Authoritative sender/origin metadata from queue/pending.json for a group message."""
    if not isinstance(message_id, int) or isinstance(message_id, bool):
        return None
    return _load_pending_group_meta_map(base_dir, chat_id).get(message_id)


def _record_turn(base_dir, chat_id, message_id, role, text, reply_mid=None,
                 origin=None, from_id=None, from_first_name=None, run=None):
    run = run or run_cmd
    argv = [sys.executable, "-S", os.path.join(base_dir, "bin", "record-state.py"),
            "--record", "--chat-id", str(chat_id),
            "--message-id", str(message_id), "--role", role,
            f"--text={text[:20000]}",
            "--state-dir", os.path.join(base_dir, "state"),
            "--config", os.path.join(base_dir, "config.json")]
    if reply_mid:
        argv += ["--reply-message-id", str(reply_mid)]
    if role == "user":
        rec_fid = from_id if (isinstance(from_id, int) and not isinstance(from_id, bool) and from_id > 0) else (
            chat_id if chat_id > 0 else None
        )
        if rec_fid is not None:
            argv += ["--from-id", str(rec_fid)]
        if from_first_name:
            sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
            import groups as _groups
            clean_name = _groups.sanitize_label(from_first_name, max_len=120)
            if clean_name:
                argv += [f"--from-first-name={clean_name}"]
        if isinstance(origin, dict) and origin:
            argv += [f"--origin-json={json.dumps(origin, ensure_ascii=False)[:2000]}"]
    return run(argv, timeout=30)


def _ack(base_dir, batch_ids, lease_epochs=None, run=None):
    if not batch_ids:
        return True
    run = run or run_cmd
    argv = [sys.executable, "-S", os.path.join(base_dir, "bin", "queue_store.py"),
            "--queue-dir", os.path.join(base_dir, "queue"), "mark-done"]
    if lease_epochs:
        argv += ["--lease-epochs", lease_epochs]
    argv += ["--"] + list(batch_ids)
    rc, _, _ = run(argv, timeout=30)
    return rc == 0


def _read_ack(base_dir, key):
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



def _metrics(base_dir, chat_id, message_id, tg_date, landed_at, woken_at,
             replied_at, callback_id=None, run=None, media_kind=None):
    run = run or run_cmd
    argv = [sys.executable, "-S", os.path.join(base_dir, "bin", "metrics.py"),
            "--metrics-file", os.path.join(base_dir, "queue", "metrics.jsonl"),
            "record", "--chat-id", str(chat_id),
            "--message-id", str(message_id),
            "--mode", "callback" if callback_id else "direct",
            "--kind", "callback" if callback_id else "message",
            "--media-kind", media_kind or ("callback" if callback_id
                                            else "text"),
            "--replied-at", str(replied_at)]
    ack = _read_ack(base_dir, f"cb:{callback_id}" if callback_id
                    else f"m:{chat_id}:{message_id}")
    # Callback tg_date is the button-message date, never the press time.
    if callback_id:
        tg_date = None
    for flag, val in (("--tg-date", tg_date), ("--landed-at", landed_at),
                      ("--ack-at", ack), ("--woken-at", woken_at)):
        if val is not None:
            argv += [flag, str(val)]
    run(argv, timeout=30)


def do_reply(args, base_dir=BASE_DIR, runner=None):
    """Core one-step reply. `runner(argv, timeout)` is injectable for tests."""
    sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
    import groups as _groups
    run = runner or run_cmd
    started = time.time()
    out = {"ok": False}
    oid = owner_id(base_dir)
    req_cid = int(args.chat_id)
    is_owner_dm = (oid is not None and req_cid == oid)
    is_group = (not is_owner_dm and oid is not None and _groups.is_installed_group(base_dir, req_cid))
    if not is_owner_dm and not is_group:
        out["error"] = "DM-only: chat_id must equal configured owner_id (fail-closed)"
        return 2, out
    chat_id = req_cid
    if is_group:
        if (
            args.callback_id
            or getattr(args, "buttons_json", None)
            or getattr(args, "export_buttons", False)
            or getattr(args, "animation_file", None)
            or getattr(args, "reaction", None)
        ):
            out["error"] = "group mode is chat-only (no callbacks, buttons, exports, media, or reactions)"
            return 2, out
    batch_ids = [b for b in (args.batch_ids or "").split(",") if b]
    if any(not _BATCH_RE.match(b) for b in batch_ids):
        out["error"] = "invalid batch_id"
        return 2, out
    if args.callback_id and not _CALLBACK_RE.match(args.callback_id):
        out["error"] = "invalid callback_id"
        return 2, out
    animation_file = getattr(args, "animation_file", None)
    if animation_file:
        if getattr(args, "buttons_json", None) or \
                getattr(args, "export_buttons", False) or \
                getattr(args, "rich", False):
            out["error"] = "animation reply takes no buttons/export/rich"
            return 2, out
        if os.path.islink(animation_file) or \
                not os.path.isfile(animation_file):
            out["error"] = "animation file missing"
            return 2, out
        if not (args.text or "").strip():
            args.text = "[انیمیشن — بدون کپشن]"
    elif not args.text or not args.text.strip():
        out["error"] = "empty reply text"
        return 2, out
    buttons = None
    if args.buttons_json:
        try:
            buttons = json.loads(args.buttons_json)
        except ValueError:
            out["error"] = "buttons-json is not valid JSON"
            return 2, out
    export_entry_id = None

    items = []
    if getattr(args, "messages_json", None):
        try:
            parsed_items = json.loads(args.messages_json)
        except ValueError:
            out["error"] = "messages-json is not valid JSON"
            return 2, out
        if not isinstance(parsed_items, list) or not parsed_items:
            out["error"] = "messages-json must be a non-empty list"
            return 2, out
        for it in parsed_items:
            if not isinstance(it, dict) or not isinstance(
                    it.get("message_id"), int):
                out["error"] = "messages-json item needs int message_id"
                return 2, out
            items.append(it)
    if not items:
        items = [{"message_id": args.message_id,
                  "user_text": args.user_text, "tg_date": args.tg_date,
                  "landed_at": args.landed_at, "woken_at": args.woken_at}]

    msg_key = f"m:{chat_id}:{args.message_id}"
    cb_key = f"cb:{args.callback_id}" if args.callback_id else None
    handled = load_state(base_dir, chat_id).get("handled_message_ids") or []
    all_item_keys = [
        f"m:{chat_id}:{it['message_id']}" for it in items
        if isinstance(it.get("message_id"), int) and not isinstance(it.get("message_id"), bool)
    ]
    if args.callback_id:
        is_dup = bool(cb_key and cb_key in handled)
    else:
        is_dup = msg_key in handled and all(k in handled for k in all_item_keys)
    if is_dup:
        out.update(ok=True, duplicate=True, acked=_ack(
            base_dir, batch_ids, getattr(args, "lease_epochs", None), run=run))
        return 0, out

    # /stop: a stop at/after this work's reference time suppresses it.
    # Reference time comes from the per-message items (the worker prompt
    # passes times only inside messages-json, never top-level): max
    # tg_date, else landed/woken. For callbacks, landing sequence
    # decides: a press that landed at/before the /stop landed is
    # suppressed; a later press resumes.
    marker = None if is_group else stop_marker(base_dir)
    if marker:
        def _num(v):
            return float(v) if isinstance(v, (int, float)) \
                and not isinstance(v, bool) else None
        if args.callback_id:
            landed = [x for x in (_num(it.get("landed_at")) for it in items)
                      if x is not None]
            ref = max(landed) if landed else _num(args.landed_at)
            marker_ref = _num(marker.get("landed_at")) \
                or _num(marker.get("stopped_at"))
            suppressed = ref is None or marker_ref is None or ref <= marker_ref
        else:
            tg = [x for x in (_num(it.get("tg_date")) for it in items)
                  if x is not None]
            if tg:
                ref = max(tg)
            else:
                alt = [x for it in items for x in
                       (_num(it.get("landed_at")), _num(it.get("woken_at")))
                       if x is not None]
                ref = max(alt) if alt else (
                    _num(args.tg_date) or _num(args.landed_at)
                    or _num(args.woken_at))
            suppressed = ref is None or marker["stopped_at"] >= ref
        if suppressed:
            for it in items:
                if it.get("user_text"):
                    _record_turn(base_dir, chat_id, it["message_id"], "user",
                                 str(it["user_text"]),
                                 origin=it.get("origin"), run=run)
            out.update(stopped=True,
                       acked=_ack(base_dir, batch_ids,
                                  getattr(args, "lease_epochs", None), run=run))
            return 3, out
        clear_stop_marker(base_dir, expected=marker)  # resume

    if getattr(args, "export_buttons", False):
        # Archive the exact text before sending (after duplicate/stop
        # checks); buttons carry only the opaque entry id and
        # mechanical.py revalidates id+hash on press.
        sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
        import sent_archive
        export_entry_id = sent_archive.create(base_dir, chat_id, args.text)
        buttons = (buttons or []) + sent_archive.export_buttons(
            export_entry_id)

    # Button-limit overflow degrades instead of failing the whole send:
    # drop the export row first, then excess rows/buttons.
    if buttons is not None:
        def _is_export_row(row):
            return any(str(b.get("action", "")).startswith(
                ("export_md:", "export_file:"))
                for b in row if isinstance(b, dict))
        rows = [r for r in buttons if isinstance(r, list) and r]
        total = sum(len(r) for r in rows)
        if len(rows) > 8 or total > 24 or any(len(r) > 4 for r in rows):
            rows = [r for r in rows if not _is_export_row(r)]
            if export_entry_id:
                sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
                import sent_archive
                sent_archive.remove(base_dir, export_entry_id)
                export_entry_id = None
                out["export_buttons_dropped"] = True
            rows = [r[:4] for r in rows[:8]]
            trimmed, count = [], 0
            for r in rows:
                if count + len(r) > 24:
                    r = r[:24 - count]
                if r:
                    trimmed.append(r); count += len(r)
            rows = trimmed
        buttons = rows or None

    helper = helper_path(base_dir)
    cb_result = {}
    # Optional worker reaction refinement (piggybacked, parallel, never
    # blocks the reply): replaces the instant heuristic ack reaction on
    # the owner's message once the agent actually understood it.
    refine_reaction = None
    if getattr(args, "reaction", None):
        sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
        import reactions as _reactions
        refine_reaction = _reactions.valid_reaction(args.reaction)
        if refine_reaction is None:
            out["reaction_ignored"] = "not in Bot API allowed set"

    cb_mid_target = (args.callback_message_id or args.message_id) if args.callback_id else None

    def _callback_chores():
        # Never re-apply a refined reaction onto a callback button message
        # (its ack reaction is cleared once the reply is sent).
        if refine_reaction and not (args.callback_id and args.message_id == cb_mid_target):
            rc, res, _ = run([sys.executable, "-S", helper, "react",
                              "--chat-id", str(chat_id),
                              "--message-id", str(args.message_id),
                              "--emoji", refine_reaction], timeout=8)
            cb_result["reaction"] = refine_reaction if (
                res and res.get("ok")) else None
        if not args.callback_id:
            return
        rc, res, _ = run([sys.executable, "-S", helper, "answer-callback",
                          "--callback-query-id", args.callback_id], timeout=8)
        cb_result["answered"] = bool(res and res.get("ok"))
        rc, res, _ = run([sys.executable, "-S", helper, "remove-keyboard",
                          "--chat-id", str(chat_id),
                          "--message-id", str(cb_mid_target)], timeout=8)
        cb_result["keyboard_removed"] = bool(res and res.get("ok"))

    chore = threading.Thread(target=_callback_chores, daemon=True)
    chore.start()

    has_table = bool(re.search(
        r"(?m)^\s*\|.*\|\s*\n\s*\|[\s:|-]+\|", args.text))
    use_rich = not animation_file and (
        bool(args.rich) or len(args.text) > RICH_THRESHOLD or has_table)
    idem = (f"reply:cb:{args.callback_id}" if args.callback_id
            else f"reply:{chat_id}:{args.message_id}")
    # Every answer replies to the user's originating message (album:
    # args.message_id is the last album message; callback: the button
    # message). Spontaneous messages never go through reply.py.
    # Callback answers reply to the owner's originating message when
    # the registry binding mapped it (--origin-message-id); otherwise
    # the button message (documented callback exception).
    origin_mid = getattr(args, "origin_message_id", None)
    reply_to = (origin_mid or args.callback_message_id or args.message_id) \
        if args.callback_id else args.message_id
    if animation_file:
        argv = [sys.executable, "-S", helper, "send-animation-file",
                "--chat-id", str(chat_id), "--path", animation_file,
                "--reply-to-message-id", str(reply_to),
                "--idempotency-key", idem]
    elif use_rich:
        argv = [sys.executable, "-S", helper, "send-rich",
                "--chat-id", str(chat_id), f"--text={args.text}",
                "--reply-to-message-id", str(reply_to),
                "--idempotency-key", idem]
    else:
        argv = [sys.executable, "-S", helper, "send-message",
                "--chat-id", str(chat_id), "--markdown",
                f"--text={args.text}",
                "--reply-to-message-id", str(reply_to),
                "--idempotency-key", idem]
    if buttons is not None:
        argv += ["--buttons-json", json.dumps(buttons, ensure_ascii=False)]
        actions = [str(b.get("action", "")) for r in buttons for b in r
                   if isinstance(b, dict)]
        if any(a.startswith(("export_md:", "export_file:",
                             "doc_summary_more:", "doc_translate:"))
               for a in actions):
            argv += ["--buttons-ttl-secs", str(7 * 86400)]
        argv += ["--origin-message-id", str(args.message_id)]
    rc, res, err = run(argv, timeout=180)
    chore.join(timeout=6)
    if cb_result:
        out["callback"] = cb_result
    res = res if isinstance(res, dict) else {}
    if res.get("rich"):
        out["rich"] = res["rich"]
    if not res.get("ok"):
        if export_entry_id and not res.get("ambiguous"):
            sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
            import sent_archive
            sent_archive.remove(base_dir, export_entry_id)
        out["error"] = _redact(str(res.get("error") or res.get("description")
                                   or err or "send failed"))[:300]
        out["ambiguous"] = bool(res.get("ambiguous"))
        return (4 if out["ambiguous"] else 1), out

    message_ids = res.get("message_ids") or []
    if not message_ids:
        mid = res.get("message_id") or (res.get("result") or {}).get("message_id")
        message_ids = [mid] if mid else []
    replied_at = time.time()
    if export_entry_id:
        sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
        import sent_archive
        sent_archive.finalize(base_dir, export_entry_id, message_ids)
        out["export_entry_id"] = export_entry_id
    # Preserve each message boundary: one user turn + one metric per
    # message, never a merged third-person summary. When runner is None
    # (production CLI), run independent state/metrics/ack updates in
    # parallel so the worker returns right after the Telegram send.
    def _do_records():
        group_meta_map = _load_pending_group_meta_map(base_dir, chat_id) if is_group else {}
        for it in items:
            if it.get("user_text"):
                rec_fid = it.get("from_id")
                rec_fname = it.get("from_first_name")
                rec_origin = it.get("origin")
                if is_group:
                    # Use authoritative sender/origin from pending.json so group
                    # owner attribution can never be omitted or spoofed.
                    meta = group_meta_map.get(it["message_id"])
                    if meta is not None:
                        rec_fid = meta["from_id"]
                        if not rec_fname and meta.get("from_first_name"):
                            rec_fname = meta["from_first_name"]
                        if meta.get("origin"):
                            merged = dict(rec_origin) if isinstance(rec_origin, dict) else {}
                            merged.update(meta["origin"])
                            rec_origin = merged
                _record_turn(base_dir, chat_id, it["message_id"], "user",
                             str(it["user_text"]), origin=rec_origin,
                             from_id=rec_fid,
                             from_first_name=rec_fname,
                             run=run)
        _record_turn(base_dir, chat_id, args.message_id, "assistant", args.text,
                     reply_mid=message_ids[0] if message_ids else None, run=run)
        if cb_key:
            _append_handled_key(base_dir, chat_id, cb_key)

    def _do_metrics():
        cb_target_mid = args.callback_message_id or args.message_id
        cb_matched = bool(args.callback_id) and any(
            it.get("message_id") == cb_target_mid for it in items
        )
        for it in items:
            is_cb_item = bool(args.callback_id) and (
                it.get("message_id") == cb_target_mid if cb_matched else it is items[-1]
            )
            _metrics(base_dir, chat_id, it["message_id"], it.get("tg_date"),
                     it.get("landed_at"), it.get("woken_at"), replied_at,
                     callback_id=args.callback_id if is_cb_item else None,
                     run=run,
                     media_kind=it.get("media_kind")
                     or getattr(args, "media_kind", None))

    def _clear_cb_reaction():
        if not cb_mid_target:
            return
        try:
            _, r_res, _ = run([sys.executable, "-S", helper, "react",
                               "--chat-id", str(chat_id),
                               "--message-id", str(cb_mid_target),
                               "--clear"], timeout=6)
            cb_result["reaction_cleared"] = bool(r_res and r_res.get("ok"))
        except (OSError, ValueError):
            cb_result["reaction_cleared"] = False

    ack_box = [False]
    if runner is None:
        t_rec = threading.Thread(target=_do_records)
        t_met = threading.Thread(target=_do_metrics)
        t_ack = threading.Thread(
            target=lambda: ack_box.__setitem__(
                0, _ack(base_dir, batch_ids, getattr(args, "lease_epochs", None), run=run)))
        threads = [t_rec, t_met, t_ack]
        if cb_mid_target:
            threads.append(threading.Thread(target=_clear_cb_reaction))
        for t in threads:
            t.start()
        for t in threads:
            t.join(timeout=30)
        acked = ack_box[0]
    else:
        _do_records()
        _do_metrics()
        _clear_cb_reaction()
        acked = _ack(base_dir, batch_ids, getattr(args, "lease_epochs", None), run=run)
    if cb_result:
        out["callback"] = cb_result
    out.update(ok=True, duplicate=bool(res.get("duplicate")),
               message_ids=message_ids,
               acked=acked,
               send_ms=round((replied_at - started) * 1000))
    return 0, out


def _append_handled_key(base_dir, chat_id, key):
    import fcntl
    import tempfile
    path = os.path.join(base_dir, "state", f"{chat_id}.json")
    os.makedirs(os.path.dirname(path), exist_ok=True)
    import stat as _stat
    _lfd = os.open(path + ".lock", os.O_CREAT | os.O_RDWR | getattr(os, "O_NOFOLLOW", 0), 0o600)
    if not _stat.S_ISREG(os.fstat(_lfd).st_mode):
        os.close(_lfd)
        raise OSError("lock path is not a regular file")
    with os.fdopen(_lfd, "r+", encoding="utf-8") as lock_fh:
        fcntl.flock(lock_fh.fileno(), fcntl.LOCK_EX)
        try:
            data = load_state(base_dir, chat_id)
            handled = data.get("handled_message_ids")
            handled = handled if isinstance(handled, list) else []
            if key not in handled:
                handled.append(key)
            data["handled_message_ids"] = handled[-500:]
            fd, tmp = tempfile.mkstemp(dir=os.path.dirname(path),
                                       prefix=".state-", suffix=".json")
            try:
                with os.fdopen(fd, "w", encoding="utf-8") as fh:
                    json.dump(data, fh, ensure_ascii=False, indent=2)
                    fh.flush(); os.fsync(fh.fileno())
                os.chmod(tmp, 0o600)
                os.replace(tmp, path)
            except BaseException:
                try:
                    os.unlink(tmp)
                except OSError:
                    pass
                raise
        finally:
            fcntl.flock(lock_fh.fileno(), fcntl.LOCK_UN)


def do_multi_reply(args, base_dir=BASE_DIR, runner=None):
    """Send one targeted reply per message_id and ACK batches only if ALL succeed.

    Prevents back-to-back messages from getting merged onto the last message_id
    or dropped on partial failures. Entries are processed strictly ascending by
    message_id, each with its own idempotency key (reply:<chat>:<mid>), so a
    retry never duplicates already-sent replies.
    """
    sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
    import groups as _groups
    run = runner or run_cmd
    started = time.time()
    oid = owner_id(base_dir)
    target_chat_id = int(args.chat_id)
    is_owner_dm = (oid is not None and target_chat_id == oid)
    is_group = (not is_owner_dm and oid is not None and _groups.is_installed_group(base_dir, target_chat_id))
    if not is_owner_dm and not is_group:
        return 2, {"ok": False, "error": "DM-only: chat_id must equal configured owner_id (fail-closed)"}
    batch_ids = [b for b in (args.batch_ids or "").split(",") if b]
    if any(not _BATCH_RE.match(b) for b in batch_ids):
        return 2, {"ok": False, "error": "invalid batch_id"}
    try:
        entries = json.loads(args.replies_json)
    except ValueError:
        return 2, {"ok": False, "error": "replies-json is not valid JSON"}
    if not isinstance(entries, list) or not entries:
        return 2, {"ok": False, "error": "replies-json must be a non-empty list"}
    seen_targets = set()
    for entry in entries:
        if not isinstance(entry, dict) or not isinstance(entry.get("message_id"), int) \
                or isinstance(entry.get("message_id"), bool):
            return 2, {"ok": False, "error": "replies-json item needs int message_id"}
        if not entry.get("animation_file") and not str(entry.get("text") or "").strip():
            return 2, {"ok": False, "error": f"empty text for message_id {entry.get('message_id')}"}
        cb_id = entry.get("callback_id")
        if cb_id is not None and not _CALLBACK_RE.match(str(cb_id)):
            return 2, {"ok": False, "error": f"invalid callback_id for message_id {entry['message_id']}"}
        if is_group and (
            entry.get("callback_id") is not None
            or entry.get("buttons")
            or entry.get("buttons_json")
            or entry.get("export_buttons")
            or entry.get("animation_file")
            or entry.get("reaction")
        ):
            return 2, {"ok": False, "error": f"group mode is chat-only for message_id {entry['message_id']}"}
        target_key = (entry["message_id"], str(cb_id or ""))
        if target_key in seen_targets:
            return 2, {"ok": False, "error": f"duplicate target for message_id {entry['message_id']}"}
        seen_targets.add(target_key)

    entries = sorted(entries, key=lambda e: (e["message_id"], str(e.get("callback_id") or "")))
    results = []
    any_failed = False
    any_ambiguous = False
    all_stopped = True
    for entry in entries:
        item_args = argparse.Namespace(
            chat_id=target_chat_id,
            message_id=entry["message_id"],
            batch_ids="",  # Never ACK prematurely inside the loop.
            text=str(entry.get("text") or ""),
            animation_file=entry.get("animation_file"),
            user_text=str(entry.get("user_text") or ""),
            messages_json=(
                json.dumps(entry["messages"], ensure_ascii=False)
                if isinstance(entry.get("messages"), list) and entry["messages"]
                else json.dumps([{
                    "message_id": entry["message_id"],
                    "user_text": str(entry.get("user_text") or ""),
                    "tg_date": entry.get("tg_date"),
                    "landed_at": entry.get("landed_at"),
                    "woken_at": entry.get("woken_at"),
                    "media_kind": entry.get("media_kind"),
                    "origin": entry.get("origin"),
                    "from_id": entry.get("from_id"),
                    "from_first_name": entry.get("from_first_name"),
                }], ensure_ascii=False)
            ),
            buttons_json=(
                json.dumps(entry["buttons"], ensure_ascii=False)
                if isinstance(entry.get("buttons"), list) else entry.get("buttons_json")
            ),
            callback_id=entry.get("callback_id"),
            callback_message_id=entry.get("callback_message_id"),
            origin_message_id=entry.get("origin_message_id"),
            lease_epochs=None,
            tg_date=entry.get("tg_date"),
            landed_at=entry.get("landed_at"),
            woken_at=entry.get("woken_at"),
            rich=bool(entry.get("rich", False)),
            quote=False,
            export_buttons=bool(entry.get("export_buttons", False)),
            reaction=entry.get("reaction"),
            media_kind=entry.get("media_kind"),
        )
        rc, res = do_reply(item_args, base_dir=base_dir, runner=run)
        res = dict(res)
        res["message_id"] = entry["message_id"]
        res["rc"] = rc
        results.append(res)
        if rc == 4:
            any_ambiguous = True
            all_stopped = False
        elif rc == 3:
            pass
        elif rc != 0 or not res.get("ok"):
            any_failed = True
            all_stopped = False
        else:
            all_stopped = False

    if any_ambiguous or any_failed:
        return (4 if any_ambiguous else 1), {
            "ok": False,
            "multi": True,
            "ambiguous": any_ambiguous,
            "acked": False,
            "results": results,
            "send_ms": round((time.time() - started) * 1000),
        }

    acked = _ack(base_dir, batch_ids, getattr(args, "lease_epochs", None), run=run)
    if all_stopped:
        return 3, {
            "ok": False,
            "multi": True,
            "stopped": True,
            "acked": acked,
            "results": results,
            "send_ms": round((time.time() - started) * 1000),
        }
    return 0, {
        "ok": True,
        "multi": True,
        "acked": acked,
        "count": len(results),
        "results": results,
        "send_ms": round((time.time() - started) * 1000),
    }


def main(argv=None):
    ap = argparse.ArgumentParser(description="One-step DM-only Telegram reply")
    ap.add_argument("--chat-id", required=True, type=int)
    ap.add_argument("--message-id", type=int, default=None)
    ap.add_argument("--batch-ids", default="")
    ap.add_argument("--text", default="",
                    help="reply text; with --animation-file, only the "
                         "internal recorded-turn label (never sent)")
    ap.add_argument("--animation-file", default=None,
                    help="send this animation with no caption/text "
                         "instead of a text reply (standing "
                         "shared-memory media-only rules)")
    ap.add_argument("--user-text", default="")
    ap.add_argument("--messages-json-stdin", action="store_true",
                    help="read messages-json list from stdin (preferred: "
                         "Telegram text is never interpolated into shell)")
    ap.add_argument("--replies-json", default=None,
                    help='atomic multi-reply list: [{"message_id":1,"text":".."}]')
    ap.add_argument("--replies-json-stdin", action="store_true",
                    help="read replies-json list from stdin (preferred for bursts)")
    ap.add_argument("--origin-message-id", type=int, default=None,
                    help="callback: owner's originating message id")
    ap.add_argument("--lease-epochs", default=None,
                    help="batch_id:epoch,... from claimed batches")
    ap.add_argument("--messages-json", default=None,
                    help='per-message boundaries: [{"message_id":1,'
                         '"user_text":"..","tg_date":..,"landed_at":..,'
                         '"woken_at":..}]')
    ap.add_argument("--buttons-json", default=None)
    ap.add_argument("--callback-id", default=None)
    ap.add_argument("--callback-message-id", type=int, default=None)
    ap.add_argument("--tg-date", type=float, default=None)
    ap.add_argument("--landed-at", type=float, default=None)
    ap.add_argument("--woken-at", type=float, default=None)
    ap.add_argument("--rich", action="store_true",
                    help="force send-rich (auto for replies over 3500 chars)")
    ap.add_argument("--quote", action="store_true",
                    help="deprecated no-op: replies always reply_to the owner message")
    ap.add_argument("--export-buttons", action="store_true",
                    help="archive reply text and add mechanical "
                         "export_md/export_file buttons (long replies)")
    ap.add_argument("--reaction", default=None,
                    help="optional refined reaction emoji for the owner "
                         "message (Bot API allowed set only; replaces "
                         "the instant heuristic ack, in parallel)")
    ap.add_argument("--media-kind", default=None,
                    help="media_kind of the triggering message (metrics)")
    ap.add_argument("--base-dir", default=BASE_DIR)
    args = ap.parse_args(argv)
    if args.replies_json_stdin:
        raw_stdin = sys.stdin.read(MAX_STDIN_BYTES + 1)
        if len(raw_stdin) > MAX_STDIN_BYTES:
            print(json.dumps({"ok": False, "error": "replies-json stdin too large"}))
            return 2
        args.replies_json = raw_stdin
    if args.replies_json is not None:
        rc, out = do_multi_reply(args, base_dir=args.base_dir)
        print(json.dumps(out, ensure_ascii=False))
        return rc
    if args.message_id is None:
        ap.error("--message-id is required unless --replies-json/--replies-json-stdin is used")
    if args.messages_json_stdin:
        raw_stdin = sys.stdin.read(MAX_STDIN_BYTES + 1)
        if len(raw_stdin) > MAX_STDIN_BYTES:
            print(json.dumps({"ok": False, "error": "messages-json stdin too large"}))
            return 2
        args.messages_json = raw_stdin
    rc, out = do_reply(args, base_dir=args.base_dir)
    print(json.dumps(out, ensure_ascii=False))
    return rc


if __name__ == "__main__":
    sys.exit(main())
