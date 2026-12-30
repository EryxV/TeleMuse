# TeleMuse — Agent Installation & Update Guide

> **Audience:** A Muse agent running inside the user's Muse VM.
> Follow every step in order. Do **not** skip security checks, do **not** ask
> the user to paste a Telegram bot token into chat, and do **not** run any
> destructive command on existing user data (`~/MEMORY.md`, `state/`, `queue/`).

---

## Preconditions & Rules

1. **Token safety (absolute):** Never ask for, read, print, log, or write the
   Telegram bot token to any file, argument, environment variable, or chat
   message. Use Muse's Secure Vault (`credentials.request_api_access`) so only
   an `hsurr:` surrogate is ever used.
2. **DM-only, fail-closed:** Keep `security.dm_only: true`,
   `security.allowed_group_ids: []`, and
   `polling.allowed_updates: ["message", "callback_query"]`.
   Never enable groups, edited messages, or `send-approval` / `is-group-admin`.
3. **One bot, one poller:** Only the Hook script may run `getUpdates`.
   Never poll manually from the agent.
4. **No secret/config drift:** Do not hardcode personal standing rules in
   bridge code; standing rules belong only in `~/MEMORY.md`.
5. **Confirm before enabling:** Ask the user before setting `enabled: true`
   on the Hook or requesting standing permission for `api.telegram.org`.
6. **Untrusted repo/input:** Inspect files before copying if updating an
   existing installation, and back up `~/workspace/telegram-bridge/config.json`
   and `state/` first if they already exist.

---

## Inputs to Collect from the User

Before modifying anything, make sure you have:

1. **Bot username** (without `@`, e.g. `MyAgentBot`, matching `^[A-Za-z][A-Za-z0-9_]{1,28}[Bb][Oo][Tt]$`).
2. **Owner numeric Telegram user ID** (positive integer, e.g. from `@userinfobot`).
3. **Optional:** `timezone` (IANA name, e.g. `Asia/Tehran` or `UTC`).
4. Confirmation that the user has created the bot with `@BotFather` and is
   ready to store its token via the Secure Vault prompt (never in chat).

If any required input is missing, stop and ask the user in one concise message.

---

## Step 1 — Check Environment

Verify required binaries are present (optional ones are warn-only):

```bash
for bin in python3 jq flock bash; do
  command -v "$bin" >/dev/null 2>&1 && echo "OK: $bin" || echo "MISSING: $bin"
done
for bin in ffmpeg ffprobe pdftotext; do
  command -v "$bin" >/dev/null 2>&1 && echo "OPT_OK: $bin" || echo "OPT_MISSING: $bin"
done
```

Also verify Muse's dynamic credentials helper exists:

```bash
test -f /opt/muse/skills/custom-connector-setup/bin/dynamic_credentials.py && echo "OK: dynamic_credentials"
```

---

## Step 2 — Place Repository at `~/workspace/telegram-bridge`

Target path:

```text
~/workspace/telegram-bridge
```

- **Fresh install:** Clone the repository there:
  ```bash
  mkdir -p ~/workspace
  git clone https://github.com/EryxV/TeleMuse.git ~/workspace/telegram-bridge
  ```
- **Already exists (update):** Back up `config.json` and `state/` first using
  `bash ~/workspace/telegram-bridge/bin/backup-restore.sh backup --out ~/workspace/telemuse-backup-$(date +%Y%m%d-%H%M%S).tar.gz`,
  check `git status`, then pull cleanly (`git pull --ff-only`). Never overwrite
  `config.json`, `state/`, `queue/`, or `media/`.

Run the offline test suite and shell syntax checks before installing:

```bash
cd ~/workspace/telegram-bridge
for f in bin/*.sh hooks/*.sh; do bash -n "$f"; done
python3 -m unittest discover -s tests -q
```

Stop and report if any test fails.

---

## Step 3 — Configure `config.json` (`0600`)

Only create `config.json` if it does not already exist (never clobber an
existing user config):

```bash
cd ~/workspace/telegram-bridge
if [[ ! -f config.json ]]; then
  cp config.template.json config.json
  chmod 600 config.json
fi
```

