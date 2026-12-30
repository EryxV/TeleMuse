#!/usr/bin/env python3
"""No-wake mechanical commands for the DM-only Telegram bridge.

/ping, /help, /health and /stop are answered by the hook/router path
without waking the model (zero tokens, sub-second to ~1s):

  mechanical.py --command ping --chat-id <owner> --message-id <mid> \
      [--tg-date <ts>] [--landed-at <ts>] [--text '/ping']

The router classifies these commands and (for /stop) synchronously
writes queue/stop.json before the hook backgrounds this script, so an
in-flight worker's reply.py sees the marker even if this confirmation
send is slow. /stop's stopped_at is the command's tg_date: messages
sent after it resume normally.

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
COMMANDS = ("ping", "help", "health", "stop", "status", "memory",
            "decline_system", "export_md", "export_file")
EXPORT_COMMANDS = ("export_md", "export_file")

HELP_TEXT = (
    "🤖 **دستورهای فوری** (بدون مصرف توکن)\n\n"
    "• /ping — تست زنده‌بودن پل و سرعت رسیدن پیام\n"
    "• /status — وضعیت صف، گفتگو و پردازشگر گرم\n"
    "• /health — گزارش کامل سلامت، واچ‌داگ و تأخیر\n"
    "• /memory — قانون‌های یادگرفته‌شده از تلگرام\n"
    "• /stop — توقف پاسخ در حال آماده‌سازی\n"
    "• /help — همین راهنما\n\n"
    "هر پیام معمولی را خودم جواب می‌دهم.\n"
    "🔒 دستورهای ترمینال و سرور (VPS/VM) میوز از تلگرام اجرا نمی‌شوند؛ "
    "آن‌ها را داخل **اپ میوز (چت اصلی)** انجام دهید."
)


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


def learned_memory_text(base_dir, memory_file=None):
    """Read-only view of ## Learned via Telegram with secret redaction."""
    sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
    import memory_bridge
    path = memory_file or os.path.join(os.path.expanduser("~"), "MEMORY.md")
    try:
        flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0)
        fd = os.open(path, flags)
        with os.fdopen(fd, "r", encoding="utf-8") as fh:
            raw = fh.read()
    except OSError:
        return "🧠 هنوز حافظهٔ مشترکی پیدا نشد."
    sliced = memory_bridge._section_slice(raw)
    if sliced is None:
        return "🧠 هنوز هیچ قانونی از تلگرام ثبت نشده."
    _, sec_body, _ = sliced
    items = [ln.strip() for ln in sec_body.splitlines() if ln.strip().startswith("- [")]
    if not items:
        return "🧠 هنوز هیچ قانونی از تلگرام ثبت نشده."
    lines = [f"🧠 **قانون‌های یادگرفته‌شده از تلگرام** ({len(items)} مورد):"]
    for ln in items[:15]:
        clean = ln[2:].strip() if ln.startswith("- ") else ln
        lines.append(f"• {_scrub_secret_text(clean)[:280]}")
    if len(items) > 15:
        lines.append(f"… و {len(items) - 15} مورد قدیمی‌تر.")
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
    with open(path + ".lock", "a+", encoding="utf-8") as lock_fh:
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


def _fmt_duration_fa(secs):
    s = max(0, int(round(secs)))
    if s < 60:
        return f"{s} ثانیه"
    m, rem = divmod(s, 60)
    if m < 60:
        return f"{m} دقیقه و {rem} ثانیه" if rem and m < 5 else f"{m} دقیقه"
    h, m_rem = divmod(m, 60)
    return f"{h} ساعت و {m_rem} دقیقه" if m_rem else f"{h} ساعت"


def _fmt_stats(label, group):
    if not group or not group.get("count"):
        return f"• {label}: هنوز داده‌ای ثبت نشده"
    e2e = group.get("e2e_s") or {}
    ack = group.get("ack_lag_s") or {}
    parts = [f"• {label} ({group['count']} پیام): "
             f"میانه {e2e.get('p50', '—')} ثانیه · صدک ۹۵: {e2e.get('p95', '—')} ثانیه"]
    if ack and ack.get("p50") is not None:
        parts.append(f"ری‌اکشن: {ack.get('p50')} ثانیه")
    last = group.get("last") or {}
    if last.get("reply_lag_s") is not None:
        parts.append(f"آخرین پاسخ: {last['reply_lag_s']} ثانیه")
    return " · ".join(parts)


