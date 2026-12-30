#!/usr/bin/env python3
"""Unified durable queue & state machine for telegram-muse-bridge (Phase 2).

State machine per batch:
  RECEIVED -> PENDING -> PROCESSING -> DONE
  Failure / stale timeout:
    PROCESSING -> RETRY (exponential backoff) -> PROCESSING
  Retries exhausted (> max_retries):
    RETRY -> DEAD_LETTER (persisted to dead_letter.jsonl for manual inspection)

Backward compatible with legacy pending.json statuses ("queued" -> "PENDING",
"inflight" -> "PROCESSING"). All mutations hold an exclusive fcntl.flock on
.queue.lock and use atomic temp-file write + os.fsync() + os.replace().
"""
import argparse
import fcntl
import json
import os
import sys
import tempfile
import time
from contextlib import contextmanager

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import groups as _groups

DEFAULT_QUEUE_DIR = os.path.expanduser("~/workspace/telegram-bridge/queue")
DONE_HISTORY_CAP = 200
DEAD_LETTER_CAP = 200
STALL_HISTORY_CAP = 200
MAX_PENDING_BATCHES = 500
MAX_MESSAGES_PER_BATCH = 100
MAX_STDIN_BYTES = 2 * 1024 * 1024


class QueueCorrupt(RuntimeError):
    pass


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
    directory = os.path.dirname(path)
    os.makedirs(directory, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=directory, prefix=".tmp-", suffix=".json")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            json.dump(obj, fh, ensure_ascii=False)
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
    _fsync_dir(directory)


def _append_jsonl_fsync(path, rows, cap=None):
    directory = os.path.dirname(path)
    os.makedirs(directory, exist_ok=True)
    if cap is not None:
        existing = []
        if os.path.isfile(path):
            with open(path, encoding="utf-8") as fh:
                existing = [ln for ln in fh.read().splitlines() if ln.strip()]
        for r in rows:
            existing.append(json.dumps(r, ensure_ascii=False))
        existing = existing[-cap:]
        fd, tmp = tempfile.mkstemp(dir=directory, prefix=".tmp-", suffix=".jsonl")
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as fh:
                fh.write("\n".join(existing) + ("\n" if existing else ""))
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
        _fsync_dir(directory)
    else:
        with open(path, "a", encoding="utf-8") as fh:
            for r in rows:
                fh.write(json.dumps(r, ensure_ascii=False) + "\n")
            fh.flush()
            os.fsync(fh.fileno())
        try:
            os.chmod(path, 0o600)
        except OSError:
            pass
        _fsync_dir(directory)


@contextmanager
def queue_lock(queue_dir):
    os.makedirs(queue_dir, exist_ok=True)
    try:
        os.chmod(queue_dir, 0o700)
    except OSError:
        pass
    lock_path = os.path.join(queue_dir, ".queue.lock")
    import stat as _stat
    flags = os.O_CREAT | os.O_RDWR | getattr(os, "O_NOFOLLOW", 0)
    fd = os.open(lock_path, flags, 0o600)
    try:
        if not _stat.S_ISREG(os.fstat(fd).st_mode):
            raise OSError("queue lock path is not a regular file")
        fcntl.flock(fd, fcntl.LOCK_EX)
        try:
            yield
        finally:
            fcntl.flock(fd, fcntl.LOCK_UN)
    finally:
        os.close(fd)


def _normalize_status(raw):
    m = {
        "queued": "PENDING",
        "inflight": "PROCESSING",
        "RECEIVED": "RECEIVED",
        "PENDING": "PENDING",
        "PROCESSING": "PROCESSING",
        "RETRY": "RETRY",
        "DONE": "DONE",
        "DEAD_LETTER": "DEAD_LETTER",
    }
    return m.get(raw, "PENDING")


def _safe_int(value, default=0):
    if isinstance(value, bool):
        return default
    try:
        return int(value)
    except (TypeError, ValueError):
        return default


def _load_pending(pending_path):
    if not os.path.isfile(pending_path) or os.path.getsize(pending_path) == 0:
        return []
    try:
        with open(pending_path, encoding="utf-8") as fh:
            data = json.load(fh)
    except (OSError, ValueError) as exc:
        # Never silently wipe a corrupt queue: fail so the caller keeps the
        # Telegram offset and an operator can inspect/repair pending.json.
        raise QueueCorrupt(f"pending queue is corrupt: {exc}") from exc
    if not isinstance(data, list):
        raise QueueCorrupt("pending queue is not a JSON list")
    items = []
    for b in data:
        if not isinstance(b, dict):
            continue
        b["status"] = _normalize_status(b.get("status"))
        b["retry_count"] = min(max(_safe_int(b.get("retry_count")), 0), 10)
        b["max_retries"] = min(max(_safe_int(b.get("max_retries"), 3), 0), 10)
        for key in ("messages", "callbacks"):
            rows = b.get(key)
            b[key] = [r for r in rows if isinstance(r, dict)] if isinstance(rows, list) else []
        items.append(b)
    return items


