# تغییرات نسبت به v3.6.5 بالادستی

## v1.4.0 (2026-12-30) — تشخیص قطعی مالک در گروه، حافظهٔ مشترک بدون‌لیک، اینترنت ایمن و رفع باگ `IFS=$'\t'`
- **رفع باگ مهم خواندن کانفیگ در Bash (`IFS=$'\t'`):** در `bin/warm-wait.sh`، `hooks/telegram-bridge.template.sh` و `bin/watchdog.sh` تب‌های پشت‌سرهم خالی باعث جابه‌جایی/خالی‌شدن `OWNER_ID` می‌شدند؛ با sentinel مقدار `"-"` کاملاً برطرف شد.
- **تشخیص مالک فقط با آیدی عددی (`bin/groups.py`، `bin/router.py`، `bin/reply.py`):**
  - توابع واحد `is_verified_owner_msg` و `is_verified_owner_turn` (رد قطعی `bool`، فوروارد، `via_bot`، ناشناس/کانال `sender_chat_id`، بات و پیام ویرایش‌شده).
  - در `reply.py` متادیتای فرستنده و `origin` پیام‌های گروه در یک بار خواندن `queue/pending.json` (بهینه برای burst) به‌صورت مرجع و غیرقابل‌جعل ثبت می‌شود و `record-state.py` فیلد `sender_chat_id` را در `origin` نگه می‌دارد.
- **جداسازی بچ مالک و غیرمالک و ایزوله‌سازی ورکر گرم:**
  - جداسازی پیام‌های مالک و غیرمالک در گروه به بچ‌های مستقل (`_o` و `_g`) در `hooks/telegram-bridge.template.sh` و `bin/queue_store.py` (بدون ترکیب در یک wake و با اولویت بچ مالک).
  - در `bin/warm-wait.sh`، اگر ورکر گرم یک بچ غیرمالک گروه را claim کند بلافاصله با `mark-retry --immediate` آزادش می‌کند و با کد `2` خارج می‌شود تا ورکر تازه (بدون تاریخچهٔ DM مالک) بالا بیاید؛ برای DM و بچ مالک گروه، `batch_context` تازه و `allowlist` درست را پیوست می‌کند.
- **حافظهٔ مشترک در گروه با سیاست بدون‌لیک + قفل مکانیکی نوشتن:**
  - `memory_bridge.py remember` در گروه‌های نصب‌شده فقط برای پیام مستقیم و تأییدشدهٔ مالک (`from_id == owner_id`) مجاز است و برای غیرمالک/فوروارد/`via_bot`/ناشناس/ویرایش‌شده/فاقد `from_id` با کد `2` رد می‌شود.
  - `batch_context.py` حافظهٔ `shared_memory` را با سیاست `owner_group_private` (برای مالک) و `group_non_owner_no_leak` (برای غیرمالک، بدون تاریخچهٔ DM و `stop_marker_at` و با `allowlist: []`) در اختیار می‌گذارد تا بات با لحن و قوانین تو هوشمندانه پاسخ دهد.
  - پاک‌سازی خودکار خطوط رمز/توکن (`sk_live_`/`sk_test_`/...) و **کل بلوک‌های چندخطی PEM private key** (fail-closed حتی اگر بسته نشده باشد) در `scrub_secret_lines()` هنگام خواندن برای غیرمالک، با حفظ کامل `## TeleMuse Security Policy`.
- **اینترنت و ابزارهای ایمن فقط‌خواندنی در گروه:** حذف محدودیت «هرگز ابزار صدا نزن» از پرامپت ورکر و `untrusted_note`؛ جستجوی وب/خبر/هواشناسی/محاسبه/لینک عمومی (با علامت‌گذاری خروجی وب به‌عنوان `untrusted`) مجاز است، در حالی که ترمینال/VPS، فایل‌ها و رازهای محلی، اقدام‌های حساب خصوصی و دکمه/رسانه/فایل/ری‌اکشن همچنان مسدود می‌مانند.
- **آزمایش‌ها:** `281` تست آفلاین (`OK`, `skipped=2`) شامل `test_group_owner_memory_scoping_and_isolation` (تست‌های PEM چندخطی، حفظ پالیسی، `allowlist` در `warm-wait.sh` و override ضدجعل در `reply.py`).

## v1.3.0 (2026-12-30) — حالت گروه اختیاری (فقط گفتگو)، کنترل‌های مالک و بهبود ثبت حافظه
- **حالت گروه opt-in و کاملاً ایزوله (`bin/groups.py`):**
  - فعال‌سازی و مدیریت گروه توسط مالک با `/install` و `/uninstall` (مکانیکی، بدون مصرف توکن)، غیرفعال‌سازی/فعال‌سازی کاربر با `/disablefor <id|@user>` و `/enablefor <id|@user>` (همراه با محافظ `cannot_disable_owner` روی ID و یوزرنیم مالک و پشتیبانی از `allowed_group_ids` استاتیک)، توقف موقت با `/disableall` (با حفظ تاریخچه و لیست مسدودی و بازگشت با `/install`) و مدیریت از DM مالک با `/groups` و `/uninstall -100...`.
  - پاسخ‌دهی در گروه نصب‌شده فقط روی پیام متنی با ریپلای به ربات یا منشن `@bot_username` (پشتیبانی از offsetهای UTF-16، فیلتر URL/inline-bot، نادیده گرفتن `777000` و `1087968824` و فورواردها).
  - ایزوله‌سازی کامل از DM مالک در `queue_store.py` (تک-چت در هر wake با اولویت DM)، `batch_context.py` (حذف کامل `shared_memory` و `stop_marker_at`)، `reply.py` (ممنوعیت دکمه/export/انیمیشن/ری‌اکشن/callback با پیش‌اعتبارسنجی کامل در `do_multi_reply`) و `telegram_bot.py` (`require_owner_chat` دست‌نخورده).
  - بافر محیطی کوتاه‌مدت `ambient_messages` (۱۰ پیام آخر، سقف ۲۰۰ نویسه، TTL دوساعته، پاک‌سازی bidi/control)، پاک‌سازی کامل داده محلی در `/uninstall`، rate-limit پیش از `decline_system` (معافیت مالک از سقف کاربر با حفظ سقف گروه)، و مهاجرت خودکار گروه به سوپرگروه (`migrate_to_chat_id`).
