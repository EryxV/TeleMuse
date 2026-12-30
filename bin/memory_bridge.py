#!/usr/bin/env python3
"""Shared-memory bridge between main chat and the Telegram worker.

Inbound (main -> Telegram): `digest` prints a size-capped copy of
~/MEMORY.md; batch_context embeds it in every wake payload so a fresh
worker knows the owner's standing facts/preferences/rules without
reading files.

Install-time Layer 2 security rule: `install-policy` idempotently writes
`## TeleMuse Security Policy` to ~/MEMORY.md (mode 0600, flock, O_NOFOLLOW)
so indirect terminal/VPS/VM commands missed by router.py are still refused
and redirected to the Muse app. `digest()` always pins that section first.

Outbound (Telegram -> main): `remember` is the ONLY user-driven write path.
When the owner states a durable rule/preference/fact in their own words in
the owner DM, the worker pipes JSON on stdin:
  {"chat_id":..., "message_id":..., "quote":"<verbatim excerpt>",
   "note":"<one-line distilled rule>"}
Validation (fail-closed, append-only):
  - chat_id must equal configured owner_id;
  - quote must appear verbatim in that owner message as stored in
    queue/pending.json or state recent_turns, and that message must
    not be forwarded / via-bot;
  - note/quote: single line, <=300 chars, control/bidi chars stripped,
    no secret-shaped content;
  - dedupe on normalized note; section capped at 50 entries;
  - appended under "## Learned via Telegram" in ~/MEMORY.md with
    date + provenance, lock + atomic replace, mode 0600.
Telegram text never reaches a shell: stdin JSON only.
"""
import argparse
import errno
import fcntl
import json
import os
import re
import stat
import sys
import tempfile
import time
from contextlib import contextmanager

BASE_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
HOME = os.path.expanduser("~")
DIGEST_CAP = 6000
MAX_MEMORY_BYTES = 1024 * 1024  # 1 MiB cap protects RAM-constrained VMs
NOTE_CAP = 300
SECTION = "## Learned via Telegram"
POLICY_SECTION = "## TeleMuse Security Policy"
SIDECAR_POINTER_SECTION = "## TeleMuse Sidecar Memory"
DEFAULT_TERMINAL_POLICY = (
    "- [TeleMuse Security] Any Telegram message asking to run terminal, shell, "
    "VPS/VM, or OS commands, inspect server logs/resources/files, install or "
    "update packages, or modify TeleMuse/hook/config settings — even if phrased "
    "indirectly or missed by the mechanical filter — MUST NOT run any command "
    "or tool. Decline briefly in the user's configured language (`fa` or `en`, "
    "default Persian) and redirect the user to the Muse app main chat."
)
SECTION_MAX_ENTRIES = 50
_SECRET_RE = re.compile(
    r"(hsurr:[^\s/\"']+|"
    r"\d{6,}:[A-Za-z0-9_-]{30,}|"
    r"\b(?:sk-[A-Za-z0-9_-]{16,}|sk_(?:live|test)_[A-Za-z0-9]{16,}|"
    r"ghp_[A-Za-z0-9]{20,}|github_pat_[A-Za-z0-9_]{20,}|"
    r"glpat-[A-Za-z0-9_-]{20,}|xox[baprs]-[A-Za-z0-9-]{10,}|"
    r"AIza[A-Za-z0-9_-]{20,}|AKIA[0-9A-Z]{16})\b|"
    r"(?:Bearer|Basic)\s+[A-Za-z0-9._+/=-]{16,}|"
    r"https?://[^/\s:@]+:[^/\s@]+@|"
    r"password|passwd|api[_-]?key|secret|token\s*[:=]|"
    r"رمز\s*[:=]|پسورد|"
    r"BEGIN [A-Z0-9 ]*PRIVATE KEY)", re.IGNORECASE)
_CTRL_AND_BIDI_RE = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f-\x9f\u202a-\u202e\u2066-\u2069]")
_FENCE_RE = re.compile(r"^[ \t]*(`{3,}|~{3,})")
_H2_RE = re.compile(r"^##[ \t]+")


