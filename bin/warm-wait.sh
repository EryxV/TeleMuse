#!/usr/bin/env bash
# warm-wait.sh — block until a new queued batch lands, or time runs out.
# Uses flock on .queue.lock (shared with telegram-bridge.sh & ack-batch.sh)
# so claiming queued batches never races with landing or acking.
set -euo pipefail

WORKER_ID=""
IDLE_SECS=180
TOTAL_SECS=600
QUEUE_DIR="${HOME}/workspace/telegram-bridge/queue"
CONFIG_FILE=""
DEFAULT_IDLE=45
DEFAULT_TOTAL=180
IDLE_SET=0
TOTAL_SET=0

while [[ $# -gt 0 ]]; do
  case "$1" in
    --worker-id) [[ $# -ge 2 ]] || { echo "--worker-id needs a value" >&2; exit 2; }; WORKER_ID="$2"; shift 2 ;;
    --idle-secs) [[ $# -ge 2 ]] || { echo "--idle-secs needs a value" >&2; exit 2; }; IDLE_SECS="$2"; IDLE_SET=1; shift 2 ;;
    --total-secs) [[ $# -ge 2 ]] || { echo "--total-secs needs a value" >&2; exit 2; }; TOTAL_SECS="$2"; TOTAL_SET=1; shift 2 ;;
    --queue-dir) [[ $# -ge 2 ]] || { echo "--queue-dir needs a value" >&2; exit 2; }; QUEUE_DIR="$2"; shift 2 ;;
    --config) [[ $# -ge 2 ]] || { echo "--config needs a value" >&2; exit 2; }; CONFIG_FILE="$2"; shift 2 ;;
    *) echo "unknown arg: $1" >&2; exit 1 ;;
  esac
done
[[ -n "$CONFIG_FILE" ]] || CONFIG_FILE="$(dirname "$QUEUE_DIR")/config.json"
DEBOUNCE_SECS=0
RECLAIM_SECS=300
if [[ -s "$CONFIG_FILE" ]]; then
  # Use "-" sentinels so Bash IFS=$'\t' never collapses consecutive empty tabs.
  IFS=$'\t' read -r cfg_enabled cfg_idle cfg_total cfg_owner cfg_debounce cfg_reclaim < <(jq -r '[
    (if .companions.warm_enabled == false then "false" else "true" end),
    (if (.companions.warm_idle_secs|type)=="number" then .companions.warm_idle_secs else "-" end),
    (if (.companions.warm_total_secs|type)=="number" then .companions.warm_total_secs else "-" end),
    (if (.security.owner_id|type)=="number" and .security.owner_id > 0 then .security.owner_id else "-" end),
    (if (.companions.inbound_debounce_secs|type)=="number" then .companions.inbound_debounce_secs else "-" end),
    (if (.companions.reclaim_secs|type)=="number" then .companions.reclaim_secs else "-" end)
  ] | @tsv' "$CONFIG_FILE" 2>/dev/null || printf 'true\t-\t-\t-\t-\t-\n')
  [[ "$cfg_idle" == "-" ]] && cfg_idle=""
  [[ "$cfg_total" == "-" ]] && cfg_total=""
  [[ "$cfg_owner" == "-" ]] && cfg_owner=""
  [[ "$cfg_debounce" == "-" ]] && cfg_debounce=""
  [[ "$cfg_reclaim" == "-" ]] && cfg_reclaim=""
  if [[ "$cfg_enabled" == "false" ]]; then
    exit 4
  fi
  (( IDLE_SET == 0 )) && [[ "${cfg_idle:-}" =~ ^[0-9]+$ ]] && IDLE_SECS="$cfg_idle"
  (( TOTAL_SET == 0 )) && [[ "${cfg_total:-}" =~ ^[0-9]+$ ]] && TOTAL_SECS="$cfg_total"
  if [[ "${cfg_debounce:-}" =~ ^[0-9]+$ ]] && (( cfg_debounce >= 0 && cfg_debounce <= 5 )); then DEBOUNCE_SECS="$cfg_debounce"; fi
  if [[ "${cfg_reclaim:-}" =~ ^[0-9]+$ ]] && (( cfg_reclaim >= 60 && cfg_reclaim <= 600 )); then RECLAIM_SECS="$cfg_reclaim"; fi
fi
(( IDLE_SET == 0 )) && [[ "${IDLE_SECS:-}" == "180" ]] && IDLE_SECS="$DEFAULT_IDLE"
(( TOTAL_SET == 0 )) && [[ "${TOTAL_SECS:-}" == "600" ]] && TOTAL_SECS="$DEFAULT_TOTAL"
[[ -n "$WORKER_ID" ]] || { echo "--worker-id is required" >&2; exit 1; }
[[ "$WORKER_ID" =~ ^[A-Za-z0-9_.-]{1,64}$ ]] || { echo "--worker-id has invalid characters" >&2; exit 1; }
[[ "$IDLE_SECS" =~ ^[0-9]+$ ]] && [[ "$TOTAL_SECS" =~ ^[0-9]+$ ]] || { echo "secs must be integers" >&2; exit 1; }

PENDING="$QUEUE_DIR/pending.json"
WARM="$QUEUE_DIR/warm.json"
LOCK_FILE="$QUEUE_DIR/.queue.lock"
mkdir -p "$QUEUE_DIR"
chmod 700 "$QUEUE_DIR" 2>/dev/null || true
# pending.json is created by queue_store under its lock.

now_s="$(date +%s)"
started_at="$now_s"
if [[ -s "$WARM" ]]; then
  prev_id="$(jq -r '.worker_id // ""' "$WARM" 2>/dev/null || printf '')"
  prev_started="$(jq -r '.started_at // 0' "$WARM" 2>/dev/null || printf '0')"
  if [[ "$prev_id" == "$WORKER_ID" ]] && [[ "$prev_started" =~ ^[0-9]+$ ]] && (( prev_started > 0 && prev_started <= now_s + 5 )); then
    started_at="$prev_started"
  fi
fi

write_marker() {
  local ts="$1"
  ( umask 077; jq -cn --arg wid "$WORKER_ID" --argjson started "$started_at" --argjson hb "$ts" \
    '{worker_id: $wid, started_at: $started, last_heartbeat: $hb}' > "$WARM.tmp.$$" ) \
    && mv "$WARM.tmp.$$" "$WARM"
}

cleanup_exit() {
  rm -f "$WARM.tmp.$$"
  remove_marker_if_mine
}

remove_marker_if_mine() {
  if [[ -s "$WARM" ]]; then
    local cur; cur="$(jq -r '.worker_id // ""' "$WARM" 2>/dev/null || printf '')"
    if [[ "$cur" == "$WORKER_ID" ]]; then rm -f "$WARM"; fi
  fi
}

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
claim_queued() {
  local now="$1"
  local claimed rc=0
  # Fast-path skip: avoid spawning Python every second while pending.json is empty.
  if [[ ! -s "$PENDING" || "$(<"$PENDING")" == "[]" ]]; then
    return 1
  fi
  local owner_arg=()
  [[ "${cfg_owner:-}" =~ ^[0-9]+$ ]] && owner_arg=(--owner-id "$cfg_owner")
  claimed="$(python3 -S "$SCRIPT_DIR/queue_store.py" --queue-dir "$QUEUE_DIR" claim-pending --now "$now" --reclaim-secs "$RECLAIM_SECS" --debounce-secs "$DEBOUNCE_SECS" "${owner_arg[@]}")" || rc=$?
  if (( rc == 0 )); then
    printf '%s\n' "$claimed"
    return 0
  fi
  if (( rc > 1 )); then
    echo "queue claim failed (rc=$rc); pending.json needs inspection" >&2
    exit "$rc"
  fi
  return 1
}

trap cleanup_exit EXIT
write_marker "$now_s"
last_hb="$now_s"
call_start="$now_s"

while true; do
  now_s="$(date +%s)"
  # Refresh warm.json every 15s (hook freshness window is 60s) to avoid 1Hz writes.
  if (( now_s - last_hb >= 15 )); then
    write_marker "$now_s"
    last_hb="$now_s"
  fi
  if claimed="$(claim_queued "$now_s")"; then
    # Warm claim ack + strict cross-trust isolation: never hand a non-owner
    # group batch to a warm worker that may already hold owner shared_memory
    # in its context window; release it immediately for a fresh isolated wake.
    _warm_ids="$(printf '%s' "$claimed" | jq -r '[.[].batch_id] | join(",")' 2>/dev/null || true)"
    _warm_owner="$(printf '%s' "$claimed" | jq -r '.[0].chat_id // ""' 2>/dev/null || true)"
    _warm_owner_cfg="${cfg_owner:-0}"
    [[ "$_warm_owner_cfg" =~ ^[0-9]+$ ]] || _warm_owner_cfg=0
    _warm_is_guest_grp="$(printf '%s' "$claimed" | jq -r --argjson oid "$_warm_owner_cfg" '
      def is_verified_owner:
        ($oid > 0) and (.from_id == $oid)
        and ((.from_is_bot // false) | not)
        and ((.is_edited // false) | not)
        and ((.is_forwarded // false) | not)
        and ((.via_bot_username // "") == "")
        and (.sender_chat_id == null);
      if ((.[0].chat_id // 0) < 0) then
        if (([.[].messages[]] | (length > 0 and all(is_verified_owner)))) then "false" else "true" end
      else "false" end
    ' 2>/dev/null || printf 'true')"
    if [[ "$_warm_is_guest_grp" == "true" ]]; then
      _warm_leases="$(printf '%s' "$claimed" | jq -r '[.[] | "\(.batch_id):\(.lease_epoch // 0)"] | join(",")' 2>/dev/null || true)"
      mapfile -t _rel_ids < <(printf '%s' "$claimed" | jq -r '.[].batch_id')
      if [[ ${#_rel_ids[@]} -gt 0 ]]; then
        _lease_arg=()
        [[ -n "$_warm_leases" ]] && _lease_arg=(--lease-epochs "$_warm_leases")
        python3 -S "$SCRIPT_DIR/queue_store.py" --queue-dir "$QUEUE_DIR" mark-retry --immediate --reason "warm_isolation_guest_group" "${_lease_arg[@]}" -- "${_rel_ids[@]}" >/dev/null 2>&1 || true
      fi
      remove_marker_if_mine
      exit 2
    fi
    remove_marker_if_mine
    if [[ -n "$_warm_ids" && "$_warm_owner" =~ ^-?[0-9]+$ ]]; then
      nohup python3 -S "$SCRIPT_DIR/status.py" --base-dir "$(dirname "$QUEUE_DIR")" spawn --chat-id "$_warm_owner" --batch-ids "$_warm_ids" >/dev/null 2>&1 </dev/null &
    fi
    _warm_bctx='{}'
    if [[ -n "$_warm_ids" && "$_warm_owner" =~ ^-?[0-9]+$ ]]; then
      _warm_bctx="$(python3 -S "$SCRIPT_DIR/batch_context.py" --base-dir "$(dirname "$QUEUE_DIR")" --chat-id "$_warm_owner" --batch-ids "$_warm_ids" --limit 8 2>/dev/null || printf '{}')"
      [[ -n "$_warm_bctx" ]] || _warm_bctx='{}'
    fi
    # Compact message fields identically to the hook wake payload (-78% size on plain text)
    # and attach explicit pending_message_ids / reply_mode_hint / batch_context metadata.
    printf '%s' "$claimed" | jq -c --argjson oid "$_warm_owner_cfg" --argjson bctx "$_warm_bctx" '
      def is_verified_owner:
        ($oid > 0) and (.from_id == $oid)
        and ((.from_is_bot // false) | not)
        and ((.is_edited // false) | not)
        and ((.is_forwarded // false) | not)
        and ((.via_bot_username // "") == "")
        and (.sender_chat_id == null);
      def compact_msg:
        . + (if ((.chat_id // 0) < 0) then {is_owner: is_verified_owner} else {} end) |
        with_entries(select(
          (.key | IN("message_id","chat_id","from_id","text","media_kind","tg_date","is_forwarded","is_album","landed_at","is_owner","reply_to_bot"))
          or (.value != null and .value != "" and .value != [] and .value != {} and .value != false)
        ));
      (map(. + {messages: (.messages | sort_by(.message_id // 0) | map(compact_msg))})) as $cb |
      ([$cb[].messages[]] | sort_by(.message_id // 0)) as $all_msgs |
      ($all_msgs | map(.message_id) | map(select(type == "number")) | unique | sort) as $pending_mids |
      (if ([$all_msgs[] | select((.is_album // false) | not)] | length) >= 2 then "multi" else "single" end) as $reply_hint |
      ($cb | map(. + {
        chat_id: (.chat_id // null),
        is_group: ((.chat_id // 0) < 0),
        owner_present: (if ((.chat_id // 0) < 0) then ($bctx.owner_present == true) else true end),
        owner_message_ids: (if ((.chat_id // 0) < 0) then ($bctx.owner_message_ids // []) else $pending_mids end),
        allowlist: (if ((.chat_id // 0) < 0) and (($bctx.owner_present == true) | not) then [] else (if $oid > 0 then [$oid] else [] end) end),
        batch_context: $bctx,
        pending_message_ids: $pending_mids,
        reply_mode_hint: $reply_hint
      }))'
    exit 0
  fi
  if (( now_s - started_at >= TOTAL_SECS )); then
    remove_marker_if_mine
    exit 3
  fi
  if (( now_s - call_start >= IDLE_SECS )); then
    remove_marker_if_mine
    exit 2
  fi
  sleep 1
done
