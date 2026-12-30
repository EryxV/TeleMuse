#!/usr/bin/env python3
"""No-wake mechanical commands for the DM-only Telegram bridge.

/start, /lang, /ping, /help, /health, /memory, /status, /stop, and
decline_system are answered by the hook/router path without waking the model
(zero tokens, sub-second to ~1s). All user-facing text is strictly parallel
in Persian (fa) and English (en) via bin/i18n.py.

DM-only and fail-closed like everything else: chat_id must equal the
configured owner_id; an empty owner refuses. Sends use idempotency key
mech:<chat>:<mid>, record both turns, and write a latency metric.
"""
import argparse
import fcntl
import json
import os
import subprocess
import sys
import tempfile
import time

BASE_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import groups
import i18n

COMMANDS = ("ping", "help", "health", "stop", "status", "memory", "groups",
            "start", "lang", "approve", "deny", "decline_system",
            "export_md", "export_file", "install", "uninstall",
            "disableall", "disablefor", "enablefor")
APPROVAL_COMMANDS = ("approve", "deny")
EXPORT_COMMANDS = ("export_md", "export_file")
GROUP_OWNER_COMMANDS = ("install", "uninstall", "disableall", "disablefor", "enablefor")

HELP_TEXT = i18n.MSG["fa"]["help"]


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


def run_cmd(argv, timeout=30):
    try:
        proc = subprocess.run(argv, capture_output=True, text=True,
                              timeout=timeout)
    except (subprocess.TimeoutExpired, OSError):
        return 124, None
    parsed = None
    for line in reversed((proc.stdout or "").strip().splitlines()):
        if line.strip().startswith("{"):
            try:
                parsed = json.loads(line)
                break
            except ValueError:
                continue
    return proc.returncode, parsed


def queue_info(base_dir, now=None):
    """Counts + oldest PROCESSING age (single read of pending.json)."""
    now = now or time.time()
    counts = {"PENDING": 0, "PROCESSING": 0, "RETRY": 0}
    oldest = None
    try:
        with open(os.path.join(base_dir, "queue", "pending.json"),
                  encoding="utf-8") as fh:
            items = json.load(fh)
        for b in items if isinstance(items, list) else []:
            st = {"queued": "PENDING", "inflight": "PROCESSING"}.get(
                b.get("status"), b.get("status"))
            if st in counts:
                counts[st] += 1
            if st == "PROCESSING":
                started = b.get("woken_ts") or b.get("woken_at") \
                    or b.get("landed_at")
                if isinstance(started, (int, float)) and not isinstance(started, bool):
                    age = max(0, round(now - started, 1))
                    oldest = age if oldest is None else max(oldest, age)
    except (OSError, ValueError, AttributeError):
        pass
    counts["oldest_processing_age_s"] = oldest
    dl_path = os.path.join(base_dir, "queue", "dead_letter.jsonl")
    dl_count = 0
    dl_recent = 0
    if os.path.isfile(dl_path) and not os.path.islink(dl_path):
        try:
            with open(dl_path, encoding="utf-8") as fh:
                for ln in fh:
                    ln = ln.strip()
                    if not ln:
                        continue
                    dl_count += 1
                    try:
                        rec = json.loads(ln)
                        ts = (rec.get("dead_lettered_at") or rec.get("ts")
                              or rec.get("at") or rec.get("landed_at"))
                        if isinstance(ts, (int, float)) \
                                and not isinstance(ts, bool) \
                                and now - ts <= 86400:
                            dl_recent += 1
                    except (ValueError, AttributeError):
                        pass
        except OSError:
            dl_count = 0
            dl_recent = 0
    counts["DEAD_LETTER"] = dl_count
    counts["DEAD_LETTER_24H"] = dl_recent
    counts["paused"] = os.path.isfile(os.path.join(base_dir, "queue", "bridge.stop"))
    counts["watchdog_age_s"] = None
    wd_path = os.path.join(base_dir, "queue", "watchdog-state.json")
    if os.path.isfile(wd_path) and not os.path.islink(wd_path):
        try:
            with open(wd_path, encoding="utf-8") as fh:
                wd = json.load(fh)
            w_ts = wd.get("checked_at") or wd.get("ts") or wd.get("last_check_at")
            if isinstance(w_ts, (int, float)) and not isinstance(w_ts, bool) and w_ts > 0:
                counts["watchdog_age_s"] = max(0, int(now - w_ts))
        except (OSError, ValueError, AttributeError):
            pass
    counts["warm_active"] = False
    warm_path = os.path.join(base_dir, "queue", "warm.json")
    if os.path.isfile(warm_path) and not os.path.islink(warm_path):
        try:
            with open(warm_path, encoding="utf-8") as fh:
                hb = (json.load(fh) or {}).get("last_heartbeat")
            if isinstance(hb, (int, float)) and not isinstance(hb, bool) \
                    and hb <= now + 5 and now - hb < 60:
                counts["warm_active"] = True
        except (OSError, ValueError, AttributeError):
            pass
    return counts