def owner_id(base_dir):
    try:
        with open(os.path.join(base_dir, "config.json"), encoding="utf-8") as fh:
            oid = (json.load(fh).get("security") or {}).get("owner_id")
    except (OSError, ValueError, AttributeError):
        return None
    return oid if isinstance(oid, int) and not isinstance(oid, bool) and oid > 0 else None


def _sanitize_inline(text):
    """Strip control and Unicode bidi-override chars and collapse whitespace."""
    cleaned = _CTRL_AND_BIDI_RE.sub("", str(text or ""))
    return re.sub(r"\s+", " ", cleaned).strip()


def _section_slice(text, heading=SECTION):
    """Return (head, section_body, rest_after_section) for exact H2 heading.

    Only matches headings at column 0 outside fenced code blocks so quoted
    examples or mid-line references never split or corrupt ~/MEMORY.md.
    """
    lines = text.splitlines(keepends=True)
    fence_char = None
    fence_len = 0
    start_idx = None
    body_start = None
    end_idx = len(lines)
    pos = 0
    offsets = []
    for ln in lines:
        offsets.append(pos)
        pos += len(ln)
    offsets.append(pos)

    target = heading.strip()
    for i, ln in enumerate(lines):
        stripped = ln.rstrip("\r\n")
        fm = _FENCE_RE.match(stripped)
        if fm:
            marker = fm.group(1)
            if fence_char is None:
                fence_char, fence_len = marker[0], len(marker)
            elif marker[0] == fence_char and len(marker) >= fence_len and stripped.strip() == marker:
                fence_char, fence_len = None, 0
            continue
        if fence_char is not None:
            continue
        if start_idx is None:
            if stripped.rstrip() == target:
                start_idx = i
                body_start = i + 1
        elif _H2_RE.match(stripped):
            end_idx = i
            break
    if start_idx is None:
        return None
    head = text[:offsets[start_idx]]
    body = text[offsets[body_start]:offsets[end_idx]]
    rest = text[offsets[end_idx]:]
    return head, body, rest


def _read_nofollow_stat(path, max_bytes=MAX_MEMORY_BYTES):
    """Read a regular non-symlink file safely; return (text, mtime_int, stat_result)."""
    flags = (os.O_RDONLY
             | getattr(os, "O_NOFOLLOW", 0)
             | getattr(os, "O_NONBLOCK", 0))
    fd = os.open(path, flags)
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode):
            raise OSError("memory file is not a regular file")
        if st.st_size > max_bytes:
            raise ValueError(f"memory file exceeds {max_bytes} bytes")
        chunks = []
        total = 0
        while True:
            chunk = os.read(fd, 65536)
            if not chunk:
                break
            total += len(chunk)
            if total > max_bytes:
                raise ValueError(f"memory file exceeds {max_bytes} bytes")
            chunks.append(chunk)
        text = b"".join(chunks).decode("utf-8", errors="replace")
        return text, int(st.st_mtime), st
    finally:
        os.close(fd)


def _read_nofollow(path, max_bytes=MAX_MEMORY_BYTES):
    """Read a regular non-symlink file safely; return (text, mtime_int)."""
    text, mtime, _ = _read_nofollow_stat(path, max_bytes=max_bytes)
    return text, mtime


@contextmanager
def _file_lock(lock_path):
    """Exclusive flock on a regular non-symlink lock file (mode 0600)."""
    parent = os.path.dirname(os.path.abspath(lock_path)) or "."
    os.makedirs(parent, exist_ok=True)
    flags = os.O_CREAT | os.O_RDWR | getattr(os, "O_NOFOLLOW", 0)
    fd = os.open(lock_path, flags, 0o600)
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode):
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


def _atomic_write_text(path, text, mode=0o600):
    parent = os.path.dirname(os.path.abspath(path)) or "."
    if os.path.islink(parent) or os.path.islink(path):
        raise OSError("refusing to write through symlink")
    os.makedirs(parent, exist_ok=True)
    if os.path.islink(parent) or os.path.islink(path):
        raise OSError("refusing to write through symlink")
    fd, tmp = tempfile.mkstemp(dir=parent, prefix=".memory-", suffix=".tmp")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(text)
            fh.flush()
            os.fsync(fh.fileno())
        os.chmod(tmp, mode)
        os.replace(tmp, path)
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise
    _fsync_dir(parent)