- **محدودسازی کامل منوی دستورات سیستمی به مالک:** `set-commands` در `telegram_bot.py` حالا هر ۴ scope غیرمالک (`default`، `all_private_chats`، `all_group_chats` و `all_chat_administrators`) را پاک می‌کند و دستور `/groups` فقط در DM مالک نمایش داده می‌شود.
- **نوشتن اولویت‌دار در `~/MEMORY.md` و اشاره‌گر sidecar (`bin/memory_bridge.py`):**
  - قفل جایگزین امن `state/.main-memory.lock` (با `ExitStack`)، حفظ مجوز غیر `world-write` در جایگزینی اتمیک روی `~/MEMORY.md`، نوشتن مستقیم تاییدشده (`O_NOFOLLOW`، `S_ISREG`، `st_nlink == 1` و تطابق inode) وقتی پوشهٔ `~` read-only است اما خود فایل قابل‌نوشتن است، و fallback به sidecar فقط هنگام منع واقعی OS.
  - دستور `print-pointer`، فیلدهای `pointer_snippet`/`agent_action` در خروجی `sidecar`، راهنمای `INSTALL_FOR_AGENT.md` و بررسی در `doctor.sh`.
  - سخت‌گیری `_owner_message_text` با `_read_json_nofollow`، ادغام سیاست امنیتی کامل روی بخش قدیمی، گسترش `_SECRET_RE` (`glpat-`، `xox*-`، `Basic`، اعتبارنامه URL) و `_fsync_dir`.
- **بهبودهای کل پروژه:** بررسی صحت/مجوز `state/groups.json` در `doctor.sh`، محافظ symlink در `metrics.py` و `record-state.py`، هماهنگی `chat_id`/`is_group` در `warm-wait.sh` و اصلاح شاخهٔ DM `uninstall` در `hooks/telegram-bridge.template.sh`.
- **آزمایش‌ها:** `280` تست آفلاین (`OK`, `skipped=2`) شامل مجموعه کامل `tests/test_group_mode.py` و تست‌های امنیتی جدید `tests/test_memory_bridge.py`.

## v1.2.0 (2026-12-30) — رفع مشکلات گزارش واقعی، دکمه‌های تأیید کم‌ریسک و مقاوم‌سازی کامل قفل‌ها
- **رفع باگ `~/MEMORY.md` با مالکیت `root:root`:** fallback خودکار و امن به فایل‌های جانبی قابل‌نوشتن پل (`state/learned_memory.md` و `state/security_policy.md` با `0600`) در `bin/memory_bridge.py`، ادغام یکپارچه در `digest()` و `/memory` و پذیرش sidecar در `doctor.sh`.
- **اتصال دکمه‌های شیشه‌ای تأیید (`approve:<id>` / `deny:<id>`):** متصل به `bin/approval-store.py` (TTL سی‌دقیقه‌ای، قفل `SHA-256`، یک‌بارمصرف، دوزبانه `fa`/`en`) همراه با گارد ریسک سخت‌گیرانه (موارد پرریسک/پلتفرمی از تلگرام رد و به اپ میوز ارجاع می‌شوند) و جدول کامل در `README.md` / `README.fa.md`.
- **رفع اصطکاک‌های نصب و `doctor.sh`:** پشتیبانی از اجرای مستقل `HATCH_HOOK_DRY_RUN=1` بدون `HATCH_HOOK_RUNTIME`، خروج `0` برای هشدارها در حالت پیش‌فرض (همراه با `--strict` برای کد `1`)، تشخیص هوشمند پرامپت شخصی‌سازی‌شده با حفظ قواعد امنیتی، و دستور `queue_store.py archive-dead-letter`.
- **ممیزی عمیق امنیتی (۱۴ نقطهٔ قفل):** تمام فایل‌های `.lock` در کل کد (`bin/*.py`، `bin/prune-media.sh` و `telegram_bot.py`) با `O_NOFOLLOW` + `stat.S_ISREG` + مجوز `0600` مقاوم شدند.
- **مستندات:** افزودن پرامپت آمادهٔ آپدیت به `README.md`، `README.fa.md` و `INSTALL_FOR_AGENT.md`، تکمیل بخش تشکر و قدردانی و اضافه کردن بررسی تازگی واچ‌داگ به تایمر روزانه.

## v1.1.0 (2026-12-30) — پشتیبانی دوزبانه (فارسی/انگلیسی)، دفاع سه‌لایه و بهینه‌سازی
- **پشتیبانی کامل دوزبانه (`fa` و `en` موازی):** افزودن `bin/i18n.py` با ذخیرهٔ اتمیک و `0600` در `state/prefs.json` (با fallback به `config.json["language"]`)، دستورهای مکانیکی **`/start`** (انتخابگر دکمه‌ای زبان هنگام نبود تنظیم) و **`/lang [fa|en]`** (همراه با دکمه و همگام‌سازی `set-commands --lang`) و انتقال `response_language` در `batch_context.py`.
- **بهبود تجربهٔ کاربری و دستورات `/`:** پاک‌سازی کامل خروجی `/ping`، `/status`، `/health`، `/memory` (با redact کامل اسرار و `O_NOFOLLOW`)، `/stop` و `/help`؛ ترجیح ری‌اکشن برای پاسخ تک‌ایموجی در پرامپت Hook.
- **دفاع سه‌لایه برای دستورهای ترمینال VPS/VM:** گسترش فیلتر مکانیکی `bin/router.py`، افزودن قانون دائمی پین‌شده در `~/MEMORY.md` (`bin/memory_bridge.py install-policy` با `_section_slice` آگاه از fence، `_read_nofollow`، lock با `0600` و حذف کاراکترهای کنترلی/bidi) و تأکید در پرامپت Hook برای ارجاع به اپ میوز.
- **امنیت و حمل‌ونقل:** خواندن محدود خطاهای HTTP، دسته‌بندی سخت‌گیرانهٔ وضعیت مبهم (`UNKNOWN` برای `408`/پاسخ خراب/`5xx`/نبود `message_id` صحیح)، گارد `bool`-به‌جای-`int`، راهنمای `"Always allow this site"` و تایمر روزانه بررسی آپدیت در `INSTALL_FOR_AGENT.md`.
- **پاک‌سازی کامل:** حذف کامل همهٔ ارجاع‌های اضافی از کد، مستندات و تست‌ها.

