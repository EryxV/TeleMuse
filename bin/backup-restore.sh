#!/usr/bin/env bash
# backup-restore.sh — zero-credential workspace memory backup & incremental restore (v2.1.0).
#
# Archives config.json, state/, archive/, ambient/, and transcripts/ (excluding
# lock/tmp files; Bot Tokens live in Muse Vault and are NEVER included).
# Default restore mode is incremental (--merge): never overwrites existing local files.
#
# Usage:
#   backup-restore.sh backup  --out <backup.tar.gz> [--base-dir <dir>]
#   backup-restore.sh restore --in  <backup.tar.gz> [--base-dir <dir>] [--merge|--overwrite]
set -euo pipefail

CMD="${1:-}"
shift || true
BASE_DIR="${TELEGRAM_BRIDGE_DIR:-$HOME/workspace/telegram-bridge}"
ARCHIVE_PATH=""
MODE="merge"

while [[ $# -gt 0 ]]; do
  case "$1" in
    --out|--in) [[ $# -ge 2 ]] || { echo "$1 needs a value" >&2; exit 2; }; ARCHIVE_PATH="$2"; shift 2 ;;
    --base-dir) [[ $# -ge 2 ]] || { echo "--base-dir needs a value" >&2; exit 2; }; BASE_DIR="$2"; shift 2 ;;
    --merge) MODE="merge"; shift ;;
    --overwrite) MODE="overwrite"; shift ;;
    *) echo "unknown arg: $1" >&2; exit 2 ;;
  esac
done

if [[ -z "$CMD" || -z "$ARCHIVE_PATH" ]]; then
  echo "usage: backup-restore.sh backup --out <file.tar.gz> | restore --in <file.tar.gz> [--merge|--overwrite]" >&2
  exit 2
fi

if [[ "$CMD" == "backup" ]]; then
  mkdir -p "$(dirname "$ARCHIVE_PATH")"
  items=()
  for rel in config.json state archive ambient transcripts; do
    [[ -e "$BASE_DIR/$rel" ]] && items+=("$rel")
  done
  if [[ ${#items[@]} -eq 0 ]]; then
    echo '{"ok": false, "error": "nothing_to_backup"}'
    exit 1
  fi
  (umask 077; tar -czf "$ARCHIVE_PATH" \
    --exclude='*.lock' --exclude='*.tmp.*' --exclude='keepers' \
    -C "$BASE_DIR" "${items[@]}")
  chmod 600 "$ARCHIVE_PATH" 2>/dev/null || true
  sz="$(stat -c '%s' "$ARCHIVE_PATH" 2>/dev/null || stat -f '%z' "$ARCHIVE_PATH" 2>/dev/null || echo 0)"
  jq -cn --arg out "$ARCHIVE_PATH" --argjson bytes "$sz" --argjson items "${#items[@]}" \
    '{ok: true, mode: "backup", out: $out, bytes: $bytes, items: $items}' 
  exit 0
fi

if [[ "$CMD" == "restore" ]]; then
  [[ -f "$ARCHIVE_PATH" ]] || { echo '{"ok": false, "error": "archive_not_found"}'; exit 1; }
  mkdir -p "$BASE_DIR"
  chmod 700 "$BASE_DIR" 2>/dev/null || true
  if ! python3 -S - "$ARCHIVE_PATH" "$BASE_DIR" <<'PYEOF'
import os, sys, tarfile
allowed = ("config.json", "state", "archive", "ambient", "transcripts")
base = os.path.realpath(sys.argv[2])
try:
    with tarfile.open(sys.argv[1], "r:gz") as tf:
        members = tf.getmembers()
        if len(members) > 10000:
            sys.exit(1)
        total = 0
        for m in members:
            name = m.name
            parts = [x for x in name.split("/") if x not in ("", ".")]
            if name.startswith("/") or ".." in parts or not parts or parts[0] not in allowed:
                sys.exit(1)
            if m.issym() or m.islnk() or m.isdev() or m.isfifo():
                sys.exit(1)
            total += max(m.size, 0)
            if total > 512 * 1024 * 1024:
                sys.exit(1)
            # Refuse to extract through any pre-existing symlink component.
            cur = base
            for part in parts:
                cur = os.path.join(cur, part)
                if os.path.islink(cur):
                    sys.exit(1)
except SystemExit:
    raise
except Exception:
    sys.exit(1)
PYEOF
  then
    echo '{"ok": false, "error": "unsafe_archive_members"}'
    exit 1
  fi
  STAGING="$(mktemp -d "$BASE_DIR/.restore-staging.XXXXXX")"
  trap 'rm -rf "$STAGING"' EXIT
  tar -xzf "$ARCHIVE_PATH" --no-same-owner --no-same-permissions -C "$STAGING"
  # Validate a restored config before it can take effect: DM-only must stay
  # on and the owner must not change under an existing configured owner.
  if [[ -f "$STAGING/config.json" ]]; then
    if ! jq -e '.security.dm_only == true' "$STAGING/config.json" >/dev/null 2>&1; then
      echo '{"ok": false, "error": "restored_config_not_dm_only"}'
      exit 1
    fi
    cur_owner="$(jq -r 'if (.security.owner_id|type)=="number" then .security.owner_id else empty end' "$BASE_DIR/config.json" 2>/dev/null || true)"
    new_owner="$(jq -r 'if (.security.owner_id|type)=="number" then .security.owner_id else empty end' "$STAGING/config.json" 2>/dev/null || true)"
    if [[ -n "$cur_owner" && "$new_owner" != "$cur_owner" ]]; then
      echo '{"ok": false, "error": "restored_config_changes_owner"}'
      exit 1
    fi
  fi
  if [[ "$MODE" == "merge" ]]; then
    (cd "$STAGING" && find . -type f -print0) | while IFS= read -r -d '' rel; do
      dest="$BASE_DIR/${rel#./}"
      if [[ ! -e "$dest" && ! -L "$dest" ]]; then
        mkdir -p "$(dirname "$dest")"
        cp "$STAGING/${rel#./}" "$dest"
      fi
    done
  else
    cp -a "$STAGING/." "$BASE_DIR/"
  fi
  rm -rf "$STAGING"
  trap - EXIT
  find "$BASE_DIR" -type d -exec chmod 700 {} + 2>/dev/null || true
  find "$BASE_DIR" -type f \( -name '*.json' -o -name '*.jsonl' -o -name '*.md' \) -exec chmod 600 {} + 2>/dev/null || true
  jq -cn --arg mode "$MODE" --arg base "$BASE_DIR" '{ok: true, mode: $mode, base_dir: $base}' 
  exit 0
fi

echo "unknown command: $CMD" >&2
exit 2