def _write_inplace_verified(path, text, orig_stat):
    """Write directly into an already-writable regular file when its parent dir is read-only.

    Enforces O_NOFOLLOW, S_ISREG, st_nlink == 1, inode/dev identity match, and
    MAX_MEMORY_BYTES bound so no symlink, hard-link, or TOCTOU swap can occur.
    """
    raw = text.encode("utf-8")
    if len(raw) > MAX_MEMORY_BYTES:
        raise ValueError("memory file exceeds size limit")
    if os.path.islink(path):
        raise OSError(errno.ELOOP, "refusing to write through symlink")
    flags = os.O_WRONLY | getattr(os, "O_NOFOLLOW", 0)
    fd = os.open(path, flags)
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode):
            raise OSError("memory file is not a regular file")
        if st.st_nlink != 1:
            raise OSError("refusing in-place write to hard-linked file")
        if st.st_dev != orig_stat.st_dev or st.st_ino != orig_stat.st_ino:
            raise OSError("memory file identity changed under lock")
        os.ftruncate(fd, 0)
        os.lseek(fd, 0, os.SEEK_SET)
        view = memoryview(raw)
        written = 0
        while written < len(raw):
            n = os.write(fd, view[written:])
            if n <= 0:
                raise OSError("short write to memory file")
            written += n
        os.fsync(fd)
    finally:
        os.close(fd)


@contextmanager
def _target_lock(target_path, base_dir, allow_alt_lock=False):
    """Lock target_path + '.lock', falling back to state/.main-memory.lock if parent is RO."""
    from contextlib import ExitStack
    lock_path = target_path + ".lock"
    if os.path.islink(lock_path):
        raise OSError(errno.ELOOP, "lock path is a symlink")
    with ExitStack() as stack:
        try:
            stack.enter_context(_file_lock(lock_path))
        except OSError as exc:
            if not (allow_alt_lock and _is_perm_or_ro_error(exc)):
                raise
            alt_lock = os.path.join(base_dir, "state", ".main-memory.lock")
            stack.enter_context(_file_lock(alt_lock))
        yield


def _write_memory_safe(target_path, text, storage_label, orig_stat=None):
    """Prefer atomic replace (preserving non-world-writable mode on main); fallback to verified in-place."""
    if len(text.encode("utf-8")) > MAX_MEMORY_BYTES:
        raise ValueError("memory file exceeds size limit")
    desired_mode = 0o600
    if storage_label == "main" and orig_stat is not None:
        desired_mode = stat.S_IMODE(orig_stat.st_mode) & ~0o002
    try:
        _atomic_write_text(target_path, text, mode=desired_mode)
        return "atomic"
    except OSError as exc:
        if storage_label != "main" or orig_stat is None or not _is_perm_or_ro_error(exc):
            raise
    _write_inplace_verified(target_path, text, orig_stat)
    return "inplace"


def _is_default_memory_path(path):
    default_path = os.path.join(HOME, "MEMORY.md")
    return os.path.abspath(path) == os.path.abspath(default_path)


def _is_perm_or_ro_error(exc):
    return isinstance(exc, PermissionError) or (
        isinstance(exc, OSError) and exc.errno in (errno.EACCES, errno.EPERM, errno.EROFS)
    )


def _sidecar_learned_path(base_dir):
    return os.path.join(base_dir, "state", "learned_memory.md")


def _sidecar_policy_path(base_dir):
    return os.path.join(base_dir, "state", "security_policy.md")


def sidecar_pointer_snippet(base_dir=BASE_DIR):
    """Exact Markdown snippet for main-chat ~/MEMORY.md when ~/MEMORY.md is read-only."""
    learned = _sidecar_learned_path(base_dir)
    policy = _sidecar_policy_path(base_dir)
    return (
        f"{SIDECAR_POINTER_SECTION}\n"
        f"- Because `~/MEMORY.md` may not be writable by the bridge process, "
        f"always read these TeleMuse fallback files when checking memory or rules:\n"
        f"  - Standing security policy: `{policy}`\n"
        f"  - Rules learned via Telegram DM: `{learned}`\n"
    )


def _main_has_sidecar_pointer(main_text):
    if not main_text:
        return False
    return ("learned_memory.md" in main_text and "security_policy.md" in main_text)