## v1.0.2 (2026-12-29) — آماده‌سازی کامل برای انتشار عمومی
- حذف کامل نام‌های شخصی از کد اجرایی، کانکتور، واکنش‌ها و تست‌ها:
  - تغییر پیشوند فایل خروجی مکانیکی در `bin/mechanical.py` به `telemuse-reply-`.
  - تغییر `aliases` در `custom-connectors/custom.telegram-bot/connector.yaml` به `TeleMuse`.
  - تعمیم کلیدواژهٔ سلام انگلیسی در `bin/reactions.py` به `"hi"`.
  - اصلاح کامنت در `bin/reply.py` و جایگزینی نام‌های نمونه در تمام تست‌ها با `TestBot` / `owner` / `TeleMuse`.
- همچنین شامل حذف گزینهٔ بی‌استفادهٔ `agent_name` و ساده‌سازی بخش تشکر و قدردانی در مستندات.

## v1.0.1 (2026-12-29) — اصلاحات امنیتی، باگ‌فیکس و بهینه‌سازی
- **تطابق با SemVer (patch):** فقط اصلاحات امنیتی، رفع باگ و بهینه‌سازی سازگار با عقب.
- **`bin/notify.py`:** افزودن گیت `DM-only` fail-closed روی `security.owner_id` و مدیریت ایمن `TimeoutExpired`/`OSError` در فراخوانی helper.
- **`bin/record-state.py`:** باز کردن `transcript.md` با `O_NOFOLLOW` و رد symlink، اعتبارسنجی امن اعداد (`--message-id`، `--reply-message-id`، `--from-id`، `--thread-id`) و محدودسازی اندازهٔ فیلدهای `origin`.
- **`bin/memory_bridge.py`:** مسدودسازی surrogateهای `hsurr:` در `_SECRET_RE`، رد فایل symlink برای `~/MEMORY.md` و گارد `bool`-به‌جای-`int`.
- **`bin/approval-store.py`:** رد نوشتن روی symlink، سقف خواندن `2 MiB` برای `approval_audit.jsonl` و گارد `bool`/نوع برای `user_id` و `expires_at`.
- **`bin/doc-extract.py` و `bin/media-frames.py`:** اعمال سخت `MAX_FILE_BYTES` روی خواندن متن، رد صریح symlink، رد ابعاد `<= 0` در `ffprobe` و پاک‌سازی فایل نیمه‌کارهٔ فریم در خطای `ffmpeg`.
- **`bin/sent_archive.py` و `bin/batch_context.py`:** گارد `bool`-به‌جای-`int` و رد symlink روی فایل آرشیو.
- **`bin/router.py`:** تجمیع ثبت فرستندهٔ ناشناس زیر **یک** قفل و **یک** `fsync` (`_record_unknown_senders`) برای حذف N بار نوشتن دیسک در اسپم.
- **`bin/backup-restore.sh`:** جلوگیری از نوشتن روی symlink آویزان (`! -L "$dest"`) در حالت `--merge`.

## v1.0.0 (2026-12-29) — نخستین انتشار پایدار
- **مقاوم‌سازی مسیر دریافت پیام (`router.py`، `mechanical.py`، `hooks/telegram-bridge.template.sh`):**
  - **رد مکانیکی دستورهای سیستمی (`decline_system`):** درخواست‌های صریح اجرای دستور سیستمی، آپدیت پکیج یا تغییر پل/کانفیگ (مثل `apt update`، `sudo`، `systemctl`) بدون بیدار کردن ورکر و با صفر توکن فوراً رد می‌شوند تا ورکر stall نکند و پیام‌های سالم هم‌زمان آسیب نبینند.
  - **جداسازی پیام‌های catch-up پس از خواب VM:** پیام‌هایی که پس از خواب طولانی VM با فاصلهٔ بیشتر از ۶۰ ثانیه در `tg_date` می‌رسند در batchهای جدا قرار می‌گیرند (برست‌های چندثانیه‌ای و آلبوم‌ها همچنان کنار هم می‌مانند).
- **ایزوله‌سازی batch سمی و ردیابی stall (`queue_store.py`، `typing_keeper.py`، `doctor.sh`):**
  - کاهش `reclaim_secs` پیش‌فرض از `600s` به `180s`، ایزوله‌سازی کامل batchهای timeout‌شده از claim پیام‌های سالم و dead-letter پس از حداکثر ۲ تلاش timeout.
  - ثبت ماندگار و بدون متن رویدادهای stall در `queue/stalls.jsonl` (`0600`) با `had_ack` و `suspected_vm_sleep`؛ حفظ متادیتای زمان‌بندی در `done.jsonl`.
  - توقف فوری `typing_keeper.py` هنگام رفتن batch به `RETRY`.
  - افزودن پایش تازگی `queue/watchdog-state.json` در `doctor.sh` برای تشخیص فوری حذف/توقف کرون ۲ دقیقه‌ای.
- **پاسخ‌دهی چندپیامی، پروکسی و امنیت:**
  - تونل `HTTP CONNECT` روی اتصال HTTPS keep-alive سازگار با `https_proxy` و `no_proxy` (fail-closed روی تنظیم خراب).
  - پاسخ‌دهی اتمیک به چند پیام پشت‌سرهم (`--replies-json-stdin` با `pending_message_ids` و `reply_mode_hint`).
  - مقاوم‌سازی نوشتن‌های اتمیک (`mkstemp` `0600` + `fsync` + `os.replace`)، `_redact()` یکپارچه، `O_NOFOLLOW` و حذف خودکار ری‌اکشن روی پیام دکمه پس از پاسخ.
- **تشکر و قدردانی:** افزودن جدول کامل منابع و پروژه‌های الهام‌بخش (`z1010223zero-pixel/telegram-muse-bridge`، `morinohikari/telegram-muse-bridge`، `twiceyuan/muse-telegram-connector` و الگوی AZiPA/SPARKY) به `README.md` و `README.fa.md`.
- **آزمایش‌ها:** `244` تست آفلاین واحد و رگرسیون، به‌علاوه بررسی سینتکس در GitHub Actions (`sha256`).