def _done_event_ids(queue_dir):
    path = os.path.join(queue_dir, "done.jsonl")
    ids = set()
    if os.path.isfile(path):
        try:
            with open(path, encoding="utf-8") as fh:
                for ln in fh:
                    try:
                        row = json.loads(ln)
                    except ValueError:
                        continue
                    if isinstance(row, dict):
                        ids |= {str(e) for e in row.get("event_ids") or []}
        except OSError:
            pass
    return ids


def _batch_event_ids(batch):
    ids = set()
    for m in batch.get("messages") or []:
        eid = m.get("event_id")
        if eid:
            ids.add(eid)
    for c in batch.get("callbacks") or []:
        eid = c.get("event_id")
        if eid:
            ids.add(eid)
    return ids


def _is_owner_group_batch(batch, owner_id):
    """True only when a group batch contains >=1 message and ALL are verified owner msgs."""
    msgs = batch.get("messages") or []
    return bool(msgs) and not batch.get("callbacks") and all(
        _groups.is_verified_owner_msg(m, owner_id) for m in msgs
    )


def _split_mixed_group_batch(batch, owner_id):
    """Split a group batch mixing verified owner and non-owner msgs into two isolated batches."""
    cid = batch.get("chat_id")
    if not _groups.is_group_chat_id(cid) or owner_id is None:
        return [batch]
    msgs = batch.get("messages") or []
    owner_msgs = [m for m in msgs if _groups.is_verified_owner_msg(m, owner_id)]
    guest_msgs = [m for m in msgs if not _groups.is_verified_owner_msg(m, owner_id)]
    if not owner_msgs or not guest_msgs:
        return [batch]
    base_bid = str(batch.get("batch_id") or "b")
    b_owner = dict(batch)
    b_owner["batch_id"] = f"{base_bid}_o"
    b_owner["messages"] = owner_msgs
    b_guest = dict(batch)
    b_guest["batch_id"] = f"{base_bid}_g"
    b_guest["messages"] = guest_msgs
    return [b_owner, b_guest]


def _enqueue_items_unlocked(queue_dir, items, incoming, now, max_retries, owner_id=None):
    existing_eids = _done_event_ids(queue_dir)
    for b in items:
        existing_eids |= _batch_event_ids(b)
    eff_owner = owner_id if owner_id is not None else _configured_owner()
    expanded = []
    for b in incoming:
        if not isinstance(b, dict):
            continue
        expanded.extend(_split_mixed_group_batch(b, eff_owner))
    added = []
    for b in expanded:
        if not isinstance(b, dict):
            continue
        for key in ("messages", "callbacks"):
            rows = b.get(key)
            rows = [r for r in rows if isinstance(r, dict)] if isinstance(rows, list) else []
            b[key] = [r for r in rows if not r.get("event_id") or str(r["event_id"]) not in existing_eids]
        if (b.get("messages") or b.get("callbacks")) and len(items) >= MAX_PENDING_BATCHES:
            raise QueueCorrupt("pending queue is full")
        if not b.get("messages") and not b.get("callbacks"):
            continue
        b["messages"] = b["messages"][:MAX_MESSAGES_PER_BATCH]
        b["messages"].sort(key=lambda m: (
            0 if isinstance(m.get("message_id"), int) and not isinstance(m.get("message_id"), bool) else 1,
            m.get("message_id") if isinstance(m.get("message_id"), int) and not isinstance(m.get("message_id"), bool) else 0,
        ))
        b["callbacks"] = b["callbacks"][:MAX_MESSAGES_PER_BATCH]
        b_eids = _batch_event_ids(b)
        b["status"] = "PENDING"
        b.setdefault("received_at", now)
        b.setdefault("landed_at", now)
        if not isinstance(b.get("landed_ts"), (int, float)) or isinstance(b.get("landed_ts"), bool):
            b["landed_ts"] = round(time.time(), 3)
        b["woken_at"] = None
        b["retry_count"] = min(max(_safe_int(b.get("retry_count")), 0), 10)
        b["max_retries"] = min(max(_safe_int(b.get("max_retries"), max_retries), 0), 10)
        b.setdefault("next_retry_at", None)
        items.append(b)
        existing_eids |= b_eids
        added.append(b)
    return added


def _read_stdin_json():
    raw = sys.stdin.read(MAX_STDIN_BYTES + 1)
    if len(raw) > MAX_STDIN_BYTES:
        raise QueueCorrupt("stdin payload exceeds 2 MiB limit")
    raw = raw.strip()
    return json.loads(raw) if raw else []


def cmd_enqueue(queue_dir, now, max_retries):
    incoming = _read_stdin_json()
    if not incoming:
        print("[]")
        return 0
    if isinstance(incoming, dict):
        incoming = [incoming]
    pending_path = os.path.join(queue_dir, "pending.json")
    with queue_lock(queue_dir):
        items = _load_pending(pending_path)
        added = _enqueue_items_unlocked(queue_dir, items, incoming, now, max_retries)
        _atomic_write_json(pending_path, items)
    print(json.dumps(added, ensure_ascii=False))
    return 0


def _is_timeout_poison(batch):
    """True when a batch previously timed out while PROCESSING."""
    return str(batch.get("last_error") or "").startswith("processing_timeout_after_")


