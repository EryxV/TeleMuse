# TeleMuse

**A hardened, DM-only Telegram bridge for [Muse](https://muse.ai) with bidirectional shared memory, proxy-aware keep-alive, atomic multi-reply bursts, and one-prompt agent installation.**

[![License: Apache-2.0](https://img.shields.io/badge/license-Apache--2.0-blue.svg)](LICENSE)
[![CI](https://github.com/EryxV/TeleMuse/actions/workflows/ci.yml/badge.svg)](https://github.com/EryxV/TeleMuse/actions/workflows/ci.yml)
[![Release](https://img.shields.io/github/v/release/EryxV/TeleMuse)](https://github.com/EryxV/TeleMuse/releases/tag/v1.4.0)
[![Security: DM-only](https://img.shields.io/badge/access-owner%20DM--only-2ea44f.svg)](#security-model)

[مستندات فارسی (Persian)](README.fa.md) · [Agent Install Guide](INSTALL_FOR_AGENT.md) · [Media Recipes](MEDIA_RECIPES.md) · [Connector Spec](custom-connectors/custom.telegram-bot/CONNECTOR.md)

TeleMuse connects your private Telegram bot to your Muse agent inside the Muse VM using Muse's official Hook mechanism and Telegram's official Bot API. No external server, no VPS, no Bluetooth pairing, and no unofficial protocol.

> [!IMPORTANT]
> TeleMuse is **single-owner and fail-closed by default (private DM-only)**. Groups stay completely blocked until the owner explicitly runs `/install` inside a group, which enables **chat-only Telegram transport with safe internet/read-only tools and scoped shared memory** (no buttons, files, media, reactions, or terminal/VPS/DM commands; memory *writes* remain strictly locked to verified direct numeric `owner_id` messages; non-owner wakes receive secret-scrubbed `shared_memory` under a strict no-leak policy without raw owner DM history or `owner_id`).

## Key Features

### Security & Trust Boundaries
- **Owner DM-only, fail-closed everywhere:** Only `chat_id == from_id == owner_id` in a private chat is processed. Missing or invalid `owner_id` fails closed across the router, connector helper, `reply.py`, `mechanical.py`, `record-state.py`, `memory_bridge.py`, `batch_context.py`, and `approval-store.py`.
- **Secure Vault surrogate isolation:** The bot token never lives in code, config, logs, or chat. Requests send an `hsurr:` surrogate from `dynamic_credentials`, and Muse's egress proxy swaps in the real token on exit to `api.telegram.org`.
- **Consistent secret scrubbing:** `_redact()` across `telegram_bot.py`, `reply.py`, `media-fetch.py`, and `notify.py` strips `hsurr:` surrogates, bot token shapes, `/bot.../` paths, `Authorization: Bearer` headers, `http(s)://user:pass@` proxy credentials, and explicit `token`/`api_key`/`password`/`passwd`/`secret` key-value pairs without mangling normal prose.
- **Anti-prompt-injection & 3-layer VPS/terminal command refusal:** All inbound Telegram content (text, captions, quotes, forwards, via-bot content, extracted files) is tagged as untrusted data and config-driven script execution is removed. Requests to run commands on Muse's VPS/VM terminal, manage OS packages/files, or change bridge config via Telegram are blocked across three layers: (1) mechanical `decline_system` in `router.py` (zero tokens, no wake), (2) a pinned standing policy installed in `~/MEMORY.md` via `memory_bridge.py install-policy` for indirect phrasing missed by layer 1, and (3) the Hook wake prompt — all redirecting the user to the **Muse app main chat**.
- **Hardened file & state handling:** Outbound uploads validate regular non-symlink files, magic bytes, and allowed `~/workspace` subdirectories via a single `O_NOFOLLOW` read. Inbound downloads stream with a 20 MiB hard cap and magic-byte checks (archives, scripts, HTML, and executables are blocked). Mutable JSON/JSONL files use locked `tempfile.mkstemp` (`0600`) + `fsync` + atomic `os.replace`, and corrupt files are quarantined instead of wiped.
- **Single-use inline buttons:** Buttons use unguessable expiring tokens (`cb1:<token>`) in a locked local registry, bound to owner DM and origin message, consumed only after durable enqueue, and automatically cleaned up on failed claims/fallbacks. Buttons never authorize sensitive actions alone.

### Speed, Reliability & Multi-Message Bursts
- **Proxy-aware HTTPS keep-alive:** `telegram_bot.py` reuses a thread-local TLS socket with proactive idle recycling (`25s`), tunneling via HTTP `CONNECT` whenever `https_proxy` / `HTTPS_PROXY` is configured (honoring `no_proxy` / `NO_PROXY`, failing closed on malformed/unsupported proxy URLs, and keeping `Proxy-Authorization` strictly scoped to `CONNECT`).
- **Hardened API client:** Responses are capped at `10 MiB`, `409 Conflict` returns immediately without hammering Telegram, `429` honors float `retry_after` with safety headroom, and `5xx`/network retries use exponential backoff with random jitter.
- **Atomic multi-reply bursts (`--replies-json-stdin`):** When multiple messages arrive back-to-back, wake payloads (both Hook and `warm-wait.sh`) sort messages ascending, list `pending_message_ids`, and set `reply_mode_hint: "multi"`. `reply.py` replies separately to each `message_id`, enforces per-message idempotency (`reply:<chat>:<mid>`), and marks batches `DONE` **only** after every reply succeeds — so retries never duplicate sent replies and never lose unanswered peers.
- **Inbound burst debouncing:** `companions.inbound_debounce_secs` (default `2s` in template) coalesces rapid plain-text messages with a `2x` starvation cap, while commands, media, and callbacks bypass immediately.
- **Continuous lease loop & optional warm mode:** One Hook run long-polls continuously for up to 9 minutes (`companions.lease_secs`, default `540s`), backed by a 2-minute `watchdog.sh` cron. Optional `companions.warm_enabled` keeps a worker waiting via `bin/warm-wait.sh`.
- **Daily update check (recommended during install):** `INSTALL_FOR_AGENT.md` configures a daily Muse-scheduler task that checks `github.com/EryxV/TeleMuse` and alerts only when a newer release or commit is available, with a summary of changes (never auto-updates without approval).

### Bidirectional Shared Memory & UX
- **Main chat <-> Telegram memory:** A capped digest of `~/MEMORY.md` (max 6,000 chars) attaches to every wake while preserving the newest `## Learned via Telegram` entries. Durable rules stated in the owner's own DM words are written back via `bin/memory_bridge.py remember` after exact-quote verification, forward/via-bot rejection, secret blocking, and exact-note dedupe.
- **Zero placeholder text:** No fake "working..." messages. Inbound messages get an instant contextual reaction (word-boundary matched across Persian and English within Telegram's 73 allowed emojis) plus continuous typing (`typing_keeper.py`).
- **Instant mechanical commands:** `/start`, `/lang`, `/ping`, `/status`, `/health`, `/memory`, `/groups`, `/stop`, and `/help` run without waking the model, separating model vs. mechanical latency and reporting `dead-letter`, `warm`, and `bridge.stop` state. The command menu is scoped strictly to the owner's private DM (clearing `default`, `all_private_chats`, `all_group_chats`, and `all_chat_administrators`).
- **Opt-in chat-only group mode:** Send `/install` in a group (owner only, non-anonymous, non-forwarded) so anyone can chat via reply or `@bot_username`. Strictly isolated from owner DM history, `~/MEMORY.md`, files, buttons, callbacks, and system commands. Owner controls include `/disablefor <id|@user>`, `/enablefor <id|@user>`, `/disableall` (temporary pause preserving blocklist & history), `/uninstall` (full removal + local purge), and DM `/groups` / remote `/uninstall -100...`. Includes a bounded per-group ambient context buffer (last 10 unmentioned messages, 2h TTL, sanitized `untrusted: true`), per-group/per-user rate limiting, and supergroup migration (`migrate_to_chat_id`). *(Note: for plain `@mention` triggers and ambient context on a non-admin bot, disable Privacy Mode via `@BotFather` `/setprivacy` → Disable and re-add the bot; replies always work either way.)*
- **Write-first `~/MEMORY.md` & sidecar pointer:** `memory_bridge.py` tries writing directly to `~/MEMORY.md` first (atomic replace preserving non-world-writable mode, or verified in-place `O_NOFOLLOW`/`st_nlink == 1`/inode-matched write with alt lock when `~` is read-only but `~/MEMORY.md` itself is writable), and falls back cleanly to `state/security_policy.md` and `state/learned_memory.md` (`0600`) only when OS permissions genuinely deny access. `print-pointer` outputs the `## TeleMuse Sidecar Memory` snippet so main-chat Muse reads both sidecars too.
- **Rich formatting, RTL wrap, drafts & media:** Markdown-to-HTML with plain-text fallback, optional code-fence-safe `rtl_wrap` (`U+200F` RLM via `--rtl-wrap` or `features.rtl_wrap`), automatic `sendRichMessage` for long replies/tables, ephemeral `send-draft` / `send-rich-draft` previews, `.txt`/`.md` export buttons backed by a SHA-256 archive, full bidirectional media (photos, GIFs, stickers with honest `.tgs` thumbnails, video, voice, audio, albums), and bounded document extraction (`txt`, `md`, `csv`, `json`, `rtf`, `pdf`, `docx`, `xlsx`, `pptx`, `odt`, `epub`).

## Quick Start (Install with Muse)

No `install.sh` is required. Paste this prompt into your Muse chat and replace the placeholders:

```text
Install TeleMuse from https://github.com/EryxV/TeleMuse by following INSTALL_FOR_AGENT.md strictly.
- bot_username: <YOUR_BOT_USERNAME_WITHOUT_AT>
- owner_id: <YOUR_NUMERIC_TELEGRAM_ID>
- timezone: <OPTIONAL_IANA_TIMEZONE, e.g. Asia/Tehran>
Ask me for the Secure Vault token prompt at Step 5 (never ask for the token in chat), run the tests, dry run, and doctor.sh, and ask before enabling the Hook.
```

> [!WARNING]
> **Never paste your Telegram bot token into chat.** If exposed, revoke it immediately with `/revoke` in `@BotFather`.
> When Muse shows permission prompts for **`telegram.org`** or **`api.telegram.org`**, **you** (the user, not the agent) must select **"Always allow this site"** so the bridge isn't blocked waiting for approval.

### Updating Existing Installations

Already using TeleMuse? Paste this prompt into your Muse chat:

```text
Update my existing TeleMuse installation from https://github.com/EryxV/TeleMuse by following the "Updating Later" section of INSTALL_FOR_AGENT.md strictly.
- Back up config.json and state/ first (keep my owner_id, language, and custom settings untouched).
- Pull the latest release/main, copy the updated telegram_bot.py connector so sha256 matches, and run memory_bridge.py install-policy (idempotent Layer 2 rule).
- Review any diff in hooks/telegram-bridge.template.json before updating ~/hooks/definitions/telegram-bridge.json and ask me before applying changes.
- Run the offline unit tests and bin/doctor.sh, sync bot commands with set-commands, and summarize what changed.
- Never ask for my bot token in chat and never print secrets.
```

See [INSTALL_FOR_AGENT.md](INSTALL_FOR_AGENT.md) for the complete install, update, and troubleshooting runbook.

## Architecture

```mermaid
flowchart TD
  TG[Telegram Private DM] <-->|Official Bot API long-poll| HOOK[hooks/telegram-bridge.template.sh]
  HOOK --> ROUTER[bin/router.py — DM-only allowlist & /commands]
  ROUTER -->|Mechanical| MECH[bin/mechanical.py — /ping /status /health /memory /stop /help & exports]
  ROUTER -->|Wake| Q[bin/queue_store.py — ordered atomic queue]
  Q --> CTX[bin/batch_context.py + ~/MEMORY.md digest]
  CTX --> WORKER[Muse Worker]
  WORKER --> REPLY[bin/reply.py — single or --replies-json-stdin]
  WORKER --> MEM[bin/memory_bridge.py remember]
  REPLY --> HELPER[custom.telegram-bot/bin/telegram_bot.py]
  MECH --> HELPER
  HELPER -->|keep-alive CONNECT tunnel + hsurr swap| PROXY[Muse Egress Proxy]
  PROXY --> API[api.telegram.org]
```

Polling and wake-up take roughly `0–1.5s`; a cold worker reply has a floor of `~8s` because Muse wakes a fresh worker per turn. If the VM deep-sleeps despite the 9-minute lease, delivery can be delayed `~2–3` minutes until the watchdog wakes it — messages are delayed, never lost.

## Commands & Scripts Guide

> [!TIP]
> Never run `telegram_bot.py get-updates` manually — only the Hook may poll, otherwise a second poller causes `409 Conflict` and steals updates.

### Telegram Commands (zero-token, mechanical)

| Command | Action |
|---|---|
| `/start` | Welcome message and interactive Persian/English language picker |
| `/lang [fa\|en]` | Switch language anytime via command or inline buttons (also syncs bot menu) |
| `/ping` | Quick liveness and latency check |
| `/status` | Queue counts, active processing age, `warm`, `dead-letter`, and `bridge.stop` state |
| `/health` | Heartbeat, watchdog freshness, and separated model vs. mechanical latency metrics |
| `/memory` | Read-only, redacted list of rules in `## Learned via Telegram` |
| `/stop` | Writes `queue/stop.json` synchronously to suppress in-flight replies |
| `/help` | Shows available commands |

### Reply Delivery (`bin/reply.py`)

```bash
# Single message or album
python3 -S ~/workspace/telegram-bridge/bin/reply.py \
  --chat-id <owner_id> --message-id <mid> \
  --batch-ids <b1> --lease-epochs <b1:epoch> \
  --text 'Reply text' --messages-json-stdin <<'JSON'
[{"message_id":<mid>,"user_text":"exact user text","media_kind":"text","tg_date":<ts>,"landed_at":<ts>,"woken_at":<ts>}]
JSON

# Multi-message burst (reply_mode_hint == "multi")
# Sends one targeted reply per message_id in ascending order; ACKs batch only if all succeed.
python3 -S ~/workspace/telegram-bridge/bin/reply.py \
  --chat-id <owner_id> --batch-ids <b1,b2> --lease-epochs <b1:1,b2:1> \
  --replies-json-stdin <<'JSON'
[
  {"message_id":101,"text":"Answer 1","user_text":"Question 1","tg_date":1000},
  {"message_id":102,"text":"Answer 2","user_text":"Question 2","tg_date":1002}
]
JSON
```

Exit codes: `0` sent/duplicate · `1` definitive send failure (batch kept) · `2` usage/security refusal · `3` suppressed by `/stop` (batch acked) · `4` ambiguous delivery (do not blind-retry).

### Connector Helper (`telegram_bot.py`)

```bash
HELPER=~/workspace/custom-connectors/custom.telegram-bot/bin/telegram_bot.py

python3 -S "$HELPER" get-me
python3 -S "$HELPER" set-commands
python3 -S "$HELPER" get-commands
python3 -S "$HELPER" send-message --chat-id <owner_id> --text='Hello' --idempotency-key manual:1 --rtl-wrap
python3 -S "$HELPER" send-rich --chat-id <owner_id> --text='# Report' --idempotency-key manual:2
python3 -S "$HELPER" send-draft --chat-id <owner_id> --draft-id 1 --text='Working...' --markdown
python3 -S "$HELPER" send-photo-file --chat-id <owner_id> --path ~/workspace/telegram-bridge/outbox/img.png
```

Typed upload commands: `send-file`, `send-photo-file`, `send-video-file`, `send-animation-file`, `send-sticker-file`, `send-voice-file`, `send-audio-file` (all capped at 45 MiB, validated via `O_NOFOLLOW` + magic bytes + `allowed_send_roots`). Other subcommands: `send-rich-draft`, `send-quote`, `send-chat-action`, `edit-message`, `delete-message`, `react`, `answer-callback`, `remove-keyboard`, `get-file`, `download-file`, `set-profile-photo`, `consume-callbacks`.

### Operations & Maintenance

```bash
bash ~/workspace/telegram-bridge/bin/doctor.sh --offline    # config, perms, helper sha256, hook parity, sanitized https_proxy
bash ~/workspace/telegram-bridge/bin/doctor.sh              # same + live getMe probe through egress proxy
bash ~/workspace/telegram-bridge/bin/watchdog.sh            # exit 0 OK/RECOVERED, 1 STALE
bash ~/workspace/telegram-bridge/bin/ack-batch.sh <id>      # manually mark batch DONE
bash ~/workspace/telegram-bridge/bin/release-batch.sh <id>  # release PROCESSING batch back to PENDING (--retry for backoff)
bash ~/workspace/telegram-bridge/bin/prune-media.sh --days 14
bash ~/workspace/telegram-bridge/bin/backup-restore.sh --help

# Pause / resume polling cleanly
touch ~/workspace/telegram-bridge/queue/bridge.stop
rm ~/workspace/telegram-bridge/queue/bridge.stop
```

Media/document pipelines (`media-fetch.py`, `media-frames.py`, `doc-extract.py`, `notify.py`, `memory_bridge.py`) are documented with copy-paste recipes in [MEDIA_RECIPES.md](MEDIA_RECIPES.md).

## Project Structure

| Path | Purpose |
|---|---|
| `INSTALL_FOR_AGENT.md` | Authoritative install, update, and troubleshooting runbook for Muse agents |
| `MEDIA_RECIPES.md` | On-demand cookbook for media, albums, documents, and callbacks |
| `config.template.json` | Safe default configuration (`dm_only: true`, `owner_id: null`, `rtl_wrap: false`, `inbound_debounce_secs: 2`) |
| `custom-connectors/custom.telegram-bot/bin/telegram_bot.py` | Single-file Bot API connector with proxy-aware keep-alive, `10 MiB` cap, `409` fast-return, jittered retries, `O_NOFOLLOW` file checks, and `rtl_wrap` |
| `custom-connectors/custom.telegram-bot/connector.yaml` | Muse connector metadata manifest |
| `custom-connectors/custom.telegram-bot/CONNECTOR.md` | Connector security contract and command reference |
| `hooks/telegram-bridge.template.json` | Hook definition template (ships `enabled: false`) and compact worker prompt |
| `hooks/telegram-bridge.template.sh` | Long-poll lease script (`540s`), dedupe, router dispatch, `enqueue-and-claim`, `pending_message_ids`, and `reply_mode_hint` |
| `bin/router.py` | Fail-closed DM-only classifier (`DROP` / `MECHANICAL` incl. `decline_system` / `WAKE`), callback validation, synchronous `/stop` marker |
| `bin/queue_store.py` | Atomic ordered JSON queue (`flock`, `fsync`, `lease_epoch`, retries, dead-lettering, text-burst debouncing) |
| `bin/reply.py` | One-step single and atomic multi-reply (`--replies-json-stdin`) worker reply handler |
| `bin/i18n.py` | Bilingual (`fa` / `en`) message catalog, formatters, and atomic `state/prefs.json` store |
| `bin/mechanical.py` | Zero-token handler for `/start`, `/lang`, `/ping`, `/status`, `/health`, `/memory`, `/stop`, `/help`, and file exports |
| `bin/batch_context.py` | Per-chat recent turn context + capped `~/MEMORY.md` digest builder |
| `bin/memory_bridge.py` | Validated, quote-checked write-back into `~/MEMORY.md` (`## Learned via Telegram`) |
| `bin/record-state.py` | Per-chat state, turn deduplication, optional `transcript.md`, archive/reset, and conclusion recorder |
| `bin/approval-store.py` | Structured TTL/SHA-256-bound approval store (kept fail-closed; platform gates remain mandatory) |
| `bin/media-fetch.py` | Streamed, magic-byte-validated inbound media fetcher + `media-index.json` lookup |
| `bin/media-frames.py` | Safe `ffprobe`/`ffmpeg` (`-protocol_whitelist file`) frame extractor for video/GIF/video stickers |
| `bin/doc-extract.py` | Bounded document text extractor (`txt`, `md`, `csv`, `json`, `rtf`, `pdf`, `docx`, `xlsx`, `pptx`, `odt`, `epub`) |
| `bin/reactions.py` | Word-boundary Persian/English contextual reaction selector (Bot API 73-emoji set) |
| `bin/status.py` | Immediate contextual reaction + typing ack (`acks.json`) and typing-keeper launcher |
| `bin/typing_keeper.py` | Continuous typing indicator with in-process keep-alive helper calls and `flock` guard |
| `bin/sent_archive.py` | SHA-256-verified archive backing mechanical `.txt`/`.md` export buttons |
| `bin/metrics.py` | Separated model vs. mechanical end-to-end latency metrics (`metrics.jsonl`) |
| `bin/notify.py` | One-way proactive push sender with quiet-hours support |
| `bin/warm-wait.sh` | Optional warm-worker waiter honoring `inbound_debounce_secs` and emitting `pending_message_ids`/`reply_mode_hint` |
| `bin/ack-batch.sh` / `bin/release-batch.sh` | CLI wrappers to mark batches `DONE` or release them back to `PENDING`/`RETRY` |
| `bin/doctor.sh` | Offline/live diagnostics (config, permissions, `sha256`, hook parity, watchdog cron liveness, `stalls.jsonl`, sanitized `https_proxy`, `getMe`) |
| `bin/watchdog.sh` | 2-minute heartbeat/sleep-gap watchdog (`OK` / `RECOVERED` / `STALE`) |
| `bin/backup-restore.sh` | Credential-free backup/restore with traversal and symlink validation |
| `bin/prune-media.sh` | Safe retention cleanup for old media files and stale index entries |
| `tests/` | Fully offline unit and regression test suite (incl. loopback HTTP `CONNECT` + TLS proxy reuse test) |
| `.github/workflows/ci.yml` | GitHub Actions workflow (`GIT_DEFAULT_HASH=sha256`, `bash -n`, offline `unittest`) |

## Configuration Highlights

Key fields in `config.json` (mode `0600`):

- `bot_username`: Bot handle without `@`.
- `language`: Optional default response language (`"fa"`, `"en"`, or `null` to prompt on `/start`).
- `timezone`: Optional IANA timezone (defaults to `Asia/Tehran` if omitted).
- `features.rtl_wrap`: Optional `true`/`false` (default `false`) to prefix RTL prose lines (outside code fences) with `U+200F` in `send-message`.
- `security.dm_only`: Must remain `true`.
- `security.owner_id`: Numeric Telegram user ID (`null` fails closed).
- `security.allowed_send_roots` / `allowed_download_roots`: Non-symlink subdirectories under `~/workspace`.
- `companions.lease_secs`: Continuous long-poll lease duration (`60`–`570`s, default `540`).
- `companions.reclaim_secs`: Processing timeout before reclaiming a stuck batch (`60`–`600`s, default `300`). Timed-out poison batches stop blocking newer messages in the same chat during cooldown and dead-letter after at most 2 timeout attempts.
- `companions.inbound_debounce_secs`: Text/voice burst coalesce window (`0`–`5`s, template default `2`).
- `companions.warm_enabled` / `warm_idle_secs` / `warm_total_secs`: Optional warm-worker mode (default `false`, `45s` idle / `180s` total).

## Testing

The suite runs completely offline outside the Muse VM (no bot token, no network, no host `~/MEMORY.md`):

```bash
python3 -W error::SyntaxWarning -m compileall -q bin custom-connectors tests
for f in bin/*.sh hooks/*.sh; do bash -n "$f"; done
python3 -m unittest discover -s tests -v
```

Optional tests skip cleanly when `python-docx`, `openpyxl`, `pdftotext`, or `openssl` are absent.

## Security Model

1. **Private single-owner access:** `chat_id == from_id == owner_id`, private chat, human sender, unedited, no threads.
2. **Minimal egress & proxy integrity:** `api.telegram.org` is the only network destination; `https_proxy` is strictly honored via `CONNECT` tunneling (fail-closed on malformed proxy URLs), and `ffmpeg`/`ffprobe` run with `-protocol_whitelist file`.
3. **No shell interpolation:** Worker passes Telegram text and filenames via stdin JSON; internal calls use `--text=...` to prevent option injection.
4. **Atomic, quarantined state:** All mutable state files use `flock` + `mkstemp` (`0600`) + `fsync` + `os.replace`, and corrupt files are quarantined with timestamps rather than silently wiped.

Whoever controls your Telegram account is treated as you. Enable Telegram two-step verification and keep the bot username private.

### Approvals: Telegram Buttons vs. Muse App Only

TeleMuse wires single-use `approve:<id>` / `deny:<id>` inline buttons to `bin/approval-store.py` (30-minute TTL, `SHA-256` payload binding, `owner_id` DM-only, fail-closed risk gating). **Denying** from Telegram is always allowed; **approving** from Telegram is strictly limited to non-destructive, internal actions:

| Action type | Telegram button? | Where to approve |
|---|---|---|
| Export/send a prepared report or file | Yes (`approve:<id>`) | Telegram DM or Muse app |
| Archive old `dead_letter.jsonl` records | Yes (`approve:<id>`) | Telegram DM or Muse app |
| Create a reminder / draft / summary / preference | Yes (`approve:<id>`) | Telegram DM or Muse app |
| VPS/VM terminal, shell, package install/update | **No** (refused) | **Muse app (main chat)** |
| Bridge/hook/config changes (`config.json`, `hooks/`) | **No** (refused) | **Muse app (main chat)** |
| Site permissions (`Always allow this site`) | **No** (platform gate) | **Muse app prompt** |
| Payments, purchases, transfers, logins, tokens | **No** (refused) | **Muse app (main chat)** |
| Destructive deletes or external/public posting | **No** (refused) | **Muse app (main chat)** |

## Acknowledgments

Special thanks to the open-source authors and projects whose work inspired and helped shape TeleMuse:

- [z1010223zero-pixel/telegram-muse-bridge](https://github.com/z1010223zero-pixel/telegram-muse-bridge) — for the original foundation (`v3.6.5`, MIT) and ongoing reliability fixes.
- [morinohikari/telegram-muse-bridge](https://github.com/morinohikari/telegram-muse-bridge) — for thoughtful reliability and hardening work.
- [twiceyuan/muse-telegram-connector](https://github.com/twiceyuan/muse-telegram-connector) — for clean companion and usability ideas.
- [Yarumin/nodbird](https://github.com/Yarumin/nodbird) — for thoughtful interaction and reaction ideas.
- [hossein-bozorg-zadeh/telegram-muse-bridge](https://github.com/hossein-bozorg-zadeh/telegram-muse-bridge) — for owner-command UX inspiration.
- [sinahosa/muse-telegram-bridge](https://github.com/sinahosa/muse-telegram-bridge) — for clean zero-token command and reliability ideas.
- The Muse community behind the AZiPA and SPARKY patterns.

Upstream MIT attribution is preserved in [NOTICE](NOTICE). TeleMuse is licensed under [Apache-2.0](LICENSE).