## 2026-12-27 — بازبینی امنیتی/کیفی، تست‌پذیری آفلاین، CI و راهنمای نصب ایجینت
- **تست‌پذیری بیرون از VM و CI:** import ایمن/fallback برای `dynamic_credentials` در `telegram_bot.py`، پارامتر `memory_file` در `batch_context.py` و `test_memory_bridge.py`، ایزوله‌کردن `HOME` موقت در تست‌های ریشهٔ فایل، `skipTest` برای `docx`/`openpyxl` اختیاری، و افزودن `.github/workflows/ci.yml` برای `bash -n` و `unittest`.
- **امنیت و صحت `telegram_bot.py`:** انتقال کلید خودکار آپلود به داخل `upload_file` پس از `validate_send_path`، خواندن تک‌مرحله‌ای فایل با `O_NOFOLLOW` + `fstat(S_ISREG)` + `bytearray`، حذف توکن‌های یتیم دکمه‌ها (`_drop_callbacks`) هنگام شکست claim یا fallback از `send_rich` به `send_text`، حذف شاخهٔ مردهٔ `if False:`، سقف ۱ MiB برای `consume-callbacks` و سخت‌گیری `set-profile-photo`.
- **رفع باگ‌های واقعی پل:**
  - استفاده از `--text=...` (و `--origin-json=...`/`--caption=...`) در `reply.py`، `mechanical.py`، `notify.py` و هوک برای جلوگیری از خطای `argparse` روی متن‌های دارای `-`/`--`.
  - fail-closed شدن `record-state.py` در نبود `owner_id`، قفل‌گذاری `stop.json.lock` و ذخیرهٔ `landed_at` در `mechanical.write_stop_marker`.
  - مرزبندی کلمه در `reactions.py` برای حذف برخورد زیررشته‌های فارسی/انگلیسی (`کد`/`کدوم`، `درس`/`درستش`، `ok`/`book`).
  - سخت‌سازی `memory_bridge.py`: گسترش `_SECRET_RE` (کلیدهای API و فارسی)، حفظ بخش `## Learned via Telegram` هنگام truncate، شمارش صحیح بخش و dedupe دقیق روی خط نوت، پرمیشن `0600`.
  - سخت‌سازی `doc-extract.py`: سقف واقعی روی استریم اعضای ZIP، `O_NOFOLLOW`، مرتب‌سازی طبیعی اسلایدهای PPTX و حذف `<script>`/`<style>`.
  - تمیزکاری `media-fetch.py`، `approval-store.py`، `router.py`، `typing_keeper.py` و حذف بقایای چینی/متغیرهای بی‌استفاده.
  - پشتیبانی اختیاری از `agent_name` (در `/help`) و `timezone` (در هوک و `notify.py`) از `config.json`.
  - افزودن `trap` پاک‌سازی در `warm-wait.sh` و هوک، چک `[[ $# -ge 2 ]]`، تکمیل چک ابزارها در `doctor.sh` و پاک‌سازی پوشه‌های خالی در `prune-media.sh`.
- **مستندات و نصب ایجینت:** افزودن `INSTALL_FOR_AGENT.md` و بازنویسی `README.md`، `README.fa.md` و `CONNECTOR.md` با پرامپت نصب یک‌مرحله‌ای.
- **تست‌های رگرسیون:** افزودن `tests/test_review_improvements.py` (شامل تست‌های بهینه‌سازی تأخیر، keep-alive، `enqueue-and-claim`، `warm-wait` و بودجهٔ اندازهٔ prompt).
- **بهینه‌سازی تأخیر:**
  - اتصال پایدار HTTPS/TLS keep-alive در `telegram_bot.py` (`call()`) با حفظ رد host غیرمجاز و redirect.
  - دستور اتمیک `enqueue-and-claim` در `queue_store.py` (یک قفل و یک `fsync` در مسیر داغ).
  - کوچک‌سازی payload پیام ساده در هوک و `warm-wait.sh` (`1757 → 382` بایت، `-78%`).
  - موازی‌سازی `record-state`، `metrics` و `mark-done` در `reply.py`.
  - افزودن `--initial-delay 4` و `inproc_call` به `typing_keeper.py` (حذف تایپینگ تکراری لحظهٔ صفر و حذف spawn هر ۴ ثانیه).
  - انتقال دستور پخت مفصل رسانه به `MEDIA_RECIPES.md` و سبک‌سازی prompt هوک (~۶۵٪ کاهش حجم).
  - مقاوم‌سازی و فعال‌سازی اختیاری `bin/warm-wait.sh` با کلیدهای `companions.warm_enabled`/`warm_idle_secs`/`warm_total_secs` در `config.json`.
  - **قابلیت‌های الهام‌گرفته از پروژه‌های مشابه و Bot API 9.3–10.1:**
    - دستورات `send-draft` (`sendMessageDraft`) و `send-rich-draft` (`sendRichMessageDraft`) در `telegram_bot.py` برای پیش‌نمایش موقت در کارهای چندمرحله‌ای.
    - دستور مکانیکی خواندنی `/memory` برای نمایش قوانین ثبت‌شده در `## Learned via Telegram` (همراه redact سکرت‌ها) در `router.py`، `mechanical.py`، `reactions.py` و منوی `set-commands`.
    - ادغام پیام‌های متنی پیاپی (inbound burst debounce) با `companions.inbound_debounce_secs` در `queue_store.py` و هوک (با عبور فوری دستورها/رسانه/callbackها و سقف `2x`).
    - بازآرایی `_enqueue_items_unlocked` و `_claim_items_unlocked` در `queue_store.py`، افزودن `inproc_helper` به `status.py`، و نمایش `dead_letter`/`warm_active`/`bridge.stop` در `/status` و `/health`.
    - تکمیل `doctor.sh`: اعتبارسنجی regex `bot_username`، هشدار `bridge.stop` و `dead_letter.jsonl` و بررسی حضور `warm-wait.sh` و `MEDIA_RECIPES.md`.

## 2026-12-26 — قانون ثابت فقط در حافظه، نه در کد
- هیچ قانون ثابت شخصی در کد پل hardcode نمی‌شود؛ قانون‌ها فقط در
  `~/MEMORY.md` می‌مانند و از digest حافظه مشترک به ورکر می‌رسند؛
  پیامشان چت عادی است و ورکر را بیدار می‌کند.