def _batch_had_ack(queue_dir, batch):
    """Return True if acks.json recorded a reaction/typing ack for this batch."""
    acks_path = os.path.join(queue_dir, "acks.json")
    try:
        with open(acks_path, encoding="utf-8") as fh:
            acks = json.load(fh)
        if not isinstance(acks, dict):
            return False
    except (OSError, ValueError):
        return False
    cid = batch.get("chat_id")
    for m in batch.get("messages") or []:
        mid = m.get("message_id")
        if mid is not None and f"m:{cid}:{mid}" in acks:
            return True
    for c in batch.get("callbacks") or []:
        cbid = c.get("callback_id")
        if cbid and f"cb:{cbid}" in acks:
            return True
    return False


def _stall_record(queue_dir, batch, started, now, reclaim_secs, dead_lettered):
    """Metadata-only stall audit entry (strictly no message text)."""
    mids = [m.get("message_id") for m in (batch.get("messages") or [])
            if isinstance(m.get("message_id"), int) and not isinstance(m.get("message_id"), bool)]
    kinds = sorted({str(m.get("media_kind") or "text") for m in (batch.get("messages") or [])})
    if batch.get("callbacks"):
        kinds.append("callback")
    elapsed = max(0, now - started)
    return {
        "batch_id": batch.get("batch_id"),
        "chat_id": batch.get("chat_id"),
        "message_ids": mids[:20],
        "media_kinds": kinds[:10],
        "landed_at": batch.get("landed_at"),
        "woken_at": started,
        "reclaimed_at": now,
        "elapsed_s": elapsed,
        "reclaim_secs": reclaim_secs,
        "suspected_vm_sleep": elapsed >= reclaim_secs * 3,
        "retry_count": batch.get("retry_count"),
        "timeout_count": batch.get("timeout_count"),
        "lease_epoch": _safe_int(batch.get("lease_epoch")),
        "had_ack": _batch_had_ack(queue_dir, batch),
        "dead_lettered": bool(dead_lettered),
        "last_error": batch.get("last_error"),
    }


def _reclaim_and_promote_unlocked(items, now, reclaim_secs, dead_letter_path, diag=None):
    kept = []
    dead = []
    timed_out = []
    stalls = []
    queue_dir = os.path.dirname(dead_letter_path)
    stalls_path = os.path.join(queue_dir, "stalls.jsonl")
    for b in items:
        st = _normalize_status(b.get("status"))
        woken_at = b.get("woken_at")
        retries = min(max(_safe_int(b.get("retry_count")), 0), 10)
        max_r = min(max(_safe_int(b.get("max_retries"), 3), 0), 10)

        if st == "PROCESSING":
            started = woken_at if isinstance(woken_at, (int, float)) and not isinstance(woken_at, bool) else None
            if started is None:
                started = b.get("landed_at") or b.get("received_at") or 0
            started = _safe_int(started)
            if (now - started) >= reclaim_secs or started > now + 300:
                retries += 1
                b["retry_count"] = retries
                b["timeout_count"] = _safe_int(b.get("timeout_count")) + 1
                b["last_error"] = f"processing_timeout_after_{reclaim_secs}s"
                b["woken_at"] = None
                timed_out.append(str(b.get("batch_id")))
                # Interactive timeout poison guard: dead-letter after at most
                # 2 timeout attempts instead of stalling the chat for 4x600s+.
                max_timeout_r = min(max_r, 2)
                is_dead = retries >= max_timeout_r or retries > max_r
                stalls.append(_stall_record(queue_dir, b, started, now, reclaim_secs, is_dead))
                if is_dead:
                    b["status"] = "DEAD_LETTER"
                    b["dead_at"] = now
                    dead.append(b)
                    continue
                backoff = min(15 * (2 ** (retries - 1)), 120)
                b["status"] = "RETRY"
                b["next_retry_at"] = now + backoff
                st = "RETRY"

        if st == "RETRY":
            due = b.get("next_retry_at")
            if due is None or now >= due:
                b["status"] = "PENDING"
                b["next_retry_at"] = None

        kept.append(b)

    if stalls:
        _append_jsonl_fsync(stalls_path, stalls, cap=STALL_HISTORY_CAP)
    if dead:
        _append_jsonl_fsync(dead_letter_path, dead, cap=DEAD_LETTER_CAP)
    if diag is not None:
        if timed_out:
            diag["reclaimed_timeouts"] = timed_out
        if dead:
            diag["dead_lettered"] = len(dead)
    elif timed_out:
        print(json.dumps({"reclaimed_timeouts": timed_out, "dead_lettered": len(dead)}), file=sys.stderr)
    return kept, dead


def _configured_owner():
    cfg_path = os.path.expanduser("~/workspace/telegram-bridge/config.json")
    try:
        with open(cfg_path, encoding="utf-8") as fh:
            cfg = json.load(fh)
        oid = (cfg.get("security") or {}).get("owner_id")
    except (OSError, ValueError, AttributeError):
        return None
    return oid if isinstance(oid, int) and not isinstance(oid, bool) and oid > 0 else None