def _scrub_secret_text(text):
    """Redact credentials consistently with telegram_bot._redact."""
    import re as _re
    out = _re.sub(r"hsurr:[^\s/\"']+", "hsurr:[redacted]", str(text))
    out = _re.sub(r"\b\d{5,}:[A-Za-z0-9_-]{30,}\b", "[redacted-token]", out)
    out = _re.sub(r"/bot[^/\s]+/", "/bot[redacted]/", out)
    out = _re.sub(r"(?i)(Bearer\s+)[A-Za-z0-9._~+/=-]{12,}", r"\1[redacted]", out)
    out = _re.sub(
        r"(?i)\b(token|api_?key|password|passwd|secret)(\s*[:=]\s*[\"']?)([^\s\"',;&]+)",
        r"\1\2[redacted]",
        out,
    )
    out = _re.sub(r"(https?://)[^/@\s:]+:[^/@\s]+@", r"\1[redacted]@", out)
    return out


def learned_memory_text(base_dir, memory_file=None, lang=None):
    """Read-only view of ## Learned via Telegram (main + sidecar) with redaction."""
    lk = lang or i18n.get_lang(base_dir)
    import memory_bridge
    path = memory_file or os.path.join(os.path.expanduser("~"), "MEMORY.md")
    raw_main, _ = memory_bridge._read_optional_nofollow(path)
    raw_sidecar = ""
    if memory_file is None or memory_bridge._is_default_memory_path(path):
        raw_sidecar, _ = memory_bridge._read_optional_nofollow(
            memory_bridge._sidecar_learned_path(base_dir))
    if not raw_main and not raw_sidecar:
        return i18n.t("mem_missing", lk)
    main_s = memory_bridge._section_slice(raw_main) if raw_main else None
    sc_s = memory_bridge._section_slice(raw_sidecar) if raw_sidecar else None
    items = memory_bridge._merge_learned_bullets(
        sc_s[1] if sc_s is not None else raw_sidecar,
        main_s[1] if main_s is not None else "",
    )
    if not items:
        return i18n.t("mem_empty", lk)
    lines = [i18n.t("mem_header", lk, n=len(items))]
    for ln in items[:15]:
        clean = ln[2:].strip() if ln.startswith("- ") else ln
        lines.append(f"• {_scrub_secret_text(clean)[:280]}")
    if len(items) > 15:
        lines.append(i18n.t("mem_more", lk, n=len(items) - 15))
    return "\n".join(lines)


def queue_counts(base_dir):
    info = queue_info(base_dir)
    return {k: info[k] for k in ("PENDING", "PROCESSING", "RETRY")}


def session_info(base_dir, chat_id):
    try:
        with open(os.path.join(base_dir, "state", f"{chat_id}.json"),
                  encoding="utf-8") as fh:
            state = json.load(fh)
        turns = state.get("recent_turns") or []
        return {"turns": len(turns),
                "session_id": state.get("session_id") or "—",
                "has_summary": bool(state.get("summary")
                                    or state.get("carryover_summary"))}
    except (OSError, ValueError, AttributeError):
        return {"turns": 0, "session_id": "—", "has_summary": False}


def heartbeat_age(base_dir, now=None):
    path = os.path.join(base_dir, "queue", "heartbeat.json")
    try:
        with open(path, encoding="utf-8") as fh:
            hb = json.load(fh)
        ts = hb.get("last_ok_at") or hb.get("ts")
        if isinstance(ts, (int, float)) and not isinstance(ts, bool) and ts > 0:
            return max(0, int((now or time.time()) - ts))
    except (OSError, ValueError, AttributeError):
        pass
    return None


def write_stop_marker(base_dir, chat_id, message_id, stopped_at, landed_at=None):
    qdir = os.path.join(base_dir, "queue")
    os.makedirs(qdir, exist_ok=True)
    path = os.path.join(qdir, "stop.json")
    landed = landed_at if isinstance(landed_at, (int, float)) \
        and not isinstance(landed_at, bool) else time.time()
    marker = {"stopped_at": stopped_at, "chat_id": chat_id,
              "message_id": message_id, "landed_at": landed}
    import stat as _stat
    _lfd = os.open(path + ".lock", os.O_CREAT | os.O_RDWR | getattr(os, "O_NOFOLLOW", 0), 0o600)
    if not _stat.S_ISREG(os.fstat(_lfd).st_mode):
        os.close(_lfd)
        raise OSError("lock path is not a regular file")
    with os.fdopen(_lfd, "r+", encoding="utf-8") as lock_fh:
        fcntl.flock(lock_fh.fileno(), fcntl.LOCK_EX)
        try:
            existing = None
            try:
                with open(path, encoding="utf-8") as fh:
                    existing = json.load(fh)
            except (OSError, ValueError):
                pass
            if isinstance(existing, dict) and isinstance(
                    existing.get("stopped_at"), (int, float)) \
                    and not isinstance(existing.get("stopped_at"), bool) \
                    and existing["stopped_at"] >= stopped_at:
                return existing
            fd, tmp = tempfile.mkstemp(dir=qdir, prefix=".stop-", suffix=".json")
            try:
                with os.fdopen(fd, "w", encoding="utf-8") as fh:
                    json.dump(marker, fh, ensure_ascii=False)
                    fh.flush(); os.fsync(fh.fileno())
                os.chmod(tmp, 0o600)
                os.replace(tmp, path)
            except BaseException:
                try:
                    os.unlink(tmp)
                except OSError:
                    pass
                raise
            return marker
        finally:
            fcntl.flock(lock_fh.fileno(), fcntl.LOCK_UN)