def build_text(command, base_dir, tg_date=None, now=None, runner=None,
               chat_id=None):
    now = now or time.time()
    run = runner or run_cmd
    counts = queue_info(base_dir, now)
    hb_age = heartbeat_age(base_dir, now)
    hb = f"{_fmt_duration_fa(hb_age)} پیش" if hb_age is not None else "نامشخص"
    queue_line = (f"• صف: {counts['PENDING']} منتظر · "
                  f"{counts['PROCESSING']} در حال پردازش · "
                  f"{counts['RETRY']} تلاش مجدد")
    if counts.get("oldest_processing_age_s") is not None:
        queue_line += f" (قدیمی‌ترین: {_fmt_duration_fa(counts['oldest_processing_age_s'])})"
    dl_total = counts.get("DEAD_LETTER") or 0
    dl_recent = counts.get("DEAD_LETTER_24H") or 0
    if command == "help":
        return HELP_TEXT
    if command == "memory":
        return learned_memory_text(base_dir)
    if command == "stop":
        return ("⏹ پاسخ در حال آماده‌سازی متوقف شد.\n"
                "هر وقت خواستی ادامه بدیم، دوباره پیام بده.")
    if command == "decline_system":
        return ("🔒 دستورهای مربوط به ترمینال و سرور (VPS/VM) میوز، اجرای کامند، "
                "مدیریت فایل یا پکیج، و تغییر تنظیمات پل از طریق تلگرام اجرا نمی‌شوند.\n"
                "لطفاً این کار را مستقیم از **اپ میوز (چت اصلی)** انجام یا تأیید کنید.")
    if command == "ping":
        valid_tg = (isinstance(tg_date, (int, float))
                    and not isinstance(tg_date, bool) and tg_date > 0)
        lines = ["🏓 **پینگ! پل آنلاین است.**"]
        if valid_tg:
            lines.append(f"• زمان رسیدن پیام: حدود {max(0, round(now - tg_date, 1))} ثانیه")
        lines.append(f"• آخرین بررسی تلگرام: {hb}")
        active_q = counts["PENDING"] + counts["PROCESSING"] + counts["RETRY"]
        if active_q > 0:
            lines.append(queue_line)
        if counts.get("paused"):
            lines.append("• ⏸ پل موقتاً متوقف است.")
        if dl_recent > 0:
            lines.append(f"• هشدار: {dl_recent} پیام در ۲۴ ساعت اخیر ناموفق بوده (جزئیات در /health).")
        return "\n".join(lines)
    if command == "status":
        sess = session_info(base_dir, chat_id) if chat_id else {}
        lines = ["📋 **وضعیت پل**",
                 f"• آخرین بررسی تلگرام: {hb}", queue_line]
        if dl_total > 0:
            extra = (f" ({dl_recent} مورد در ۲۴ ساعت اخیر)"
                     if dl_recent > 0 else " (مربوط به گذشته)")
            lines.append(f"• بایگانی ناموفق: {dl_total} مورد{extra}")
        if counts.get("paused"):
            lines.append("• ⏸ پل موقتاً با `bridge.stop` متوقف است.")
        lines.append(f"• پردازشگر گرم: {'فعال' if counts.get('warm_active') else 'غیرفعال'}")
        if sess:
            sess_line = f"• گفتگو: {sess['turns']} پیام اخیر"
            sid = sess.get("session_id")
            if sid and sid != "—":
                sess_line += f" · نشست `{sid}`"
            lines.append(sess_line)
        rc, summary = run(
            [sys.executable, "-S", os.path.join(base_dir, "bin", "metrics.py"),
             "--metrics-file", os.path.join(base_dir, "queue", "metrics.jsonl"),
             "summary", "--window", "20"], timeout=10)
        if isinstance(summary, dict) and summary.get("model"):
            lines.append(_fmt_stats("پاسخ مدل", summary.get("model")))
        return "\n".join(lines)
    if command == "health":
        rc, summary = run(
            [sys.executable, "-S", os.path.join(base_dir, "bin", "metrics.py"),
             "--metrics-file", os.path.join(base_dir, "queue", "metrics.jsonl"),
             "summary", "--window", "20"], timeout=10)
        wd_age = counts.get("watchdog_age_s")
        wd_label = (f"{_fmt_duration_fa(wd_age)} پیش"
                    if wd_age is not None else "هنوز اجرا نشده")
        lines = ["🩺 **سلامت پل تلگرام**",
                 f"• آخرین بررسی تلگرام: {hb}",
                 f"• آخرین بررسی واچ‌داگ: {wd_label}",
                 queue_line]
        if dl_total > 0:
            extra = (f" ({dl_recent} مورد در ۲۴ ساعت اخیر)"
                     if dl_recent > 0 else " (همه قدیمی — خطای جدیدی نیست)")
            lines.append(f"• بایگانی ناموفق: {dl_total} مورد{extra}")
        lines.append(f"• پردازشگر گرم: {'فعال' if counts.get('warm_active') else 'غیرفعال'}")
        lines.append("• حلقهٔ پیوسته (lease نه‌دقیقه‌ای) فعال است و واچ‌داگ هر ۲ دقیقه "
                     "فقط برای بیدار کردن VM خوابیده اجرا می‌شود.")
        if counts.get("paused"):
            lines.append("• ⏸ هشدار: پل با `queue/bridge.stop` متوقف است.")
        if isinstance(summary, dict) and summary.get("count"):
            lines.append(_fmt_stats("مدل", summary.get("model")))
            lines.append(_fmt_stats("دستورهای فوری", summary.get("mechanical")))
        else:
            lines.append("• هنوز آمار تأخیری ثبت نشده.")
        return "\n".join(lines)
    return HELP_TEXT

