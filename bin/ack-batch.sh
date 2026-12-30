#!/usr/bin/env bash
# ack-batch.sh — mark Telegram bridge batches as DONE via queue_store.py (flock + fsync).
set -euo pipefail
SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
QUEUE_DIR="${TELEGRAM_BRIDGE_QUEUE_DIR:-$HOME/workspace/telegram-bridge/queue}"
if [[ $# -eq 0 ]]; then
  echo "usage: ack-batch.sh <batch_id> [...]" >&2
  exit 2
fi
for id in "$@"; do
  [[ "$id" =~ ^[A-Za-z0-9_.-]+$ ]] || { echo "invalid batch_id: $id" >&2; exit 2; }
done
exec python3 -S "$SCRIPT_DIR/queue_store.py" --queue-dir "$QUEUE_DIR" mark-done -- "$@"