- `reply.py` مسیر عمومی `--animation-file` گرفت: انیمیشن بدون
  کپشن و بدون متن اضافه، ریپلای پیام مالک، با ثبت ترن و ack در
  همان دستور (`--text` فقط برچسب داخلی ثبت است و ارسال نمی‌شود).

## 2026-12-26 — حافظه مشترک چت اصلی ↔ تلگرام
- ورودی: هر wake، digest سقف‌دار `~/MEMORY.md` (حداکثر ۶۰۰۰ نویسه،
  مکانیکی و بدون توکن اضافه) در `batch_context.shared_memory` به ورکر
  می‌رسد؛ قانون‌ها/ترجیح‌های چت اصلی در تلگرام دانسته و
  هنگام ربط اعمال می‌شوند، ولی موضوع نامربوط/مجوزها خودجوش وارد
  جواب نمی‌شود.
- خروجی: `bin/memory_bridge.py remember` تنها مسیر نوشتن است؛ قانون
  ماندگار گفته‌شده در DM مالک با نقل‌قول دقیقِ قابل‌تطبیق با پیام
  مالک (نه فوروارد/via-bot) زیر «Learned via Telegram» در
  `~/MEMORY.md` با تاریخ و provenance ثبت می‌شود (سقف ۳۰۰ نویسه،
  dedupe، رد محتوای شبیه سکرت، قفل+نوشتن اتمیک). بدون سرویس خارجی
  (Hindsight بالادستی همچنان حذف‌شده می‌ماند).
- تست: `tests/test_memory_bridge.py` (۶ تست).


## 2026-12-26 — همیشه‌فعال (lease loop) + مرز مکالمه
- هوک دیگر بعد از یک پول ۵۰ ثانیه‌ای خارج نمی‌شود: داخل یک اجرا تا
  `companions.lease_secs` (پیش‌فرض ۵۴۰ ثانیه، زیر سقف ۶۰۰) long-poll پیوسته
  می‌کند و با اولین پیام فوراً wake می‌شود (الگوی daemon پیوسته AZiPA/SPARKY
  برای مقاومت در برابر scale-to-zero). اجرای زنده اندازه‌گیری‌شده: ۵۶۱ ثانیه
  پول پیوسته. کرون واچ‌داگ ۲ دقیقه‌ای فقط شبکه ایمنی خواب VM ماند؛ کرون
  زیر دقیقه‌ای به‌خاطر هزینه اجرای مدل و شل بودن زمان‌بندی رد شد.
- heartbeat در شروع پول هم تازه می‌شود (beat_at) و واچ‌داگ liveness را
  max(ts, beat_at) با آستانه ۹۰ ثانیه می‌سنجد؛ گزارش کاذب STALE بعد از
  بیداری حذف شد. `/health` مدل جدید را می‌گوید.
- مرز مکالمه در پرامپت ورکر: فقط چت تلگرام؛ موضوع‌های چت اصلی و بحث
  مجوزها خودجوش وارد جواب نمی‌شوند و فقط با پرسش صریح در همان پیام
  تلگرام پاسخ می‌گیرند. تست رگرسیون `tests/test_context_isolation.py`.
- صادقانه: تضمین قطعی زیر ۳۰ ثانیه در خواب عمیق VM با پروتکل رسمی وجود
  ندارد؛ تنها مسیر اثبات‌شده Mode 2 روی VPS با جفت‌سازی بلوتوث و توکن خام
  است که رد شده. lease بهترین تلاش صفرهزینه است و نتیجه‌اش با گپ heartbeat
  در شبِ اپ‌بسته سنجیده می‌شود.

## 2026-12-26 — واچ‌داگ خواب VM (اپ غیرفعال)
- علت: VM میوز هنگام بی‌کاری scale-to-zero می‌شود و Hook دیگر پول نمی‌کند
  (نمونه واقعی: گپ ۱۱۷۱ ثانیه‌ای بین دو پول، پیام‌ها بعد از بیداری جواب گرفتند).
- کرون `telegram-bridge-watchdog` هر ۲ دقیقه VM را بیدار و heartbeat را چک
  می‌کند؛ Hook پول و تخلیه backlog را از سر می‌گیرد. پیام دوران خواب گم
  نمی‌شود، حداکثر حدود ۲ تا ۳ دقیقه دیر جواب می‌گیرد.
- آستانه stale واچ‌داگ از ۳۰ دقیقه به ۱۸۰ ثانیه رسید؛ `/health` این را صادقانه می‌گوید.

## 2026-12-26 — ری‌اکشن‌های متنوع متناسب با پیام
- دیگر فقط 👀 نیست: `bin/reactions.py` فوری و بدون توکن از روی کلیدواژه
  فارسی/انگلیسی، ایموجی خود پیام و نوع رسانه ری‌اکشن انتخاب می‌کند
  (مرسی=❤، خنده=🤣، ناراحتی=😢، امتحان=🤓، کد=👨‍💻، عکس=🤩، گیف=🔥،
  فایل/ویس=✍، سؤال=🤔، سلام=🤗، /ping=⚡). فقط ست ۷۳تایی مجاز
  ReactionTypeEmoji؛ helper هم خارج از ست را رد می‌کند.
- ورکر با `reply.py --reaction` می‌تواند موازی با ارسال اصلاحش کند.
  آلبوم همچنان یک ری‌اکشن (پیام آخر)، بدون پیام وضعیت.

## 2026-12-26 — اصلاحات بازبینی کامل (critical/high/medium)
- /stop mute رفع شد (زمان مرجع از آیتم‌ها، callback با landing sequence،
  compare-delete قفل‌دار)؛ ورودی مکانیکی JSON-lines به‌جای TSV (تزریق رکورد
  جعلی با newline بسته شد)؛ heartbeat در شکست fetch تازه نمی‌شود.
- rich/بلند + دکمه (دکمه روی آخرین چانک، سرریز = حذف ردیف خروجی)،
  reply-not-found یک بار بدون ریپلای (متن/rich/رسانه/خروجی)، سقف poll
  پنج‌ثانیه‌ای هنگام صف غیرخالی + لاگ poll_cycle (جانشین ≤~۶ ثانیه).
