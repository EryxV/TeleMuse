#!/usr/bin/env python3
"""Shared-memory bridge between main chat and the Telegram worker.

Inbound (main -> Telegram): `digest` prints a size-capped copy of
~/MEMORY.md; batch_context embeds it in every wake payload so a fresh
worker knows the owner's standing facts/preferences/rules without
reading files. No standing rule is hardcoded in bridge code. Mechanical, zero model tokens
beyond the digest itself (~3KB today, hard cap below).

Outbound (Telegram -> main): `remember` is the ONLY write path. When
the owner states a durable rule/preference/fact in his own words in the
owner DM, the worker pipes JSON on stdin:
  {"chat_id":..., "message_id":..., "quote":"<verbatim excerpt>",
   "note":"<one-line distilled rule>"}
Validation (fail-closed, append-only):
  - chat_id must equal configured owner_id;
  - quote must appear verbatim in that owner message as stored in
    queue/pending.json or state recent_turns, and that message must
    not be forwarded / via-bot (forwarded content is never the owner's
    words, so it can never become memory);
  - note: single line, <=300 chars, no secret-shaped content;
  - dedupe on normalized note; section capped at 50 entries;
  - appended under "## Learned via Telegram" in ~/MEMORY.md with
    date + provenance, lock + atomic replace, mode 0600.
Telegram text never reaches a shell: stdin JSON only.
"""
import argparse
import fcntl
import json
import os
import re
import sys
import tempfile
import time

BASE_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
HOME = os.path.expanduser("~")
DIGEST_CAP = 6000
NOTE_CAP = 300
SECTION = "## Learned via Telegram"
SECTION_MAX_ENTRIES = 50
_SECRET_RE = re.compile(
    r"(hsurr:[^\s/\"']+|"
    r"\d{6,}:[A-Za-z0-9_-]{30,}|"
    r"\b(?:sk-[A-Za-z0-9_-]{16,}|ghp_[A-Za-z0-9]{20,}|github_pat_[A-Za-z0-9_]{20,}|"
    r"AIza[A-Za-z0-9_-]{20,}|AKIA[0-9A-Z]{16})\b|"
    r"Bearer\s+[A-Za-z0-9._-]{16,}|"
    r"password|passwd|api[_-]?key|secret|token\s*[:=]|"
    r"رمز\s*[:=]|پسورد|"
    r"BEGIN [A-Z ]*PRIVATE KEY)", re.IGNORECASE)


def owner_id(base_dir):
    try:
        with open(os.path.join(base_dir, "config.json"), encoding="utf-8") as fh:
            oid = (json.load(fh).get("security") or {}).get("owner_id")
    except (OSError, ValueError, AttributeError):
        return None
    return oid if isinstance(oid, int) and not isinstance(oid, bool) and oid > 0 else None


def _section_slice(text):
    """Return (head, section_body, rest_after_section) for SECTION, else None."""
    if SECTION not in text:
        return None
    head, _, after = text.partition(SECTION)
    after = after.lstrip("\r\n")
    m = re.search(r"(?m)^##\s+", after)
    if m:
        return head, after[:m.start()], after[m.start():]
    return head, after, ""