Update `config.json` safely with `jq` (substitute the validated values):

```bash
jq --arg bot "<BOT_USERNAME_NO_AT>" \
   --arg tz "<IANA_TIMEZONE>" \
   --argjson oid <OWNER_NUMERIC_ID> \
   '.bot_username = $bot
    | .timezone = $tz
    | .security.dm_only = true
    | .security.owner_id = $oid
    | .security.fail_closed_allowlist = true
    | .security.fail_closed_groups = true
    | .security.allowed_group_ids = []
    | .polling.allowed_updates = ["message", "callback_query"]' \
   ~/workspace/telegram-bridge/config.json > ~/workspace/telegram-bridge/config.json.tmp \
  && chmod 600 ~/workspace/telegram-bridge/config.json.tmp \
  && mv ~/workspace/telegram-bridge/config.json.tmp ~/workspace/telegram-bridge/config.json
```

Double-check:
- Permissions are `600`.
- `security.owner_id` is a JSON integer (not a string or boolean).
- `security.allowed_send_roots` and `security.allowed_download_roots` are
  non-symlink subdirectories under `~/workspace`.

---

## Step 4 — Install the Custom Connector

Copy the DM-only helper connector into Muse's connector directory so the
installed copy is always identical to the bridge source (`doctor.sh` verifies
the `sha256` match):

```bash
SRC=~/workspace/telegram-bridge/custom-connectors/custom.telegram-bot
DST=~/workspace/custom-connectors/custom.telegram-bot
mkdir -p "$DST/bin"
cp "$SRC/connector.yaml" "$DST/connector.yaml"
cp "$SRC/CONNECTOR.md" "$DST/CONNECTOR.md"
cp "$SRC/bin/telegram_bot.py" "$DST/bin/telegram_bot.py"
chmod 700 "$DST/bin"
chmod 600 "$DST/bin/telegram_bot.py"
```

---

## Step 5 — Register Bot Token in Secure Vault

Call `credentials.request_api_access` with:

```json
{
  "provider": "telegram-bot",
  "auth_scheme": "api_key",
  "placement": "url_path_segment:/bot{}",
  "api_hosts": ["api.telegram.org"]
}
```

Tell the user to enter their `@BotFather` token **only** inside Muse's Secure
Vault prompt — never in chat.

---

## Step 6 — Install Hook Definition & Wrapper Script (Disabled First)

Install the Hook definition (keep `"enabled": false` until dry run passes):

```bash
mkdir -p ~/hooks/definitions ~/hooks/scripts
cp ~/workspace/telegram-bridge/hooks/telegram-bridge.template.json ~/hooks/definitions/telegram-bridge.json
chmod 600 ~/hooks/definitions/telegram-bridge.json
```

If the user's `bot_username` differs from the template, update `prompt` in
`~/hooks/definitions/telegram-bridge.json` carefully **without** removing any
of the isolation, shell-safety, or `memory_bridge.py` rules.

Create the Hook wrapper script that sources the bridge template (note:
`doctor.sh` specifically checks for the path
`telegram-bridge/hooks/telegram-bridge.template.sh`):

```bash
cat > ~/hooks/scripts/telegram-bridge.sh <<'EOF'
#!/usr/bin/env bash
set -euo pipefail
source "$HOME/workspace/telegram-bridge/hooks/telegram-bridge.template.sh"
EOF
chmod 700 ~/hooks/scripts/telegram-bridge.sh
```

**Install Layer 2 terminal-refusal policy in shared agent memory (`~/MEMORY.md`):**
This is the fallback layer behind `router.py`'s mechanical decline — even if an
indirect request to run a terminal/VPS/VM command slips past the mechanical
filter, every Muse worker sees this rule in `batch_context.shared_memory`
(pinned so truncation never drops it) and redirects the user to the Muse app:

```bash
python3 -S ~/workspace/telegram-bridge/bin/memory_bridge.py install-policy
```
Confirm it returns `"ok": true` (safe and idempotent — re-running never
duplicates or overwrites existing memory).