def do_export(args, base_dir=BASE_DIR, runner=None):
    """Mechanical export button: revalidate archive entry + hash, write
    the file under outbox/exports/ (an allowed send root), verify the
    written bytes hash-match, and send with a FRESH one-time export
    button row. The button only re-sends the owner's own reply text."""
    import hashlib
    import re as _re
    run = runner or run_cmd
    oid = owner_id(base_dir)
    if oid is None or int(args.chat_id) != oid:
        return 2, {"ok": False, "error": "DM-only fail-closed"}
    action = getattr(args, "action", "") or ""
    base_action, _, entry_id = action.partition(":")
    if base_action != args.command or not _re.fullmatch(
            r"[A-Za-z0-9_-]{8,64}", entry_id or ""):
        return 2, {"ok": False, "error": "invalid export action"}
    sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
    import sent_archive
    entry = sent_archive.load_valid(base_dir, entry_id, oid)
    if entry is None:
        # Honest, visible failure instead of silence: toast + keyboard
        # removal + a reply message (reply-not-found fallback in helper).
        if getattr(args, "callback_id", None):
            run([sys.executable, "-S", helper_path(base_dir), "answer-callback",
                 "--callback-query-id", args.callback_id,
                 "--text", "این خروجی منقضی شده 📄"], timeout=8)
            run([sys.executable, "-S", helper_path(base_dir), "remove-keyboard",
                 "--chat-id", str(oid), "--message-id", str(args.message_id)],
                timeout=8)
        run([sys.executable, "-S", helper_path(base_dir), "send-message",
             "--chat-id", str(oid), "--text",
             "📄 این خروجی دیگه در دسترس نیست (منقضی شده)؛ اگه لازمش داری دوباره بگو تا بفرستم.",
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
    # Path revalidation: must stay under outbox/exports, no symlink.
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
                   "--caption", "📄 خروجی پاسخ قبلی",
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


def do_mechanical(args, base_dir=BASE_DIR, runner=None):
    run = runner or run_cmd
    oid = owner_id(base_dir)
    if oid is None or int(args.chat_id) != oid:
        return 2, {"ok": False,
                   "error": "DM-only: chat_id must equal configured owner_id (fail-closed)"}
    if args.command not in COMMANDS:
        return 2, {"ok": False, "error": f"unknown mechanical command {args.command}"}
    if args.command in EXPORT_COMMANDS:
        return do_export(args, base_dir=base_dir, runner=runner)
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
    send_argv = [sys.executable, "-S", helper_path(base_dir), "send-message",
                 "--chat-id", str(oid), "--markdown", f"--text={text}",
                 "--reply-to-message-id", str(args.message_id),
                 "--idempotency-key",
                 f"mech:{oid}:{getattr(args, 'callback_id', None) or args.message_id}"]
    rc, res = run(send_argv, timeout=60)
    ok = bool(res and res.get("ok"))
    if not ok:
        # Turns/metrics only on success: a failed mechanical send must
        # not fabricate a conversation turn or a latency sample.
        return 1, {"ok": False, "command": args.command, "message_ids": []}
    if getattr(args, "callback_id", None):
        run([sys.executable, "-S", helper_path(base_dir), "react",
             "--chat-id", str(oid), "--message-id", str(args.message_id),
             "--clear"], timeout=5)
    _record_and_metric(args, base_dir, run, oid,
                       args.text or f"/{args.command}", text)
    return (0 if ok else 1), {"ok": ok, "command": args.command,
                              "message_ids": (res or {}).get("message_ids") or
                              ([(res.get("result") or {}).get("message_id")]
                               if res and (res.get("result") or {}).get("message_id")
                               else [])}


def _record_and_metric(args, base_dir, run, oid, user_text, assistant_text):
    # Record turns + metric best-effort; the send already happened.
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
        sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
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
                    help="full callback action (export_md:<id>)")
    ap.add_argument("--base-dir", default=BASE_DIR)
    args = ap.parse_args(argv)
    rc, out = do_mechanical(args, base_dir=args.base_dir)
    print(json.dumps(out, ensure_ascii=False))
    return rc


if __name__ == "__main__":
    sys.exit(main())