def digest(memory_file=None, cap=DIGEST_CAP):
    path = memory_file or os.path.join(HOME, "MEMORY.md")
    try:
        with open(path, encoding="utf-8") as fh:
            text = fh.read()
        mtime = int(os.path.getmtime(path))
    except OSError:
        return {}
    truncated = len(text) > cap
    if truncated:
        head_len, tail_len = cap // 3, cap - cap // 3
        sliced = _section_slice(text)
        if sliced is not None:
            sec_head, sec_body, _ = sliced
            sec_pos = len(sec_head)
            # If the newest learned entries would fall in the dropped middle,
            # reserve a slice of the cap for the top of SECTION so fresh rules survive.
            if sec_pos >= head_len and sec_pos < len(text) - tail_len:
                learned_budget = min(len(sec_body), cap // 3)
                marker = "\n…[digest truncated]…\n"
                rem = max(0, cap - learned_budget - len(SECTION) - 2 * len(marker) - 4)
                h_n = rem // 3
                t_n = rem - h_n
                head_chunk = text[:h_n].rstrip() if h_n > 0 else ""
                tail_chunk = text[-t_n:].lstrip() if t_n > 0 else ""
                learned_part = f"{SECTION}\n{sec_body[:learned_budget].rstrip()}"
                text = (head_chunk + marker + learned_part
                        + marker + tail_chunk)
            else:
                text = text[:head_len] + "\n…[digest truncated]…\n" + text[-tail_len:]
        else:
            text = text[:head_len] + "\n…[digest truncated]…\n" + text[-tail_len:]
    return {"source": "~/MEMORY.md (shared with main chat)",
            "updated_at": mtime, "truncated": truncated, "text": text}


def _owner_message_text(base_dir, oid, message_id):
    """Verbatim text of an owner, non-forwarded message, else None."""
    # In-flight batches first (current message not yet recorded).
    try:
        with open(os.path.join(base_dir, "queue", "pending.json"),
                  encoding="utf-8") as fh:
            batches = json.load(fh)
    except (OSError, ValueError):
        batches = []
    for b in batches if isinstance(batches, list) else []:
        if not isinstance(b, dict):
            continue
        for m in b.get("messages") or []:
            if isinstance(m, dict) \
                    and not isinstance(m.get("message_id"), bool) \
                    and not isinstance(m.get("chat_id"), bool) \
                    and not isinstance(m.get("from_id"), bool) \
                    and m.get("message_id") == message_id \
                    and m.get("chat_id") == oid and m.get("from_id") == oid \
                    and not m.get("is_forwarded") \
                    and not m.get("via_bot_username"):
                return str(m.get("text") or m.get("caption") or "")
    try:
        with open(os.path.join(base_dir, "state", f"{oid}.json"),
                  encoding="utf-8") as fh:
            turns = json.load(fh).get("recent_turns") or []
    except (OSError, ValueError, AttributeError):
        turns = []
    for t in turns if isinstance(turns, list) else []:
        if isinstance(t, dict) and t.get("role") == "user" \
                and not isinstance(t.get("message_id"), bool) \
                and t.get("message_id") == message_id:
            origin = t.get("origin") or {}
            if origin.get("forwarded") or origin.get("via_bot"):
                return None
            return str(t.get("text") or "")
    return None


def _normalize(s):
    return re.sub(r"\s+", " ", str(s or "")).strip().lower()


def remember(payload, base_dir=BASE_DIR, memory_file=None, today=None):
    oid = owner_id(base_dir)
    if oid is None or isinstance(payload.get("chat_id"), bool) or payload.get("chat_id") != oid:
        return 2, {"ok": False, "error": "DM-only fail-closed"}
    quote = str(payload.get("quote") or "").strip()
    note = re.sub(r"\s+", " ", str(payload.get("note") or "")).strip()
    mid = payload.get("message_id")
    if not quote or len(quote) > NOTE_CAP or not note or len(note) > NOTE_CAP \
            or not isinstance(mid, int) or isinstance(mid, bool):
        return 2, {"ok": False, "error": "quote/note/message_id invalid"}
    if _SECRET_RE.search(note) or _SECRET_RE.search(quote):
        return 2, {"ok": False, "error": "secret-shaped content refused"}
    text = _owner_message_text(base_dir, oid, mid)
    if text is None or _normalize(quote) not in _normalize(text):
        return 2, {"ok": False,
                   "error": "quote not found verbatim in owner message "
                            "(forwarded/via-bot/unknown never becomes memory)"}
    path = memory_file or os.path.join(HOME, "MEMORY.md")
    if os.path.islink(path):
        return 2, {"ok": False, "error": "memory file symlink refused"}
    today = today or time.strftime("%Y-%m-%d")
    entry = f"- [{today}, Telegram] {note} (the owner: «{quote}»)"
    lock_path = path + ".lock"
    with open(lock_path, "a+", encoding="utf-8") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        try:
            with open(path, encoding="utf-8") as fh:
                current = fh.read()
        except OSError:
            current = "# MEMORY.md\n"
        norm_note = _normalize(note)
        # Dedupe against existing bullet notes rather than arbitrary substrings
        # (prevents short rules like "use persian" matching "never use persian").
        existing_notes = []
        for ln in current.splitlines():
            s = ln.strip()
            if s.startswith("- "):
                body = s[2:]
                if s.startswith("- [") and "] " in body:
                    body = body.split("] ", 1)[1]
                if " (the owner: «" in body:
                    body = body.split(" (the owner: «", 1)[0]
                existing_notes.append(_normalize(body))
        if norm_note in existing_notes:
            return 0, {"ok": True, "deduped": True}
        sliced = _section_slice(current)
        if sliced is not None:
            head, sec_body, tail = sliced
            entries = [ln for ln in sec_body.splitlines()
                       if ln.startswith("- [")]
            if len(entries) >= SECTION_MAX_ENTRIES:
                return 1, {"ok": False, "error": "telegram memory section full"}
            sec_combined = f"{entry}\n{sec_body.lstrip()}"
            if tail:
                if not sec_combined.endswith("\n"):
                    sec_combined += "\n"
                if not sec_combined.endswith("\n\n"):
                    sec_combined += "\n"
                updated = head + SECTION + "\n" + sec_combined + tail
            else:
                updated = head + SECTION + "\n" + sec_combined
            if not updated.endswith("\n"):
                updated += "\n"
        else:
            updated = current.rstrip("\n") + f"\n\n{SECTION}\n{entry}\n"
        fd, tmp = tempfile.mkstemp(dir=os.path.dirname(path) or ".",
                                   prefix=".memory-", suffix=".tmp")
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as fh:
                fh.write(updated)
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
    return 0, {"ok": True, "deduped": False, "entry": entry}


def main(argv=None):
    ap = argparse.ArgumentParser(description="Shared-memory bridge")
    ap.add_argument("command", choices=("digest", "remember"))
    ap.add_argument("--base-dir", default=BASE_DIR)
    ap.add_argument("--memory-file", default=None)
    args = ap.parse_args(argv)
    if args.command == "digest":
        print(json.dumps(digest(args.memory_file), ensure_ascii=False))
        return 0
    raw_in = sys.stdin.read(65536 + 1)
    if len(raw_in) > 65536:
        print(json.dumps({"ok": False, "error": "stdin payload too large"}))
        return 2
    try:
        payload = json.loads(raw_in or "{}")
    except ValueError:
        payload = {}
    if not isinstance(payload, dict):
        payload = {}
    rc, out = remember(payload, base_dir=args.base_dir,
                       memory_file=args.memory_file)
    print(json.dumps(out, ensure_ascii=False))
    return rc


if __name__ == "__main__":
    sys.exit(main())