def _filter_owner_batches(items, owner_id, base_dir=None):
    """Keep owner DM items and installed group text-chat items; drop all else."""
    if owner_id is None:
        return [], items
    kept, dropped = [], []
    for b in items:
        msgs = []
        for m in b.get("messages") or []:
            cid = m.get("chat_id")
            fid = m.get("from_id")
            ctype = m.get("chat_type")
            if (
                cid == owner_id and fid == owner_id
                and ctype in (None, "private")
                and not m.get("from_is_bot") and not m.get("is_edited")
                and not m.get("callback_id") and m.get("message_thread_id") is None
            ):
                msgs.append(m)
            elif (
                base_dir is not None
                and _groups.is_installed_group(base_dir, cid)
                and ctype in ("group", "supergroup")
                and isinstance(fid, int) and not isinstance(fid, bool) and fid > 0
                and fid not in _groups.IGNORED_SENDER_UIDS
                and not _groups.is_user_blocked(base_dir, cid, fid, m.get("from_username"))
                and m.get("sender_chat_id") is None
                and not m.get("from_is_bot") and not m.get("is_edited")
                and not m.get("callback_id")
                and (m.get("media_kind") or "text") == "text"
            ):
                msgs.append(m)
        # Callbacks are strictly owner DM only.
        cbs = [c for c in b.get("callbacks") or []
               if c.get("chat_id") == owner_id and c.get("from_id") == owner_id
               and c.get("chat_type") == "private"
               and not c.get("from_is_bot") and c.get("callback_action")
               and c.get("message_thread_id") is None]
        if msgs or cbs:
            b = dict(b); b["messages"] = msgs; b["callbacks"] = cbs
            kept.append(b)
        else:
            dropped.append(b)
    return kept, dropped


def cmd_reclaim_and_list(queue_dir, now, reclaim_secs, owner_id=None, limit=20):
    pending_path = os.path.join(queue_dir, "pending.json")
    dl_path = os.path.join(queue_dir, "dead_letter.jsonl")
    base_dir = os.path.dirname(os.path.abspath(queue_dir))
    with queue_lock(queue_dir):
        items = _load_pending(pending_path)
        before = _snapshot(items)
        diag = {}
        kept, dead = _reclaim_and_promote_unlocked(items, now, reclaim_secs, dl_path, diag=diag)
        owner = owner_id if owner_id is not None else _configured_owner()
        kept, dropped = _filter_owner_batches(kept, owner, base_dir=base_dir)
        if dropped:
            _append_jsonl_fsync(dl_path, dropped, cap=DEAD_LETTER_CAP)
            diag["quarantined_non_owner"] = len(dropped)
        if diag:
            print(json.dumps(diag), file=sys.stderr)
        _write_if_changed(pending_path, kept, before)
        ready = [b for b in kept if b.get("status") == "PENDING"][:limit]
    print(json.dumps(ready, ensure_ascii=False))
    return 0


def _write_if_changed(path, items, before):
    """Atomic write only when serialized content actually changed."""
    after = json.dumps(items, ensure_ascii=False, sort_keys=True)
    if after != before:
        _atomic_write_json(path, items)
        return True
    return False


def _snapshot(items):
    return json.dumps(items, ensure_ascii=False, sort_keys=True)


def _album_incomplete(batch, now):
    """True while a split album may still be landing (debounce ~4s)."""
    landed = batch.get("landed_ts") or batch.get("landed_at")
    if not isinstance(landed, (int, float)) or isinstance(landed, bool) or now - landed >= 4:
        return False
    groups = {}
    for m in batch.get("messages") or []:
        gid = m.get("media_group_id") or ""
        if gid and m.get("is_album"):
            groups.setdefault(gid, []).append(m)
    for msgs in groups.values():
        size = msgs[0].get("album_size")
        if isinstance(size, int) and not isinstance(size, bool) and size > len(msgs):
            return True
    return False


def _text_burst_debouncing(kept_pending, now, debounce_secs):
    """Hold plain-text and voice bursts briefly so rapid back-to-back sends coalesce.

    Coalescing rapid voice notes (like text) keeps them in one ordered wake with
    pending_message_ids + reply_mode_hint=multi so replies never get mixed up.
    Bypasses debounce immediately for callbacks, albums, other media, commands,
    or once the oldest pending batch has waited >= 2 * debounce_secs.
    """
    if not debounce_secs or debounce_secs <= 0 or not kept_pending:
        return False
    pending = [b for b in kept_pending if b.get("status") == "PENDING"]
    if not pending:
        return False
    landed_vals = []
    for b in pending:
        if b.get("callbacks"):
            return False
        msgs = b.get("messages") or []
        if not msgs:
            return False
        for m in msgs:
            kind = m.get("media_kind") or "text"
            if kind not in ("text", "voice") or m.get("is_album"):
                return False
            if kind == "text" and (m.get("text") or "").strip().startswith("/"):
                return False
        ts_float = b.get("landed_ts")
        ts_int = b.get("landed_at")
        # Match timestamp precision to `now`: integer `now` (from `date +%s`)
        # compares against integer `landed_at` so fractional `landed_ts` never
        # adds an extra poll cycle or negative age.
        if isinstance(now, int) and isinstance(ts_int, (int, float)) \
                and not isinstance(ts_int, bool):
            ts = float(ts_int)
        else:
            ts = ts_float if isinstance(ts_float, (int, float)) and not isinstance(ts_float, bool) else ts_int
        if isinstance(ts, (int, float)) and not isinstance(ts, bool):
            landed_vals.append(float(ts))
    if not landed_vals:
        return False
    oldest_age = now - min(landed_vals)
    newest_age = now - max(landed_vals)
    if oldest_age >= debounce_secs * 2:
        return False
    return newest_age < debounce_secs


