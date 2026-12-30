#!/usr/bin/env bash
# watchdog.sh — Telegram bridge health check & sleep-gap tracker.
# Usage: watchdog.sh
# Prints one line and exits 0 when healthy/paused, 1 when stale.
#   OK:        last liveness (max of ts/beat_at/last_ok_at) <90s ago
#              (poll ~50s, heartbeat touched at poll start and end).
#   PAUSED:    queue/bridge.stop exists (intentional maintenance pause).
#   STALE:     no heartbeat file, or last liveness >=90s ago
#              (VM likely scaled to zero while the Muse app was closed).
#   RECOVERED: previously STALE, heartbeat fresh again (records last_gap_s
#              and recovery_count in watchdog-state.json).
# Must be scheduled via Muse's OWN cron/scheduler (every 2 minutes) — a
# standard Linux crontab freezes along with the VM and will NOT wake it.
set -euo pipefail

QUEUE_DIR="${TELEGRAM_BRIDGE_QUEUE_DIR:-$HOME/workspace/telegram-bridge/queue}"
mkdir -p "$QUEUE_DIR"
HEARTBEAT="$QUEUE_DIR/heartbeat.json"
PENDING="$QUEUE_DIR/pending.json"
STATE_FILE="$QUEUE_DIR/watchdog-state.json"
STOP_FILE="$QUEUE_DIR/bridge.stop"
STALE_SECS=90

now="$(date +%s)"

if [[ -f "$STOP_FILE" ]]; then
  ( umask 077; printf '{"status": "paused", "ts": %s}\n' "$now" > "$STATE_FILE.tmp.$$" ) \
    && mv "$STATE_FILE.tmp.$$" "$STATE_FILE"
  echo "PAUSED: bridge paused by queue/bridge.stop"
  exit 0
fi

last_ts=0
if [[ -s "$HEARTBEAT" ]]; then
  last_ts="$(jq -r '[.ts, .beat_at, .last_ok_at] | map(select(type=="number")) | max // 0' "$HEARTBEAT" 2>/dev/null || echo 0)"
  [[ "$last_ts" =~ ^[0-9]+$ ]] || last_ts=0
fi
age=$((now - last_ts))

q_summary=""
if [[ -s "$PENDING" ]]; then
  q_summary="$(jq -r '
    if type == "array" then
      "queued=" + ([.[] | select(.status == "PENDING" or .status == "queued")] | length | tostring)
      + " processing=" + ([.[] | select(.status == "PROCESSING" or .status == "inflight")] | length | tostring)
      + " retry=" + ([.[] | select(.status == "RETRY")] | length | tostring)
    else "" end
  ' "$PENDING" 2>/dev/null || true)"
fi
q_suffix=""
[[ -n "$q_summary" ]] && q_suffix=" ($q_summary)"

prev="ok"
prev_rec=0
prev_gap=0
if [[ -s "$STATE_FILE" ]]; then
  IFS=$'\t' read -r prev prev_rec prev_gap < <(jq -r '[
    (if (.status // "") != "" then .status else "ok" end),
    (if (.recovery_count|type)=="number" then .recovery_count else 0 end),
    (if (.last_gap_s|type)=="number" then .last_gap_s else 0 end)
  ] | @tsv' "$STATE_FILE" 2>/dev/null || printf 'ok\t0\t0\n')
  [[ "${prev_rec:-0}" =~ ^[0-9]+$ ]] || prev_rec=0
  [[ "${prev_gap:-0}" =~ ^[0-9]+$ ]] || prev_gap=0
fi

if (( age < 0 || age >= STALE_SECS )); then
  gap="$age"
  (( last_ts == 0 || gap < 0 )) && gap=0
  ( umask 077; jq -cn --argjson ts "$now" --argjson gap "$gap" --argjson rc "$prev_rec" \
    '{status: "stale", ts: $ts, last_gap_s: $gap, recovery_count: $rc}' > "$STATE_FILE.tmp.$$" ) \
    && mv "$STATE_FILE.tmp.$$" "$STATE_FILE"
  if [[ "$last_ts" == "0" ]]; then
    echo "STALE: no heartbeat file (bridge never polled successfully)${q_suffix}"
  else
    echo "STALE: last heartbeat ${age}s ago${q_suffix}"
  fi
  exit 1
fi

if [[ "$prev" == "stale" ]]; then
  new_rec=$((prev_rec + 1))
  ( umask 077; jq -cn --argjson ts "$now" --argjson gap "$prev_gap" --argjson rc "$new_rec" \
    '{status: "ok", ts: $ts, last_gap_s: $gap, recovery_count: $rc}' > "$STATE_FILE.tmp.$$" ) \
    && mv "$STATE_FILE.tmp.$$" "$STATE_FILE"
  echo "RECOVERED: heartbeat fresh again (was stale, gap ${prev_gap}s, recoveries=${new_rec})${q_suffix}"
  exit 0
fi

( umask 077; jq -cn --argjson ts "$now" --argjson gap "$prev_gap" --argjson rc "$prev_rec" \
  '{status: "ok", ts: $ts, last_gap_s: $gap, recovery_count: $rc}' > "$STATE_FILE.tmp.$$" ) \
  && mv "$STATE_FILE.tmp.$$" "$STATE_FILE"
echo "OK: last heartbeat ${age}s ago${q_suffix}"
exit 0