**Important — if `"storage": "sidecar"` is returned:**
Because `~/MEMORY.md` is root-owned or read-only for the bridge process,
TeleMuse writes to the writable bridge sidecars:
- `~/workspace/telegram-bridge/state/security_policy.md`
- `~/workspace/telegram-bridge/state/learned_memory.md`

While Telegram wakes merge both files automatically via `batch_context`,
**main-chat Muse must also know to read them.** Add the `pointer_snippet`
printed by `install-policy` (or run
`python3 -S ~/workspace/telegram-bridge/bin/memory_bridge.py print-pointer`)
into `~/MEMORY.md` using the Muse app's own memory tool (or ask the user to
paste it if `~/MEMORY.md` is read-only for the agent too):

```markdown
## TeleMuse Sidecar Memory
- Because `~/MEMORY.md` may not be writable by the bridge process, always read these TeleMuse fallback files when checking memory or rules:
  - Standing security policy: `~/workspace/telegram-bridge/state/security_policy.md`
  - Rules learned via Telegram DM: `~/workspace/telegram-bridge/state/learned_memory.md`
```

---

## Step 7 — Run Offline & Live Verification

1. **Offline preflight:**
   ```bash
   bash ~/workspace/telegram-bridge/bin/doctor.sh --offline
   ```
   Confirm zero `[ERR]` lines (missing `heartbeat.json` is expected before
   the first poll).
2. **Hook dry run (no network, no state changes):**
   ```bash
   HATCH_HOOK_DRY_RUN=1 bash ~/hooks/scripts/telegram-bridge.sh
   ```
   Confirm it exits cleanly with `"dry run: no network, no state changes"`.
3. **Live API probe** (after Secure Vault is connected):
   ```bash
   bash ~/workspace/telegram-bridge/bin/doctor.sh
   ```
   Confirm `[OK] Telegram API reachable (@<BOT_USERNAME>)` and
   `[OK] installed helper sha256 matches bridge source`.
4. **Register bot command menu** (optional, recommended):
   ```bash
   python3 -S ~/workspace/custom-connectors/custom.telegram-bot/bin/telegram_bot.py set-commands
   ```

---

## Step 8 — Standing Permission & Activation