def _fmt_stats(label, group, lang="fa"):
    if not group or not group.get("count"):
        return i18n.t("stats_empty", lang, label=label)
    e2e = group.get("e2e_s") or {}
    ack = group.get("ack_lag_s") or {}
    parts = [i18n.t("stats_head", lang, label=label, count=group["count"],
                    p50=e2e.get("p50", "—"), p95=e2e.get("p95", "—"))]
    if ack and ack.get("p50") is not None:
        parts.append(i18n.t("stats_ack", lang, ack=ack.get("p50")))
    last = group.get("last") or {}
    if last.get("reply_lag_s") is not None:
        parts.append(i18n.t("stats_last", lang, last=last["reply_lag_s"]))
    return " · ".join(parts)


def groups_list_text(base_dir, lang=None):
    """Owner-DM view of installed/paused chat-only groups."""
    lk = lang or i18n.get_lang(base_dir)
    installed = groups.load_groups(base_dir)
    if not installed:
        return i18n.t("groups_empty", lk)
    lines = [i18n.t("groups_header", lk, n=len(installed))]
    for cid_s, rec in sorted(installed.items(), key=lambda kv: kv[1].get("installed_at", 0)):
        title = groups.sanitize_title(rec.get("title") or "") or cid_s
        ctype = rec.get("chat_type") if rec.get("chat_type") in ("group", "supergroup") else "group"
        is_active = rec.get("enabled", True) is not False
        status_lbl = i18n.t("group_status_active" if is_active else "group_status_paused", lk)
        n_blocked = (
            len(groups._clean_blocked_ids(rec.get("blocked_users")))
            + len(groups._clean_blocked_usernames(rec.get("blocked_usernames")))
        )
        blocked_sfx = f" · 🚫 {n_blocked}" if n_blocked > 0 else ""
        lines.append(i18n.t("groups_item", lk, title=title, cid=cid_s,
                            ctype=ctype, status=status_lbl, blocked=blocked_sfx))
    lines.append(i18n.t("groups_footer", lk))
    return "\n".join(lines)


def build_text(command, base_dir, tg_date=None, now=None, runner=None,
               chat_id=None, lang=None):
    now = now or time.time()
    run = runner or run_cmd
    lang_state = i18n.get_lang_state(base_dir)
    lk = lang or lang_state or i18n.DEFAULT_LANG
    counts = queue_info(base_dir, now)
    hb_age = heartbeat_age(base_dir, now)
    hb = (i18n.t("ago", lk, dur=i18n.fmt_duration(hb_age, lk))
          if hb_age is not None else i18n.t("unknown", lk))
    queue_line = i18n.t("queue_line", lk,
                        p=counts["PENDING"], pr=counts["PROCESSING"], r=counts["RETRY"])
    if counts.get("oldest_processing_age_s") is not None:
        queue_line += i18n.t("oldest_label", lk,
                             age=i18n.fmt_duration(counts["oldest_processing_age_s"], lk))
    dl_total = counts.get("DEAD_LETTER") or 0
    dl_recent = counts.get("DEAD_LETTER_24H") or 0
    if command == "help":
        return i18n.t("help", lk)
    if command == "start":
        if lang is None and lang_state is None:
            return i18n.START_UNSET_TEXT
        return i18n.t("start_configured", lk)
    if command == "lang":
        return i18n.t("lang_prompt", lk)
    if command == "memory":
        return learned_memory_text(base_dir, lang=lk)
    if command == "groups":
        return groups_list_text(base_dir, lang=lk)
    if command == "stop":
        return i18n.t("stop", lk)
    if command == "decline_system":
        return i18n.t("decline_system", lk)
    if command == "ping":
        valid_tg = (isinstance(tg_date, (int, float))
                    and not isinstance(tg_date, bool) and tg_date > 0)
        lines = [i18n.t("ping_title", lk)]
        if valid_tg:
            lines.append(i18n.t("ping_lag", lk, lag=i18n.fmt_lag(now - tg_date, lk)))
        lines.append(i18n.t("ping_last_poll", lk, hb=hb))
        active_q = counts["PENDING"] + counts["PROCESSING"] + counts["RETRY"]
        if active_q > 0:
            lines.append(queue_line)
        if counts.get("paused"):
            lines.append(i18n.t("ping_paused", lk))
        if dl_recent > 0:
            lines.append(i18n.t("ping_recent_fail", lk, n=dl_recent))
        return "\n".join(lines)
    if command == "status":
        sess = session_info(base_dir, chat_id) if chat_id else {}
        lines = [i18n.t("status_title", lk),
                 i18n.t("ping_last_poll", lk, hb=hb), queue_line]
        if dl_total > 0:
            extra = (i18n.t("dl_recent", lk, n=dl_recent)
                     if dl_recent > 0 else i18n.t("dl_old", lk))
            lines.append(i18n.t("dl_label", lk, total=dl_total, extra=extra))
        if counts.get("paused"):
            lines.append(i18n.t("health_paused", lk))
        lines.append(i18n.t("warm_label", lk,
                            state=i18n.t("on" if counts.get("warm_active") else "off", lk)))
        if sess:
            sess_line = i18n.t("conv_label", lk, n=sess["turns"])
            sid = sess.get("session_id")
            if sid and sid != "—":
                sess_line += i18n.t("session_label", lk, sid=sid)
            lines.append(sess_line)
        rc, summary = run(
            [sys.executable, "-S", os.path.join(base_dir, "bin", "metrics.py"),
             "--metrics-file", os.path.join(base_dir, "queue", "metrics.jsonl"),
             "summary", "--window", "20"], timeout=10)
        if isinstance(summary, dict) and summary.get("model"):
            lines.append(_fmt_stats(i18n.t("model_reply_label", lk), summary.get("model"), lk))
        return "\n".join(lines)
    if command == "health":
        rc, summary = run(
            [sys.executable, "-S", os.path.join(base_dir, "bin", "metrics.py"),
             "--metrics-file", os.path.join(base_dir, "queue", "metrics.jsonl"),
             "summary", "--window", "20"], timeout=10)
        wd_age = counts.get("watchdog_age_s")
        wd_label = (i18n.t("ago", lk, dur=i18n.fmt_duration(wd_age, lk))
                    if wd_age is not None else i18n.t("wd_never", lk))
        lines = [i18n.t("health_title", lk),
                 i18n.t("ping_last_poll", lk, hb=hb),
                 i18n.t("wd_label", lk, wd=wd_label),
                 queue_line]
        if dl_total > 0:
            extra = (i18n.t("dl_recent", lk, n=dl_recent)
                     if dl_recent > 0 else i18n.t("dl_old_clean", lk))
            lines.append(i18n.t("dl_label", lk, total=dl_total, extra=extra))
        lines.append(i18n.t("warm_label", lk,
                            state=i18n.t("on" if counts.get("warm_active") else "off", lk)))
        lines.append(i18n.t("health_loop", lk))
        if counts.get("paused"):
            lines.append(i18n.t("health_paused", lk))
        if isinstance(summary, dict) and summary.get("count"):
            lines.append(_fmt_stats(i18n.t("model_label", lk), summary.get("model"), lk))
            lines.append(_fmt_stats(i18n.t("mech_label", lk), summary.get("mechanical"), lk))
        else:
            lines.append(i18n.t("no_metrics", lk))
        return "\n".join(lines)
    return i18n.t("help", lk)


