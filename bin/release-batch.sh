#!/usr/bin/env bash
# release-batch.sh — release PROCESSING batch(es) back to PENDING or RETRY via queue_store.py.
# Usage: release-batch.sh [--retry --reason "msg"] <batch_id> [<batch_id> ...]
set -euo pipefail
SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
QUEUE_DIR="${TELEGRAM_BRIDGE_QUEUE_DIR:-$HOME/workspace/telegram-bridge/queue}"
IMMEDIATE="--immediate"
REASON=""
IDS=()
while [[ $# -gt 0 ]]; do
  case "$1" in
    --retry) IMMEDIATE=""; shift ;;
    --reason) [[ $# -ge 2 ]] || { echo "--reason needs a value" >&2; exit 2; }; REASON="$2"; shift 2 ;;
    *) IDS+=("$1"); shift ;;
  esac
done
if [[ ${#IDS[@]} -eq 0 ]]; then
  echo "usage: release-batch.sh [--retry --reason msg] <batch_id> [...]" >&2
  exit 2
fi
for id in "${IDS[@]}"; do
  [[ "$id" =~ ^[A-Za-z0-9_.-]+$ ]] || { echo "invalid batch_id: $id" >&2; exit 2; }
done
if [[ -n "$IMMEDIATE" ]]; then
  exec python3 -S "$SCRIPT_DIR/queue_store.py" --queue-dir "$QUEUE_DIR" mark-retry --immediate --reason "$REASON" -- "${IDS[@]}"
else
  exec python3 -S "$SCRIPT_DIR/queue_store.py" --queue-dir "$QUEUE_DIR" mark-retry --reason "$REASON" -- "${IDS[@]}"
fi