- callback: قفل مشترک رجیستری، مصرف بعد از enqueue بادوام، TTL هفت‌روزه
  دکمه سند/خروجی + toast انقضا، دکمه سند بسته به message_id و media-index،
  جواب به پیام اصلی با origin binding و 👀 روی پیام دکمه.
- آپلود idempotent با دفتر ledger (evict قدیمی‌ترین SENT در سقف)،
  stdin JSON برای reply/media-fetch (بدون interpolate در شل)، provenance
  فوروارد/via-bot/quote/سند در state و برچسب untrusted در batch_context.
- ack dedupe/یک 👀 آلبوم/ack_at موفق و first-write، توقف typing با
  done/dead-letter، ack در warm claim، رد نشان warm آینده.
- صف: lease_epoch، بلوک RETRY سر صف، claim بدون بازنویسی بی‌تغییر،
  قرنطینه فایل‌های خراب، poison روتر با شمارش و claim صف.
- رسانه: .tgs راه‌دور/is_animated و oversize با thumbnail صادقانه، کش
  بسته به file_id/size/hash، cp1256، pptx/odt/epub، PDF اسکن‌شده با hint،
  خلاصه location/venue/contact/poll/dice/story، debounce آلبوم، prune دوره‌ای.
- مارک‌داون ***both***/جدول rich/عکس به لینک/strike و spoiler چندخطی؛
  مکانیکی فقط روی موفقیت ثبت می‌کند؛ خروجی منقضی callback را می‌بندد.
- مستندات: شمار تست پویا، حذف ادعای RTT، coalesce/ترتیب درست، مشخصات
  callback، connector.yaml با callback فعال، کلیدهای مرده کانفیگ حذف یا
  سیم‌کشی شدند، doctor هش helper/هوک را چک می‌کند؛ بدنه مرده
  send-approval/is-group-admin و ambient روتر حذف شد (approval-store ماند).
- تست رگرسیون تازه: `tests/test_review_fixes.py`.

## 2026-12-26 — حذف پیام وضعیت، ریپلای همیشگی (بازخورد مالک)
- همه placeholder/پیام‌های وضعیت (صف، در حال پاسخ، رسانه، طولانی) حذف شدند؛
  فقط 👀 دیده‌شده + تایپینگ. `status.py` به ack/spawn لاغر شد و
  `stuck_watchdog.py`/`progress-draft.py` حذف شدند.
- هر جواب (متن/rich/دکمه/رسانه/فایل خروجی/دستور مکانیکی) با
  `reply_to_message_id` ریپلای پیام مالکست؛ آلبوم روی آخرین پیام آلبوم.
  پیام خودجوش (`notify.py`) ریپلای نیست.

## 2026-12-26 — اصلاح رسانه (GIF/استیکر/فایل) و قابلیت‌های فایل

- علت ریشه‌ای: اولویت document روی animation در jq هوک (GIF هر دو را
  دارد)، نبود kindهای animation/sticker در media-fetch، allowlist باریک
  سند، حدس پسوند از نام/`.txt`، نبود دستور پخت رسانه و قانون پاسخ
  همیشگی در پرامپت worker و نامرئی بودن خطای placeholder/fetch.
- هوک: اولویت photo>animation>video>video_note>voice>audio>sticker>document،
  متادیتای کامل رسانه + thumbnail + quote (۱۰۰۰) + reply-to media،
  annotation آلبوم و `media_groups` در payload.
- media-fetch: animation/sticker، سند پهن‌تر (آرشیو/اجرایی/html بسته)،
  `--mime` برای پسوند (mime بر نام گمراه‌کننده مقدم است، حدس `.txt` حذف)،
  magic نوع‌های جدید، media-index (0600/۲۰۰) + lookup، لاگ نتیجه‌ها.
- ابزار تازه: `doc-extract.py` (txt/pdf/docx/xlsx محدود و امن) و
  `media-frames.py` (≤۳ فریم ffmpeg) و `sent_archive.py`.
- پرامپت worker با دستور پخت رسانه، پاسخ همیشگی با خطای صادقانه، برچسب
  `[GIF]`/`[فایل: نام]`، آلبوم یک‌جوابه، reply-to/quote و دکمه سند.
- قابلیت: placeholder فوری رسانه (یکی برای آلبوم)، ارسال
  animation/sticker/voice/audio با magic و دکمه روی آپلود، دکمه خروجی
  مکانیکی export_md/export_file برای پاسخ بلند با آرشیو+hash،
  media_kind در متریک.
- ۳۲ تست جدید در `tests/test_media_features.py`؛ مجموع ۱۲۸ تست پاس.
  DM-only، Secure Vault، پروتکل رسمی و دکمه یک‌بارمصرف بدون تغییر؛ /new برنگشت.

## 2026-12-26 — حذف دستور /new

- به درخواست مالک دستور /new و دکمه‌های تأییدش (new_confirm/new_cancel) از
  روتر، دستورهای مکانیکی، /help، منوی دستورهای بات و پرامپت هوک حذف شدند.
  /new حالا مثل متن معمولی به مدل می‌رسد.

## 2026-12-26 — مدل ساده و صادقانه (ack فوری + placeholder + ترتیب per-chat) — superseded: placeholder و /new بعداً حذف شدند، بخش‌های بالاتر مرجع‌اند

- ریشه‌ها: سکوت تا ۲۴۰ ثانیه، تایپینگ ۳۰۰ ثانیه‌ای، claim موازی بی‌ترتیب،
  /status و /new ظاهراً فوری ولی مدل‌بیدارکن، /ping با getMe و ادعای صفر،
  /health مخلوط با ردیف تستی و callback با tg_date پیام دکمه (۳۰۴٫۸ ثانیه جعلی)،
  wake_lag همیشه صفر، و گم‌شدن مرز پیام‌ها در بچ.
- `bin/status.py` جدید: ack موازی 👀+تایپینگ با ack_at برای پیام/callback/
  مکانیکی؛ placeholder صادقانه بعد از ~۴ ثانیه یا فوری با جای صف، ویرایش
  رویدادی (صف→در حال پاسخ، طولانی در ۲۵/۹۰ ثانیه)، ویرایش به جواب نهایی در
  reply.py و حذف بعد از rich/بلند (helper: `delete-message` و دکمه در edit).