def do_export(args, base_dir=BASE_DIR, runner=None):
    """Mechanical export button: revalidate archive entry + hash and re-send."""
    import hashlib
    import re as _re
    run = runner or run_cmd
    oid = owner_id(base_dir)
    if oid is None or int(args.chat_id) != oid:
        return 2, {"ok": False, "error": "DM-only fail-closed"}
    lk = i18n.get_lang(base_dir)
    action = getattr(args, "action", "") or ""
    base_action, _, entry_id = action.partition(":")
    if base_action != args.command or not _re.fullmatch(
            r"[A-Za-z0-9_-]{8,64}", entry_id or ""):
        return 2, {"ok": False, "error": "invalid export action"}
    import sent_archive
    entry = sent_archive.load_valid(base_dir, entry_id, oid)
    if entry is None:
        if getattr(args, "callback_id", None):
            run([sys.executable, "-S", helper_path(base_dir), "answer-callback",
                 "--callback-query-id", args.callback_id,
                 "--text", i18n.t("export_expired_toast", lk)], timeout=8)
            run([sys.executable, "-S", helper_path(base_dir), "remove-keyboard",
                 "--chat-id", str(oid), "--message-id", str(args.message_id)],
                timeout=8)
        run([sys.executable, "-S", helper_path(base_dir), "send-message",
             "--chat-id", str(oid), "--text", i18n.t("export_expired_msg", lk),
             "--reply-to-message-id", str(args.message_id),
             "--idempotency-key",
             f"export-expired:{oid}:{entry_id}"], timeout=30)
        if getattr(args, "callback_id", None):
            run([sys.executable, "-S", helper_path(base_dir), "react",
                 "--chat-id", str(oid), "--message-id", str(args.message_id),
                 "--clear"], timeout=5)
        return 1, {"ok": False, "error": "export entry expired or invalid"}
    if getattr(args, "callback_id", None):
        run([sys.executable, "-S", helper_path(base_dir), "answer-callback",
             "--callback-query-id", args.callback_id], timeout=8)
        run([sys.executable, "-S", helper_path(base_dir), "remove-keyboard",
             "--chat-id", str(oid), "--message-id", str(args.message_id)],
            timeout=8)
    ext = ".md" if args.command == "export_md" else ".txt"
    out_dir = os.path.join(base_dir, "outbox", "exports")
    os.makedirs(out_dir, exist_ok=True)
    out_path = os.path.join(out_dir, f"telemuse-reply-{entry_id[:12]}{ext}")
    real_dir = os.path.realpath(out_dir)
    if os.path.islink(out_path) or os.path.dirname(
            os.path.realpath(out_path)) != real_dir:
        return 2, {"ok": False, "error": "export path invalid"}
    fd = os.open(out_path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC
                 | getattr(os, "O_NOFOLLOW", 0), 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as fh:
        fh.write(entry["text"])
    os.chmod(out_path, 0o600)
    with open(out_path, "rb") as fh:
        digest = hashlib.sha256(fh.read()).hexdigest()
    if digest != entry["sha256"]:
        return 1, {"ok": False, "error": "export hash mismatch"}
    buttons = sent_archive.export_buttons(entry_id)
    rc, res = run([sys.executable, "-S", helper_path(base_dir), "send-file",
                   "--chat-id", str(oid), "--path", out_path,
                   "--caption", i18n.t("export_caption", lk),
                   "--reply-to-message-id", str(args.message_id),
                   "--buttons-json", json.dumps(buttons, ensure_ascii=False),
                   "--buttons-ttl-secs", str(7 * 86400),
                   "--origin-message-id", str(args.message_id),
                   "--idempotency-key",
                   f"export:{getattr(args, 'callback_id', None) or entry_id}:{ext}"],
                  timeout=120)
    ok = bool(res and res.get("ok"))
    if ok and getattr(args, "callback_id", None):
        run([sys.executable, "-S", helper_path(base_dir), "react",
             "--chat-id", str(oid), "--message-id", str(args.message_id),
             "--clear"], timeout=5)
    mid = (res or {}).get("message_id") or (
        ((res or {}).get("result") or {}).get("message_id"))
    return (0 if ok else 1), {"ok": ok, "command": args.command,
                              "export_path": out_path,
                              "message_ids": [mid] if mid else []}


def _handle_lang(args, base_dir, run, oid):
    cb_id = getattr(args, "callback_id", None)
    chosen = None
    if cb_id:
        action = getattr(args, "action", "") or ""
        base_a, _, suffix = action.partition(":")
        if base_a != "lang" or suffix not in i18n.SUPPORTED_LANGS:
            return 2, {"ok": False, "error": "invalid lang callback action"}
        chosen = suffix
    else:
        raw_arg = i18n.extract_lang_arg(getattr(args, "text", "") or "")
        if raw_arg is not None:
            chosen = i18n.parse_lang_arg(raw_arg)
            if chosen is None:
                lk = i18n.get_lang(base_dir)
                text = i18n.t("lang_invalid", lk)
                buttons = i18n.lang_buttons(i18n.get_lang_state(base_dir))
                return _send_mech(args, base_dir, run, oid, text, buttons=buttons)
    if chosen is not None:
        i18n.set_lang(base_dir, chosen)
        if cb_id:
            run([sys.executable, "-S", helper_path(base_dir), "answer-callback",
                 "--callback-query-id", cb_id,
                 "--text", i18n.t("lang_toast", chosen)], timeout=8)
            run([sys.executable, "-S", helper_path(base_dir), "remove-keyboard",
                 "--chat-id", str(oid), "--message-id", str(args.message_id)],
                timeout=8)
        # Sync Telegram bot menu descriptions best-effort.
        run([sys.executable, "-S", helper_path(base_dir), "set-commands",
             "--lang", chosen], timeout=15)
        text = i18n.t("lang_set", chosen)
        return _send_mech(args, base_dir, run, oid, text, chosen_lang=chosen)
    lk = i18n.get_lang(base_dir)
    buttons = i18n.lang_buttons(i18n.get_lang_state(base_dir))
    return _send_mech(args, base_dir, run, oid, i18n.t("lang_prompt", lk), buttons=buttons)


def _send_mech(args, base_dir, run, oid, text, buttons=None, chosen_lang=None):
    cb_id = getattr(args, "callback_id", None)
    send_argv = [sys.executable, "-S", helper_path(base_dir), "send-message",
                 "--chat-id", str(oid), "--markdown", f"--text={text}",
                 "--reply-to-message-id", str(args.message_id),
                 "--idempotency-key",
                 f"mech:{oid}:{cb_id or args.message_id}"]
    if buttons:
        send_argv += ["--buttons-json", json.dumps(buttons, ensure_ascii=False),
                      "--buttons-ttl-secs", str(7 * 86400),
                      "--origin-message-id", str(args.message_id)]
    rc, res = run(send_argv, timeout=60)
    ok = bool(res and res.get("ok"))
    if not ok:
        return 1, {"ok": False, "command": args.command, "message_ids": []}
    if cb_id:
        run([sys.executable, "-S", helper_path(base_dir), "react",
             "--chat-id", str(oid), "--message-id", str(args.message_id),
             "--clear"], timeout=5)
    _record_and_metric(args, base_dir, run, oid,
                       args.text or f"/{args.command}", text)
    out = {
        "ok": ok,
        "command": args.command,
        "message_ids": (res or {}).get("message_ids") or (
            [(res.get("result") or {}).get("message_id")]
            if res and (res.get("result") or {}).get("message_id") else []),
    }
    if chosen_lang:
        out["language"] = chosen_lang
    return (0 if ok else 1), out


def _handle_approval(args, base_dir, run, oid):
    """Handle single-use approve:<id> / deny:<id> inline buttons (soft approvals only)."""
    import importlib.util
    import re as _re
    cb_id = getattr(args, "callback_id", None)
    lk = i18n.get_lang(base_dir)
    if not cb_id:
        return 2, {"ok": False, "error": "approval requires inline callback"}
    action = getattr(args, "action", "") or ""
    base_a, _, aid = action.partition(":")
    if base_a not in APPROVAL_COMMANDS or not _re.fullmatch(r"ap_[0-9a-f]{16,64}", aid or ""):
        return 2, {"ok": False, "error": "invalid approval callback action"}
    spec = importlib.util.spec_from_file_location(
        "telemuse_approval_store",
        os.path.join(os.path.dirname(os.path.abspath(__file__)), "approval-store.py"),
    )
    astore = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(astore)
    qdir = os.path.join(base_dir, "queue")
    cfg_path = os.path.join(base_dir, "config.json")
    rc, res = astore.decide_record(
        qdir, cfg_path, aid, base_a, oid, str(oid),
        thread_id=None, bot_id=None, source="telegram",
    )
    err = res.get("error") or ""
    summary = str(res.get("summary") or "")[:120]
    if rc == 0 and res.get("status") == "APPROVED":
        toast = i18n.t("approval_approved_toast", lk)
        text = i18n.t("approval_approved", lk, summary=summary or "—", aid=aid)
    elif rc == 0 and res.get("status") == "DENIED":
        toast = i18n.t("approval_denied_toast", lk)
        text = i18n.t("approval_denied", lk, summary=summary or "—", aid=aid)
    elif err == "platform_or_high_risk_requires_app":
        toast = i18n.t("approval_platform_toast", lk)
        text = i18n.t("approval_platform_only", lk)
    elif err == "approval_expired":
        toast = i18n.t("approval_expired_toast", lk)
        text = i18n.t("approval_expired", lk, aid=aid)
    elif err.startswith("already_"):
        toast = i18n.t("approval_already_decided", lk, status=res.get("status", ""))[:64]
        text = i18n.t("approval_already_decided", lk, status=res.get("status", ""))
    else:
        toast = i18n.t("approval_not_found", lk)[:64]
        text = i18n.t("approval_not_found", lk)
    run([sys.executable, "-S", helper_path(base_dir), "answer-callback",
         "--callback-query-id", cb_id, "--text", toast], timeout=8)
    run([sys.executable, "-S", helper_path(base_dir), "remove-keyboard",
         "--chat-id", str(oid), "--message-id", str(args.message_id)], timeout=8)
    send_rc, send_out = _send_mech(args, base_dir, run, oid, text)
    send_out["approval_id"] = aid
    send_out["approval_status"] = res.get("status") or err
    return (0 if rc == 0 and send_rc == 0 else rc or send_rc), send_out


def _bot_username(base_dir, override=None):
    if override:
        return str(override).lstrip("@").strip()
    try:
        with open(os.path.join(base_dir, "config.json"), encoding="utf-8") as fh:
            cfg = json.load(fh)
        return str(cfg.get("bot_username") or "").lstrip("@").strip()
    except (OSError, ValueError, AttributeError):
        return ""


def _send_group_mech(args, base_dir, run, chat_id, text):
    send_argv = [
        sys.executable, "-S", helper_path(base_dir), "send-message",
        "--chat-id", str(chat_id), "--markdown", f"--text={text}",
        "--reply-to-message-id", str(args.message_id),
        "--idempotency-key", f"mech:{chat_id}:{args.message_id}",
    ]
    rc, res = run(send_argv, timeout=60)
    ok = bool(res and res.get("ok"))
    mids = (res or {}).get("message_ids") or (
        [(res.get("result") or {}).get("message_id")]
        if res and (res.get("result") or {}).get("message_id") else []
    )
    return (0 if ok else 1), {
        "ok": ok,
        "command": args.command,
        "chat_id": chat_id,
        "message_ids": mids,
    }


def _handle_group_command(args, base_dir, run, oid):
    cid = int(args.chat_id)
    if not groups.is_group_chat_id(cid):
        return 2, {"ok": False, "error": "group command requires negative group chat_id"}
    lk = i18n.get_lang(base_dir)
    if args.command == "decline_system":
        if not groups.is_installed_group(base_dir, cid):
            return 2, {"ok": False, "error": "group not installed (fail-closed)"}
        return _send_group_mech(args, base_dir, run, cid, i18n.t("group_decline_system", lk))
    fid = getattr(args, "from_id", None)
    if oid is None or fid is None or isinstance(fid, bool) or int(fid) != oid:
        return 2, {"ok": False, "error": "only configured owner may install/uninstall groups"}
    if args.command == "install":
        added, rec = groups.install_group(
            base_dir,
            cid,
            title=getattr(args, "chat_title", "") or "",
            chat_type=getattr(args, "chat_type", "group") or "group",
            installed_by=oid,
        )
        if not added and rec.get("error"):
            return 1, {"ok": False, "command": "install", "error": rec["error"]}
        bot_name = _bot_username(base_dir, getattr(args, "bot_username", None)) or "bot"
        if added and rec.get("_reenabled"):
            msg = i18n.t("group_reenabled", lk)
        elif added:
            msg = i18n.t("group_installed", lk, bot=bot_name)
        else:
            msg = i18n.t("group_already_installed", lk)
        rc, out = _send_group_mech(args, base_dir, run, cid, msg)
        out["installed"] = True
        out["added"] = added
        out["reenabled"] = bool(rec.get("_reenabled"))
        return rc, out
    if args.command == "disableall":
        was_active = groups.is_installed_group(base_dir, cid)
        if was_active:
            # Send confirmation BEFORE pausing so fail-closed helper stays strict.
            rc, out = _send_group_mech(args, base_dir, run, cid, i18n.t("group_disabled_all", lk))
            # Pause fail-closed even if the confirmation send experienced a transient error.
            status, rec = groups.disable_group_temporarily(
                base_dir, cid,
                title=getattr(args, "chat_title", "") or "",
                chat_type=getattr(args, "chat_type", "group") or "group",
                installed_by=oid,
            )
            if status == "error":
                return 1, {"ok": False, "command": "disableall", "error": rec.get("error", "error")}
            out["installed"] = False
            out["enabled"] = False
            out["already_disabled"] = (status == "already_disabled")
            return rc, out
        # Already paused or not installed: keep helper fail-closed (no send, no state pollution).
        status, rec = groups.disable_group_temporarily(
            base_dir, cid,
            title=getattr(args, "chat_title", "") or "",
            chat_type=getattr(args, "chat_type", "group") or "group",
            installed_by=oid,
        )
        if status == "error":
            return 1, {"ok": False, "command": "disableall", "error": rec.get("error", "error")}
        return 0, {
            "ok": True,
            "command": "disableall",
            "chat_id": cid,
            "installed": False,
            "enabled": False,
            "already_disabled": (status == "already_disabled"),
            "not_installed": (status == "not_installed"),
            "message_ids": [],
        }
    if args.command in ("disablefor", "enablefor"):
        if not groups.is_installed_group(base_dir, cid):
            return 2, {"ok": False, "error": "group not installed (fail-closed)"}
        bot_name = _bot_username(base_dir, getattr(args, "bot_username", None))
        _, raw_arg = groups.extract_group_command(getattr(args, "text", "") or "", bot_name)
        parsed = groups.parse_user_target(raw_arg)
        if parsed is None:
            return _send_group_mech(
                args, base_dir, run, cid, i18n.t("group_target_invalid", lk, cmd=args.command)
            )
        t_kind, t_val = parsed
        target_display = str(t_val) if t_kind == "id" else f"@{t_val}"
        blocked_flag = (args.command == "disablefor")
        status, _rec = groups.set_user_blocked(
            base_dir, cid, t_kind, t_val, blocked=blocked_flag,
            owner_id=oid, owner_username=getattr(args, "from_username", "") or "",
        )
        if status == "cannot_disable_owner":
            msg = i18n.t("group_cannot_disable_owner", lk)
        elif status == "limit_reached":
            msg = i18n.t("group_blocklist_full", lk, n=groups.MAX_BLOCKED_PER_GROUP)
        elif status == "updated":
            msg = i18n.t("group_user_disabled" if blocked_flag else "group_user_enabled", lk, target=target_display)
        elif status == "unchanged":
            msg = i18n.t(
                "group_user_already_disabled" if blocked_flag else "group_user_not_disabled",
                lk, target=target_display,
            )
        else:
            return 1, {"ok": False, "command": args.command, "error": status}
        rc, out = _send_group_mech(args, base_dir, run, cid, msg)
        out["target"] = target_display
        out["status"] = status
        return rc, out
    was_active = groups.is_installed_group(base_dir, cid)
    rc, out = (0, {"ok": True, "command": "uninstall", "chat_id": cid, "message_ids": []})
    if was_active:
        # Send confirmation BEFORE uninstalling so fail-closed helper stays strict.
        rc, out = _send_group_mech(args, base_dir, run, cid, i18n.t("group_uninstalled", lk))
    removed = groups.uninstall_group(base_dir, cid)
    out["installed"] = False
    out["removed"] = removed
    return rc, out


def do_mechanical(args, base_dir=BASE_DIR, runner=None):
    run = runner or run_cmd
    oid = owner_id(base_dir)
    if oid is None:
        return 2, {"ok": False,
                   "error": "DM-only: chat_id must equal configured owner_id (fail-closed)"}
    if args.command not in COMMANDS:
        return 2, {"ok": False, "error": f"unknown mechanical command {args.command}"}
    cid = int(args.chat_id)
    if args.command == "uninstall" and cid == oid:
        # Remote group uninstall from owner DM: /uninstall -100...
        import re as _re
        lk = i18n.get_lang(base_dir)
        m = _re.fullmatch(r"/uninstall(?:@[A-Za-z0-9_]+)?\s+(-[0-9]{1,20})",
                          str(getattr(args, "text", "") or "").strip(), _re.IGNORECASE)
        if not m:
            return _send_mech(args, base_dir, run, oid, i18n.t("group_remote_invalid", lk))
        target_gid = int(m.group(1))
        removed = groups.uninstall_group(base_dir, target_gid)
        msg = (
            i18n.t("group_remote_uninstalled", lk, cid=target_gid)
            if removed else i18n.t("group_not_installed", lk)
        )
        rc, out = _send_mech(args, base_dir, run, oid, msg)
        out["target_group_id"] = target_gid
        out["removed"] = removed
        return rc, out
    if args.command in GROUP_OWNER_COMMANDS:
        return _handle_group_command(args, base_dir, run, oid)
    if args.command == "decline_system" and groups.is_group_chat_id(cid):
        return _handle_group_command(args, base_dir, run, oid)
    if cid != oid:
        return 2, {"ok": False,
                   "error": "DM-only: chat_id must equal configured owner_id (fail-closed)"}
    if args.command in EXPORT_COMMANDS:
        return do_export(args, base_dir=base_dir, runner=runner)
    if args.command in APPROVAL_COMMANDS:
        return _handle_approval(args, base_dir, run, oid)
    if args.command == "lang":
        return _handle_lang(args, base_dir, run, oid)
    now = time.time()
    if args.command == "stop":
        write_stop_marker(base_dir, oid, args.message_id,
                          args.tg_date or now, landed_at=args.landed_at or now)
    if getattr(args, "callback_id", None):
        run([sys.executable, "-S", helper_path(base_dir), "answer-callback",
             "--callback-query-id", args.callback_id], timeout=8)
        run([sys.executable, "-S", helper_path(base_dir), "remove-keyboard",
             "--chat-id", str(oid), "--message-id", str(args.message_id)],
            timeout=8)
    text = build_text(args.command, base_dir, tg_date=args.tg_date, now=now,
                      runner=run, chat_id=oid)
    buttons = i18n.lang_buttons(i18n.get_lang_state(base_dir)) if args.command == "start" else None
    return _send_mech(args, base_dir, run, oid, text, buttons=buttons)


def _record_and_metric(args, base_dir, run, oid, user_text, assistant_text):
    for role, turn_text in (("user", user_text),
                            ("assistant", assistant_text)):
        run([sys.executable, "-S", os.path.join(base_dir, "bin", "record-state.py"),
             "--record", "--chat-id", str(oid),
             "--message-id", str(args.message_id), "--role", role,
             f"--text={turn_text}",
             "--state-dir", os.path.join(base_dir, "state"),
             "--config", os.path.join(base_dir, "config.json")], timeout=30)
    metric = [sys.executable, "-S", os.path.join(base_dir, "bin", "metrics.py"),
              "--metrics-file", os.path.join(base_dir, "queue", "metrics.jsonl"),
              "record", "--chat-id", str(oid),
              "--message-id", str(args.message_id), "--mode", "mechanical",
              "--kind", "callback" if getattr(args, "callback_id", None)
              else "mechanical",
              "--replied-at", str(time.time())]
    if args.tg_date and not getattr(args, "callback_id", None):
        metric += ["--tg-date", str(args.tg_date)]
    if args.landed_at:
        metric += ["--landed-at", str(args.landed_at)]
    try:
        import status as _status
        _key = (f"cb:{args.callback_id}" if getattr(args, "callback_id", None)
                else f"m:{oid}:{args.message_id}")
        _ack = _status.read_ack(base_dir, _key)
        if _ack:
            metric += ["--ack-at", str(_ack)]
    except (ImportError, OSError, ValueError, TypeError):
        pass
    run(metric, timeout=30)


def main(argv=None):
    ap = argparse.ArgumentParser(description="No-wake mechanical bridge commands")
    ap.add_argument("--command", required=True, choices=COMMANDS)
    ap.add_argument("--chat-id", required=True, type=int)
    ap.add_argument("--message-id", required=True, type=int)
    ap.add_argument("--tg-date", type=float, default=None)
    ap.add_argument("--landed-at", type=float, default=None)
    ap.add_argument("--text", default="")
    ap.add_argument("--callback-id", default=None)
    ap.add_argument("--action", default="",
                    help="full callback action (export_md:<id> or lang:fa|en)")
    ap.add_argument("--from-id", type=int, default=None,
                    help="sender user id (required for group /install and /uninstall)")
    ap.add_argument("--from-username", default="",
                    help="sender username (used to prevent /disablefor @owner)")
    ap.add_argument("--chat-title", default="",
                    help="sanitized group title (for /install)")
    ap.add_argument("--chat-type", default="group",
                    help="group or supergroup (for /install)")
    ap.add_argument("--bot-username", default="",
                    help="bot username without @ (for /install confirmation text)")
    ap.add_argument("--base-dir", default=BASE_DIR)
    args = ap.parse_args(argv)
    rc, out = do_mechanical(args, base_dir=args.base_dir)
    print(json.dumps(out, ensure_ascii=False))
    return rc


if __name__ == "__main__":
    sys.exit(main())