def _claim_items_unlocked(items, now, reclaim_secs, owner_id, limit, dl_path, debounce_secs=0.0):
    diag = {}
    base_dir = os.path.dirname(os.path.dirname(os.path.abspath(dl_path)))
    kept, dead = _reclaim_and_promote_unlocked(items, now, reclaim_secs, dl_path, diag=diag)
    owner = owner_id if owner_id is not None else _configured_owner()
    kept, dropped = _filter_owner_batches(kept, owner, base_dir=base_dir)
    if dropped:
        _append_jsonl_fsync(dl_path, dropped, cap=DEAD_LETTER_CAP)
        diag["quarantined_non_owner"] = len(dropped)
    if diag:
        print(json.dumps(diag), file=sys.stderr)
    # Per-chat ordering AND strict DM/group context isolation: never claim
    # batches from two different chat_ids in the same wake payload, and
    # prioritize owner DM so group chatter can never starve the owner.
    busy_chats = {b.get("chat_id") for b in kept
                  if b.get("status") == "PROCESSING"}
    claimed = []
    blocked_chats = set(busy_chats)
    if debounce_secs and debounce_secs > 0:
        by_chat = {}
        for b in kept:
            if b.get("status") == "PENDING" and not _is_timeout_poison(b):
                by_chat.setdefault(b.get("chat_id"), []).append(b)
        for chat, cbatches in by_chat.items():
            if _text_burst_debouncing(cbatches, now, debounce_secs):
                blocked_chats.add(chat)
    # Ensure no already-queued mixed group batch ever reaches claim together.
    split_kept = []
    for b in kept:
        if b.get("status") == "PENDING":
            split_kept.extend(_split_mixed_group_batch(b, owner))
        else:
            split_kept.append(b)
    kept = split_kept
    poison_ready = []
    ready_healthy = []
    for b in kept:
        chat = b.get("chat_id")
        if b.get("status") == "RETRY":
            # Do not let a timed-out poison batch block newer interactive
            # messages in the same chat during its cooldown backoff.
            if not _is_timeout_poison(b):
                blocked_chats.add(chat)
            continue
        if b.get("status") != "PENDING" or chat in blocked_chats:
            continue
        if _is_timeout_poison(b):
            poison_ready.append(b)
            continue
        if _album_incomplete(b, now):
            blocked_chats.add(chat)
            continue
        ready_healthy.append(b)
    # Pick a single target chat scope (owner DM preferred over groups).
    target_chat = None
    target_is_owner_group = None
    if ready_healthy:
        if any(b.get("chat_id") == owner for b in ready_healthy):
            target_chat = owner
        else:
            def _chat_age_key(b):
                return (b.get("landed_ts") or b.get("landed_at") or 0, b.get("chat_id") or 0)
            target_chat = min(ready_healthy, key=_chat_age_key).get("chat_id")
            if _groups.is_group_chat_id(target_chat):
                same_chat = [b for b in ready_healthy if b.get("chat_id") == target_chat]
                # Never mix owner-only and non-owner batches in the same group wake.
                target_is_owner_group = any(_is_owner_group_batch(b, owner) for b in same_chat)
    for b in ready_healthy:
        if b.get("chat_id") != target_chat:
            continue
        if target_is_owner_group is not None and _is_owner_group_batch(b, owner) != target_is_owner_group:
            continue
        if len(claimed) >= limit:
            continue
        b["status"] = "PROCESSING"
        b["woken_at"] = now
        b["woken_ts"] = round(time.time(), 3)
        b["lease_epoch"] = _safe_int(b.get("lease_epoch")) + 1
        claimed.append(b)
    if not claimed and poison_ready:
        # Retry at most one isolated poison batch when no healthy batch is waiting
        # (preferring owner DM poison before group poison).
        poison_ready.sort(key=lambda b: (0 if b.get("chat_id") == owner else 1,
                                         b.get("landed_ts") or b.get("landed_at") or 0))
        p = poison_ready[0]
        p["status"] = "PROCESSING"
        p["woken_at"] = now
        p["woken_ts"] = round(time.time(), 3)
        p["lease_epoch"] = _safe_int(p.get("lease_epoch")) + 1
        claimed.append(p)
    if len(claimed) > 1:
        def _batch_sort_key(b):
            mids = [m.get("message_id") for m in (b.get("messages") or [])
                    if isinstance(m.get("message_id"), int) and not isinstance(m.get("message_id"), bool)]
            return (b.get("landed_ts") or b.get("landed_at") or 0, min(mids) if mids else 0)
        claimed.sort(key=_batch_sort_key)
    return kept, claimed