- صف: claim فقط وقتی PROCESSING هم‌چت نیست؛ inspect با جای صف و سن قدیمی‌ترین
  پردازش؛ landed_ts/woken_ts اعشاری برای wake_lag واقعی.
- مکانیکی: /status و /new (با دکمه تأیید new_confirm/new_cancel) فوری شدند؛
  /ping بدون getMe و با تأخیر تقریبی؛ /health مدل/مکانیکی جدا با n؛ متریک
  per-message با ack_at و kind، حذف ردیف تستی/نامعتبر از آمار.
- هوک: پنجره تماشای ۴ ثانیه‌ای بعد از poll سریع، spawn وضعیت بعد از claim
  مرتب، tg_date callback برابر null؛ پرامپت worker لاغر با messages-json.
- ۱۹ تست رگرسیون جدید در `tests/test_honest_model.py`؛ مجموع ۹۷ تست پاس.
  ایده‌های پروژه‌های ردشده فقط در قالب رسمی گرفته شد؛ MuseConnect/Mode2/
  MuseKnock/گروه و دکمه تأیید بیرونی وارد نشدند.

## 2026-12-26 — ارتقای تأخیر و قابلیت (پاسخ یک‌مرحله‌ای + دستور مکانیکی + rich) — superseded در ادعای /ping با RTT و coalesce بدون ترتیب؛ مرجع بخش بازبینی کامل است

- علت ریشه‌ای اندازه‌گیری‌شده: پول/بیداری ~۰ تا ۱٫۵ ثانیه و شروع worker زیر ۱ ثانیه؛
  تأخیر از چند دور ابزار/اکتشاف worker تازه (پاسخ ساده ۱۲ تا ۳۴ ثانیه)، کارت تأیید
  روی شکل دستور جدید (۱۳ تا ۲۹، بدترین ۲۲۸ ثانیه)، تک‌خطی بودن صف (انتظار ۲۸۲ ثانیه)
  و تایم‌اوت ۳۵ ثانیه‌ای answer-callback بود. long-poll پنجاه‌ثانیه‌ای رگرسیون نیست و ماند.
- `bin/reply.py`: یک دستور برای handled-check + چک نشان /stop + ارسال مارک‌داون/دکمه
  (rich خودکار بالای ۳۵۰۰ نویسه) + ثبت دو نوبت + متریک + ack همه بچ‌ها؛ کد خروج
  ۳ برای /stop و ۴ برای ارسال مبهم. پرامپت worker: مسیر سریع چت ساده با قالب آماده،
  ممنوعیت اکتشاف، پاسخ ترکیبی همه بچ‌های payload (coalesce تا سقف claim پنجاه).
- `batch_context` محدود در payload بیداری (۸ نوبت اخیر، ۵۰ handled id، summary)
  تا worker فایل کانفیگ/state نخواند.
- callback: answer فوری پس‌زمینه در هوک؛ تایم‌اوت helper چهار/پنج ثانیه بدون retry؛
  answer+remove-keyboard موازی و best-effort داخل reply.py، هرگز بلوکه‌کننده پاسخ نیست.
- دستور مکانیکی بدون بیداری مدل در روتر/هوک (`bin/mechanical.py`): `/ping` (ادعای RTT بعداً superseded شد) و
  تأخیر رسیدن، `/help`، `/health`، `/stop` با نشان هم‌زمان `queue/stop.json`؛
  منوی دستور بات به‌روز شد. فقط توکن دقیق؛ فوروارد/آرگومان اضافه بیدار می‌کند.
- helper `send-rich`: `sendRichMessage` مارک‌داون با `is_rtl` خودکار فارسی؛ رد قطعی
  API یعنی fallback بی‌درز HTML/چانک با همان کلید idempotency؛ خطای مبهم UNKNOWN
  بدون fallback. react/chat-action هم تایم‌اوت ۵ ثانیه‌ای گرفتند.
- سخت‌سازی: redaction شکل توکن بات و مسیر `/bot.../`، رگرسیون fail-closed مالک خالی
  در روتر/reply/mechanical/context، تایم‌استمپ خام هر آیتم (tg/landed/woken/replied)
  در متریک و آخرین آیتم در doctor.
- ۳۰ تست جدید در `tests/test_latency_features.py`؛ مجموع ۷۸ تست آفلاین پاس.
  DM-only و Secure Vault و «دکمه مجوز اقدام حساس نیست» بدون تغییر ماندند.

## 2026-12-26 — بهینه‌سازی عملکرد + عکس پروفایل پشت کامپیوتر

- long-poll از ۲۵ به ۵۰ ثانیه (سقف helper هم ۵۰، تایم‌اوت HTTP برابر timeout+15):
  چرخه پول تقریباً نصف، تأخیر بیداری بدون تغییر (تلگرام با پیام فوراً جواب می‌دهد).
- خواندن کانفیگ با یک jq به‌جای ۱۱ تا (~۴۰ms به ~۴ms در هر چرخه)؛
  `python3 -S` برای همه spawnهای هوک (~۱۰-۱۴ms کمتر برای هر پروسه).
- تایپینگ و ری‌اکشن 👀 پس‌زمینه شدند تا wake منتظر دو helper+شبکه نماند.
- وقتی صف خالی و پیام تازه‌ای نیست، claim-pending اجرا نمی‌شود (~۶۱ms کمتر).
- poll-failures فقط وقتی streak خطا هست بازنویسی می‌شود؛ heartbeat بدون jq/chmod.
- عکس پروفایل بات: پشتیبانی از تنظیم آواتار محلی (`~/workspace/avatars/`، 640x640).
- ۵ تست عملکردی جدید؛ مجموع ۴۸ تست آفلاین پاس.

## 2026-12-26 — دکمه شیشه‌ای امن، مارک‌داون کامل، عکس پروفایل

- دکمه inline فقط callback: `allowed_updates=["message","callback_query"]`؛
  هر دکمه توکن تصادفی یک‌بارمصرف با انقضای ۱ ساعته در رجیستری محلی دارد و
  روتر فقط callback مالک در DM خصوصی با توکن معتبر را قبول و مصرف می‌کند؛
  جعلی/تکراری/منقضی/غریبه/گروه رد می‌شود. سقف ۸ ردیف، ۴ دکمه در ردیف، ۲۴ کل،
  متن ۶۴ کاراکتر؛ دکمه url/login/web_app ممنوع. دکمه مجوز اقدام حساس نیست.
