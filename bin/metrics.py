#!/usr/bin/env python3
"""End-to-end hook latency metrics recorder & reporter.

Tracks real timings per handled Telegram message:
  - poll_lag_s:  landed_at - tg_date   (Telegram -> poll script landing)
  - wake_lag_s:  woken_at  - landed_at (queue wait -> worker wake)
  - reply_lag_s: replied_at - woken_at (worker execution -> reply sent)
  - e2e_s:       replied_at - tg_date  (full user-perceived latency)

Usage:
  metrics.py record --chat-id <id> --message-id <mid> --tg-date <ts>
                    --landed-at <ts> --woken-at <ts> [--replied-at <ts>] [--mode direct|escalated|warm]
  metrics.py summary [--window 100] [--metrics-file <path>]
"""
import argparse
import fcntl
import json
import os
import sys
import tempfile
import time

DEFAULT_METRICS = os.path.expanduser("~/workspace/telegram-bridge/queue/metrics.jsonl")
MAX_ENTRIES = 500


def _percentile(sorted_vals, pct):
    """Nearest-rank percentile."""
    if not sorted_vals:
        return None
    import math
    rank = max(1, math.ceil(pct / 100.0 * len(sorted_vals)))
    return round(sorted_vals[min(rank, len(sorted_vals)) - 1], 2)


def record_metric(path, entry):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    import stat as _stat
    lock_path = path + ".lock"
    _lfd = os.open(lock_path, os.O_CREAT | os.O_RDWR | getattr(os, "O_NOFOLLOW", 0), 0o600)
    if not _stat.S_ISREG(os.fstat(_lfd).st_mode):
        os.close(_lfd)
        raise OSError("lock path is not a regular file")
    with os.fdopen(_lfd, "r+", encoding="utf-8") as lfh:
        fcntl.flock(lfh.fileno(), fcntl.LOCK_EX)
        try:
            lines = []
            if os.path.islink(path):
                raise OSError("metrics path is a symlink")
            if os.path.isfile(path):
                with open(path, encoding="utf-8") as fh:
                    lines = [ln for ln in fh.read().splitlines() if ln.strip()]
            lines.append(json.dumps(entry, ensure_ascii=False))
            lines = lines[-MAX_ENTRIES:]
            fd, tmp = tempfile.mkstemp(dir=os.path.dirname(path) or ".", prefix=".metrics-", suffix=".jsonl")
            try:
                with os.fdopen(fd, "w", encoding="utf-8") as fh:
                    fh.write("\n".join(lines) + "\n")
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
        finally:
            fcntl.flock(lfh.fileno(), fcntl.LOCK_UN)


MODEL_MODES = ("direct", "warm", "escalated", "callback")
MECHANICAL_MODES = ("mechanical",)


def _valid_row(r):
    """Exclude synthetic/invalid rows from every statistic.

    Synthetic test rows (message_id "0"), explicitly invalid rows, and
    rows with impossible ordering (replied before tg_date, poll lag over
    a day) never pollute /health again. Callback rows recorded before
    the tg_date fix carry kind absent + poll_lag from the button
    message date; new callback rows omit tg_date entirely.
    """
    if not isinstance(r, dict):
        return False
    if str(r.get("message_id")) in ("0", "", "None"):
        return False
    if r.get("valid") is False or r.get("synthetic"):
        return False
    tg, rep = r.get("tg_date"), r.get("replied_at")
    if isinstance(tg, bool) or isinstance(rep, bool):
        return False
    if isinstance(tg, (int, float)) and isinstance(rep, (int, float)):
        if rep < tg or rep - tg > 86400:
            return False
    return True


def _group_stats(rows):
    out = {"count": len(rows)}
    for key in ("poll_lag_s", "ack_lag_s", "wake_lag_s", "reply_lag_s", "e2e_s"):
        vals = sorted(r[key] for r in rows
                      if isinstance(r.get(key), (int, float))
                      and not isinstance(r.get(key), bool)
                      and r[key] >= 0)
        if vals:
            out[key] = {"n": len(vals), "p50": _percentile(vals, 50),
                        "p95": _percentile(vals, 95),
                        "max": round(vals[-1], 2)}
    if rows:
        last = rows[-1]
        out["last"] = {k: last[k] for k in
                       ("ts", "mode", "kind", "media_kind", "poll_lag_s", "ack_lag_s",
                        "wake_lag_s", "reply_lag_s", "e2e_s", "tg_date",
                        "landed_at", "ack_at", "woken_at", "replied_at")
                       if k in last}
    return out