def cmd_claim_pending(queue_dir, now, reclaim_secs, owner_id=None, limit=20, debounce_secs=0.0):
    pending_path = os.path.join(queue_dir, "pending.json")
    dl_path = os.path.join(queue_dir, "dead_letter.jsonl")
    with queue_lock(queue_dir):
        items = _load_pending(pending_path)
        before = _snapshot(items)
        kept, claimed = _claim_items_unlocked(
            items, now, reclaim_secs, owner_id, limit, dl_path, debounce_secs=debounce_secs)
        _write_if_changed(pending_path, kept, before)
    print(json.dumps(claimed, ensure_ascii=False))
    return 0 if claimed else 1


def cmd_enqueue_and_claim(queue_dir, now, max_retries, reclaim_secs, owner_id=None, limit=20, debounce_secs=0.0):
    """Atomic enqueue + reclaim + claim under ONE queue lock and ONE fsync."""
    incoming = _read_stdin_json()
    if isinstance(incoming, dict):
        incoming = [incoming]
    pending_path = os.path.join(queue_dir, "pending.json")
    dl_path = os.path.join(queue_dir, "dead_letter.jsonl")
    with queue_lock(queue_dir):
        items = _load_pending(pending_path)
        before = _snapshot(items)
        _enqueue_items_unlocked(queue_dir, items, incoming, now, max_retries, owner_id=owner_id)
        kept, claimed = _claim_items_unlocked(
            items, now, reclaim_secs, owner_id, limit, dl_path, debounce_secs=debounce_secs)
        _write_if_changed(pending_path, kept, before)
    print(json.dumps(claimed, ensure_ascii=False))
    return 0 if claimed else 1


def cmd_mark_processing(queue_dir, batch_ids, now):
    pending_path = os.path.join(queue_dir, "pending.json")
    id_set = set(batch_ids)
    matched = 0
    with queue_lock(queue_dir):
        items = _load_pending(pending_path)
        for b in items:
            if b.get("batch_id") in id_set and b.get("status") == "PENDING":
                b["status"] = "PROCESSING"
                b["woken_at"] = now
                b["woken_ts"] = round(time.time(), 3)
                b["lease_epoch"] = _safe_int(b.get("lease_epoch")) + 1
                matched += 1
        _atomic_write_json(pending_path, items)
    return 0 if matched == len(id_set) else 1


def _lease_ok(batch, lease_epochs):
    if not lease_epochs:
        return True
    expected = lease_epochs.get(str(batch.get("batch_id")))
    if expected is None:
        return True
    return _safe_int(batch.get("lease_epoch")) == _safe_int(expected, -1)


def cmd_mark_done(queue_dir, batch_ids, now, lease_epochs=None):
    pending_path = os.path.join(queue_dir, "pending.json")
    done_path = os.path.join(queue_dir, "done.jsonl")
    id_set = set(batch_ids)
    with queue_lock(queue_dir):
        items = _load_pending(pending_path)
        kept = []
        finished = []
        for b in items:
            if b.get("batch_id") in id_set and _lease_ok(b, lease_epochs):
                entry = {
                    "batch_id": b.get("batch_id"),
                    "chat_id": b.get("chat_id"),
                    "message_thread_id": b.get("message_thread_id"),
                    "status": "DONE",
                    "done_at": now,
                    "event_ids": sorted(_batch_event_ids(b)),
                }
                landed = b.get("landed_at")
                woken = b.get("woken_at")
                if isinstance(landed, (int, float)) and not isinstance(landed, bool):
                    entry["landed_at"] = landed
                if isinstance(woken, (int, float)) and not isinstance(woken, bool):
                    entry["woken_at"] = woken
                    entry["elapsed_s"] = max(0, now - _safe_int(woken))
                if _safe_int(b.get("retry_count")) > 0:
                    entry["retry_count"] = _safe_int(b.get("retry_count"))
                if _safe_int(b.get("timeout_count")) > 0:
                    entry["timeout_count"] = _safe_int(b.get("timeout_count"))
                    if _normalize_status(b.get("status")) != "PROCESSING":
                        entry["recovered_before_retry"] = True
                finished.append(entry)
            else:
                kept.append(b)
        if finished:
            _append_jsonl_fsync(done_path, finished, cap=DONE_HISTORY_CAP)
        _atomic_write_json(pending_path, kept)
    return 0 if len(finished) == len(id_set) else 1


