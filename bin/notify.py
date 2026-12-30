#!/usr/bin/env python3
"""Proactive notification / push CLI for telegram-muse-bridge.

Lets Meta Muse background tasks, long-running main sessions, watchdogs, or
external scripts proactively push task completions, alerts, and reminders
to Telegram without manually tracking chat_id / thread_id / formatting.

Usage:
  notify.py --level info|done|warn|critical --title "Task Done" --text "Details..."
            [--chat-id <id>] [--thread-id <tid>] [--dedupe-key <key>]
            [--file <path> | --photo <path> | --video <path>]
            [--config <path>] [--helper <path>] [--force]
"""
import argparse
import json
import re
import os
import subprocess
import sys
from datetime import datetime
from zoneinfo import ZoneInfo

TEHRAN = ZoneInfo("Asia/Tehran")  # name kept for compatibility
DEFAULT_CONFIG = os.path.expanduser("~/workspace/telegram-bridge/config.json")
def _default_helper():
    installed = os.path.expanduser(
        "~/workspace/custom-connectors/custom.telegram-bot/bin/telegram_bot.py")
    if os.path.isfile(installed):
        return installed
    return os.path.expanduser(
        "~/workspace/telegram-bridge/custom-connectors/custom.telegram-bot/bin/telegram_bot.py")


DEFAULT_HELPER = _default_helper()

def _redact(text):
    out = re.sub(r"hsurr:[^\s/\"']+", "hsurr:[redacted]", str(text))
    out = re.sub(r"\b\d{5,}:[A-Za-z0-9_-]{30,}\b", "[redacted-token]", out)
    out = re.sub(r"/bot[^/\s\"']+/", "/bot[redacted]/", out)
    out = re.sub(r"(?i)(authorization\s*[:=]\s*bearer\s+)\S+", r"\1<redacted>", out)
    out = re.sub(r"(?i)\b(token|api[_-]?key|password|passwd|secret)\b(\s*[:=]\s*)\S+",
                 r"\1\2<redacted>", out)
    return re.sub(r"(https?://)[^/@\s:]+:[^/@\s]+@", r"\1<redacted>@", out)


LEVEL_ICONS = {
    "info": "ℹ️",
    "done": "✅",
    "warn": "⚠️",
    "critical": "🚨",
}


def _in_quiet_hours(quiet_spec, now_dt=None, tz_name="Asia/Tehran"):
    """Check if current local HH:MM falls inside 'HH:MM-HH:MM' (supports midnight wrap)."""
    if not quiet_spec or "-" not in str(quiet_spec):
        return False
    try:
        start_s, end_s = [p.strip() for p in str(quiet_spec).split("-", 1)]
        sh, sm = [int(x) for x in start_s.split(":")]
        eh, em = [int(x) for x in end_s.split(":")]
    except ValueError:
        return False
    if now_dt is None:
        try:
            tz = ZoneInfo(tz_name) if tz_name else TEHRAN
        except Exception:
            tz = TEHRAN
        now_dt = datetime.now(tz)
    cur = now_dt.hour * 60 + now_dt.minute
    start = sh * 60 + sm
    end = eh * 60 + em
    if not (0 <= sh <= 23 and 0 <= eh <= 23 and 0 <= sm <= 59 and 0 <= em <= 59):
        return False
    if start == end:
        return False
    if start < end:
        return start <= cur < end
    return cur >= start or cur < end


def _load_cfg(path):
    if not os.path.isfile(path):
        return {}
    try:
        with open(path, encoding="utf-8") as fh:
            data = json.load(fh)
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


