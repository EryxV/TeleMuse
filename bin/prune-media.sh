#!/usr/bin/env bash
# prune-media.sh — remove downloaded Telegram media older than N days (default 14).
# Usage: prune-media.sh [--days 14] [--media-dir <dir>] [--dry-run]
set -euo pipefail

DAYS=14
MEDIA_DIR="${TELEGRAM_BRIDGE_MEDIA_DIR:-$HOME/workspace/telegram-bridge/media}"
DRY_RUN=0

while [[ $# -gt 0 ]]; do
  case "$1" in
    --days) [[ $# -ge 2 ]] || { echo "--days needs a value" >&2; exit 2; }; DAYS="$2"; shift 2 ;;
    --media-dir) [[ $# -ge 2 ]] || { echo "--media-dir needs a value" >&2; exit 2; }; MEDIA_DIR="$2"; shift 2 ;;
    --dry-run) DRY_RUN=1; shift ;;
    *) echo "usage: prune-media.sh [--days 14] [--media-dir <dir>] [--dry-run]" >&2; exit 2 ;;
  esac
done

[[ "$DAYS" =~ ^[0-9]+$ ]] || { echo "--days must be an integer" >&2; exit 2; }
MEDIA_REAL="$(cd "$MEDIA_DIR" 2>/dev/null && pwd -P || printf '%s' "$MEDIA_DIR")"
case "$MEDIA_REAL" in
  /|"$HOME"|"$HOME/workspace"|"$HOME/workspace/telegram-bridge")
    echo "refusing to prune broad directory: $MEDIA_REAL" >&2; exit 2 ;;
esac
case "$MEDIA_REAL" in
  */media|*/media/*) : ;;
  *) echo "refusing to prune non-media directory: $MEDIA_REAL" >&2; exit 2 ;;
esac
if [[ ! -d "$MEDIA_DIR" ]]; then
  printf '{"deleted": 0, "freed_bytes": 0, "dry_run": %s}\n' "$( (( DRY_RUN == 1 )) && echo true || echo false )"
  exit 0
fi

deleted=0
freed=0
while IFS= read -r -d '' f; do
  sz="$(stat -c '%s' "$f" 2>/dev/null || stat -f '%z' "$f" 2>/dev/null || echo 0)"
  if (( DRY_RUN == 0 )); then
    rm -f "$f"
  fi
  deleted=$((deleted + 1))
  freed=$((freed + sz))
done < <(find "$MEDIA_DIR" -type f -mtime +"$DAYS" ! -name 'media-index.json' ! -name 'media-index.json.lock' -print0 2>/dev/null)

# Clean empty subdirectories left behind inside media/frames/ and dated folders.
if (( DRY_RUN == 0 )); then
  find "$MEDIA_DIR" -mindepth 1 -type d -empty -delete 2>/dev/null || true
fi

# Index cleanup: drop entries whose file is gone (pruned/expired).
if (( DRY_RUN == 0 )) && [[ -f "$MEDIA_DIR/media-index.json" ]]; then
  MEDIA_DIR="$MEDIA_DIR" python3 -S - <<'PYEOF' || true
import fcntl, json, os, tempfile
media = os.environ["MEDIA_DIR"]
path = os.path.join(media, "media-index.json")
try:
    import stat as _stat
    _lfd = os.open(path + ".lock", os.O_CREAT | os.O_RDWR | getattr(os, "O_NOFOLLOW", 0), 0o600)
    if not _stat.S_ISREG(os.fstat(_lfd).st_mode):
        os.close(_lfd)
        raise OSError("lock path is not a regular file")
    with os.fdopen(_lfd, "r+") as lock:
        fcntl.flock(lock.fileno(), fcntl.LOCK_EX)
        with open(path, encoding="utf-8") as fh:
            data = json.load(fh)
        entries = data.get("entries") if isinstance(data, dict) else {}
        if isinstance(entries, dict):
            kept = {k: v for k, v in entries.items()
                    if isinstance(v, dict)
                    and os.path.isfile(str(v.get("local_path") or ""))
                    and not os.path.islink(str(v.get("local_path") or ""))}
            if len(kept) != len(entries):
                fd, tmp = tempfile.mkstemp(dir=media, prefix=".idx-")
                with os.fdopen(fd, "w", encoding="utf-8") as fh:
                    json.dump({"entries": kept}, fh, ensure_ascii=False)
                    fh.flush(); os.fsync(fh.fileno())
                os.chmod(tmp, 0o600)
                os.replace(tmp, path)
except Exception:
    pass
PYEOF
fi

printf '{"deleted": %d, "freed_bytes": %d, "dry_run": %s}\n' \
  "$deleted" "$freed" "$( (( DRY_RUN == 1 )) && echo true || echo false )"