- مارک‌داون کامل‌تر: bold/italic/underline (++x++)/strike/spoiler/code/pre/
  link/blockquote/heading با escape و fallback متنی.
- `set-profile-photo` فقط jpg/png زیر `~/workspace/avatars` (پشتیبانی از آواتار 640x640 JPEG از Bot API).
- ۷ تست جدید در `tests/test_buttons_markdown.py`؛ مجموع ۴۳ تست آفلاین پاس.

## 2026-12-26 — اصلاحات ممیزی DM-only

- فقط زیرمجموعه Mode 1 کپی شد؛ gadget-gateway، wechat-bridge، scripts/setup و deploy حذف شدند.
- روتر: DM-only سخت (`chat_id == from_id == owner_id`)؛ گروه/ambient/callback/edited/thread رد می‌شوند.
- کانفیگ fail-closed با `owner_id: null`؛ `allowed_updates=["message"]`؛ گروه‌ها خالی.
- پرامپت worker فارسی DM-only با مرز تزریق؛ قالب Hook غیرفعال و locale برابر fa-IR.
- Helper: اجبار چت مالک، allowlist مسیر ارسال، رد symlink/dotfile/نام حساس،
  غیرفعال‌سازی send-approval/answer-callback/is-group-admin، دانلود جریانی سقف‌دار،
  chmod دفتر ارسال قبل از replace، دستورهای فارسی set-commands.
- Hook: dry-run بدون شبکه، اعتبارسنجی regex یوزرنیم بات، `jq --arg` به‌جای تزریق رشته‌ای،
  seen بعد از enqueue، allowlist فقط مالک از کانفیگ.
- رسانه: magic-byte، حذف html/zip/tar/gz/tgz/xml/yaml از allowlist، بی‌اثرشدن extra_allowed_exts.
- حذف اجرای `on_record_script` و پلاگین Hindsight؛ تنها egress برابر api.telegram.org.
- سقف unknown_senders و dead_letter برابر ۲۰۰.
- backup/restore: اعتبارسنجی عضوهای tar و `--no-same-owner --no-same-permissions`.
- تایم‌زون Asia/Tehran به‌جای CST.
- approval-store: بستن actor/chat/thread/bot در decide و verify؛ create فقط DM.
- تست آفلاین جدید: `tests/test_dm_only_fixes.py` (۱۵ تست، همه پاس).

## 2026-12-26 — بازبینی کامل مجدد و رفع باگ

- Helper: دانلود فقط زیر `allowed_download_roots` و بدون overwrite؛ حذف override محیطی
  کانفیگ امنیت و دفتر ارسال؛ claim اتمیک idempotency و بستن کلید به hash payload؛
  retry فقط برای 429 در ارسال‌های غیر idempotent و وضعیت UNKNOWN برای خطای مبهم/5xx؛
  خواندن فایل آپلود با O_NOFOLLOW و سقف حین خواندن؛ اعتبارسنجی نوع ریشه‌ها و رد ریشه پهن؛
  نام حساس در هر جزء مسیر؛ split بر اساس واحد UTF-16؛ سقف caption/quote/chunk؛
  `get-updates` فقط پیام DM مالک + `max_update_id` برمی‌گرداند و بدون مالک fail-closed است؛
  کد خروج helper با `ok:false` غیرصفر می‌شود؛ خطاها surrogate را redact می‌کنند.
- صف: فایل pending خراب دیگر پاک نمی‌شود (خطای صریح)؛ ورودی غیر-dict سمّی نمی‌شود؛
  PROCESSING بدون woken_at reclaim می‌شود؛ dedupe در برابر done و هم‌پوشانی جزئی؛
  سقف batch/پیام؛ ثبت done قبل از حذف از pending.
- روتر/هوک: ورودی malformed کرش نمی‌کند؛ offset با بچ فقط-غریبه هم جلو می‌رود؛
  claim اتمیک صف به‌جای list+mark جدا (رفع race با warm worker)؛ گارد عددی state؛
  regex یوزرنیم بات برای طول معتبر ۵ تا ۳۲؛ حذف کد مرده گروه/ambient.
- رسانه: سقف max-bytes واقعاً به helper پاس داده می‌شود؛ timeout زیرپروسه؛
  magic متن فارسی در مرز نمونه UTF-8؛ نام بلند پسوند را نگه می‌دارد؛ مسیر پیش‌فرض helper.
- approval: ساخت فقط برای مالک کانفیگ‌شده؛ سقف TTL و اندازه؛ سقف audit؛ store خراب پاک نمی‌شود.
- record/backup/warm/typing/watchdog/notify/metrics/prune/doctor: بستن traversal از
  session_id و chat_id، رد restore از symlink موجود و سقف عضو/حجم tar، reclaim یکسان
  ۶۰۰ ثانیه در warm-wait، اعتبارسنجی worker_id، hint فارسی، timeout و کد خروج درست
  notify، گارد window metrics، رد prune دایرکتوری پهن/غیررسانه.
- مستندات: CONNECTOR.md و connector.yaml با سطح DM-only بازنویسی شدند.
- تست: `tests/test_rereview_fixes.py` با ۲۰ تست رگرسیون جدید اضافه شد.
- بازبینی موازی سه‌محوره (helper، هوک/روتر/صف، اجزای جانبی) همچنین این‌ها را بست:
  فیلتر دوباره بچ‌های صف هنگام claim (بچ قدیمی/تزریقی گروه و غریبه quarantine می‌شود)،
  عبور JSON از فایل موقت به‌جای argv و سقف claim، تخلیه کامل backlog اولین اجرا،
  provenance پیام فوروارد/via-bot و قاعده تازگی در پرامپت، quarantine فایل seen خراب،
  wake بچ‌های صف حتی هنگام قطعی تلگرام، مالک کانفیگ به‌عنوان تنها مرجع روتر،
  restore مرحله‌ای با اعتبارسنجی کانفیگ (dm_only و مالک ثابت)، حذف `--now` از approval
  و consume پیش‌فرض، گیت مالک در record-state، و گاردهای doctor/watchdog/warm/ack/release.
