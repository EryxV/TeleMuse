# TeleMuse

**پل تلگرام DM-only و مقاوم‌شده برای [Muse](https://muse.ai) با حافظهٔ مشترک دوطرفه، keep-alive سازگار با پروکسی، پاسخ‌دهی اتمیک به پیام‌های پشت‌سرهم و نصب با یک پرامپت.**

[![License: Apache-2.0](https://img.shields.io/badge/license-Apache--2.0-blue.svg)](LICENSE)
[![CI](https://github.com/EryxV/TeleMuse/actions/workflows/ci.yml/badge.svg)](https://github.com/EryxV/TeleMuse/actions/workflows/ci.yml)
[![Release](https://img.shields.io/github/v/release/EryxV/TeleMuse)](https://github.com/EryxV/TeleMuse/releases/tag/v1.4.0)
[![Security: DM-only](https://img.shields.io/badge/access-owner%20DM--only-2ea44f.svg)](#مدل-امنیتی)

[English Docs](README.md) · [راهنمای نصب ایجینت](INSTALL_FOR_AGENT.md) · [دستورهای رسانه](MEDIA_RECIPES.md) · [مشخصات کانکتور](custom-connectors/custom.telegram-bot/CONNECTOR.md)

TeleMuse بات خصوصی تلگرام شما را داخل VM میوز و فقط از طریق Hook رسمی میوز و Bot API رسمی تلگرام متصل می‌کند؛ بدون سرور خارجی، بدون VPS، بدون بلوتوث و بدون پروتکل غیررسمی.

> [!IMPORTANT]
> TeleMuse به‌صورت پیش‌فرض **تک‌مالک، DM-only و fail-closed** است. گروه‌ها کاملاً مسدودند تا زمانی که مالک صریحاً داخل گروه `/install` بزند؛ آن‌وقت **حالت گروه با دسترسی به اینترنت/ابزارهای ایمن فقط‌خواندنی و حافظهٔ مشترک کنترل‌شده** فعال می‌شود (بدون دکمه، فایل، رسانه، ری‌اکشن و دستورهای ترمینال/VPS/DM؛ *نوشتن* در حافظه فقط برای پیام مستقیم و تأییدشدهٔ `owner_id` عددی مجاز است؛ پیام‌های غیرمالک حافظهٔ پاک‌سازی‌شده از اسرار را با سیاست بدون‌لیک و بدون تاریخچهٔ DM و `owner_id` دریافت می‌کنند).

## ویژگی‌های کلیدی

### امنیت و مرز اعتماد
- **دسترسی انحصاری مالک (fail-closed):** فقط `chat_id == from_id == owner_id` در چت خصوصی عبور می‌کند. نبود یا نامعتبر بودن `owner_id` در روتر، helper، `reply.py`، `mechanical.py`، `record-state.py`، `memory_bridge.py`، `batch_context.py` و `approval-store.py` باعث رد قطعی می‌شود.
- **ایزوله‌سازی توکن در Secure Vault:** توکن بات هرگز در کد، کانفیگ، لاگ یا چت قرار نمی‌گیرد. کد فقط `hsurr:` surrogate را از `dynamic_credentials` می‌گیرد و پروکسی خروجی VM میوز هنگام خروج به `api.telegram.org` آن را با توکن واقعی جایگزین می‌کند.
- **پاک‌سازی یکپارچهٔ اسرار (`_redact`):** در `telegram_bot.py`، `reply.py`، `media-fetch.py` و `notify.py`، علاوه بر `hsurr:` و الگوی توکن و `/bot.../`، هدر `Authorization: Bearer`، اعتبارنامهٔ URL (`http://user:pass@...`) و جفت‌های صریح `token`/`api_key`/`password`/`passwd`/`secret` هم redact می‌شوند بدون آن‌که متن عادی خراب شود.
- **مرز ضد تزریق پرامپت و ارجاع سه‌لایهٔ دستورهای ترمینال VPS:** تمام محتوای ورودی تلگرام با برچسب `untrusted` جدا می‌شود و اجرای اسکریپت از کانفیگ حذف شده است. درخواست‌های اجرای دستور روی ترمینال/سرور (VPS/VM) میوز، مدیریت پکیج/فایل یا تغییر تنظیمات پل در سه لایه مسدود و به **اپ میوز (چت اصلی)** ارجاع می‌شوند: (۱) رد مکانیکی `decline_system` در `router.py` (صفر توکن)، (۲) قانون دائمیِ پین‌شده در `~/MEMORY.md` با `memory_bridge.py install-policy` برای مواردی که از فیلتر مکانیکی عبور می‌کنند، و (۳) پرامپت Hook.
- **امنیت فایل و فایل‌های حالت:** آپلود خروجی با خواندن تک‌مرحله‌ای `O_NOFOLLOW` و بررسی magic-byte فقط از زیرپوشه‌های مجاز `~/workspace` انجام می‌شود. دانلود ورودی سقف سخت ۲۰ MiB دارد و آرشیو/اسکریپت/HTML/فایل اجرایی مسدودند. تمام نوشتن‌های اتمیک در `bin/` از `tempfile.mkstemp` (`0600`) + `fsync` + `os.replace` استفاده می‌کنند و فایل خراب قرنطینه می‌شود.
- **دکمه‌های شیشه‌ای یک‌بارمصرف:** توکن‌های `cb1:<token>` با قفل مشترک، فقط در DM مالک، مصرف پس از enqueue پایدار و پاک‌سازی خودکار توکن‌های یتیم.

### سرعت، پایداری و مدیریت پیام‌های پشت‌سرهم
- **اتصال HTTPS keep-alive از داخل پروکسی (`HTTP CONNECT`):** `telegram_bot.py` یک سوکت TLS دائمی را با انقضای بیکاری ۲۵ ثانیه نگه می‌دارد و وقتی `https_proxy` / `HTTPS_PROXY` ست باشد، دقیقاً مطابق `urllib` از تونل `CONNECT` عبور می‌کند (`no_proxy` رعایت می‌شود، URL خراب/ناپشتیبانی fail-closed است و `Proxy-Authorization` فقط در `CONNECT` ارسال می‌شود).
- **مقاوم‌سازی کلاینت Bot API:** سقف پاسخ `10 MiB`، بازگشت فوری روی `409 Conflict`، پشتیبانی از `retry_after` اعشاری در `429` و backoff نمایی همراه با jitter روی خطاهای `5xx`/شبکه.
- **پاسخ‌دهی اتمیک به چند پیام پشت‌سرهم (`--replies-json-stdin`):** در wake payload (چه Hook و چه `warm-wait.sh`) پیام‌ها صعودی مرتب می‌شوند و `pending_message_ids` و `reply_mode_hint` اضافه می‌شود. `reply.py` به هر `message_id` جداگانه و دقیق ریپلای می‌زند و بچ را **فقط** وقتی `mark-done` می‌کند که همهٔ پاسخ‌ها موفق باشند (retry هیچ پاسخ ارسال‌شده‌ای را تکرار نمی‌کند).
- **debounce پیام‌های متنی پیاپی:** `companions.inbound_debounce_secs` (پیش‌فرض قالب `2` ثانیه، با سقف انتظار `2x`) پیام‌های متنی کوتاه را ادغام می‌کند؛ دستورها، رسانه و callbackها فوری عبور می‌کنند.
- **حلقهٔ پیوستهٔ lease و حالت `warm`:** هر اجرای Hook تا ۹ دقیقه (`540s`) long-poll می‌زند؛ کرون ۲ دقیقه‌ای `watchdog.sh` شبکهٔ ایمنی خواب VM است. حالت اختیاری `companions.warm_enabled` از `bin/warm-wait.sh` استفاده می‌کند.
- **بررسی روزانهٔ آپدیت (در راهنمای نصب):** `INSTALL_FOR_AGENT.md` یک تایمر روزانه در scheduler میوز می‌سازد که `github.com/EryxV/TeleMuse` را چک می‌کند و فقط در صورت انتشار نسخه یا کامیت جدید، خلاصهٔ تغییرات را اطلاع می‌دهد (بدون آپدیت خودکار).

### حافظهٔ مشترک دوطرفه و تجربهٔ کاربری
- **حافظهٔ دوطرفه `~/MEMORY.md`:** digest سقف‌دار (۶۰۰۰ نویسه) با حفظ جدیدترین قوانین `## Learned via Telegram` در هر wake قرار می‌گیرد و نوشتن معکوس با `memory_bridge.py remember` فقط پس از تطبیق نقل‌قول دقیق، رد فوروارد/via-bot، مسدودسازی اسرار و dedupe انجام می‌شود.
- **بدون پیام وضعیت جعلی:** فقط ری‌اکشن زمینه‌ای (فارسی/انگلیسی از ست ۷۳ ایموجی مجاز) و تایپینگ پیوسته (`typing_keeper.py`).
- **دستورهای مکانیکی فوری:** `/start`، `/lang`، `/ping`، `/status`، `/health`، `/memory`، `/groups`، `/stop` و `/help` بدون بیداری مدل پاسخ داده می‌شوند. منوی `/` تلگرام فقط روی چت خصوصی مالک تنظیم می‌شود و هر ۴ scope غیرمالک (`default`، `all_private_chats`، `all_group_chats`، `all_chat_administrators`) پاک‌سازی می‌شوند.
- **حالت گروه اختیاری (فقط گفتگو):** مالک داخل گروه `/install` می‌زند تا هر کسی با ریپلای یا منشن `@bot_username` چت کند؛ با ایزوله‌سازی کامل از DM، `~/MEMORY.md`، فایل‌ها، دکمه‌ها، callbackها و دستورهای سیستمی. کنترل‌های مالک: `/disablefor <id|@user>`، `/enablefor <id|@user>`، `/disableall` (توقف موقت با حفظ لیست مسدودی و تاریخچه)، `/uninstall` (حذف کامل و پاک‌سازی داده محلی)، و در DM دستور `/groups` و `/uninstall -100...`. شامل بافر کوتاه‌مدت `ambient_messages` (۱۰ پیام آخر، سقف ۲۰۰ نویسه، TTL دوساعته، `untrusted: true`)، rate-limit، و مهاجرت سوپرگروه (`migrate_to_chat_id`). *(نکته: برای دریافت منشن ساده و بافر محیطی بدون ادمین کردن ربات، در `@BotFather` گزینهٔ `/setprivacy` → Disable را بزنید و ربات را دوباره اضافه کنید؛ ریپلای در هر حالت کار می‌کند.)*
- **نوشتن اولویت‌دار در `~/MEMORY.md` و اشاره‌گر sidecar:** `memory_bridge.py` ابتدا روی `~/MEMORY.md` اصلی می‌نویسد (جایگزینی اتمیک با حفظ سطح دسترسی غیر `world-write`، یا نوشتن مستقیم ایمن با `O_NOFOLLOW`/`st_nlink == 1`/تطابق inode و قفل جایگزین وقتی `~` read-only است اما خود فایل قابل‌نوشتن است) و فقط هنگام منع واقعی OS به `state/security_policy.md` و `state/learned_memory.md` (`0600`) سقوط می‌کند؛ دستور `print-pointer` بلوک `## TeleMuse Sidecar Memory` را برای چت اصلی میوز چاپ می‌کند.
- **مارک‌داون، `rtl_wrap`، `sendRichMessage`، پیش‌نمایش و رسانه:** تبدیل مارک‌داون به HTML با fallback، تابع اختیاری `rtl_wrap` ایمن در برابر بلاک‌های کد (`--rtl-wrap` یا `features.rtl_wrap: true`)، `sendRichMessage` خودکار برای جدول/پاسخ بلند، `send-draft` / `send-rich-draft`، آرشیو خروجی `.txt`/`.md` با SHA-256، رسانهٔ دوطرفه (عکس، GIF، استیکر با thumbnail صادقانه برای `.tgs`، ویدیو، ویس، صدا، آلبوم) و استخراج محدود متن اسناد.

## نصب سریع (با یک پرامپت به میوز)

نیازی به `install.sh` نیست. این پرامپت را با جایگزینی مقادیر `<...>` به میوز بدهید:

```text
TeleMuse رو از https://github.com/EryxV/TeleMuse نصب کن و دقیقاً طبق INSTALL_FOR_AGENT.md جلو برو.
- bot_username: <یوزرنیم بات بدون @>
- owner_id: <آیدی عددی تلگرام من>
- timezone: <اختیاری، مثلاً Asia/Tehran>
توکن رو از من توی چت نخواه و در مرحله ۵ از Secure Vault استفاده کن.
قبل از فعال کردن Hook، تست‌ها، dry-run و doctor.sh رو اجرا کن و ازم تأیید بگیر.
```

> [!WARNING]
> **هرگز توکن بات تلگرام را در چت نفرستید.** اگر لو رفت فوراً با `/revoke` در `@BotFather` باطلسش کنید.
> هنگام نمایش درخواست مجوز برای **`telegram.org`** و **`api.telegram.org`**، **شخص کاربر** (نه ایجینت) باید گزینهٔ **"Always allow this site"** را انتخاب کند تا پل برای دریافت و ارسال پیام متوقف نشود.

### آپدیت نسخهٔ قبلی

اگر قبلاً TeleMuse را نصب کرده‌اید، این پرامپت را به میوز بدهید:

```text
نصب فعلی TeleMuse من رو از https://github.com/EryxV/TeleMuse دقیقاً طبق بخش «Updating Later» فایل INSTALL_FOR_AGENT.md آپدیت کن.
- اول از config.json و state/ بکاپ بگیر و owner_id، زبان و تنظیمات شخصی من رو دست‌نخورده نگه دار.
- آخرین نسخه/تغییرات رو بگیر، telegram_bot.py جدید رو کپی کن تا sha256 هماهنگ بشه و memory_bridge.py install-policy رو اجرا کن (idempotent).
- قبل از تغییر ~/hooks/definitions/telegram-bridge.json، تفاوت‌هاش رو با hooks/telegram-bridge.template.json نشون بده و ازم تأیید بگیر.
- تست‌های آفلاین، bin/doctor.sh و set-commands رو اجرا کن و در پایان خلاصهٔ تغییرات جدید رو بگو.
- هیچ‌وقت توکن بات رو در چت نخواه و هیچ رازی چاپ نکن.
```

راهنمای کامل نصب/آپدیت/عیب‌یابی در [INSTALL_FOR_AGENT.md](INSTALL_FOR_AGENT.md) است.

## معماری

```mermaid
flowchart TD
  TG[چت خصوصی تلگرام] <-->|Bot API long-poll رسمی| HOOK[hooks/telegram-bridge.template.sh]
  HOOK --> ROUTER[bin/router.py — فیلتر DM-only و دستورهای فوری]
  ROUTER -->|مکانیکی| MECH[bin/mechanical.py — /ping /status /health /memory /stop /help و خروجی فایل]
  ROUTER -->|Wake| Q[bin/queue_store.py — صف اتمیک و مرتب]
  Q --> CTX[bin/batch_context.py + digest حافظه ~/MEMORY.md]
  CTX --> WORKER[Worker میوز]
  WORKER --> REPLY[bin/reply.py — تک‌پیام یا --replies-json-stdin]
  WORKER --> MEM[bin/memory_bridge.py remember]
  REPLY --> HELPER[custom.telegram-bot/bin/telegram_bot.py]
  MECH --> HELPER
  HELPER -->|تونل keep-alive + تعویض hsurr| PROXY[پروکسی خروجی VM میوز]
  PROXY --> API[api.telegram.org]
```

## راهنمای دستورات و اسکریپت‌ها

> [!TIP]
> هیچ‌وقت دستی `telegram_bot.py get-updates` اجرا نکنید؛ فقط Hook مجاز به polling است تا `409 Conflict` رخ ندهد.

### دستورات تلگرام (مکانیکی و بدون مصرف توکن)

| دستور | عملکرد |
|---|---|
| `/start` | خوش‌آمدگویی و انتخابگر دکمه‌ای زبان (فارسی / English) |
| `/lang [fa\|en]` | تغییر زبان با دستور یا دکمهٔ شیشه‌ای (همراه با همگام‌سازی منوی بات) |
| `/ping` | بررسی سرعت و زنده‌بودن پل |
| `/status` | تعداد پیام‌های صف، وضعیت `warm`، `dead-letter` و `bridge.stop` |
| `/health` | وضعیت heartbeat، واچ‌داگ و تفکیک تأخیر مدل از مکانیکی |
| `/memory` | نمایش فقط‌خواندنی و redact‌شدهٔ قوانین `## Learned via Telegram` |
| `/stop` | ثبت هم‌زمان `queue/stop.json` برای توقف پاسخ در حال آماده‌سازی |
| `/help` | نمایش راهنمای دستورها |

### ارسال پاسخ (`bin/reply.py`)

```bash
# تک‌پیام یا آلبوم
python3 -S ~/workspace/telegram-bridge/bin/reply.py \
  --chat-id <owner_id> --message-id <mid> \
  --batch-ids <b1> --lease-epochs <b1:epoch> \
  --text 'پاسخ فارسی' --messages-json-stdin <<'JSON'
[{"message_id":<mid>,"user_text":"متن دقیق کاربر","media_kind":"text","tg_date":<ts>,"landed_at":<ts>,"woken_at":<ts>}]
JSON

# چند پیام پشت‌سرهم (reply_mode_hint == "multi")
# به هر message_id جداگانه ریپلای می‌شود؛ بچ فقط پس از موفقیت همه ack می‌شود.
python3 -S ~/workspace/telegram-bridge/bin/reply.py \
  --chat-id <owner_id> --batch-ids <b1,b2> --lease-epochs <b1:1,b2:1> \
  --replies-json-stdin <<'JSON'
[
  {"message_id":101,"text":"جواب اول","user_text":"سؤال اول","tg_date":1000},
  {"message_id":102,"text":"جواب دوم","user_text":"سؤال دوم","tg_date":1002}
]
JSON
```

کدهای خروج: `0` موفق/تکراری · `1` خطای قطعی (بچ نگه داشته می‌شود) · `2` خطای ورودی/امنیت · `3` توقف با `/stop` (بچ ack می‌شود) · `4` نامشخص (retry کور نکنید).

### هلپر کانکتور (`telegram_bot.py`)

```bash
HELPER=~/workspace/custom-connectors/custom.telegram-bot/bin/telegram_bot.py

python3 -S "$HELPER" get-me
python3 -S "$HELPER" set-commands
python3 -S "$HELPER" get-commands
python3 -S "$HELPER" send-message --chat-id <owner_id> --text='سلام' --idempotency-key manual:1 --rtl-wrap
python3 -S "$HELPER" send-rich --chat-id <owner_id> --text='# گزارش' --idempotency-key manual:2
python3 -S "$HELPER" send-draft --chat-id <owner_id> --draft-id 1 --text='در حال بررسی...' --markdown
python3 -S "$HELPER" send-photo-file --chat-id <owner_id> --path ~/workspace/telegram-bridge/outbox/img.png
```

سایر دستورات ارسال فایل: `send-file`، `send-video-file`، `send-animation-file`، `send-sticker-file`، `send-voice-file`، `send-audio-file` (سقف ۴۵ MiB با `O_NOFOLLOW` و بررسی magic-byte). سایر دستورات: `send-rich-draft`، `send-quote`، `send-chat-action`، `edit-message`، `delete-message`، `react`، `answer-callback`، `remove-keyboard`، `get-file`، `download-file`، `set-profile-photo`، `consume-callbacks`.

### اسکریپت‌های عملیاتی و نگهداری

```bash
bash ~/workspace/telegram-bridge/bin/doctor.sh --offline    # بررسی آفلاین کانفیگ، sha256 هلپر، پرامپت هوک و پروکسی (بدون افشای رمز)
bash ~/workspace/telegram-bridge/bin/doctor.sh              # بررسی کامل + تست زندهٔ getMe از طریق پروکسی
bash ~/workspace/telegram-bridge/bin/watchdog.sh            # خروجی 0 = OK/RECOVERED، 1 = STALE
bash ~/workspace/telegram-bridge/bin/ack-batch.sh <id>      # ack دستی بچ
bash ~/workspace/telegram-bridge/bin/release-batch.sh <id>  # آزادکردن بچ نیمه‌کاره (--retry برای backoff)
bash ~/workspace/telegram-bridge/bin/prune-media.sh --days 14
bash ~/workspace/telegram-bridge/bin/backup-restore.sh --help

# توقف موقت و ازسرگیری پل
touch ~/workspace/telegram-bridge/queue/bridge.stop
rm ~/workspace/telegram-bridge/queue/bridge.stop
```

دستورات کامل رسانه، آلبوم، اسناد و callbackها در [MEDIA_RECIPES.md](MEDIA_RECIPES.md) قرار دارد.

## ساختار پروژه

| مسیر | کاربرد |
|---|---|
| `INSTALL_FOR_AGENT.md` | راهنمای نصب، آپدیت و عیب‌یابی برای ایجینت میوز |
| `MEDIA_RECIPES.md` | راهنمای درخواستی رسانه، آلبوم، اسناد و دکمه‌ها |
| `config.template.json` | قالب امن پیکربندی (`dm_only: true`، `owner_id: null`، `rtl_wrap: false`، `inbound_debounce_secs: 2`) |
| `custom-connectors/custom.telegram-bot/bin/telegram_bot.py` | کانکتور تک‌فایل Bot API با تونل keep-alive پروکسی، سقف `10 MiB`، بازگشت فوری `409`، jitter، بررسی `O_NOFOLLOW` و `rtl_wrap` |
| `custom-connectors/custom.telegram-bot/connector.yaml` | مانیفست کانکتور میوز |
| `custom-connectors/custom.telegram-bot/CONNECTOR.md` | قرارداد امنیتی و مرجع دستورات کانکتور |
| `hooks/telegram-bridge.template.json` | قالب تعریف Hook (پیش‌فرض `enabled: false`) و پرامپت فشردهٔ worker |
| `hooks/telegram-bridge.template.sh` | اسکریپت حلقهٔ lease (`540s`)، dedupe، اجرای روتر، `enqueue-and-claim`، `pending_message_ids` و `reply_mode_hint` |
| `bin/router.py` | روتر DM-only (`DROP` / `MECHANICAL` شامل `decline_system` / `WAKE`)، اعتبارسنجی callback و ثبت هم‌زمان `/stop` |
| `bin/queue_store.py` | صف اتمیک و مرتب (`flock`، `fsync`، `lease_epoch`، retry، dead-letter و debounce) |
| `bin/reply.py` | ارسال یک‌مرحله‌ای تک‌پیام و چندپاسخی اتمیک (`--replies-json-stdin`) |
| `bin/i18n.py` | کاتالوگ دو‌زبانه (`fa` / `en`)، قالب‌بندها و ذخیرهٔ اتمیک `state/prefs.json` |
| `bin/mechanical.py` | پاسخ فوری `/start`، `/lang`، `/ping`، `/status`، `/health`، `/memory`، `/stop`، `/help` و خروجی فایل |
| `bin/batch_context.py` | ساخت کانتکست گفتگو و digest سقف‌دار `~/MEMORY.md` |
| `bin/memory_bridge.py` | ثبت اعتبارسنجی‌شدهٔ قوانین جدید در `~/MEMORY.md` (`## Learned via Telegram`) |
| `bin/record-state.py` | ثبت وضعیت چت، dedupe نوبت‌ها، `transcript.md` اختیاری، آرشیو و جمع‌بندی |
| `bin/approval-store.py` | فروشگاه تاییدیه‌های محدود به TTL و SHA-256 (با `mkstemp` امن `0600`) |
| `bin/media-fetch.py` | دانلود جریانی و اعتبارسنجی‌شدهٔ رسانه + ایندکس `media-index.json` |
| `bin/media-frames.py` | استخراج امن فریم با `ffprobe`/`ffmpeg` (`-protocol_whitelist file`) |
| `bin/doc-extract.py` | استخراج محدود متن اسناد (`txt`, `md`, `csv`, `json`, `rtf`, `pdf`, `docx`, `xlsx`, `pptx`, `odt`, `epub`) |
| `bin/reactions.py` | انتخاب ری‌اکشن زمینه‌ای فارسی/انگلیسی (مرزبندی کلمه در ست ۷۳ ایموجی) |
| `bin/status.py` | ری‌اکشن و تایپینگ فوری (`acks.json`) و راه‌اندازی `typing_keeper.py` |
| `bin/typing_keeper.py` | تایپینگ پیوسته با فراخوانی درون‌پروسه‌ای keep-alive و قفل `flock` |
| `bin/sent_archive.py` | آرشیو SHA-256 برای دکمه‌های مکانیکی خروجی `.txt`/`.md` |
| `bin/metrics.py` | ثبت و گزارش متریک تأخیر تفکیک‌شده (`metrics.jsonl`) |
| `bin/notify.py` | ارسال اعلان یک‌طرفه با پشتیبانی از ساعات سکوت |
| `bin/warm-wait.sh` | حالت اختیاری worker گرم با رعایت `inbound_debounce_secs` و متادیتای چندپیامی |
| `bin/ack-batch.sh` / `bin/release-batch.sh` | ابزارهای خط فرمان برای `DONE` کردن یا آزادسازی بچ |
| `bin/doctor.sh` | تشخیص سلامت آفلاین/زنده (کانفیگ، `sha256`، هوک، زنده‌بودن کرون واچ‌داگ، `stalls.jsonl`، `https_proxy` و `getMe`) |
| `bin/watchdog.sh` | واچ‌داگ ۲ دقیقه‌ای heartbeat (`OK` / `RECOVERED` / `STALE`) |
| `bin/backup-restore.sh` | بکاپ/بازیابی بدون اعتبارنامه با محافظت در برابر path-traversal و symlink |
| `bin/prune-media.sh` | پاک‌سازی امن مدیای قدیمی و ورودی‌های یتیم ایندکس |
| `tests/` | مجموعه تست واحد و رگرسیون کاملاً آفلاین (شامل تست تونل واقعی `HTTP CONNECT` + TLS) |
| `.github/workflows/ci.yml` | بررسی سینتکس شل و اجرای تست‌ها در GitHub Actions (`GIT_DEFAULT_HASH=sha256`) |

## تنظیمات اصلی (`config.json` با پرمیشن `0600`)

- `bot_username`: یوزرنیم بات بدون `@`
- `language`: زبان پیش‌فرض پاسخ (`"fa"`، `"en"` یا `null` برای پرسش هنگام `/start`)
- `timezone`: تایم‌زون IANA اختیاری (پیش‌فرض `Asia/Tehran`)
- `features.rtl_wrap`: اختیاری (`false`/`true`، پیش‌فرض `false`) برای پیشوندگذاری خطوط فارسی خارج از بلاک کد با `U+200F`
- `security.dm_only`: باید `true` بماند
- `security.owner_id`: آیدی عددی تلگرام مالک (`null` یعنی fail-closed)
- `security.allowed_send_roots` / `allowed_download_roots`: زیرپوشه‌های غیر-symlink داخل `~/workspace`
- `companions.lease_secs`: مدت حلقهٔ long-poll پیوسته (`60` تا `570` ثانیه، پیش‌فرض `540`)
- `companions.reclaim_secs`: مهلت timeout پردازش یک بچ گیرکرده (`60` تا `600` ثانیه، پیش‌فرض `300`). بچ سمی بعد از اولین timeout دیگر پیام‌های جدیدتر را قفل نمی‌کند و حداکثر پس از ۲ تلاش timeout به `DEAD_LETTER` می‌رود.
- `companions.inbound_debounce_secs`: پنجرهٔ ادغام پیام‌های متنی/وویس پشت‌سرهم (`0` تا `5` ثانیه، پیش‌فرض قالب `2`)
- `companions.warm_enabled` / `warm_idle_secs` / `warm_total_secs`: حالت اختیاری worker گرم (پیش‌فرض `false`، `45s` بیکاری / `180s` کل)

## تست آفلاین

```bash
python3 -W error::SyntaxWarning -m compileall -q bin custom-connectors tests
for f in bin/*.sh hooks/*.sh; do bash -n "$f"; done
python3 -m unittest discover -s tests -v
```

تست‌های وابسته به ابزارهای اختیاری (`python-docx`، `openpyxl`، `pdftotext`، `openssl`) در صورت نبود آن ابزارها به‌صورت تمیز skip می‌شوند.

## مدل امنیتی

1. فقط `chat_id == from_id == owner_id` در چت خصوصی، فرستندهٔ انسانی، بدون ویرایش و بدون thread.
2. تنها مقصد شبکه `api.telegram.org` است؛ `https_proxy` همیشه با تونل `CONNECT` رعایت می‌شود (fail-closed روی تنظیم خراب) و `ffmpeg`/`ffprobe` با `-protocol_whitelist file` اجرا می‌شوند.
3. متن تلگرام و نام فایل از طریق stdin JSON منتقل می‌شوند و فراخوانی‌های داخلی از `--text=...` استفاده می‌کنند.
4. فایل‌های حالت با `flock` + `mkstemp` (`0600`) + `fsync` + `os.replace` نوشته و در صورت خرابی قرنطینه می‌شوند.

### تأیید با دکمهٔ شیشه‌ای تلگرام در برابر اپ میوز

دکمه‌های یک‌بارمصرف `approve:<id>` و `deny:<id>` به `bin/approval-store.py` متصل هستند (TTL سی‌دقیقه‌ای، قفل روی `SHA-256` پارامترها، فقط DM مالک و بررسی ریسک fail-closed). **رد کردن (`deny`)** از تلگرام همیشه مجاز است، اما **تأیید (`approve`)** فقط برای کارهای نرم و داخلی بات فعال است:

| نوع اقدام | دکمهٔ تأیید در تلگرام؟ | محل تأیید |
|---|---|---|
| ارسال یا خروجی گرفتن از گزارش/فایل آماده | بله (`approve:<id>`) | تلگرام یا اپ میوز |
| بایگانی رکوردهای قدیمی `dead_letter.jsonl` | بله (`approve:<id>`) | تلگرام یا اپ میوز |
| ثبت یادآوری، پیش‌نویس، خلاصه یا ترجیح | بله (`approve:<id>`) | تلگرام یا اپ میوز |
| دستور ترمینال/شل/VPS/VM و نصب/آپدیت پکیج | **خیر** (رد می‌شود) | **اپ میوز (چت اصلی)** |
| تغییر تنظیمات پل/هوک (`config.json`، `hooks/`) | **خیر** (رد می‌شود) | **اپ میوز (چت اصلی)** |
| مجوزهای سایت (`Always allow this site`) | **خیر** (گیت پلتفرم) | **پنجرهٔ اپ میوز** |
| پرداخت، خرید، انتقال پول، توکن/رمز و لاگین | **خیر** (رد می‌شود) | **اپ میوز (چت اصلی)** |
| حذف مخرب یا انتشار عمومی/خارجی | **خیر** (رد می‌شود) | **اپ میوز (چت اصلی)** |

## تشکر و قدردانی

با تشکر ویژه از نویسندگان و پروژه‌های متن‌بازی که الهام‌بخش و پشتوانهٔ شکل‌گیری TeleMuse بودند:

- [z1010223zero-pixel/telegram-muse-bridge](https://github.com/z1010223zero-pixel/telegram-muse-bridge) — به‌خاطر پایه و هستهٔ اولیهٔ پروژه (`v3.6.5`، MIT) و بهبودهای مستمر پایداری.
- [morinohikari/telegram-muse-bridge](https://github.com/morinohikari/telegram-muse-bridge) — به‌خاطر رویکردهای دقیق در پایداری و مقاوم‌سازی.
- [twiceyuan/muse-telegram-connector](https://github.com/twiceyuan/muse-telegram-connector) — به‌خاطر ایده‌های تمیز و کاربردی.
- [Yarumin/nodbird](https://github.com/Yarumin/nodbird) — به‌خاطر ایده‌های خوب در تعامل و ری‌اکشن.
- [hossein-bozorg-zadeh/telegram-muse-bridge](https://github.com/hossein-bozorg-zadeh/telegram-muse-bridge) — به‌خاطر ایده‌های تجربهٔ کاربری دستورات مالک.
- [sinahosa/muse-telegram-bridge](https://github.com/sinahosa/muse-telegram-bridge) — به‌خاطر ایده‌های تمیز در دستورات بدون توکن و پایداری.
- جامعهٔ میوز و ایده‌پردازان الگوهای AZiPA و SPARKY.

متن کامل مجوز MIT بالادستی در [NOTICE](NOTICE) حفظ شده و TeleMuse با مجوز [Apache-2.0](LICENSE) منتشر می‌شود.