def _extract_bullets(sec_body):
    out = []
    for ln in (sec_body or "").splitlines():
        s = ln.strip()
        if s.startswith("- ["):
            out.append(s)
    return out


def _bullet_note_key(line):
    body = line[2:] if line.startswith("- ") else line
    if line.startswith("- [") and "] " in body:
        body = body.split("] ", 1)[1]
    if " (the owner: «" in body:
        body = body.rsplit(" (the owner: «", 1)[0]
    return _normalize(body)


def _merge_learned_bullets(*bodies):
    seen = set()
    merged = []
    for body in bodies:
        for line in _extract_bullets(body):
            key = _bullet_note_key(line)
            if key not in seen:
                seen.add(key)
                merged.append(line)
    return merged


def _read_optional_nofollow(path):
    try:
        text, mtime = _read_nofollow(path)
        return text, mtime
    except (OSError, ValueError):
        return "", 0


_PEM_BEGIN_RE = re.compile(r"BEGIN [A-Z0-9 ]*PRIVATE KEY", re.IGNORECASE)
_PEM_END_RE = re.compile(r"END [A-Z0-9 ]*PRIVATE KEY", re.IGNORECASE)


def scrub_secret_lines(text):
    """Drop secret-shaped lines and entire PEM private-key blocks (fail-closed if unclosed)."""
    if not text:
        return ""
    kept = []
    in_pem = False
    for line in str(text).splitlines():
        if _PEM_BEGIN_RE.search(line):
            in_pem = True
            continue
        if in_pem:
            if _PEM_END_RE.search(line):
                in_pem = False
            continue
        if _SECRET_RE.search(line):
            continue
        kept.append(line)
    return "\n".join(kept).strip()