def summarize(path, window):
    if not os.path.isfile(path):
        return {"count": 0}
    rows = []
    with open(path, encoding="utf-8") as fh:
        for ln in fh:
            ln = ln.strip()
            if not ln:
                continue
            try:
                rows.append(json.loads(ln))
            except ValueError:
                continue
    if window <= 0:
        return {"count": 0}
    rows = [r for r in rows if _valid_row(r)]
    if not rows:
        return {"count": 0, "model": {"count": 0},
                "mechanical": {"count": 0}}
    model = [r for r in rows if r.get("mode") in MODEL_MODES][-window:]
    mech = [r for r in rows if r.get("mode") in MECHANICAL_MODES][-window:]
    out = {"count": len(model) + len(mech),
           "model": _group_stats(model),
           "mechanical": _group_stats(mech)}
    # Backward-compatible top-level view = model rows only (never mixed
    # with mechanical again).
    for key in ("poll_lag_s", "ack_lag_s", "wake_lag_s", "reply_lag_s", "e2e_s"):
        if key in out["model"]:
            out[key] = out["model"][key]
    if "last" in out["model"]:
        out["last"] = out["model"]["last"]
    return out


def main():
    ap = argparse.ArgumentParser(description="Telegram bridge latency metrics")
    ap.add_argument("--metrics-file", default=DEFAULT_METRICS)
    sub = ap.add_subparsers(dest="cmd", required=True)

    p_rec = sub.add_parser("record")
    p_rec.add_argument("--chat-id", required=True)
    p_rec.add_argument("--message-id", required=True)
    p_rec.add_argument("--tg-date", type=float, default=None)
    p_rec.add_argument("--landed-at", type=float, default=None)
    p_rec.add_argument("--woken-at", type=float, default=None)
    p_rec.add_argument("--replied-at", type=float, default=None)
    p_rec.add_argument("--ack-at", type=float, default=None)
    p_rec.add_argument("--kind", choices=["message", "callback", "mechanical"], default="message")
    p_rec.add_argument("--mode", choices=["direct", "warm", "escalated", "mechanical", "callback"], default="direct")
    p_rec.add_argument("--media-kind", default="text",
                       choices=["text", "photo", "animation", "video",
                                "video_note", "voice", "audio", "sticker",
                                "document", "callback", "mechanical",
                                "service", "none", "location", "venue",
                                "contact", "poll", "dice", "story"])

    p_sum = sub.add_parser("summary")
    p_sum.add_argument("--window", type=int, default=100)

    args = ap.parse_args()
    if args.cmd == "record":
        now = args.replied_at if args.replied_at is not None else time.time()
        entry = {
            "ts": round(now, 2),
            "chat_id": str(args.chat_id),
            "message_id": str(args.message_id),
            "mode": args.mode,
            "kind": args.kind,
            "media_kind": args.media_kind,
        }
        # Raw per-item timestamps so doctor/reporting can attribute lag
        # to poll vs queue vs worker without recomputing from lags alone.
        for key, val in (("tg_date", args.tg_date), ("landed_at", args.landed_at),
                         ("ack_at", args.ack_at),
                         ("woken_at", args.woken_at), ("replied_at", now)):
            if val is not None:
                entry[key] = round(float(val), 2)
        if args.tg_date is not None and args.landed_at is not None:
            entry["poll_lag_s"] = round(max(0.0, args.landed_at - args.tg_date), 2)
        if args.tg_date is not None and args.ack_at is not None:
            entry["ack_lag_s"] = round(max(0.0, args.ack_at - args.tg_date), 2)
        elif args.landed_at is not None and args.ack_at is not None:
            entry["ack_lag_s"] = round(max(0.0, args.ack_at - args.landed_at), 2)
        if args.landed_at is not None and args.woken_at is not None:
            entry["wake_lag_s"] = round(max(0.0, args.woken_at - args.landed_at), 2)
        if args.woken_at is not None:
            entry["reply_lag_s"] = round(max(0.0, now - args.woken_at), 2)
        if args.tg_date is not None:
            entry["e2e_s"] = round(max(0.0, now - args.tg_date), 2)
        record_metric(args.metrics_file, entry)
        print(json.dumps(entry, ensure_ascii=False))
        return 0

    print(json.dumps(summarize(args.metrics_file, args.window), ensure_ascii=False))
    return 0


if __name__ == "__main__":
    sys.exit(main())
