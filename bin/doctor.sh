#!/usr/bin/env bash
# doctor.sh — one-command preflight & runtime health check for TeleMuse.
# Exit codes: 0 = healthy (warnings allowed unless --strict), 1 = warnings (--strict), 2 = error.
set -euo pipefail

OFFLINE=0
STRICT=0
BASE_DIR="${TELEGRAM_BRIDGE_DIR:-$HOME/workspace/telegram-bridge}"
HELPER="${TELEGRAM_BOT_HELPER:-$HOME/workspace/custom-connectors/custom.telegram-bot/bin/telegram_bot.py}"

while [[ $# -gt 0 ]]; do
  case "$1" in
    --offline) OFFLINE=1; shift ;;
    --strict) STRICT=1; shift ;;
    --base-dir) [[ $# -ge 2 ]] || { echo "--base-dir needs a value" >&2; exit 2; }; BASE_DIR="$2"; shift 2 ;;
    --helper) [[ $# -ge 2 ]] || { echo "--helper needs a value" >&2; exit 2; }; HELPER="$2"; shift 2 ;;
    *) echo "usage: doctor.sh [--offline] [--strict] [--base-dir <dir>] [--helper <path>]" >&2; exit 2 ;;
  esac
done

warns=0
errs=0
ok()   { printf '[OK]   %s\n' "$1"; }
warn() { printf '[WARN] %s\n' "$1"; warns=$((warns + 1)); }
err()  { printf '[ERR]  %s\n' "$1"; errs=$((errs + 1)); }

# 1. Required tools
for bin in python3 jq flock bash; do
  if command -v "$bin" >/dev/null 2>&1; then
    ok "binary found: $bin"
  else
    err "missing required binary: $bin"
  fi
done

# 2. Config validation & permissions
CFG="$BASE_DIR/config.json"
if [[ -s "$CFG" ]]; then
  if jq empty "$CFG" 2>/dev/null; then
    ok "config.json is valid JSON"
  else
    err "config.json is invalid JSON: $CFG"
  fi
  perm="$(stat -c '%a' "$CFG" 2>/dev/null || stat -f '%Lp' "$CFG" 2>/dev/null || echo '')"
  if [[ -n "$perm" && "$perm" != "600" ]]; then
    warn "config.json permissions are $perm (recommended: 600)"
  fi
else
  warn "config.json not found at $CFG"
fi

# 2a. DM-only config invariants
if [[ -s "$CFG" ]] && jq empty "$CFG" 2>/dev/null; then
  if [[ "$(jq -r '.security.dm_only' "$CFG")" != "true" ]]; then
    err "security.dm_only is not true"
  fi
  owner_cfg="$(jq -r 'if (.security.owner_id|type)=="number" and .security.owner_id>0 then .security.owner_id else empty end' "$CFG")"
  if [[ -z "$owner_cfg" ]]; then
    warn "security.owner_id not configured yet (bridge fail-closed, not activated)"
  fi
  if [[ "$(jq -r '(.security.allowed_group_ids // []) | length' "$CFG")" != "0" ]]; then
    err "security.allowed_group_ids must be empty in DM-only mode"
  fi
  if [[ "$(jq -r '(.polling.allowed_updates // []) | join(",")' "$CFG")" != "message,callback_query" ]]; then
    err "polling.allowed_updates must be exactly [message,callback_query]"
  fi
  bot_cfg="$(jq -r '.bot_username // ""' "$CFG")"
  bot_cfg="${bot_cfg#@}"
  if [[ -z "$bot_cfg" ]]; then
    warn "bot_username not configured yet"
  elif [[ ! "$bot_cfg" =~ ^[A-Za-z][A-Za-z0-9_]{1,28}[Bb][Oo][Tt]$ ]] || (( ${#bot_cfg} < 5 || ${#bot_cfg} > 32 )); then
    err "invalid bot_username format (hook will fail-closed): $bot_cfg"
  fi
fi

# 3. Queue & heartbeat inspection
PENDING="$BASE_DIR/queue/pending.json"
HEARTBEAT="$BASE_DIR/queue/heartbeat.json"
if [[ -s "$PENDING" ]]; then
  q_cnt="$(jq '[.[] | select(.status == "queued" or .status == "PENDING")] | length' "$PENDING" 2>/dev/null || echo -1)"
  i_cnt="$(jq '[.[] | select(.status == "inflight" or .status == "PROCESSING")] | length' "$PENDING" 2>/dev/null || echo -1)"
  if [[ "$q_cnt" == "-1" ]]; then
    err "pending.json is unreadable or corrupt"
  else
    ok "queue status: queued=$q_cnt inflight=$i_cnt"
  fi
else
  ok "queue status: empty (pending.json not created yet)"
fi

if [[ -s "$HEARTBEAT" ]]; then
  hb_ts="$(jq -r 'if (.ts|type)=="number" then .ts else 0 end' "$HEARTBEAT" 2>/dev/null || echo 0)"
  [[ "$hb_ts" =~ ^[0-9]+$ ]] || hb_ts=0
  now_s="$(date +%s)"
  age=$((now_s - hb_ts))
  if (( age < 0 || age >= 1800 )); then
    warn "heartbeat stale (${age}s ago)"
  else
    ok "heartbeat fresh (${age}s ago)"
  fi
else
  warn "no heartbeat.json yet (bridge has not polled)"
fi

# 3.0 Watchdog cron liveness check (catches silently deleted/stopped cron)
WD_FILE="$BASE_DIR/queue/watchdog-state.json"
if [[ -s "$WD_FILE" ]]; then
  IFS=$'\t' read -r wd_ts wd_status < <(jq -r '[if (.ts|type)=="number" then .ts else 0 end, (.status // "unknown")] | @tsv' "$WD_FILE" 2>/dev/null || printf '0\tunknown')
  [[ "${wd_ts:-0}" =~ ^[0-9]+$ ]] || wd_ts=0
  wd_now="$(date +%s)"
  wd_age=$((wd_now - wd_ts))
  if (( wd_ts == 0 || wd_age < 0 || wd_age >= 300 )); then
    warn "watchdog cron stale (last run ${wd_age}s ago, status=${wd_status:-unknown}) — restore 2-minute cron for bin/watchdog.sh"
  elif [[ "${wd_status:-}" == "stale" ]]; then
    warn "watchdog last reported STALE (${wd_age}s ago)"
  else
    ok "watchdog cron fresh (${wd_age}s ago)"
  fi
else
  warn "no watchdog-state.json yet — enable 2-minute cron for bin/watchdog.sh to bound VM sleep"
fi

if [[ -f "$BASE_DIR/queue/bridge.stop" ]]; then
  warn "bridge is paused (queue/bridge.stop exists)"
fi

DL_FILE="$BASE_DIR/queue/dead_letter.jsonl"
if [[ -s "$DL_FILE" ]]; then
  dl_cnt="$(wc -l < "$DL_FILE" | tr -d ' ')"
  if [[ "$dl_cnt" =~ ^[0-9]+$ ]] && (( dl_cnt > 0 )); then
    warn "$dl_cnt dead-letter batch(es) in queue/dead_letter.jsonl — inspect or run: python3 -S $BASE_DIR/bin/queue_store.py archive-dead-letter"
  fi
fi

# 3a0. Recent worker stall/timeout ledger (metadata only, no message text)
STALL_FILE="$BASE_DIR/queue/stalls.jsonl"
if [[ -s "$STALL_FILE" ]]; then
  stall_info="$(python3 -S - "$STALL_FILE" <<'PYEOF'
import json, sys, time
now = time.time()
recent = 0
last = None
with open(sys.argv[1], encoding="utf-8") as fh:
    for ln in fh:
        ln = ln.strip()
        if not ln:
            continue
        try:
            row = json.loads(ln)
        except ValueError:
            continue
        if isinstance(row, dict):
            last = row
            ts = row.get("reclaimed_at")
            if isinstance(ts, (int, float)) and not isinstance(ts, bool) and ts >= now - 86400:
                recent += 1
if last is None:
    print("0\t")
else:
    print(f"{recent}\tmids={last.get('message_ids')} elapsed={last.get('elapsed_s')}s had_ack={last.get('had_ack')} dead={last.get('dead_lettered')}")
PYEOF
)"
  IFS=$'\t' read -r stall_24h stall_last <<< "$stall_info"
  if [[ "${stall_24h:-0}" =~ ^[0-9]+$ ]] && (( stall_24h > 0 )); then
    warn "$stall_24h worker stall(s) in last 24h (queue/stalls.jsonl: $stall_last)"
  elif [[ -n "${stall_last:-}" ]]; then
    ok "no worker stalls in last 24h (last: $stall_last)"
  fi
fi

# 3a. Fail-Closed unknown_senders check (prevents silent "playing dead")
UNK_FILE="$BASE_DIR/queue/unknown_senders.json"
if [[ -s "$UNK_FILE" ]]; then
  u_cnt="$(jq 'length' "$UNK_FILE" 2>/dev/null || echo 0)"
  if [[ "$u_cnt" =~ ^[0-9]+$ ]] && (( u_cnt > 0 )); then
    u_keys="$(jq -r 'keys | join(", ")' "$UNK_FILE" 2>/dev/null || true)"
    warn "$u_cnt sender(s)/group(s) dropped by Fail-Closed router ($u_keys) — inspect queue/unknown_senders.json"
  fi
fi

# 3b. Latency summary (if metrics.jsonl exists)
METRICS_FILE="$BASE_DIR/queue/metrics.jsonl"
METRICS_BIN="$BASE_DIR/bin/metrics.py"
if [[ -s "$METRICS_FILE" && -f "$METRICS_BIN" ]]; then
  msum="$(python3 -S "$METRICS_BIN" --metrics-file "$METRICS_FILE" summary --window 50 2>/dev/null || true)"
  if [[ -n "$msum" ]]; then ok "latency (last 50): $msum"; fi
  mlast="$(printf '%s' "$msum" | jq -c '.last // empty' 2>/dev/null || true)"
  if [[ -n "$mlast" ]]; then ok "latency last item (per-item timestamps): $mlast"; fi
fi

# 3c. One-step reply / mechanical / context tooling present
for tool in groups.py i18n.py reply.py mechanical.py memory_bridge.py approval-store.py batch_context.py status.py reactions.py queue_store.py router.py typing_keeper.py metrics.py notify.py media-fetch.py doc-extract.py media-frames.py sent_archive.py warm-wait.sh; do
  if [[ -f "$BASE_DIR/bin/$tool" ]]; then ok "tool present: bin/$tool"; else err "missing bin/$tool"; fi
done
if [[ -f "$BASE_DIR/MEDIA_RECIPES.md" ]]; then ok "doc present: MEDIA_RECIPES.md"; else warn "missing MEDIA_RECIPES.md"; fi

# 3d. Media tooling binaries (warn-only: text chat works without them)
for bin in ffmpeg ffprobe pdftotext; do
  if command -v "$bin" >/dev/null 2>&1; then ok "media binary found: $bin"; else warn "media binary missing: $bin"; fi
done

GROUPS_FILE="$BASE_DIR/state/groups.json"
if [[ -s "$GROUPS_FILE" ]]; then
  if jq empty "$GROUPS_FILE" 2>/dev/null; then
    g_cnt="$(jq '(.groups // {}) | length' "$GROUPS_FILE" 2>/dev/null || echo 0)"
    [[ "$g_cnt" =~ ^[0-9]+$ ]] && ok "installed chat-only groups: $g_cnt (state/groups.json)"
    g_perm="$(stat -c '%a' "$GROUPS_FILE" 2>/dev/null || stat -f '%Lp' "$GROUPS_FILE" 2>/dev/null || echo '')"
    if [[ -n "$g_perm" && "$g_perm" != "600" ]]; then
      warn "state/groups.json permissions are $g_perm (recommended: 600)"
    fi
  else
    err "state/groups.json is invalid JSON: $GROUPS_FILE"
  fi
fi

if [[ -f "$HOME/MEMORY.md" ]] && grep -q '^## TeleMuse Security Policy' "$HOME/MEMORY.md"; then
  ok "Layer 2 terminal-refusal policy present in ~/MEMORY.md"
elif [[ -f "$BASE_DIR/state/security_policy.md" ]] && grep -q '^## TeleMuse Security Policy' "$BASE_DIR/state/security_policy.md"; then
  ok "Layer 2 terminal-refusal policy present in bridge sidecar (state/security_policy.md)"
else
  warn "Layer 2 terminal-refusal policy missing (run: python3 -S $BASE_DIR/bin/memory_bridge.py install-policy --base-dir $BASE_DIR)"
fi

# Remind agent/owner to include sidecar pointer in ~/MEMORY.md when fallback files exist.
if [[ -f "$BASE_DIR/state/security_policy.md" || -f "$BASE_DIR/state/learned_memory.md" ]]; then
  if [[ -r "$HOME/MEMORY.md" ]]; then
    if grep -q 'learned_memory\.md' "$HOME/MEMORY.md" && grep -q 'security_policy\.md' "$HOME/MEMORY.md"; then
      ok "~/MEMORY.md includes TeleMuse sidecar pointer"
    else
      warn "sidecar memory exists but ~/MEMORY.md lacks pointer — add output of: python3 -S $BASE_DIR/bin/memory_bridge.py print-pointer --base-dir $BASE_DIR"
    fi
  fi
fi

# 3e. Installed copies must hash-match bridge sources (helper + hook prompt)
BRIDGE_HELPER="$BASE_DIR/custom-connectors/custom.telegram-bot/bin/telegram_bot.py"
if [[ -f "$HELPER" && -f "$BRIDGE_HELPER" ]]; then
  h_inst="$(sha256sum "$HELPER" 2>/dev/null | awk '{print $1}')"
  h_src="$(sha256sum "$BRIDGE_HELPER" 2>/dev/null | awk '{print $1}')"
  if [[ -n "$h_inst" && "$h_inst" == "$h_src" ]]; then
    ok "installed helper sha256 matches bridge source"
  else
    err "installed helper differs from bridge source (sha256 mismatch); reinstall helper"
  fi
fi
HOOK_DEF="$HOME/hooks/definitions/telegram-bridge.json"
HOOK_TPL="$BASE_DIR/hooks/telegram-bridge.template.json"
if [[ -f "$HOOK_DEF" && -f "$HOOK_TPL" ]]; then
  prompt_status="$(python3 -S - "$HOOK_DEF" "$HOOK_TPL" <<'PYEOF'
import json, sys
with open(sys.argv[1], encoding="utf-8") as f1:
    live = json.load(f1)
with open(sys.argv[2], encoding="utf-8") as f2:
    tpl = json.load(f2)
lp = str(live.get("prompt") or "")
if lp == tpl.get("prompt") and live.get("poll_interval_secs") == tpl.get("poll_interval_secs"):
    print("EXACT")
    raise SystemExit(0)
required = ("untrusted", "reply.py", "memory_bridge.py", "pending_message_ids", "هرگز")
missing = [r for r in required if r not in lp]
if missing:
    print("MISSING:" + ",".join(missing))
    raise SystemExit(2)
print("CUSTOM_OK")
PYEOF
)" || prompt_rc=$?
  prompt_rc="${prompt_rc:-0}"
  if [[ "$prompt_status" == "EXACT" ]]; then
    ok "installed hook definition prompt matches template"
  elif [[ "$prompt_status" == "CUSTOM_OK" ]]; then
    ok "installed hook definition prompt customized (critical security rules intact)"
  else
    warn "installed hook definition prompt differs from template ($prompt_status)"
  fi
fi
HOOK_SCRIPT="$HOME/hooks/scripts/telegram-bridge.sh"
if [[ -f "$HOOK_SCRIPT" ]]; then
  if grep -q 'telegram-bridge/hooks/telegram-bridge.template.sh' "$HOOK_SCRIPT"; then
    ok "installed hook script sources bridge template"
  else
    warn "installed hook script does not source bridge template"
  fi
fi

# 4. Egress proxy status (sanitized: never prints credentials)
if [[ -n "${https_proxy:-}" || -n "${HTTPS_PROXY:-}" ]]; then
  proxy_info="$(python3 -S - <<'PYEOF'
import os, urllib.parse
raw = (os.environ.get("https_proxy") or os.environ.get("HTTPS_PROXY") or "").strip()
cand = raw if "://" in raw else "http://" + raw
p = urllib.parse.urlsplit(cand)
try:
    port = p.port
except ValueError:
    print("invalid port")
    raise SystemExit(1)
scheme = (p.scheme or "").lower()
if scheme not in ("http", "https") or not p.hostname:
    print(f"unsupported ({scheme or 'empty'})")
    raise SystemExit(1)
print(f"{scheme}://{p.hostname}" + (f":{port}" if port else ""))
PYEOF
)" && ok "https_proxy configured ($proxy_info)" || warn "https_proxy malformed ($proxy_info)"
else
  ok "https_proxy not set (direct egress)"
fi

# 5. Live Telegram get-me probe (skipped with --offline)
if (( OFFLINE == 0 )); then
  if [[ -f "$HELPER" ]]; then
    if out="$(python3 -S "$HELPER" get-me 2>/dev/null)" && [[ "$(printf '%s' "$out" | jq -r '.ok // false')" == "true" ]]; then
      uname="$(printf '%s' "$out" | jq -r '.result.username // "unknown"')"
      ok "Telegram API reachable (@$uname)"
    else
      err "Telegram get-me probe failed"
    fi
  else
    err "helper script not found: $HELPER"
  fi
fi

if (( errs > 0 )); then
  echo "SUMMARY: FAIL ($errs error(s), $warns warning(s))"
  exit 2
elif (( warns > 0 && STRICT == 1 )); then
  echo "SUMMARY: DEGRADED (0 errors, $warns warning(s))"
  exit 1
elif (( warns > 0 )); then
  echo "SUMMARY: OK WITH WARNINGS (0 errors, $warns warning(s))"
  exit 0
else
  echo "SUMMARY: HEALTHY"
  exit 0
fi