def cmd_mark_retry(queue_dir, batch_ids, now, reason, immediate,
                   lease_epochs=None):
    pending_path = os.path.join(queue_dir, "pending.json")
    dl_path = os.path.join(queue_dir, "dead_letter.jsonl")
    id_set = set(batch_ids)
    with queue_lock(queue_dir):
        items = _load_pending(pending_path)
        kept = []
        dead = []
        for b in items:
            if b.get("batch_id") in id_set and _lease_ok(b, lease_epochs):
                b["woken_at"] = None
                if reason:
                    b["last_error"] = reason
                if immediate:
                    releases = min(max(_safe_int(b.get("release_count")), 0), 100) + 1
                    b["release_count"] = releases
                    if releases > 10:
                        b["status"] = "DEAD_LETTER"
                        b["dead_at"] = now
                        dead.append(b)
                    else:
                        b["status"] = "PENDING"
                        b["next_retry_at"] = None
                        kept.append(b)
                else:
                    retries = min(max(_safe_int(b.get("retry_count")), 0), 10) + 1
                    max_r = min(max(_safe_int(b.get("max_retries"), 3), 0), 10)
                    b["retry_count"] = retries
                    if retries > max_r:
                        b["status"] = "DEAD_LETTER"
                        b["dead_at"] = now
                        dead.append(b)
                    else:
                        backoff = min(30 * (2 ** (retries - 1)), 300)
                        b["status"] = "RETRY"
                        b["next_retry_at"] = now + backoff
                        kept.append(b)
            else:
                kept.append(b)
        _atomic_write_json(pending_path, kept)
        if dead:
            _append_jsonl_fsync(dl_path, dead, cap=DEAD_LETTER_CAP)
    matched = sum(1 for b in kept + dead if b.get("batch_id") in id_set)
    return 0 if matched == len(id_set) else 1


def cmd_inspect(queue_dir, now=None):
    """Counts + oldest PROCESSING age + per-batch queue position.

    Position is 1-based among PENDING/RETRY batches for the same chat in
    landed order; PROCESSING batches report position 0 (being worked on).
    """
    now = now if now is not None else int(time.time())
    pending_path = os.path.join(queue_dir, "pending.json")
    dl_path = os.path.join(queue_dir, "dead_letter.jsonl")
    with queue_lock(queue_dir):
        items = _load_pending(pending_path)
        counts = {"PENDING": 0, "PROCESSING": 0, "RETRY": 0}
        oldest_processing_age = None
        positions = {}
        per_chat_waiting = {}
        for b in items:
            st = _normalize_status(b.get("status"))
            counts[st] = counts.get(st, 0) + 1
            if st == "PROCESSING":
                started = b.get("woken_ts") or b.get("woken_at") \
                    or b.get("landed_at") or now
                age = max(0, round(now - float(started), 1))
                if oldest_processing_age is None or age > oldest_processing_age:
                    oldest_processing_age = age
                positions[str(b.get("batch_id"))] = 0
            elif st in ("PENDING", "RETRY"):
                cid = b.get("chat_id")
                per_chat_waiting[cid] = per_chat_waiting.get(cid, 0) + 1
                positions[str(b.get("batch_id"))] = per_chat_waiting[cid]
        dl_count = 0
        if os.path.isfile(dl_path):
            with open(dl_path, encoding="utf-8") as fh:
                dl_count = sum(1 for ln in fh if ln.strip())
        stalls_path = os.path.join(queue_dir, "stalls.jsonl")
        stalls_24h = 0
        last_stall = None
        if os.path.isfile(stalls_path):
            try:
                cutoff = now - 86400
                with open(stalls_path, encoding="utf-8") as fh:
                    for ln in fh:
                        ln = ln.strip()
                        if not ln:
                            continue
                        try:
                            row = json.loads(ln)
                        except ValueError:
                            continue
                        if isinstance(row, dict):
                            last_stall = row
                            ts = row.get("reclaimed_at")
                            if isinstance(ts, (int, float)) and not isinstance(ts, bool) and ts >= cutoff:
                                stalls_24h += 1
            except OSError:
                pass
        counts["DEAD_LETTER"] = dl_count
        counts["oldest_processing_age_s"] = oldest_processing_age
        counts["stalls_24h"] = stalls_24h
        if last_stall is not None:
            counts["last_stall"] = last_stall
        counts["positions"] = positions
    print(json.dumps(counts, ensure_ascii=False))
    return 0


def cmd_archive_dead_letter(queue_dir, now):
    """Archive dead_letter.jsonl into dead_letter.archive.jsonl under lock."""
    dl_path = os.path.join(queue_dir, "dead_letter.jsonl")
    arch_path = os.path.join(queue_dir, "dead_letter.archive.jsonl")
    with queue_lock(queue_dir):
        if os.path.islink(dl_path) or os.path.islink(arch_path):
            print(json.dumps({"ok": False, "error": "symlink refused"}), file=sys.stderr)
            return 2
        if not os.path.isfile(dl_path):
            print(json.dumps({"ok": True, "archived": 0}))
            return 0
        records = []
        with open(dl_path, encoding="utf-8") as fh:
            for ln in fh:
                ln = ln.strip()
                if not ln:
                    continue
                try:
                    rec = json.loads(ln)
                except ValueError:
                    rec = {"raw": ln[:2000]}
                if isinstance(rec, dict):
                    rec.setdefault("archived_at", now)
                records.append(rec)
        if records:
            _append_jsonl_fsync(arch_path, records, cap=DEAD_LETTER_CAP * 5)
        fd, tmp = tempfile.mkstemp(dir=queue_dir, prefix=".dl-", suffix=".jsonl")
        try:
            os.close(fd)
            os.chmod(tmp, 0o600)
            os.replace(tmp, dl_path)
        except BaseException:
            try:
                os.unlink(tmp)
            except OSError:
                pass
            raise
    print(json.dumps({"ok": True, "archived": len(records), "archive": arch_path}))
    return 0


