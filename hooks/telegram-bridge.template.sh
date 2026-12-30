#!/usr/bin/env bash
set -euo pipefail
if [[ -n "${HATCH_HOOK_RUNTIME:-}" && -f "${HATCH_HOOK_RUNTIME}" ]]; then
  source "$HATCH_HOOK_RUNTIME"
else
  # Allow standalone offline dry-run outside the Muse hook runtime.
  if [[ "${HATCH_HOOK_DRY_RUN:-0}" == "1" || "${HATCH_HOOK_DRY_RUN:-0}" == "true" ]]; then
    echo "dry run: no network, no state changes"
    exit 0
  fi
  echo "error: HATCH_HOOK_RUNTIME is not set (run via Muse Hook manager)" >&2
  exit 2
fi

# Watch-window driver (honest model): one poll is run_poll() below.
# If it finishes quickly with "silent" (e.g. a mechanical command or an
# empty short poll), stay alive for one more ~4s long-poll instead of
# leaving a ~5s blind gap until the next scheduled poll. A wake is
# emitted immediately; a long empty poll needs no watch window.
run_poll() {
HELPER="${TELEGRAM_BOT_HELPER:-$HOME/workspace/custom-connectors/custom.telegram-bot/bin/telegram_bot.py}"
if [[ ! -f "$HELPER" ]]; then
  HELPER="$HOME/workspace/telegram-bridge/custom-connectors/custom.telegram-bot/bin/telegram_bot.py"
fi
export TZ="Asia/Tehran"
QUEUE_STORE="${TELEGRAM_BRIDGE_QUEUE_STORE:-$HOME/workspace/telegram-bridge/bin/queue_store.py}"
if [[ ! -f "$QUEUE_STORE" ]]; then
  _SELF_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
  [[ -f "$_SELF_DIR/../telegram-bridge/bin/queue_store.py" ]] && QUEUE_STORE="$_SELF_DIR/../telegram-bridge/bin/queue_store.py"
fi
ROUTER_BIN="${TELEGRAM_BRIDGE_ROUTER:-$HOME/workspace/telegram-bridge/bin/router.py}"
if [[ ! -f "$ROUTER_BIN" ]]; then
  _SELF_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
  [[ -f "$_SELF_DIR/../telegram-bridge/bin/router.py" ]] && ROUTER_BIN="$_SELF_DIR/../telegram-bridge/bin/router.py"
fi
DRY="${HATCH_HOOK_DRY_RUN:-0}"
[[ "$DRY" == "true" ]] && DRY="1"
CONFIG_FILE="$HOME/workspace/telegram-bridge/config.json"
# Template note: replace YOUR_BOT_USERNAME with your bot username (without @),
# or set bot_username in config.json.
BOT_USERNAME="YOUR_BOT_USERNAME"
ACK_REACTIONS="true"
ALLOWED_UPDATES="message,callback_query"
SKIP_BACKLOG_FIRST_RUN="true"
TYPING_KEEPER_ENABLED="true"
TYPING_MAX_SECS=1200
WATCH_WINDOW_SECS=4
DEBOUNCE_SECS=0
RECLAIM_SECS=300

if [[ -s "$CONFIG_FILE" ]]; then
  # One jq pass for all config values (was 11 jq spawns per poll cycle).
  # Use "-" sentinels so Bash IFS=$'\t' never collapses consecutive empty tabs.
  IFS=$'\t' read -r cfg_bot ACK_REACTIONS TYPING_KEEPER_ENABLED cfg_typing_max cfg_watch OWNER_ID cfg_tz cfg_debounce cfg_reclaim < <(jq -r '[
    (if (.bot_username // "") != "" then .bot_username else "-" end),
    (if .features.ack_reactions == false then "false" else "true" end),
    (if .companions.typing_keeper_enabled == false then "false" else "true" end),
    (if (.companions.typing_max_secs|type)=="number" then .companions.typing_max_secs else "-" end),
    (if (.companions.watch_window_secs|type)=="number" then .companions.watch_window_secs else "-" end),
    (if (.security.owner_id|type)=="number" and .security.owner_id > 0 then .security.owner_id else "-" end),
    (if (.timezone // "") != "" then .timezone else "-" end),
    (if (.companions.inbound_debounce_secs|type)=="number" then .companions.inbound_debounce_secs else "-" end),
    (if (.companions.reclaim_secs|type)=="number" then .companions.reclaim_secs else "-" end)
  ] | @tsv' "$CONFIG_FILE" 2>/dev/null || true)
  [[ "${cfg_bot:-}" == "-" ]] && cfg_bot=""
  [[ "${cfg_typing_max:-}" == "-" ]] && cfg_typing_max=""
  [[ "${cfg_watch:-}" == "-" ]] && cfg_watch=""
  [[ "${OWNER_ID:-}" == "-" ]] && OWNER_ID=""
  [[ "${cfg_tz:-}" == "-" ]] && cfg_tz=""
  [[ "${cfg_debounce:-}" == "-" ]] && cfg_debounce=""
  [[ "${cfg_reclaim:-}" == "-" ]] && cfg_reclaim=""
  [[ -n "${cfg_bot:-}" ]] && BOT_USERNAME="${cfg_bot#@}"
  [[ "${cfg_typing_max:-}" =~ ^[0-9]+$ ]] && TYPING_MAX_SECS="$cfg_typing_max"
  if [[ "${cfg_watch:-}" =~ ^[0-9]+$ ]] && (( cfg_watch >= 1 && cfg_watch <= 30 )); then WATCH_WINDOW_SECS="$cfg_watch"; fi
  if [[ "${cfg_tz:-}" =~ ^[A-Za-z0-9_/+.-]{1,64}$ ]]; then export TZ="$cfg_tz"; fi
  if [[ "${cfg_debounce:-}" =~ ^[0-9]+$ ]] && (( cfg_debounce >= 0 && cfg_debounce <= 5 )); then DEBOUNCE_SECS="$cfg_debounce"; fi
  if [[ "${cfg_reclaim:-}" =~ ^[0-9]+$ ]] && (( cfg_reclaim >= 60 && cfg_reclaim <= 600 )); then RECLAIM_SECS="$cfg_reclaim"; fi
fi
# Status spawn flags from config (ack reactions / typing keeper wired).
STATUS_FLAGS=()
[[ "$ACK_REACTIONS" == "false" ]] && STATUS_FLAGS+=(--no-react)
[[ "$TYPING_KEEPER_ENABLED" == "false" ]] && STATUS_FLAGS+=(--no-keeper)
STATUS_FLAGS+=(--typing-max-secs "$TYPING_MAX_SECS")
export TG_WATCH_WINDOW_SECS="$WATCH_WINDOW_SECS"
if [[ ! "$BOT_USERNAME" =~ ^[A-Za-z][A-Za-z0-9_]{1,28}[Bb][Oo][Tt]$ ]] || (( ${#BOT_USERNAME} < 5 || ${#BOT_USERNAME} > 32 )); then
  silent "invalid bot_username in config (fail-closed)"
fi
OWNER_ID="${OWNER_ID:-}"
if [[ ! "$OWNER_ID" =~ ^[0-9]+$ ]]; then
  silent "owner_id not configured (fail-closed)"
fi
if [[ "$DRY" == "1" ]]; then
  silent "dry run: no network, no state changes"
fi

QUEUE_DIR="$HOME/workspace/telegram-bridge/queue"
mkdir -p "$QUEUE_DIR"
chmod 700 "$QUEUE_DIR" 2>/dev/null || true
PENDING="$QUEUE_DIR/pending.json"
SEEN="$QUEUE_DIR/seen.json"
HEARTBEAT="$QUEUE_DIR/heartbeat.json"
LOCK_FILE="$QUEUE_DIR/.queue.lock"
WATCH_LOCK="$QUEUE_DIR/.watch.lock"
STOP_FILE="$QUEUE_DIR/bridge.stop"
FAIL_STATE="$QUEUE_DIR/poll-failures.json"
new_batches=""
NEW_BATCH_IDS=""

# Maintenance stop switch (twiceyuan pattern): exit cleanly when present.
if [[ -f "$STOP_FILE" ]]; then
  silent "bridge paused by bridge.stop"
fi

# Prevent overlapping getUpdates pollers (eliminates Telegram 409 Conflict).
exec 8>"$WATCH_LOCK"
if ! flock -n 8; then
  silent "poller already running"
fi

# Skip jq validation of seen.json on empty polls (only needed when count != 0).
jq_write_locked() {
  local file="$1"; shift
  (
    flock -w 10 9
    local tmp="$file.tmp.$$"
    if ( umask 077; jq "$@" "$file" > "$tmp" 2>/dev/null ); then
      mv "$tmp" "$file"
    else
      rm -f "$tmp"; exit 1
    fi
  ) 9>"$LOCK_FILE"
}

touch_heartbeat() {
  [[ "$DRY" == "1" ]] && return 0
  local ok_flag="${1:-1}"
  local now_hb prev_ok
  now_hb="$(date +%s)"
  prev_ok=0
  if [[ -s "$HEARTBEAT" ]]; then
    _hb="$(<"$HEARTBEAT")"
    if [[ "$_hb" =~ \"last_ok_at\":[[:space:]]*([0-9]+) ]]; then prev_ok="${BASH_REMATCH[1]}";
    elif [[ "$_hb" =~ \"ts\":[[:space:]]*([0-9]+) ]]; then prev_ok="${BASH_REMATCH[1]}"; fi
  fi
  local last_ok="$prev_ok"
  if [[ "$ok_flag" == "1" ]]; then last_ok="$now_hb"; fi
  ( umask 077; printf '{"ts": %s, "beat_at": %s, "last_ok_at": %s}' "$last_ok" "$now_hb" "$last_ok" > "$HEARTBEAT.tmp.$$" ) && mv "$HEARTBEAT.tmp.$$" "$HEARTBEAT"
}

state="$(hook_state_get)"
offset="$(printf '%s' "$state" | jq -r 'if (.offset|type)=="number" and .offset>=0 then .offset else empty end' 2>/dev/null || true)"

# Wake-on-done: while any batch is pending/processing, cap the long-poll
# at 5s so a successor batch is claimed <=~6s after its predecessor is
# marked done instead of waiting out a 50s poll (162s stall observed).
POLL_TIMEOUT="${TG_POLL_TIMEOUT:-50}"
# Respect remaining lease budget so a poll never pushes past script_timeout_secs (600s).
if [[ "${TG_LEASE_REMAINING:-}" =~ ^[0-9]+$ ]] && (( TG_LEASE_REMAINING > 0 && POLL_TIMEOUT > TG_LEASE_REMAINING )); then
  POLL_TIMEOUT="$TG_LEASE_REMAINING"
fi
PENDING_NONEMPTY=0
if [[ -s "$PENDING" && "$(<"$PENDING")" != "[]" ]]; then
  PENDING_NONEMPTY=1
  if (( POLL_TIMEOUT > 5 )); then POLL_TIMEOUT=5; fi
  if (( DEBOUNCE_SECS > 0 && POLL_TIMEOUT > DEBOUNCE_SECS )); then POLL_TIMEOUT="$DEBOUNCE_SECS"; fi
fi
POLL_STARTED="$(date +%s)"
# Liveness at poll START (beat_at only; last_ok_at preserved) so the
# watchdog does not false-report STALE during a 50s long-poll after wake.
touch_heartbeat 0
FETCH_OK=1
args=(get-updates --timeout "$POLL_TIMEOUT" --allowed-updates "$ALLOWED_UPDATES")
if [[ -n "$offset" ]]; then
  args+=(--offset "$offset")
fi

if ! raw="$(python3 -S "$HELPER" "${args[@]}" 2>/dev/null)"; then
  FETCH_OK=0
  echo "#TM_FETCH_FAIL"
  touch_heartbeat 0
  log "fetch_failed" '{}'
  if [[ "$DRY" != "1" ]]; then
    f_now="$(date +%s)"
    f_cnt=1
    f_last_alert=0
    if [[ -s "$FAIL_STATE" ]]; then
      f_prev="$(jq -r 'if (.consecutive|type)=="number" then .consecutive else 0 end' "$FAIL_STATE" 2>/dev/null || echo 0)"
      [[ "$f_prev" =~ ^[0-9]+$ ]] || f_prev=0
      f_cnt=$(( f_prev + 1 ))
      f_last_alert="$(jq -r 'if (.last_alert_at|type)=="number" then .last_alert_at else 0 end' "$FAIL_STATE" 2>/dev/null || echo 0)"
      [[ "$f_last_alert" =~ ^[0-9]+$ ]] || f_last_alert=0
    fi
    if (( f_cnt >= 3 && f_now - f_last_alert >= 3600 )); then
      ( umask 077; printf '{"consecutive": 0, "last_alert_at": %s}' "$f_now" > "$FAIL_STATE.tmp.$$" ) && mv "$FAIL_STATE.tmp.$$" "$FAIL_STATE"
      wake "telegram-poll-error" "$(jq -cn --argjson n "$f_cnt" '{consecutive_failures: $n}')"
    else
      ( umask 077; printf '{"consecutive": %s, "last_alert_at": %s}' "$f_cnt" "$f_last_alert" > "$FAIL_STATE.tmp.$$" ) && mv "$FAIL_STATE.tmp.$$" "$FAIL_STATE"
    fi
  fi
  # Fall through with an empty result so already-queued batches still wake
  # during a Telegram outage instead of being held hostage to fetch success.
  raw='{"ok":true,"result":[],"max_update_id":null,"raw_count":0}'
fi
if [[ "$FETCH_OK" == "1" && "$DRY" != "1" && -s "$FAIL_STATE" ]]; then
  # Only rewrite when there is a failure streak to reset (avoids a write per poll).
  _fs="$(<"$FAIL_STATE")"
  if [[ "$_fs" =~ \"consecutive\":[[:space:]]*([1-9][0-9]*) ]]; then
    f_last_alert=0
    [[ "$_fs" =~ \"last_alert_at\":[[:space:]]*([0-9]+) ]] && f_last_alert="${BASH_REMATCH[1]}"
    ( umask 077; printf '{"consecutive": 0, "last_alert_at": %s}' "$f_last_alert" > "$FAIL_STATE.tmp.$$" ) && mv "$FAIL_STATE.tmp.$$" "$FAIL_STATE"
  fi
fi

# Refresh timestamp AFTER the long-poll completes. A fetch failure
# must never refresh last_ok_at (honest heartbeat).
now_s="$(date +%s)"

if [[ "$FETCH_OK" == "1" ]]; then
  touch_heartbeat
else
  touch_heartbeat 0
fi
log "poll_cycle" "$(jq -cn --argjson timeout "$POLL_TIMEOUT" --argjson pending "$PENDING_NONEMPTY" --argjson fetch_ok "$FETCH_OK" --argjson elapsed "$((now_s - POLL_STARTED))" '{poll_timeout: $timeout, pending_nonempty: $pending, fetch_ok: $fetch_ok, elapsed_s: $elapsed}')"
# Periodic media prune (14d, incl. index cleanup), at most daily.
PRUNE_MARK="$QUEUE_DIR/prune-last"
if [[ "$DRY" != "1" ]]; then
  _prune_last=0
  [[ -s "$PRUNE_MARK" ]] && _prune_last="$(<"$PRUNE_MARK")"
  [[ "$_prune_last" =~ ^[0-9]+$ ]] || _prune_last=0
  if (( now_s - _prune_last >= 86400 )); then
    ( umask 077; printf '%s' "$now_s" > "$PRUNE_MARK.tmp.$$" ) && mv "$PRUNE_MARK.tmp.$$" "$PRUNE_MARK"
    nohup bash "$HOME/workspace/telegram-bridge/bin/prune-media.sh" --days 14 >/dev/null 2>&1 </dev/null 8>&- &
  fi
fi

IFS=$'\t' read -r count max_update_id < <(printf '%s' "$raw" | jq -r '[(.result|length), (if (.max_update_id|type)=="number" then .max_update_id else "" end)] | @tsv' 2>/dev/null || printf '0\t')
if [[ "$count" == "0" && -n "$max_update_id" ]]; then
  # Batch contained only non-owner/non-DM updates (filtered by helper):
  # advance the cursor so they cannot block the owner's later messages.
  new_state="$(printf '%s' "$state" | jq -c --argjson off "$((max_update_id + 1))" '.offset = $off')"
  hook_state_set "$new_state"
  log "non_owner_updates_skipped" "$(jq -cn --argjson off "$((max_update_id + 1))" '{offset: $off}')"
fi

if [[ "$count" != "0" ]]; then
# Validate seen.json only when updates actually arrived.
if [[ -s "$SEEN" ]] && ! jq -e 'type == "array"' "$SEEN" >/dev/null 2>&1; then
  mv "$SEEN" "$SEEN.corrupt.$(date +%s)"
  log "seen_quarantined" '{}'
fi
if [[ ! -s "$SEEN" ]]; then
  ( umask 077; printf '%s' '[]' > "$SEEN.tmp.$$" ) && mv "$SEEN.tmp.$$" "$SEEN"
fi
# First-run backlog guard: when offset is empty on initial setup, advance the
# cursor past stale pre-install messages without waking Muse.
if [[ -z "$offset" && "$SKIP_BACKLOG_FIRST_RUN" == "true" ]]; then
  init_offset="$((max_update_id + 1))"
  init_state="$(printf '%s' "$state" | jq -c --argjson off "$init_offset" '.offset = $off')"
  hook_state_set "$init_state"
  state="$init_state"
  # Drain further backlog pages so >100 pre-install updates cannot leak in.
  drain_i=0
  raw_count="$(printf '%s' "$raw" | jq -r '.raw_count // 0' 2>/dev/null || printf '0')"
  while [[ "$raw_count" == "100" ]] && (( drain_i < 20 )); do
    drain_i=$((drain_i + 1))
    drain_raw="$(python3 -S "$HELPER" get-updates --timeout 0 --allowed-updates "$ALLOWED_UPDATES" --offset "$init_offset" 2>/dev/null)" || break
    drain_max="$(printf '%s' "$drain_raw" | jq -r 'if (.max_update_id|type)=="number" then .max_update_id else empty end' 2>/dev/null || true)"
    [[ -n "$drain_max" ]] || break
    init_offset="$((drain_max + 1))"
    init_state="$(printf '%s' "$state" | jq -c --argjson off "$init_offset" '.offset = $off')"
    hook_state_set "$init_state"
    state="$init_state"
    raw_count="$(printf '%s' "$drain_raw" | jq -r '.raw_count // 0' 2>/dev/null || printf '0')"
  done
  log "first_run_backlog_skipped" "$(jq -cn --argjson n "$count" --argjson off "$init_offset" '{skipped: $n, offset: $off}')"
  silent "first-run backlog skipped"
fi
messages="$(printf '%s' "$raw" | jq -c --arg bot "$BOT_USERNAME" '
  # Media kind precedence: a GIF arrives as BOTH animation and document,
  # so animation must win over document (the old document-first order
  # mislabeled every GIF and the worker guessed --kind video for 42s).
  def kindof($m):
    if $m.photo then "photo"
    elif $m.animation then "animation"
    elif $m.video then "video"
    elif $m.video_note then "video_note"
    elif $m.voice then "voice"
    elif $m.audio then "audio"
    elif $m.sticker then "sticker"
    elif $m.document then "document"
    elif $m.location then "location"
    elif $m.venue then "venue"
    elif $m.contact then "contact"
    elif $m.poll then "poll"
    elif $m.dice then "dice"
    elif $m.story then "story"
    elif ($m.text != null) then "text"
    elif ($m.new_chat_members != null or $m.left_chat_member != null or $m.new_chat_title != null or $m.pinned_message != null or $m.migrate_from_chat_id != null or $m.migrate_to_chat_id != null or $m.group_chat_created != null or $m.supergroup_chat_created != null or $m.forum_topic_created != null or $m.forum_topic_edited != null or $m.forum_topic_closed != null or $m.forum_topic_reopened != null or $m.video_chat_started != null or $m.video_chat_ended != null or $m.video_chat_participants_invited != null or $m.message_auto_delete_timer_changed != null or $m.chat_owner_left != null or $m.chat_owner_changed != null or $m.proximity_alert_triggered != null) then "service"
    else "none" end;
  def primary_fid($m):
    if $m.photo then ($m.photo[-1].file_id // "")
    elif $m.animation then ($m.animation.file_id // "")
    elif $m.video then ($m.video.file_id // "")
    elif $m.video_note then ($m.video_note.file_id // "")
    elif $m.voice then ($m.voice.file_id // "")
    elif $m.audio then ($m.audio.file_id // "")
    elif $m.sticker then ($m.sticker.file_id // "")
    elif $m.document then ($m.document.file_id // "")
    else "" end;
  def thumb_fid($m):
    ($m.animation.thumbnail.file_id // $m.video.thumbnail.file_id
     // $m.video_note.thumbnail.file_id // $m.document.thumbnail.file_id
     // $m.sticker.thumbnail.file_id // $m.audio.thumbnail.file_id // "");
  ([.result[] | select(.message != null) | .message as $msg | false as $is_ed | {
  update_id: .update_id,
  event_id: (if $is_ed then "tg:" + $bot + ":" + ($msg.chat.id|tostring) + ":" + ($msg.message_id|tostring) + ":edit:" + (($msg.edit_date // .update_id)|tostring) else "tg:" + $bot + ":" + ($msg.chat.id|tostring) + ":" + ($msg.message_id|tostring) end),
  tg_date: ($msg.date // null),
  is_edited: $is_ed,
  edit_date: ($msg.edit_date // null),
  message_id: $msg.message_id,
  chat_id: $msg.chat.id,
  chat_type: ($msg.chat.type // ""),
  chat_title: ($msg.chat.title // ""),
  message_thread_id: ($msg.message_thread_id // null),
  from_id: $msg.from.id,
  from_username: ($msg.from.username // ""),
  from_first_name: ($msg.from.first_name // ""),
  from_is_bot: ($msg.from.is_bot // false),
  mentions_bot: ($msg as $m | ((($m.text // "") + " " + ($m.caption // "")) | ascii_downcase | contains("@" + ($bot | ascii_downcase)))),
  reply_to_bot: ((($msg.reply_to_message.from.is_bot // false) == true) and ((($msg.reply_to_message.from.username // "") | ascii_downcase) == ($bot | ascii_downcase))),
  entities: ([(($msg.entities // []) + ($msg.caption_entities // []))[] | select(.type == "mention" or .type == "bot_command") | {type, offset, length}] | .[0:20]),
  reply_to_message_id: ($msg.reply_to_message.message_id // null),
  reply_to_from_username: ($msg.reply_to_message.from.username // ""),
  reply_to_from_first_name: ($msg.reply_to_message.from.first_name // ""),
  reply_to_is_bot: ($msg.reply_to_message.from.is_bot // false),
  reply_to_text: ($msg.reply_to_message.text // $msg.reply_to_message.caption // ""),
  media_group_id: ($msg.media_group_id // ""),
  is_forwarded: (($msg.forward_origin // $msg.forward_from // $msg.forward_from_chat) != null),
  forward_origin: (if $msg.forward_origin then {
      type: ($msg.forward_origin.type // ""),
      date: ($msg.forward_origin.date // null),
      sender_name: ($msg.forward_origin.sender_user.first_name // $msg.forward_origin.sender_user_name // ""),
      chat_title: ($msg.forward_origin.chat.title // $msg.forward_origin.sender_chat.title // ""),
      message_id: ($msg.forward_origin.message_id // null)
    } else null end),
  via_bot_username: ($msg.via_bot.username // ""),
  text_links: ([(($msg.entities // []) + ($msg.caption_entities // []))[] | select(.type == "text_link") | .url] | .[0:10]),
  location: (if $msg.location then {latitude: $msg.location.latitude, longitude: $msg.location.longitude} else null end),
  venue: (if $msg.venue then {title: ($msg.venue.title // ""), address: ($msg.venue.address // "")} else null end),
  contact: (if $msg.contact then {first_name: ($msg.contact.first_name // ""), last_name: ($msg.contact.last_name // ""), has_phone: (($msg.contact.phone_number // "") != "")} else null end),
  poll: (if $msg.poll then {question: ($msg.poll.question // ""), options: [($msg.poll.options // [])[] | .text]} else null end),
  dice: (if $msg.dice then {emoji: ($msg.dice.emoji // ""), value: ($msg.dice.value // null)} else null end),
  story_id: ($msg.story.id // null),
  sender_chat_id: ($msg.sender_chat.id // null),
  text: ($msg.text // $msg.caption // ""),
  caption: ($msg.caption // ""),
  has_photo: ($msg.photo != null),
  photo_file_id: (if $msg.photo then ($msg.photo[-1].file_id) else "" end),
  photo_count: ($msg.photo // [] | length),
  media_kind: kindof($msg),
  service_kind: (if $msg.new_chat_members then "new_chat_members" elif $msg.left_chat_member then "left_chat_member" elif $msg.new_chat_title then "new_chat_title" elif $msg.pinned_message then "pinned_message" elif $msg.migrate_from_chat_id then "migrate_from_chat_id" elif $msg.migrate_to_chat_id then "migrate_to_chat_id" elif $msg.group_chat_created then "group_chat_created" elif $msg.supergroup_chat_created then "supergroup_chat_created" elif ($msg.forum_topic_created != null or $msg.forum_topic_edited != null or $msg.forum_topic_closed != null or $msg.forum_topic_reopened != null or $msg.video_chat_started != null or $msg.video_chat_ended != null or $msg.video_chat_participants_invited != null or $msg.message_auto_delete_timer_changed != null or $msg.chat_owner_left != null or $msg.chat_owner_changed != null or $msg.proximity_alert_triggered != null) then "other" else "" end),
  new_chat_members: (($msg.new_chat_members // []) | map({id: .id, username: (.username // ""), first_name: (.first_name // ""), is_bot: (.is_bot // false)})),
  migrate_from_chat_id: ($msg.migrate_from_chat_id // null),
  migrate_to_chat_id: ($msg.migrate_to_chat_id // null),
  sticker_file_id: ($msg.sticker.file_id // ""),
  sticker_emoji: ($msg.sticker.emoji // ""),
  sticker_set_name: ($msg.sticker.set_name // ""),
  animation_file_id: ($msg.animation.file_id // ""),
  video_note_file_id: ($msg.video_note.file_id // ""),
  video_note_duration: ($msg.video_note.duration // 0),
  voice_file_id: ($msg.voice.file_id // ""),
  voice_duration: ($msg.voice.duration // 0),
  document_file_id: ($msg.document.file_id // ""),
  document_file_name: ($msg.document.file_name // ""),
  document_mime_type: ($msg.document.mime_type // ""),
  video_file_id: ($msg.video.file_id // ""),
  audio_file_id: ($msg.audio.file_id // ""),
  audio_duration: ($msg.audio.duration // 0),
  file_name: ($msg.document.file_name // $msg.audio.file_name // $msg.audio.title // ""),
  has_media: (kindof($msg) | IN("photo","animation","video","video_note","voice","audio","sticker","document")),
  media_file_id: primary_fid($msg),
  media_file_name: ($msg.animation.file_name // $msg.document.file_name // $msg.video.file_name // $msg.audio.file_name // ""),
  media_mime_type: ($msg.animation.mime_type // $msg.document.mime_type // $msg.video.mime_type // $msg.voice.mime_type // $msg.audio.mime_type // $msg.sticker.mime_type // ""),
  media_file_size: ($msg.animation.file_size // $msg.document.file_size // $msg.video.file_size // $msg.video_note.file_size // $msg.voice.file_size // $msg.audio.file_size // $msg.sticker.file_size // (if $msg.photo then $msg.photo[-1].file_size else null end) // null),
  media_width: ($msg.animation.width // $msg.video.width // $msg.sticker.width // (if $msg.photo then $msg.photo[-1].width else null end) // $msg.video_note.length // null),
  media_height: ($msg.animation.height // $msg.video.height // $msg.sticker.height // (if $msg.photo then $msg.photo[-1].height else null end) // $msg.video_note.length // null),
  media_duration: ($msg.animation.duration // $msg.video.duration // $msg.video_note.duration // $msg.voice.duration // $msg.audio.duration // null),
  thumbnail_file_id: thumb_fid($msg),
  sticker_is_animated: ($msg.sticker.is_animated // false),
  sticker_is_video: ($msg.sticker.is_video // false),
  animation_duration: ($msg.animation.duration // 0),
  animation_mime_type: ($msg.animation.mime_type // ""),
  animation_file_name: ($msg.animation.file_name // ""),
  video_duration: ($msg.video.duration // 0),
  audio_title: ($msg.audio.title // ""),
  audio_performer: ($msg.audio.performer // ""),
  document_file_size: ($msg.document.file_size // null),
  quote_text: (($msg.quote.text // "")[0:1000]),
  reply_to_media_kind: (if $msg.reply_to_message then kindof($msg.reply_to_message) else "" end),
  reply_to_media_file_id: (if $msg.reply_to_message then primary_fid($msg.reply_to_message) else "" end),
  reply_to_thumbnail_file_id: (if $msg.reply_to_message then thumb_fid($msg.reply_to_message) else "" end),
  reply_to_file_name: ($msg.reply_to_message.document.file_name // $msg.reply_to_message.animation.file_name // $msg.reply_to_message.audio.file_name // ""),
  reply_to_mime_type: ($msg.reply_to_message.document.mime_type // $msg.reply_to_message.animation.mime_type // $msg.reply_to_message.video.mime_type // $msg.reply_to_message.voice.mime_type // $msg.reply_to_message.audio.mime_type // ""),
  reply_to_file_ids: (if $msg.reply_to_message then {
    photo: (if $msg.reply_to_message.photo then ($msg.reply_to_message.photo[-1].file_id // "") else "" end),
    animation: ($msg.reply_to_message.animation.file_id // ""),
    video: ($msg.reply_to_message.video.file_id // ""),
    video_note: ($msg.reply_to_message.video_note.file_id // ""),
    voice: ($msg.reply_to_message.voice.file_id // ""),
    audio: ($msg.reply_to_message.audio.file_id // ""),
    sticker: ($msg.reply_to_message.sticker.file_id // ""),
    document: ($msg.reply_to_message.document.file_id // "")
  } else {} end)
}] ) as $all
  | [$all[] | . as $m | . + {
      is_album: ((.media_group_id // "") != ""),
      album_size: (if (.media_group_id // "") != ""
        then ([$all[] | select(.media_group_id == $m.media_group_id)] | length)
        else 1 end),
      album_index: (if (.media_group_id // "") != ""
        then ([$all[] | select(.media_group_id == $m.media_group_id) | .message_id] | index($m.message_id))
        else 0 end),
      album_caption: (if (.media_group_id // "") != ""
        then ([$all[] | select(.media_group_id == $m.media_group_id) | (.caption // "") | select(length > 0)] | first // "")
        else (.caption // "") end)
    }]')"

callbacks="$(printf '%s' "$raw" | jq -c --arg bot "$BOT_USERNAME" '[.result[] | select(.callback_query != null) | .callback_query as $cb | {
  update_id: .update_id,
  event_id: ("tg:" + $bot + ":cb:" + $cb.id),
  tg_date: null,
  is_edited: false,
  callback_id: $cb.id,
  callback_data: ($cb.data // ""),
  message_id: $cb.message.message_id,
  chat_id: $cb.message.chat.id,
  chat_type: ($cb.message.chat.type // ""),
  message_thread_id: ($cb.message.message_thread_id // null),
  from_id: $cb.from.id,
  from_username: ($cb.from.username // ""),
  from_first_name: ($cb.from.first_name // ""),
  from_is_bot: ($cb.from.is_bot // false),
  text: ($cb.message.text // ""),
  media_kind: "callback"
}]')"

# --- dedupe against seen.json under lock ---
seen_keys="$(
  (
    flock -w 10 9
    jq -r '.[].key' "$SEEN" 2>/dev/null | jq -R . | jq -s -c .
  ) 9>"$LOCK_FILE"
)"
new_messages="$(printf '%s' "$messages" | jq -c --argjson seen "$seen_keys" \
  '[.[] | select((((if .is_edited then "e:" + (.chat_id|tostring) + ":" + (.message_id|tostring) + ":" + ((.edit_date // .update_id)|tostring) else "m:" + (.chat_id|tostring) + ":" + (.message_id|tostring) end)) as $k | ($seen | index($k)) | not)) ]')"
new_callbacks="$(printf '%s' "$callbacks" | jq -c --argjson seen "$seen_keys" \
  '[.[] | select((("cb:" + .callback_id) as $k | ($seen | index($k)) | not)) ]')"
new_msg_keys="$(printf '%s' "$new_messages" | jq -c '[.[] | (if .is_edited then "e:" + (.chat_id|tostring) + ":" + (.message_id|tostring) + ":" + ((.edit_date // .update_id)|tostring) else "m:" + (.chat_id|tostring) + ":" + (.message_id|tostring) end)]')"
new_cb_keys="$(printf '%s' "$new_callbacks" | jq -c '[.[] | "cb:" + .callback_id]')"
all_new_keys="$(jq -cn --argjson a "$new_msg_keys" --argjson b "$new_cb_keys" '$a + $b')"


# --- zero-token router (DROP / MECHANICAL / WAKE, DM-only) ---
router_allowlist="$(jq -cn --argjson oid "$OWNER_ID" '[$oid]')"
router_dry_arg=()
if [[ "$DRY" == "1" ]]; then router_dry_arg=(--dry-run); fi
route_in="$(jq -cn --argjson m "$new_messages" --argjson c "$new_callbacks" '$m + $c')"
ROUTER_OK=1
route_out=""
if ! route_out="$(printf '%s' "$route_in" | python3 -S "$ROUTER_BIN" --bot-id "$BOT_USERNAME" --base-dir "$HOME/workspace/telegram-bridge" --config "$CONFIG_FILE" --allowlist "$router_allowlist" --now "$now_s" "${router_dry_arg[@]}" 2>/dev/null)"; then
  # Poison router failure: count it, still claim already-queued batches
  # below, and only advance the offset past the poison update after 3
  # consecutive failures on the same max_update_id.
  ROUTER_OK=0
  route_out='{"wake":[],"mechanical":[],"expired_callbacks":[]}'
  ROUTER_FAIL_STATE="$QUEUE_DIR/router-failures.json"
  rf_prev_id=""; rf_cnt=0
  if [[ -s "$ROUTER_FAIL_STATE" ]]; then
    rf_prev_id="$(jq -r '.max_update_id // ""' "$ROUTER_FAIL_STATE" 2>/dev/null || true)"
    rf_cnt="$(jq -r 'if (.consecutive|type)=="number" then .consecutive else 0 end' "$ROUTER_FAIL_STATE" 2>/dev/null || echo 0)"
    [[ "$rf_cnt" =~ ^[0-9]+$ ]] || rf_cnt=0
  fi
  if [[ "$rf_prev_id" == "${max_update_id:-}" ]]; then rf_cnt=$((rf_cnt + 1)); else rf_cnt=1; fi
  ( umask 077; printf '{"max_update_id": %s, "consecutive": %s, "last_at": %s}' "${max_update_id:-null}" "$rf_cnt" "$now_s" > "$ROUTER_FAIL_STATE.tmp.$$" ) && mv "$ROUTER_FAIL_STATE.tmp.$$" "$ROUTER_FAIL_STATE"
  log "router_failed" "$(jq -cn --argjson n "$rf_cnt" '{consecutive: $n}')"
  if (( rf_cnt >= 3 )) && [[ -n "${max_update_id:-}" ]]; then
    log "poison_updates_quarantined" "$(jq -cn --argjson off "$((max_update_id + 1))" '{offset: $off}')"
  else
    # Do not advance offset: redelivery retries routing next poll.
    max_update_id=""
  fi
fi
new_messages="$(printf '%s' "$route_out" | jq -c '[.wake[]? | select(.callback_id == null)]')"
new_callbacks="$(printf '%s' "$route_out" | jq -c '[.wake[]? | select(.callback_id != null)]')"
mechanical_msgs="$(printf '%s' "$route_out" | jq -c '.mechanical // []')"
expired_callbacks="$(printf '%s' "$route_out" | jq -c '.expired_callbacks // []')"

# Expired/used button press: visible toast + keyboard removal.
if [[ "$(printf '%s' "$expired_callbacks" | jq -r 'length')" != "0" ]]; then
  while IFS= read -r _exp; do
    e_cb="$(printf '%s' "$_exp" | jq -r '.callback_id // ""')"
    e_mid="$(printf '%s' "$_exp" | jq -r '.message_id // ""')"
    [[ "$e_cb" =~ ^[A-Za-z0-9_-]{1,64}$ ]] || continue
    nohup python3 -S "$HELPER" answer-callback --callback-query-id "$e_cb" --text "این دکمه دیگه معتبر نیست (منقضی یا استفاده‌شده)" >/dev/null 2>&1 </dev/null 8>&- &
    if [[ "$e_mid" =~ ^[0-9]+$ ]]; then
      nohup python3 -S "$HELPER" remove-keyboard --chat-id "$OWNER_ID" --message-id "$e_mid" >/dev/null 2>&1 </dev/null 8>&- &
    fi
  done < <(printf '%s' "$expired_callbacks" | jq -c '.[]')
fi

# No-wake mechanical commands (/ping /help /health /stop): answered in the
# background without waking the model. /stop's marker was already written
# synchronously by the router, so an in-flight worker reply is suppressed
# even if this confirmation send is slow. Idempotency key mech:<chat>:<mid>
# makes a crash-redelivery safe.
if [[ "$(printf '%s' "$mechanical_msgs" | jq -r 'length')" != "0" ]]; then
  # JSON-lines, never TSV: crafted newline/tab in button/message text
  # stays inside its JSON object and cannot inject a fake record
  # (e.g. a forged /stop) into this loop.
  while IFS= read -r _mech_entry; do
    m_cmd="$(printf '%s' "$_mech_entry" | jq -r '.mechanical_command // ""')"
    m_cid="$(printf '%s' "$_mech_entry" | jq -r '.chat_id // ""')"
    m_mid="$(printf '%s' "$_mech_entry" | jq -r '.message_id // ""')"
    m_tg="$(printf '%s' "$_mech_entry" | jq -r '.tg_date // ""')"
    m_cb="$(printf '%s' "$_mech_entry" | jq -r '.callback_id // ""')"
    m_action="$(printf '%s' "$_mech_entry" | jq -r '.callback_action // ""')"
    m_text="$(printf '%s' "$_mech_entry" | jq -r '.text // ""')"
    m_from="$(printf '%s' "$_mech_entry" | jq -r '.from_id // ""')"
    m_uname="$(printf '%s' "$_mech_entry" | jq -r '.from_username // ""')"
    m_title="$(printf '%s' "$_mech_entry" | jq -r '.chat_title // ""')"
    m_ctype="$(printf '%s' "$_mech_entry" | jq -r '.chat_type // ""')"
    case "$m_cmd" in ping|help|health|stop|status|memory|groups|start|lang|approve|deny|decline_system|export_md|export_file|install|uninstall|disableall|disablefor|enablefor) ;; *) continue ;; esac
    if [[ "$m_cmd" == "install" || "$m_cmd" == "disableall" || "$m_cmd" == "disablefor" || "$m_cmd" == "enablefor" || ( "$m_cmd" == "uninstall" && "$m_cid" =~ ^-[0-9]+$ ) ]]; then
      [[ "$m_cid" =~ ^-[0-9]+$ && "$m_from" == "$OWNER_ID" && "$m_mid" =~ ^[0-9]+$ ]] || continue
    elif [[ "$m_cmd" == "uninstall" ]]; then
      [[ "$m_cid" == "$OWNER_ID" && "$m_mid" =~ ^[0-9]+$ ]] || continue
    elif [[ "$m_cmd" == "decline_system" ]]; then
      [[ ( "$m_cid" == "$OWNER_ID" || "$m_cid" =~ ^-[0-9]+$ ) && "$m_mid" =~ ^[0-9]+$ ]] || continue
    else
      [[ "$m_cid" == "$OWNER_ID" && "$m_mid" =~ ^[0-9]+$ ]] || continue
    fi
    [[ -z "$m_tg" || "$m_tg" =~ ^[0-9]+$ ]] || m_tg=""
    [[ -z "$m_cb" || "$m_cb" =~ ^[A-Za-z0-9_-]{1,64}$ ]] || continue
    # Immediate contextual-reaction ack + typing for mechanical too.
    # Callback ack puts the reaction on the button message.
    if [[ -n "$m_cb" ]]; then
      nohup python3 -S "$HOME/workspace/telegram-bridge/bin/status.py" ack \
        --chat-id "$m_cid" --message-id "$m_mid" --callback-id "$m_cb" \
        --mechanical-command "$m_cmd" --callback-action "$m_action" "${STATUS_FLAGS[@]}" \
        >/dev/null 2>&1 </dev/null 8>&- &
      nohup python3 -S "$HOME/workspace/telegram-bridge/bin/mechanical.py" \
        --command "$m_cmd" --chat-id "$m_cid" --message-id "$m_mid" \
        --callback-id "$m_cb" --landed-at "$now_s" --action "$m_action" --text="$m_text" \
        >/dev/null 2>&1 </dev/null 8>&- &
    elif [[ "$m_cmd" == "install" || "$m_cmd" == "disableall" || "$m_cmd" == "disablefor" || "$m_cmd" == "enablefor" || ( "$m_cmd" == "uninstall" && "$m_cid" =~ ^-[0-9]+$ ) ]]; then
      nohup python3 -S "$HOME/workspace/telegram-bridge/bin/status.py" ack \
        --chat-id "$m_cid" --message-id "$m_mid" \
        --mechanical-command "$m_cmd" "${STATUS_FLAGS[@]}" \
        >/dev/null 2>&1 </dev/null 8>&- &
      nohup python3 -S "$HOME/workspace/telegram-bridge/bin/mechanical.py" \
        --command "$m_cmd" --chat-id "$m_cid" --message-id "$m_mid" \
        --from-id "$m_from" --from-username="$m_uname" \
        --chat-title="$m_title" --chat-type="$m_ctype" \
        --bot-username "$BOT_USERNAME" \
        --tg-date "${m_tg:-$now_s}" --landed-at "$now_s" --text="$m_text" \
        >/dev/null 2>&1 </dev/null 8>&- &
    else
      nohup python3 -S "$HOME/workspace/telegram-bridge/bin/status.py" ack \
        --chat-id "$m_cid" --message-id "$m_mid" \
        --mechanical-command "$m_cmd" "${STATUS_FLAGS[@]}" \
        >/dev/null 2>&1 </dev/null 8>&- &
      nohup python3 -S "$HOME/workspace/telegram-bridge/bin/mechanical.py" \
        --command "$m_cmd" --chat-id "$m_cid" --message-id "$m_mid" \
        --tg-date "${m_tg:-$now_s}" --landed-at "$now_s" --text="$m_text" \
        >/dev/null 2>&1 </dev/null 8>&- &
    fi
  done < <(printf '%s' "$mechanical_msgs" | jq -c '.[]')
  log "mechanical_commands" "$(jq -cn --argjson n "$(printf '%s' "$mechanical_msgs" | jq -r 'length')" '{count: $n}')"
fi

# Answer callbacks immediately (best-effort, 4s helper timeout) so the
# button spinner stops before the worker even starts; reply.py re-answers
# harmlessly as part of its combined callback path.
if [[ "$(printf '%s' "$new_callbacks" | jq -r 'length')" != "0" ]]; then
  while IFS= read -r cb_id; do
    [[ -n "$cb_id" ]] || continue
    nohup python3 -S "$HELPER" answer-callback --callback-query-id "$cb_id" >/dev/null 2>&1 </dev/null 8>&- &
  done < <(printf '%s' "$new_callbacks" | jq -r '.[].callback_id')
fi

# --- land new batches bucketed by (chat_id, message_thread_id) BEFORE advancing offset ---
if [[ "$(printf '%s' "$new_messages" | jq -r 'length')" != "0" || "$(printf '%s' "$new_callbacks" | jq -r 'length')" != "0" ]]; then
  base_id="b$(date +%s%N)"
  _msgs_file="$(mktemp "$QUEUE_DIR/.msgs.XXXXXX")"
  _cbs_file="$(mktemp "$QUEUE_DIR/.cbs.XXXXXX")"
  trap 'rm -f "${_msgs_file:-}" "${_cbs_file:-}" "${_wake_file:-}"' EXIT
  printf '%s' "$new_messages" > "$_msgs_file"
  printf '%s' "$new_callbacks" > "$_cbs_file"
  new_batches="$(jq -cn --arg base "$base_id" --argjson ts "$now_s" --argjson owner_id "$OWNER_ID" \
    --slurpfile msgs "$_msgs_file" --slurpfile cbs "$_cbs_file" '
    ($msgs[0]) as $msgs | ($cbs[0]) as $cbs |
    # Keep live bursts and albums together, but split catch-up messages
    # separated by >60s in tg_date (e.g. after VM sleep) into distinct
    # batches so one stalled message can never dead-letter unrelated peers.
    # Also isolate verified owner group messages from non-owner group messages
    # so shared_memory can never share a wake payload with a stranger.
    def msg_ts: if (.tg_date|type)=="number" then .tg_date else $ts end;
    def is_verified_owner:
      ((.from_id == $owner_id)
       and ((.from_is_bot // false) | not)
       and ((.is_edited // false) | not)
       and ((.is_forwarded // false) | not)
       and ((.via_bot_username // "") == "")
       and (.sender_chat_id == null));
    def trust_zone:
      if ((.chat_id // 0) < 0) then (if is_verified_owner then "owner" else "guest" end) else "dm" end;
    def split_msg_groups($list):
      ($list | sort_by([msg_ts, (.message_id // 0)])) as $sorted |
      reduce $sorted[] as $m ([];
        if length == 0 then [[$m]]
        else
          (.[-1][-1]) as $prev |
          if (($m.media_group_id // "") != "" and ($m.media_group_id == ($prev.media_group_id // "")))
             or ((($m | msg_ts) - ($prev | msg_ts)) <= 60)
          then .[:-1] + [.[-1] + [$m]]
          else . + [[$m]]
          end
        end
      );
    (
      ($msgs | map({chat_id, message_thread_id, tz: trust_zone})) +
      ($cbs  | map({chat_id, message_thread_id, tz: "dm"}))
    ) | unique_by([.chat_id, .message_thread_id, .tz]) |
    [ .[] as $k |
      ([$msgs[] | select(.chat_id == $k.chat_id and .message_thread_id == $k.message_thread_id and trust_zone == $k.tz)]) as $km |
      ([$cbs[]  | select(.chat_id == $k.chat_id and .message_thread_id == $k.message_thread_id and $k.tz == "dm")]) as $kc |
      (if ($km | length) > 0 then split_msg_groups($km) else [[]] end) as $mgroups |
      $mgroups | to_entries[] | {
        chat_id: $k.chat_id,
        message_thread_id: $k.message_thread_id,
        messages: .value,
        callbacks: (if .key == (($mgroups | length) - 1) then $kc else [] end)
      }
    ] | to_entries | map(
      {
        batch_id: ($base + "_" + (.key | tostring)),
        chat_id: .value.chat_id,
        message_thread_id: .value.message_thread_id,
        landed_at: $ts,
        woken_at: null,
        status: "queued",
        messages: .value.messages,
        callbacks: .value.callbacks
      }
    )
  ')"
  rm -f "$_msgs_file" "$_cbs_file"

  if [[ "$DRY" == "1" ]]; then
    silent "dry run: would enqueue $(printf '%s' "$new_batches" | jq -r 'length') batch(es)"
  fi
fi

# Check warm worker before touching the queue so we can use single-spawn
# atomic enqueue-and-claim when no warm worker is active (saves 1 spawn + 1 fsync).
WARM="$QUEUE_DIR/warm.json"
WARM_ACTIVE=0
WARM_CHECKED=1
if [[ "$DRY" != "1" && -s "$WARM" ]]; then
  warm_hb="$(jq -r 'if (.last_heartbeat|type)=="number" then .last_heartbeat else 0 end' "$WARM" 2>/dev/null || printf '0')"
  # Future-dated warm markers are rejected (clock/forgery guard).
  if [[ "$warm_hb" =~ ^[0-9]+$ ]] && (( warm_hb <= now_s + 5 && now_s - warm_hb < 60 )); then
    WARM_ACTIVE=1
  fi
fi

COMBINED_CLAIMED=""
COMBINED_CLAIM_DONE=0
COMBINED_CLAIM_RC=0
if [[ -n "${new_batches:-}" && "$DRY" != "1" ]]; then
  if (( WARM_ACTIVE == 0 )); then
    COMBINED_CLAIMED="$(printf '%s' "$new_batches" | python3 -S "$QUEUE_STORE" --queue-dir "$QUEUE_DIR" enqueue-and-claim --now "$now_s" --reclaim-secs "$RECLAIM_SECS" --owner-id "$OWNER_ID" --limit 50 --debounce-secs "$DEBOUNCE_SECS")" || COMBINED_CLAIM_RC=$?
    if (( COMBINED_CLAIM_RC > 1 )); then
      log "queue_claim_failed" "$(jq -cn --argjson rc "$COMBINED_CLAIM_RC" '{rc: $rc}')"
      silent "queue claim failed (rc=$COMBINED_CLAIM_RC); pending.json needs inspection"
    fi
    COMBINED_CLAIM_DONE=1
  else
    printf '%s' "$new_batches" | python3 -S "$QUEUE_STORE" --queue-dir "$QUEUE_DIR" enqueue --now "$now_s" >/dev/null
  fi
fi

# Record seen only after successful enqueue (queue dedupe covers crash-before-seen).
# On router failure (not yet poison-quarantined) seen is NOT recorded,
# so redelivery can route the same updates again.
if [[ "${ROUTER_OK:-1}" == "1" || -n "${max_update_id:-}" ]] && [[ "$(printf '%s' "$all_new_keys" | jq -r 'length')" != "0" ]]; then
  jq_write_locked "$SEEN" --argjson keys "$all_new_keys" --argjson now "$now_s" \
    '. + [$keys[] | {key: ., ts: $now}] | sort_by(.ts) | .[-500:]'
fi

# Consume callback tokens only after durable enqueue (wake batches) /
# mechanical spawn: crash before this redelivers and queue event
# dedupe + this consume make it exactly-once.
_cb_tokens="$(printf '%s' "$route_out" | jq -c '[((.wake // []) + (.mechanical // []))[] | .callback_token // empty]')"
if [[ "$_cb_tokens" != "[]" && "$DRY" != "1" ]]; then
  printf '%s' "$_cb_tokens" | python3 -S "$HELPER" consume-callbacks >/dev/null 2>&1 || true
fi

# Ack (contextual reaction+typing) spawns after the ordered claim.
# No placeholder/status text is ever sent (the owner's model).
NEW_BATCH_IDS=""
if [[ -n "${new_batches:-}" ]]; then
  NEW_BATCH_IDS="$(printf '%s' "$new_batches" | jq -r '[.[].batch_id] | join(",")' 2>/dev/null || true)"
fi

if [[ "$DRY" != "1" && -n "${max_update_id:-}" ]]; then
  new_offset="$((max_update_id + 1))"
  new_state="$(printf '%s' "$state" | jq -c --argjson off "$new_offset" '.offset = $off')"
  hook_state_set "$new_state"
fi
fi

# --- atomically reclaim stale inflight batches (>RECLAIM_SECS) and inspect queued batches ---
if [[ "$DRY" == "1" ]]; then
  silent "dry run: poll finished cleanly"
fi
# Warm worker check happens before claiming so we never steal its batches
# (even on count == 0 polls, e.g. while a warm worker is active).
if [[ "${WARM_CHECKED:-0}" != "1" ]]; then
  WARM="$QUEUE_DIR/warm.json"
  WARM_ACTIVE=0
  if [[ "$DRY" != "1" && -s "$WARM" ]]; then
    warm_hb="$(jq -r 'if (.last_heartbeat|type)=="number" then .last_heartbeat else 0 end' "$WARM" 2>/dev/null || printf '0')"
    # Future-dated warm markers are rejected (clock/forgery guard).
    if [[ "$warm_hb" =~ ^[0-9]+$ ]] && (( warm_hb <= now_s + 5 && now_s - warm_hb < 60 )); then
      WARM_ACTIVE=1
    fi
  fi
fi
if [[ "${WARM_ACTIVE:-0}" == "1" ]]; then
  if [[ -n "${NEW_BATCH_IDS:-}" ]]; then
    _warm_cid="$(printf '%s' "${new_batches:-[]}" | jq -r '.[0].chat_id // empty' 2>/dev/null || true)"
    [[ "$_warm_cid" =~ ^-?[0-9]+$ ]] || _warm_cid="$OWNER_ID"
    nohup python3 -S "$HOME/workspace/telegram-bridge/bin/status.py" spawn \
      --chat-id "$_warm_cid" --batch-ids "$NEW_BATCH_IDS" "${STATUS_FLAGS[@]}" \
      >/dev/null 2>&1 </dev/null 8>&- &
  fi
  log "warm_worker_active" '{}'
  silent "warm worker active"
fi
# Atomic claim: reclaim + PENDING->PROCESSING under one queue lock, so the
# warm worker cannot claim the same batch between list and mark.
claim_rc=0
if [[ "${COMBINED_CLAIM_DONE:-0}" == "1" ]]; then
  to_wake="${COMBINED_CLAIMED:-[]}"
else
  if [[ "$count" == "0" && -s "$PENDING" && "$(<"$PENDING")" == "[]" ]]; then
    silent "no new telegram messages"
  fi
  to_wake="$(python3 -S "$QUEUE_STORE" --queue-dir "$QUEUE_DIR" claim-pending --now "$now_s" --reclaim-secs "$RECLAIM_SECS" --owner-id "$OWNER_ID" --limit 50 --debounce-secs "$DEBOUNCE_SECS")" || claim_rc=$?
  if (( claim_rc > 1 )); then
    log "queue_claim_failed" "$(jq -cn --argjson rc "$claim_rc" '{rc: $rc}')"
    silent "queue claim failed (rc=$claim_rc); pending.json needs inspection"
  fi
fi
[[ -n "$to_wake" ]] || to_wake='[]'

# Immediate ack (contextual reaction+typing per message) + keeper
# (until handled, cap 1200s > max reclaim 600s). No status text.
WAKE_CHAT_ID="$(printf '%s' "$to_wake" | jq -r '.[0].chat_id // empty' 2>/dev/null || true)"
[[ "$WAKE_CHAT_ID" =~ ^-?[0-9]+$ ]] || WAKE_CHAT_ID="$OWNER_ID"
_status_ids="$(jq -cn --arg a "$(printf '%s' "$to_wake" | jq -r '[.[].batch_id] | join(",")')" --arg b "${NEW_BATCH_IDS:-}" -r '[$a, $b] | map(select(length > 0)) | join(",") | split(",") | unique | join(",")')"
if [[ -n "$_status_ids" ]]; then
  nohup python3 -S "$HOME/workspace/telegram-bridge/bin/status.py" spawn \
    --chat-id "$WAKE_CHAT_ID" --batch-ids "$_status_ids" "${STATUS_FLAGS[@]}" \
    >/dev/null 2>&1 </dev/null 8>&- &
fi

if [[ "$(printf '%s' "$to_wake" | jq -r 'length')" == "0" ]]; then
  silent "no new telegram messages"
fi

wake_messages="$(printf '%s' "$to_wake" | jq -c '[.[].messages[]]')"
wake_callbacks="$(printf '%s' "$to_wake" | jq -c '[.[].callbacks[]]')"
wake_batch_ids="$(printf '%s' "$to_wake" | jq -c '[.[].batch_id]')"
wake_batch_ids_csv="$(printf '%s' "$to_wake" | jq -r '[.[].batch_id] | join(",")')"
_wake_file="$(mktemp "$QUEUE_DIR/.wake.XXXXXX")"
trap 'rm -f "${_msgs_file:-}" "${_cbs_file:-}" "${_wake_file:-}"' EXIT
printf '%s' "$to_wake" > "$_wake_file"
batch_context="$(python3 -S "$HOME/workspace/telegram-bridge/bin/batch_context.py" --chat-id "$WAKE_CHAT_ID" --batch-ids "$wake_batch_ids_csv" --limit 8 2>/dev/null || printf '{}')"
[[ -n "$batch_context" ]] || batch_context='{}'
payload="$(jq -cn --slurpfile batches "$_wake_file" \
  --argjson owner_id "$OWNER_ID" \
  --argjson batch_context "$batch_context" \
  'def is_verified_owner:
     ((.from_id == $owner_id)
      and ((.from_is_bot // false) | not)
      and ((.is_edited // false) | not)
      and ((.is_forwarded // false) | not)
      and ((.via_bot_username // "") == "")
      and (.sender_chat_id == null));
   def compact_msg:
     . + (if ((.chat_id // 0) < 0) then {is_owner: is_verified_owner} else {} end) |
     with_entries(select(
       (.key | IN("message_id","chat_id","from_id","text","media_kind","tg_date","is_forwarded","is_album","landed_at","is_owner","reply_to_bot"))
       or (.value != null and .value != "" and .value != [] and .value != {} and .value != false)
     ));
   ($batches[0] | map(. + {messages: (.messages | sort_by(.message_id // 0) | map(compact_msg))})) as $cb |
   ([$cb[].messages[]] | sort_by(.message_id // 0)) as $all_msgs |
   ($all_msgs | map(.message_id) | map(select(type == "number")) | unique | sort) as $pending_mids |
   (($cb[0].chat_id // 0) < 0) as $is_grp |
   (if $is_grp then ($batch_context.owner_present == true) else true end) as $owner_present |
   (if $is_grp then ($batch_context.owner_message_ids // []) else $pending_mids end) as $owner_mids |
   (if $is_grp and ($owner_present | not) then [] else [$owner_id] end) as $eff_allowlist |
   (if ([$all_msgs[] | select((.is_album // false) | not)] | length) >= 2 then "multi" else "single" end) as $reply_hint |
   {chat_id: ($cb[0].chat_id // null), is_group: $is_grp, owner_present: $owner_present, owner_message_ids: $owner_mids, batches: $cb, messages: $all_msgs, pending_message_ids: $pending_mids, reply_mode_hint: $reply_hint, callbacks: [$cb[].callbacks[]], allowlist: $eff_allowlist, batch_ids: [$cb[].batch_id], batch_context: $batch_context, media_groups: ([$all_msgs[] | select((.media_group_id // "") != "")] | sort_by(.media_group_id) | group_by(.media_group_id) | map({media_group_id: .[0].media_group_id, message_ids: map(.message_id), count: length, caption: ([.[].caption // ""] | map(select(length > 0)) | first // "")}))}')"
rm -f "$_wake_file"
log "messages_received" "$(jq -cn --argjson msgs "$wake_messages" --argjson cbs "$wake_callbacks" \
  '{count: ($msgs | length), callbacks: ($cbs | length), media_kinds: [$msgs[].media_kind // "text"]}')"

# Batches were already claimed (PROCESSING) atomically above; revert on wake failure.
mapfile -t wake_id_arr < <(printf '%s' "$wake_batch_ids" | jq -r '.[]')
if wake "telegram messages received" "$payload"; then
  : # unreachable on success: wake() exits 0 inside _hatch_hook_emit
else
  log "wake_failed" "$(jq -cn --argjson ids "$wake_batch_ids" '{batch_ids: $ids}')"
  python3 -S "$QUEUE_STORE" --queue-dir "$QUEUE_DIR" mark-retry --now "$now_s" --reason "wake_failed" "${wake_id_arr[@]}"
fi

}

# Lease loop (always-active): keep long-polling inside ONE hook run for up
# to LEASE_SECS (default 540s, under the 600s script timeout) instead of
# exiting silent after a single ~50s poll. A continuous poller with live
# network egress is the AZiPA/SPARKY pattern for resisting VM scale-to-zero
# when the app is inactive; a wake is emitted immediately on a message.
# The 2-minute cron watchdog remains only as a safety net if the VM still
# freezes. Lease length: companions.lease_secs in config (60..570).
LEASE_SECS="${TG_LEASE_SECS:-540}"
if [[ -z "${TG_LEASE_SECS:-}" && -s "$HOME/workspace/telegram-bridge/config.json" ]]; then
  _lease="$(jq -r 'if (.companions.lease_secs|type)=="number" then .companions.lease_secs else 540 end' "$HOME/workspace/telegram-bridge/config.json" 2>/dev/null || echo 540)"
  [[ "$_lease" =~ ^[0-9]+$ ]] && LEASE_SECS="$_lease"
fi
[[ "$LEASE_SECS" =~ ^[0-9]+$ ]] || LEASE_SECS=540
# LEASE_SECS=0 disables the loop (single poll; tests/maintenance).
(( LEASE_SECS > 0 && LEASE_SECS < 60 )) && LEASE_SECS=60
(( LEASE_SECS > 570 )) && LEASE_SECS=570
_lease_start="$(date +%s)"
_lease_out="$(mktemp)"
trap 'rm -f "$_lease_out"' EXIT
while true; do
  _iter_start="$(date +%s)"
  _lease_remaining=$(( 570 - (_iter_start - _lease_start) ))
  (( _lease_remaining < 5 )) && _lease_remaining=5
  set +e
  ( export TG_LEASE_REMAINING="$_lease_remaining"; run_poll ) >"$_lease_out"
  _lease_rc=$?
  set -e
  _fetch_failed=0
  if grep -qx '#TM_FETCH_FAIL' "$_lease_out" 2>/dev/null; then
    _fetch_failed=1
  fi
  _lease_result="$(grep '^HATCH_HOOK_RESULT:' "$_lease_out" | tail -n 1 || true)"
  _lease_elapsed=$(( $(date +%s) - _lease_start ))
  _iter_elapsed=$(( $(date +%s) - _iter_start ))
  if [[ -n "$_lease_result" ]] \
     && [[ "$_lease_result" == *'"decision":"silent"'* ]] \
     && [[ "$_lease_result" != *"poller already running"* ]] \
     && [[ "$_lease_result" != *"dry run"* ]] \
     && [[ "$_lease_result" != *"fail-closed"* ]] \
     && [[ "$_lease_result" != *"bridge paused"* ]] \
     && [[ "$_lease_result" != *"queue claim failed"* ]] \
     && [[ "${HATCH_HOOK_DRY_RUN:-0}" != "1" ]] \
     && (( _lease_elapsed < LEASE_SECS && _lease_elapsed < 565 )); then
    # Back off 3s ONLY on actual fetch failure (outage); never stall healthy
    # mechanical commands, skipped non-owner updates, or text-burst debounces.
    if (( _fetch_failed == 1 )); then
      sleep 3
    elif (( _iter_elapsed < 1 )); then
      sleep 0.2
    fi
    continue
  fi
  grep -vx '#TM_FETCH_FAIL' "$_lease_out" || true
  exit "$_lease_rc"
done
