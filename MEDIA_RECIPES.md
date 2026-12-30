# TeleMuse — Media, Document & Callback Recipes

On-demand reference for the Muse Telegram worker. Read this file only when a
message contains media, an album, a reply-to media attachment, or a document
callback (plain text chats never need to read it).

## Security Rules

- Always pass Telegram filenames, captions, and text via stdin JSON
  (`<<'JSON'` single-quoted heredoc), never interpolated into shell arguments.
- Never execute, extract (`unzip`/`tar`), or render downloaded archives/scripts.
- Always reply via `reply.py` even when fetching/reading media fails (give an
  honest Persian error instead of silence).

## 1. Download Inbound Media (`media-fetch.py`)

```bash
python3 -S ~/workspace/telegram-bridge/bin/media-fetch.py --stdin-json <<'JSON'
{
  "kind": "<media_kind>",
  "file_id": "<media_file_id>",
  "message_id": <message_id>,
  "file_name": "<media_file_name>",
  "mime": "<media_mime_type>",
  "thumbnail_file_id": "<thumbnail_file_id>",
  "is_animated": <sticker_is_animated>
}
JSON
```

Lookup an already-downloaded file (for `reply_to_media` or doc buttons):

```bash
python3 -S ~/workspace/telegram-bridge/bin/media-fetch.py --lookup-message-id <message_id>
```

## 2. Handle Each `media_kind`

- **`photo` / static `sticker` (`.webp`):** Inspect `local_path` directly.
- **Animated `sticker` (`.tgs` / `sticker_is_animated: true`):** `media-fetch.py`
  returns an honestly labeled thumbnail (`thumbnail: true`). Inspect it; if
  unavailable, state honestly that animated stickers aren't directly viewable
  and use `sticker_emoji` / `sticker_set_name`.
- **Oversize files (> 20 MiB):** `media-fetch.py` returns a thumbnail if one
  exists (`thumbnail_reason: "oversize"`). Tell the user honestly that you
  only saw the thumbnail, not the original file.
- **`animation` (GIF) / `video` / `video_note` / video `sticker` (`.webm`):**
  Extract up to 3 frames with:
  ```bash
  python3 -S ~/workspace/telegram-bridge/bin/media-frames.py --path <local_path>
  ```
  Inspect the returned JPEG frame paths (a `.gif` can also be viewed directly).
- **`document`:**
  - If it's an image/GIF/video, handle as above.
  - Otherwise extract bounded UTF-8 text:
    ```bash
    python3 -S ~/workspace/telegram-bridge/bin/doc-extract.py --path <local_path>
    ```
    Read `text_path`. If `empty_text: true`, tell the user honestly it looks
    scanned/image-only and suggest resending as a photo.
  - Mention the original filename in the reply and attach document buttons
    (7-day TTL applied automatically):
    ```json
    [[{"text":"📝 خلاصه بیشتر","action":"doc_summary_more:<message_id>"},{"text":"🌐 ترجمه","action":"doc_translate:<message_id>"}]]
    ```
- **`voice` / `audio` — ~~رونویسی محلی با `transcribe.py`~~ *(موقتاً حذف شد / Temporarily removed)*:**
  Local voice transcription was temporarily removed from TeleMuse because
  running `faster-whisper` + a CTranslate2 model is not worthwhile on
  RAM-constrained Muse VMs (and `ffmpeg` alone cannot transcribe speech).
  Download the file safely with `media-fetch.py` if needed, then reply
  honestly using `media_duration` (e.g. «پیام صوتی X ثانیه‌ای رسید ولی قابلیت
  تبدیل وویس به متن موقتاً حذف شده است»). Never invent a transcript.
- **`location` / `venue` / `contact` / `poll` / `dice` / `story`:** Answer from
  the summary field already in the payload (`[موقعیت]`، `[نظرسنجی: سؤال]`،
  `[تاس 🎲=۴]`، `[مخاطب: نام]`).

## 3. Albums, `reply_to_media`, and `user_text` Labels

- **Albums (`is_album: true`, `media_groups`):** Fetch and inspect every item
  in the album, then send **one combined reply** via `reply.py` with the last
  `message_id` and every item separated inside `--messages-json-stdin`.
- **Reply-to media:** If `reply_to_media_kind` is media, first run
  `media-fetch.py --lookup-message-id <reply_to_message_id>`. If not cached,
  fetch with `reply_to_media_file_id` and `reply_to_media_kind`.
- **`user_text` in `--messages-json-stdin`:** Use the exact caption when
  present, else a clear Persian label: `[GIF]`, `[عکس]`, `[استیکر 😀]`,
  `[پیام صوتی ۱۲ ثانیه]`, `[ویدیو]`, `[فایل: <file_name>]`.

## 4. Callbacks

- Pass `--callback-id <callback_id> --callback-message-id <message_id>` and
  (when present) `--origin-message-id <origin_message_id>` so the reply lands
  on the owner's originating message.
- For `doc_summary_more:<mid>` / `doc_translate:<mid>`, locate the file via
  `media-fetch.py --lookup-message-id <mid>` (never by filename).
- In `--messages-json-stdin`, set `user_text` to `[دکمه: <callback_action>]`
  and omit `tg_date`.

## 5. Outbound Typed Uploads (Allowed Roots Only)

All uploads run through `~/workspace/custom-connectors/custom.telegram-bot/bin/telegram_bot.py`
with `--chat-id <owner_id> --path <allowed_path> --reply-to-message-id <mid>`:

- `send-file` (documents)
- `send-photo-file` (`.jpg/.jpeg/.png/.webp/.gif`)
- `send-video-file` (`.mp4/.mov/.webm/.mkv`)
- `send-animation-file` (`.gif/.mp4/.webm`)
- `send-sticker-file` (`.webp/.webm/.tgs`, no caption)
- `send-voice-file` (`.ogg/.opus`)
- `send-audio-file` (`.mp3/.m4a/.ogg/.oga/.opus/.flac/.wav/.aac`)

Optional: `--caption`, `--buttons-json`, `--buttons-ttl-secs 604800` (for
document/export buttons), and `--origin-message-id <mid>`. Uploads are
idempotent automatically. For a media-only reply matching a standing memory
rule (e.g. an animation with no caption/text), use `reply.py --animation-file`.

## 6. Live Progress Drafts (Multi-Step Tasks Only)

For slow tool-heavy work (reading large PDFs, video frames, multi-step lookups),
you may send an ephemeral preview that does **not** clutter chat history:

```bash
python3 -S ~/workspace/custom-connectors/custom.telegram-bot/bin/telegram_bot.py \
  send-draft --chat-id <owner_id> --draft-id <non_zero_int> --markdown --text='در حال بررسی سند...'
```

For rich Markdown/tables use `send-rich-draft` (with `--rtl auto|true|false`).
Never use drafts for short replies (adds an extra round-trip). Always finish
with `reply.py`, which writes the permanent reply.