def main():
    ap = argparse.ArgumentParser(description="Proactive Telegram push notifier for Muse")
    ap.add_argument("--level", choices=["info", "done", "warn", "critical"], default="info")
    ap.add_argument("--title", default="")
    ap.add_argument("--text", required=True)
    ap.add_argument("--chat-id", default=None)
    ap.add_argument("--thread-id", type=int, default=None)
    ap.add_argument("--dedupe-key", default=None)
    ap.add_argument("--file", dest="file_path", default=None)
    ap.add_argument("--photo", dest="photo_path", default=None)
    ap.add_argument("--video", dest="video_path", default=None)
    ap.add_argument("--force", action="store_true", help="bypass quiet_hours")
    ap.add_argument("--config", default=DEFAULT_CONFIG)
    ap.add_argument("--helper", default=DEFAULT_HELPER)
    args = ap.parse_args()

    cfg = _load_cfg(args.config)
    ncfg = cfg.get("notifications") or {}

    owner_raw = (cfg.get("security") or {}).get("owner_id") if isinstance(cfg.get("security"), dict) else None
    owner = owner_raw if isinstance(owner_raw, int) and not isinstance(owner_raw, bool) and owner_raw > 0 else None
    if owner is None:
        print(json.dumps({"ok": False, "error": "DM-only fail-closed: security.owner_id not configured"}))
        return 2

    chat_id = args.chat_id or ncfg.get("default_chat_id")
    if not chat_id:
        print(json.dumps({"ok": False, "error": "no chat_id provided and notifications.default_chat_id is unset"}))
        return 2
    if isinstance(chat_id, bool) or not str(chat_id).strip().isdigit() or int(str(chat_id).strip()) != owner:
        print(json.dumps({"ok": False, "error": "DM-only fail-closed: chat_id must equal security.owner_id"}))
        return 2
    chat_id = owner

    thread_id = None  # threads are disabled in DM-only mode

    quiet_hours = ncfg.get("quiet_hours") or ""
    tz_name = str(cfg.get("timezone") or "Asia/Tehran")
    if not args.force and args.level != "critical" and _in_quiet_hours(quiet_hours, tz_name=tz_name):
        print(json.dumps({"ok": True, "suppressed": True, "reason": f"quiet_hours ({quiet_hours})"}))
        return 0

    icon = LEVEL_ICONS[args.level]
    prefix = (cfg.get("response_prefix") or "").strip()
    header = f"{icon} **{args.title}**" if args.title else icon
    body = f"{header}\n\n{args.text}" if args.title else f"{icon} {args.text}"
    if prefix:
        body = f"{prefix} {body}"

    cmd = [sys.executable, "-S", args.helper, "send-message", "--chat-id", str(chat_id), "--markdown", f"--text={body}"]
    if thread_id is not None:
        cmd += ["--message-thread-id", str(thread_id)]
    if args.dedupe_key:
        cmd += ["--idempotency-key", f"notify:{args.dedupe_key}"]

    try:
        proc = subprocess.run(cmd, capture_output=True, text=True, timeout=120)
    except (subprocess.TimeoutExpired, OSError) as exc:
        print(json.dumps({"ok": False, "error": _redact(str(exc))[:300]}))
        return 1
    if proc.returncode != 0:
        print(json.dumps({"ok": False, "error": _redact(proc.stderr.strip() or proc.stdout.strip())[:300]}))
        return 1

    try:
        text_result = json.loads(proc.stdout)
    except ValueError:
        text_result = {"ok": False, "raw": _redact(proc.stdout)[:200]}
    res = {"ok": bool(text_result.get("ok")) if isinstance(text_result, dict) else False,
           "text_result": text_result}

    # Optional media attachment push
    media_ops = [
        ("send-file", args.file_path),
        ("send-photo-file", args.photo_path),
        ("send-video-file", args.video_path),
    ]
    for subcmd, mpath in media_ops:
        if not mpath:
            continue
        mcmd = [sys.executable, "-S", args.helper, subcmd, "--chat-id", str(chat_id), "--path", mpath]
        if thread_id is not None:
            mcmd += ["--message-thread-id", str(thread_id)]
        if args.title:
            mcmd += [f"--caption={icon} {args.title}"]
        try:
            mp = subprocess.run(mcmd, capture_output=True, text=True, timeout=300)
        except (subprocess.TimeoutExpired, OSError) as exc:
            res[subcmd] = {"ok": False, "error": _redact(str(exc))[:300]}
            res["ok"] = False
            continue
        try:
            res[subcmd] = json.loads(mp.stdout) if mp.returncode == 0 else {
                "ok": False,
                "error": _redact(mp.stderr.strip() or mp.stdout.strip())[:300],
            }
        except ValueError:
            res[subcmd] = {"ok": False, "error": "helper returned non-JSON output"}
        if not (isinstance(res[subcmd], dict) and res[subcmd].get("ok")):
            res["ok"] = False

    print(json.dumps(res, ensure_ascii=False))
    return 0 if res["ok"] else 1


if __name__ == "__main__":
    sys.exit(main())