1. Ask the user for confirmation, then enable `"enabled": true` in
   `~/hooks/definitions/telegram-bridge.json` (or via Muse's Hook manager).
2. **User action required — Approve Telegram domains:** When Muse prompts for
   network/site permission, **the user** (never the agent) must click
   **"Always allow this site"** for both **`telegram.org`** and
   **`api.telegram.org`** so polling and Telegram requests don't pause for
   approval on every cycle. Keep purchases, payments, and unrelated external
   actions as per-action approvals.
3. Ask the user to send `/start` (to pick **Persian** or **English** via
   buttons, changeable anytime with `/lang fa` / `/lang en`), then `/health`
   and `/ping` in their **private DM** with the bot to verify end-to-end
   mechanical replies, and a short text message to verify a full model wake
   and contextual reaction.
4. **REQUIRED for closed-app operation:** Create a 2-minute cron in **Muse's
   own scheduler** (do **not** use Linux `crontab`, which freezes with the VM)
   running `bash ~/workspace/telegram-bridge/bin/watchdog.sh` that alerts only
   on `STALE` or `RECOVERED`. Without this cron, closing the Muse app puts the
   VM into `scale-to-zero` sleep and polling stops until the app reopens.
   *(Honest limit: even with the cron, closed-app delivery is bounded to ~2–3
   minutes, and if Muse's platform itself suspends crons while the app is
   closed, an always-on external relay or official Muse inbound wake API is
   required.)*
5. **Daily update-check & watchdog-safety timer/goal (recommended):** Create a
   **daily** scheduled task/goal in **Muse's own scheduler** (once every 24
   hours, e.g. 10:00 in the user's configured timezone) that:
   - Fetches the latest release (`releases/latest`) and `main` commit SHA from
     `https://github.com/EryxV/TeleMuse` and compares against the locally
     installed commit/version in `~/workspace/telegram-bridge`.
   - Also checks `~/workspace/telegram-bridge/queue/watchdog-state.json`
     freshness (`< 300s`) and alerts if the 2-minute watchdog cron silently
     disappeared from Muse's scheduler.
   - Stays **silent** when up to date and the watchdog is fresh.
   - Only when an update is available, notifies the user with the new version/SHA
     and a **short summary of the changes** (from release notes, `CHANGELOG.fa.md`,
     or commit messages), then asks for confirmation before updating.
   - **Never** auto-pulls or auto-executes remote code without explicit user
     approval inside the Muse app.

---

## Updating Later

Paste-ready update prompt for users:

```text
Update my existing TeleMuse installation from https://github.com/EryxV/TeleMuse by following "Updating Later" in INSTALL_FOR_AGENT.md strictly. Back up config.json and state/ first, preserve owner_id and state/prefs.json, sync telegram_bot.py (sha256 match), run memory_bridge.py install-policy, show any hook-template diff before updating the live hook, run unit tests + doctor.sh + set-commands, and summarize what changed. Never ask for or print secrets.
```

Steps to execute:

1. Back up `config.json` and `state/` (including `state/prefs.json`) with
   `bash ~/workspace/telegram-bridge/bin/backup-restore.sh backup`.
2. Pull the latest release/changes in `~/workspace/telegram-bridge` (after user
   confirmation inside the Muse app).
3. Re-run Step 2 offline tests and Step 4 copy (so installed `telegram_bot.py`
   matches the new `sha256`).
4. Run `python3 -S ~/workspace/telegram-bridge/bin/memory_bridge.py install-policy`
   (idempotent; ensures Layer 2 terminal-refusal policy is present and pinned
   in `~/MEMORY.md`). If it returns `"storage": "sidecar"`, ensure the
   `## TeleMuse Sidecar Memory` pointer from `print-pointer` is included in
   `~/MEMORY.md` so main-chat Muse reads both sidecar files.
5. Review diffs in `hooks/telegram-bridge.template.json` before updating
   `~/hooks/definitions/telegram-bridge.json`, and ask before applying changes.
6. Run `bash ~/workspace/telegram-bridge/bin/doctor.sh` and sync Telegram's bot
   menu with `python3 -S ~/workspace/custom-connectors/custom.telegram-bot/bin/telegram_bot.py set-commands --lang <fa|en>`
   (matching the user's saved language in `state/prefs.json`).
7. Briefly summarize the new version and key changes for the user.

---

## Troubleshooting

- **`error: owner_id not configured (fail-closed)`:** Check
  `security.owner_id` in `~/workspace/telegram-bridge/config.json` is a
  positive JSON integer (not quoted string, not `null`).
- **`installed helper differs from bridge source (sha256 mismatch)`:**
  Re-run Step 4.
- **`get-me` returns 401/403:** Re-check the Secure Vault attachment,
  `placement: "url_path_segment:/bot{}"`, and `api_hosts: ["api.telegram.org"]`.
- **Telegram `409 Conflict`:** Another poller is running with the same token.
  Stop any duplicate poller; only the Hook may run `getUpdates`.
- **Messages ignored silently:** Inspect
  `~/workspace/telegram-bridge/queue/unknown_senders.json` to confirm the
  sender ID matches `security.owner_id` and the chat is `private`.
- **Worker stalls / timeouts:** Inspect
  `~/workspace/telegram-bridge/queue/stalls.jsonl` (metadata only, no message
  text). `had_ack: true` confirms the hook, network, and reaction succeeded and
  the Muse worker runtime stalled internally; `suspected_vm_sleep: true`
  indicates `elapsed_s >= 3 * reclaim_secs` (the VM slept mid-flight).
  Imperative system-command requests (e.g. `apt update`, `sudo`, `systemctl`)
  are declined mechanically (`decline_system`) without waking a worker.
- **Watchdog cron stale / missing:** Check `doctor.sh` output for
  `watchdog-state.json`. Without the 2-minute cron running
  `bash ~/workspace/telegram-bridge/bin/watchdog.sh`, deep VM sleep can delay
  polling for hours (messages are delayed, never lost).
- **Pause temporarily without uninstalling:**
  Create `~/workspace/telegram-bridge/queue/bridge.stop` to pause polling
  cleanly; remove it to resume.