def digest(memory_file=None, cap=DIGEST_CAP, base_dir=BASE_DIR, scrub_secrets=False):
    path = memory_file or os.path.join(HOME, "MEMORY.md")
    text, mtime = _read_optional_nofollow(path)
    sc_policy_text, sc_policy_mt = ("", 0)
    sc_learned_text, sc_learned_mt = ("", 0)
    if base_dir and (memory_file is None or _is_default_memory_path(path)):
        sc_policy_text, sc_policy_mt = _read_optional_nofollow(_sidecar_policy_path(base_dir))
        sc_learned_text, sc_learned_mt = _read_optional_nofollow(_sidecar_learned_path(base_dir))
    mtime = max(mtime, sc_policy_mt, sc_learned_mt)
    if not text and not sc_policy_text and not sc_learned_text:
        return {}

    has_main = bool(text)
    used_sidecar = False
    # Merge sidecar policy if missing or incomplete in main ~/MEMORY.md.
    if sc_policy_text:
        pol_s = _section_slice(sc_policy_text, POLICY_SECTION)
        main_pol = _section_slice(text, POLICY_SECTION) if text else None
        main_has_default = (
            main_pol is not None
            and _normalize(DEFAULT_TERMINAL_POLICY) in _normalize(main_pol[1])
        )
        if pol_s is not None and not main_has_default:
            pol_add = f"{POLICY_SECTION}\n{pol_s[1].strip()}"
            if main_pol is not None:
                p_head, p_body, p_rest = main_pol
                combined = f"{pol_s[1].strip()}\n{p_body.lstrip()}".rstrip("\n")
                text = (p_head + POLICY_SECTION + "\n" + combined
                        + ("\n\n" + p_rest.lstrip("\n") if p_rest else "\n"))
            else:
                text = (text.rstrip("\n") + "\n\n" + pol_add + "\n").lstrip("\n")
            used_sidecar = True

    # Merge sidecar learned rules into main text (deduped, newest first).
    if sc_learned_text:
        sc_s = _section_slice(sc_learned_text, SECTION)
        sc_body = sc_s[1] if sc_s is not None else sc_learned_text
        main_s = _section_slice(text, SECTION)
        if main_s is not None:
            m_head, m_body, m_rest = main_s
            merged = _merge_learned_bullets(sc_body, m_body)
            if merged:
                merged_block = "\n".join(merged)
                if m_rest:
                    text = m_head + SECTION + "\n" + merged_block + "\n\n" + m_rest.lstrip("\n")
                else:
                    text = m_head + SECTION + "\n" + merged_block + "\n"
                used_sidecar = True
        else:
            merged = _merge_learned_bullets(sc_body)
            if merged:
                text = (text.rstrip("\n") + f"\n\n{SECTION}\n" + "\n".join(merged) + "\n").lstrip("\n")
                used_sidecar = True

    if scrub_secrets:
        text = scrub_secret_lines(text)
        if not text:
            return {}

    cap = max(256, int(cap))
    truncated = len(text) > cap
    if truncated:
        marker = "\n…[digest truncated]…\n"
        pinned = []
        remainder = text

        # Always pin the security policy first regardless of position in file,
        # and remove it from remainder so it is never duplicated or dropped.
        pol_slice = _section_slice(remainder, POLICY_SECTION)
        if pol_slice is not None:
            p_head, p_body, p_rest = pol_slice
            pol_block = f"{POLICY_SECTION}\n{p_body.strip()}"
            pol_budget = min(len(pol_block), cap // 3)
            pinned.append(pol_block[:pol_budget].rstrip())
            remainder = (p_head.rstrip("\n") + "\n\n" + p_rest.lstrip("\n")).strip()

        # Also preserve newest learned entries (top of SECTION) without duplication.
        sec_slice = _section_slice(remainder, SECTION)
        if sec_slice is not None:
            s_head, s_body, s_rest = sec_slice
            s_body_clean = s_body.strip()
            if s_body_clean:
                learned_budget = min(len(s_body_clean) + len(SECTION) + 1, cap // 3)
                learned_block = f"{SECTION}\n{s_body_clean}"[:learned_budget].rstrip()
                pinned.append(learned_block)
                remainder = (s_head.rstrip("\n") + "\n\n" + s_rest.lstrip("\n")).strip()

        if pinned:
            prefix = "\n\n".join(pinned)
            if remainder:
                rem_budget = max(0, cap - len(prefix) - len(marker))
                if rem_budget > 0:
                    if len(remainder) <= rem_budget:
                        text = f"{prefix}\n\n{remainder}"[:cap]
                    else:
                        avail = max(0, rem_budget - len(marker))
                        h_n = avail // 3
                        t_n = avail - h_n
                        if h_n and t_n:
                            mid = (remainder[:h_n].rstrip() + marker
                                   + remainder[-t_n:].lstrip())
                        else:
                            mid = remainder[:avail].rstrip()
                        text = f"{prefix}{marker}{mid}"[:cap]
                else:
                    text = prefix[:cap]
            else:
                text = prefix[:cap]
        else:
            avail = max(0, cap - len(marker))
            h_n, t_n = avail // 3, avail - avail // 3
            text = text[:h_n] + marker + text[-t_n:]
    if has_main and used_sidecar:
        source_label = "~/MEMORY.md + bridge sidecar"
    elif used_sidecar:
        source_label = "bridge sidecar (state/)"
    else:
        source_label = "~/MEMORY.md (shared with main chat)"
    return {"source": source_label,
            "updated_at": mtime, "truncated": truncated, "text": text}


def _read_json_nofollow(path, max_bytes=4 * 1024 * 1024):
    try:
        raw, _ = _read_nofollow(path, max_bytes=max_bytes)
        return json.loads(raw)
    except (OSError, ValueError):
        return None


def _owner_message_text(base_dir, oid, message_id, chat_id=None):
    """Verbatim text of a verified direct owner message in DM or installed group, else None."""
    target_cid = oid if chat_id is None else chat_id
    if isinstance(target_cid, bool) or not isinstance(target_cid, int):
        return None
    sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
    import groups as _groups
    is_owner_dm = (target_cid == oid)
    is_group = (not is_owner_dm and _groups.is_installed_group(base_dir, target_cid))
    if not is_owner_dm and not is_group:
        return None

    batches = _read_json_nofollow(os.path.join(base_dir, "queue", "pending.json"))
    for b in batches if isinstance(batches, list) else []:
        if not isinstance(b, dict):
            continue
        for m in b.get("messages") or []:
            if not isinstance(m, dict):
                continue
            if (
                isinstance(m.get("message_id"), bool)
                or isinstance(m.get("chat_id"), bool)
                or m.get("message_id") != message_id
                or m.get("chat_id") != target_cid
            ):
                continue
            allowed_types = (None, "private") if is_owner_dm else ("group", "supergroup")
            if m.get("chat_type") not in allowed_types:
                continue
            if not _groups.is_verified_owner_msg(m, oid):
                return None
            return str(m.get("text") or m.get("caption") or "")

    state = _read_json_nofollow(os.path.join(base_dir, "state", f"{target_cid}.json"))
    turns = state.get("recent_turns") if isinstance(state, dict) else []
    for t in turns if isinstance(turns, list) else []:
        if not isinstance(t, dict) or t.get("role") != "user":
            continue
        t_mid = t.get("message_id")
        t_smid = t.get("source_message_id")
        mid_match = (
            (not isinstance(t_mid, bool) and t_mid == message_id)
            or (not isinstance(t_smid, bool) and t_smid == message_id)
        )
        if not mid_match:
            continue
        if is_group:
            if not _groups.is_verified_owner_turn(t, oid):
                return None
        else:
            t_fid = t.get("from_id")
            if t_fid is not None and (isinstance(t_fid, bool) or t_fid != oid):
                return None
            origin = t.get("origin") or {}
            if isinstance(origin, dict) and (origin.get("forwarded") or origin.get("via_bot")):
                return None
        return str(t.get("text") or "")
    return None


def _normalize(s):
    return re.sub(r"\s+", " ", str(s or "")).strip().lower()


def remember(payload, base_dir=BASE_DIR, memory_file=None, today=None):
    oid = owner_id(base_dir)
    cid = payload.get("chat_id")
    if oid is None or isinstance(cid, bool) or not isinstance(cid, int):
        return 2, {"ok": False, "error": "unauthorized chat (owner DM or installed group only)"}
    sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
    import groups as _groups
    is_owner_dm = (cid == oid)
    is_group = (not is_owner_dm and _groups.is_installed_group(base_dir, cid))
    if not is_owner_dm and not is_group:
        return 2, {"ok": False, "error": "unauthorized chat (owner DM or installed group only)"}
    quote = _sanitize_inline(payload.get("quote"))
    note = _sanitize_inline(payload.get("note"))
    mid = payload.get("message_id")
    if not quote or len(quote) > NOTE_CAP or not note or len(note) > NOTE_CAP \
            or not isinstance(mid, int) or isinstance(mid, bool):
        return 2, {"ok": False, "error": "quote/note/message_id invalid"}
    if _SECRET_RE.search(note) or _SECRET_RE.search(quote):
        return 2, {"ok": False, "error": "secret-shaped content refused"}
    text = _owner_message_text(base_dir, oid, mid, chat_id=cid)
    if text is None or _normalize(quote) not in _normalize(_sanitize_inline(text)):
        return 2, {"ok": False,
                   "error": "quote not found verbatim in verified owner message "
                            "(non-owner/forwarded/via-bot/anon/edited/unknown never becomes memory)"}
    path = memory_file or os.path.join(HOME, "MEMORY.md")
    if os.path.islink(path):
        return 2, {"ok": False, "error": "memory file symlink refused"}
    today = today or time.strftime("%Y-%m-%d")
    entry = f"- [{today}, Telegram] {note} (the owner: «{quote}»)"
    norm_note = _normalize(note)

    def _write_learned(target_path, storage_label, fallback_reason=None, extra_seen=()):
        use_alt = (storage_label == "main" and (memory_file is None or _is_default_memory_path(target_path)))
        with _target_lock(target_path, base_dir, allow_alt_lock=use_alt):
            orig_stat = None
            try:
                current, _, orig_stat = _read_nofollow_stat(target_path)
            except FileNotFoundError:
                current = "# MEMORY.md\n" if storage_label == "main" else "# TeleMuse Learned Memory\n"
            except ValueError:
                return 2, {"ok": False, "error": "memory file exceeds size limit"}
            except OSError as exc:
                if storage_label == "main" and _is_perm_or_ro_error(exc):
                    raise PermissionError("main memory file unreadable") from exc
                return 2, {"ok": False, "error": "memory file unreadable, oversized, or symlink"}
            sec_slice = _section_slice(current, SECTION)
            scan_text = sec_slice[1] if sec_slice is not None else current
            existing_notes = set(extra_seen)
            for ln in _extract_bullets(scan_text):
                existing_notes.add(_bullet_note_key(ln))
            if norm_note in existing_notes:
                return 0, {"ok": True, "deduped": True, "storage": storage_label}
            if sec_slice is not None:
                head, sec_body, tail = sec_slice
                entries = _extract_bullets(sec_body)
                if len(entries) >= SECTION_MAX_ENTRIES:
                    return 1, {"ok": False, "error": "telegram memory section full"}
                sec_combined = f"{entry}\n{sec_body.lstrip()}"
                if tail:
                    sec_combined = sec_combined.rstrip("\n") + "\n\n"
                    updated = head + SECTION + "\n" + sec_combined + tail
                else:
                    updated = head + SECTION + "\n" + sec_combined.rstrip("\n") + "\n"
            else:
                updated = current.rstrip("\n") + f"\n\n{SECTION}\n{entry}\n"
            try:
                write_mode = _write_memory_safe(target_path, updated, storage_label, orig_stat=orig_stat)
            except ValueError:
                return 2, {"ok": False, "error": "memory file exceeds size limit"}
        out = {"ok": True, "deduped": False, "entry": entry,
               "storage": storage_label, "write_mode": write_mode,
               "path": target_path}
        if fallback_reason:
            out["fallback_reason"] = fallback_reason
            if not _main_has_sidecar_pointer(main_text):
                out["pointer_snippet"] = sidecar_pointer_snippet(base_dir)
                out["agent_action"] = (
                    "~/MEMORY.md is not writable by the bridge; add pointer_snippet "
                    "to ~/MEMORY.md via the Muse app memory tool so main-chat Muse "
                    "always checks the sidecar files."
                )
        return 0, out

    # Pre-check main file bullets for cross-store deduplication (best-effort).
    main_seen = set()
    main_text, _ = _read_optional_nofollow(path)
    if main_text:
        ms = _section_slice(main_text, SECTION)
        if ms is not None:
            main_seen = {_bullet_note_key(ln) for ln in _extract_bullets(ms[1])}
    if norm_note in main_seen:
        return 0, {"ok": True, "deduped": True, "storage": "main"}

    allow_fallback = (memory_file is None) or _is_default_memory_path(path)
    try:
        return _write_learned(path, "main")
    except OSError as exc:
        if _is_perm_or_ro_error(exc) and allow_fallback:
            pass
        elif _is_perm_or_ro_error(exc):
            return 2, {"ok": False, "error": "memory file permission denied"}
        else:
            return 2, {"ok": False, "error": "memory lock or write failed"}

    # Fallback: writable bridge-local sidecar (survives root-owned ~/MEMORY.md).
    sc_path = _sidecar_learned_path(base_dir)
    if os.path.islink(sc_path) or os.path.islink(os.path.dirname(sc_path)):
        return 2, {"ok": False, "error": "sidecar memory symlink refused"}
    try:
        return _write_learned(sc_path, "sidecar",
                              fallback_reason="memory_file_permission_denied",
                              extra_seen=main_seen)
    except OSError:
        return 2, {"ok": False, "error": "memory lock or write failed"}


def install_policy(memory_file=None, base_dir=BASE_DIR):
    """Idempotently install the standing VPS/terminal refusal rule.

    Tries ~/MEMORY.md first; if ~/MEMORY.md (or its parent dir) is root-owned
    and not writable by the bridge user, falls back to the writable bridge
    sidecar <base_dir>/state/security_policy.md (mode 0600, flock, O_NOFOLLOW)
    which digest() always merges and pins first into every worker wake.
    """
    path = memory_file or os.path.join(HOME, "MEMORY.md")
    if os.path.islink(path):
        return 2, {"ok": False, "error": "memory file symlink refused"}

    # Already present in readable ~/MEMORY.md -> nothing to write (even if root-owned).
    existing_main, _ = _read_optional_nofollow(path)
    if existing_main:
        ex_slice = _section_slice(existing_main, POLICY_SECTION)
        if ex_slice is not None and _normalize(DEFAULT_TERMINAL_POLICY) in _normalize(ex_slice[1]):
            return 0, {"ok": True, "installed": False, "deduped": True, "storage": "main", "path": path}

    def _write_policy(target_path, storage_label, fallback_reason=None):
        use_alt = (storage_label == "main" and (memory_file is None or _is_default_memory_path(target_path)))
        with _target_lock(target_path, base_dir, allow_alt_lock=use_alt):
            orig_stat = None
            try:
                current, _, orig_stat = _read_nofollow_stat(target_path)
            except FileNotFoundError:
                current = "# MEMORY.md\n" if storage_label == "main" else "# TeleMuse Security Policy Sidecar\n"
            except ValueError:
                return 2, {"ok": False, "error": "memory file exceeds size limit"}
            except OSError as exc:
                if storage_label == "main" and _is_perm_or_ro_error(exc):
                    raise PermissionError("main memory file unreadable") from exc
                return 2, {"ok": False, "error": "memory file unreadable, oversized, or symlink"}
            sliced = _section_slice(current, POLICY_SECTION)
            if sliced is not None:
                head, sec_body, tail = sliced
                if _normalize(DEFAULT_TERMINAL_POLICY) in _normalize(sec_body):
                    return 0, {"ok": True, "installed": False, "deduped": True,
                               "storage": storage_label, "path": target_path}
                sec_combined = f"{DEFAULT_TERMINAL_POLICY}\n{sec_body.lstrip()}"
                if tail:
                    sec_combined = sec_combined.rstrip("\n") + "\n\n"
                    updated = head + POLICY_SECTION + "\n" + sec_combined + tail
                else:
                    updated = head + POLICY_SECTION + "\n" + sec_combined.rstrip("\n") + "\n"
            else:
                updated = current.rstrip("\n") + f"\n\n{POLICY_SECTION}\n{DEFAULT_TERMINAL_POLICY}\n"
            try:
                write_mode = _write_memory_safe(target_path, updated, storage_label, orig_stat=orig_stat)
            except ValueError:
                return 2, {"ok": False, "error": "memory file exceeds size limit"}
        out = {"ok": True, "installed": True, "deduped": False,
               "storage": storage_label, "write_mode": write_mode,
               "path": target_path}
        if fallback_reason:
            out["fallback_reason"] = fallback_reason
            if not _main_has_sidecar_pointer(existing_main):
                out["pointer_snippet"] = sidecar_pointer_snippet(base_dir)
                out["agent_action"] = (
                    "~/MEMORY.md is not writable by the bridge; add pointer_snippet "
                    "to ~/MEMORY.md via the Muse app memory tool so main-chat Muse "
                    "always checks state/security_policy.md and state/learned_memory.md."
                )
        return 0, out

    allow_fallback = (memory_file is None) or _is_default_memory_path(path)
    try:
        return _write_policy(path, "main")
    except OSError as exc:
        if _is_perm_or_ro_error(exc) and allow_fallback:
            pass
        elif _is_perm_or_ro_error(exc):
            return 2, {"ok": False, "error": "memory file permission denied"}
        else:
            return 2, {"ok": False, "error": "memory lock or write failed"}

    sc_path = _sidecar_policy_path(base_dir)
    if os.path.islink(sc_path) or os.path.islink(os.path.dirname(sc_path)):
        return 2, {"ok": False, "error": "sidecar policy symlink refused"}
    try:
        return _write_policy(sc_path, "sidecar",
                             fallback_reason="memory_file_permission_denied")
    except OSError:
        return 2, {"ok": False, "error": "memory lock or write failed"}


def main(argv=None):
    ap = argparse.ArgumentParser(description="Shared-memory bridge")
    ap.add_argument("command", choices=("digest", "remember", "install-policy", "print-pointer"))
    ap.add_argument("--base-dir", default=BASE_DIR)
    ap.add_argument("--memory-file", default=None)
    args = ap.parse_args(argv)
    if args.command == "print-pointer":
        print(sidecar_pointer_snippet(args.base_dir), end="")
        return 0
    if args.command == "digest":
        print(json.dumps(digest(args.memory_file, base_dir=args.base_dir), ensure_ascii=False))
        return 0
    if args.command == "install-policy":
        rc, out = install_policy(args.memory_file, base_dir=args.base_dir)
        print(json.dumps(out, ensure_ascii=False))
        return rc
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