def main():
    ap = argparse.ArgumentParser(description="Durable queue state machine for telegram-muse-bridge")
    ap.add_argument("--queue-dir", default=os.environ.get("TELEGRAM_BRIDGE_QUEUE_DIR", DEFAULT_QUEUE_DIR))
    sub = ap.add_subparsers(dest="cmd", required=True)

    p_enq = sub.add_parser("enqueue")
    p_enq.add_argument("--now", type=int, default=None)
    p_enq.add_argument("--max-retries", type=int, default=3)

    p_rec = sub.add_parser("reclaim-and-list")
    p_rec.add_argument("--now", type=int, default=None)
    p_rec.add_argument("--reclaim-secs", type=int, default=300)
    p_rec.add_argument("--owner-id", type=int, default=None)
    p_rec.add_argument("--limit", type=int, default=20)

    p_clm = sub.add_parser("claim-pending")
    p_clm.add_argument("--now", type=int, default=None)
    p_clm.add_argument("--reclaim-secs", type=int, default=300)
    p_clm.add_argument("--owner-id", type=int, default=None)
    p_clm.add_argument("--limit", type=int, default=20)
    p_clm.add_argument("--debounce-secs", type=float, default=0.0)

    p_ec = sub.add_parser("enqueue-and-claim")
    p_ec.add_argument("--now", type=int, default=None)
    p_ec.add_argument("--max-retries", type=int, default=3)
    p_ec.add_argument("--reclaim-secs", type=int, default=300)
    p_ec.add_argument("--owner-id", type=int, default=None)
    p_ec.add_argument("--limit", type=int, default=20)
    p_ec.add_argument("--debounce-secs", type=float, default=0.0)

    p_proc = sub.add_parser("mark-processing")
    p_proc.add_argument("--now", type=int, default=None)
    p_proc.add_argument("batch_ids", nargs="+")

    p_done = sub.add_parser("mark-done")
    p_done.add_argument("--now", type=int, default=None)
    p_done.add_argument("--lease-epochs", default=None,
                        help="batch_id:epoch,... stale leases are rejected")
    p_done.add_argument("batch_ids", nargs="+")

    p_ret = sub.add_parser("mark-retry")
    p_ret.add_argument("--now", type=int, default=None)
    p_ret.add_argument("--reason", default="")
    p_ret.add_argument("--immediate", action="store_true")
    p_ret.add_argument("--lease-epochs", default=None)
    p_ret.add_argument("batch_ids", nargs="+")

    p_ins = sub.add_parser("inspect")
    p_ins.add_argument("--now", type=int, default=None)

    p_adl = sub.add_parser("archive-dead-letter")
    p_adl.add_argument("--now", type=int, default=None)

    args = ap.parse_args()
    now = getattr(args, "now", None)
    if now is None:
        now = int(time.time())

    try:
        return _dispatch(args, now)
    except QueueCorrupt as exc:
        print(json.dumps({"ok": False, "error": str(exc)}), file=sys.stderr)
        return 3


def _parse_lease_epochs(raw):
    out = {}
    for part in (raw or "").split(","):
        bid, sep, epoch = part.partition(":")
        if sep and bid.strip():
            try:
                out[bid.strip()] = int(epoch)
            except ValueError:
                pass
    return out or None


def _dispatch(args, now):
    if args.cmd == "enqueue":
        return cmd_enqueue(args.queue_dir, now, args.max_retries)
    if args.cmd == "reclaim-and-list":
        return cmd_reclaim_and_list(args.queue_dir, now, args.reclaim_secs, args.owner_id, max(1, min(args.limit, 50)))
    if args.cmd == "claim-pending":
        return cmd_claim_pending(args.queue_dir, now, args.reclaim_secs, args.owner_id, max(1, min(args.limit, 50)), debounce_secs=max(0.0, min(args.debounce_secs, 10.0)))
    if args.cmd == "enqueue-and-claim":
        return cmd_enqueue_and_claim(args.queue_dir, now, args.max_retries, args.reclaim_secs, args.owner_id, max(1, min(args.limit, 50)), debounce_secs=max(0.0, min(args.debounce_secs, 10.0)))
    if args.cmd == "mark-processing":
        return cmd_mark_processing(args.queue_dir, args.batch_ids, now)
    if args.cmd == "mark-done":
        return cmd_mark_done(args.queue_dir, args.batch_ids, now,
                             _parse_lease_epochs(args.lease_epochs))
    if args.cmd == "mark-retry":
        return cmd_mark_retry(args.queue_dir, args.batch_ids, now, args.reason,
                              args.immediate,
                              _parse_lease_epochs(args.lease_epochs))
    if args.cmd == "inspect":
        return cmd_inspect(args.queue_dir, now)
    if args.cmd == "archive-dead-letter":
        return cmd_archive_dead_letter(args.queue_dir, now)
    return 2


if __name__ == "__main__":
    sys.exit(main())
