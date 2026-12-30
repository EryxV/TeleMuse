#!/usr/bin/env python3
"""Bilingual (Persian / English) i18n and language preference store for TeleMuse.

Single source of truth for all user-facing strings across mechanical commands,
exports, refusals, and bot command menus.

Storage: <base_dir>/state/prefs.json (mode 0600, flock, O_NOFOLLOW, atomic
replace), falling back to <base_dir>/config.json["language"] when unset.
When neither is set, get_lang_state() returns None so /start prompts the owner
to choose Persian or English via single-use inline buttons.
"""
import fcntl
import json
import os
import re
import stat
import tempfile
from contextlib import contextmanager

SUPPORTED_LANGS = ("fa", "en")
DEFAULT_LANG = "fa"
MAX_PREFS_BYTES = 16 * 1024

_LANG_ALIASES = {
    "fa": "fa", "farsi": "fa", "persian": "fa", "ir": "fa",
    "فارسی": "fa", "پارس": "fa", "پارسی": "fa",
    "en": "en", "eng": "en", "english": "en", "us": "en", "gb": "en",
    "انگلیسی": "en",
}

MSG = {
    "fa": {
        "help": (
            "🤖 **دستورهای فوری** (بدون مصرف توکن)\n\n"
            "• /start — خوش‌آمدگویی و انتخاب زبان\n"
            "• /lang — تغییر زبان (`fa` / `en`)\n"
            "• /ping — تست زنده‌بودن پل و سرعت رسیدن پیام\n"
            "• /status — وضعیت صف، گفتگو و پردازشگر گرم\n"
            "• /health — گزارش کامل سلامت، واچ‌داگ و تأخیر\n"
            "• /memory — قانون‌های یادگرفته‌شده از تلگرام\n"
            "• /groups — گروه‌های نصب‌شده (فقط گفتگو)\n"
            "• /stop — توقف پاسخ در حال آماده‌سازی\n"
            "• /help — همین راهنما\n\n"
            "هر پیام معمولی را خودم جواب می‌دهم.\n"
            "🔒 دستورهای ترمینال و سرور (VPS/VM) میوز از تلگرام اجرا نمی‌شوند؛ "
            "آن‌ها را داخل **اپ میوز (چت اصلی)** انجام دهید."
        ),
        "start_configured": (
            "👋 **سلام! به TeleMuse خوش آمدی.**\n"
            "زبان فعلی: **فارسی** 🇮🇷\n"
            "برای تغییر زبان از دکمه‌های زیر یا دستور `/lang en` استفاده کن.\n"
            "برای دیدن دستورهای فوری، /help را بفرست."
        ),
        "lang_prompt": (
            "🌐 **انتخاب زبان / Choose Language**\n"
            "زبان فعلی: **فارسی** 🇮🇷\n"
            "یکی از دکمه‌های زیر را بزن یا `/lang fa` / `/lang en` بفرست:"
        ),
        "lang_set": "✅ زبان ربات روی **فارسی** 🇮🇷 تنظیم شد.\nبرای دیدن راهنما: /help",
        "lang_invalid": (
            "⚠️ زبان نامعتبر است.\n"
            "لطفاً `/lang fa` یا `/lang en` بفرست، یا از دکمه‌های زیر انتخاب کن:"
        ),
        "ping_title": "🏓 **پینگ! پل آنلاین است.**",
        "ping_lag": "• زمان رسیدن پیام: حدود {lag}",
        "ping_last_poll": "• آخرین بررسی تلگرام: {hb}",
        "ping_paused": "• ⏸ پل موقتاً متوقف است.",
        "ping_recent_fail": "• هشدار: {n} پیام در ۲۴ ساعت اخیر ناموفق بوده (جزئیات در /health).",
        "status_title": "📋 **وضعیت پل**",
        "health_title": "🩺 **سلامت پل تلگرام**",
        "queue_line": "• صف: {p} منتظر · {pr} در حال پردازش · {r} تلاش مجدد",
        "oldest_label": " (قدیمی‌ترین: {age})",
        "dl_label": "• بایگانی ناموفق: {total} مورد{extra}",
        "dl_recent": " ({n} مورد در ۲۴ ساعت اخیر)",
        "dl_old": " (مربوط به گذشته)",
        "dl_old_clean": " (همه قدیمی — خطای جدیدی نیست)",
        "warm_label": "• پردازشگر گرم: {state}",
        "on": "فعال",
        "off": "غیرفعال",
        "conv_label": "• گفتگو: {n} پیام اخیر",
        "session_label": " · نشست `{sid}`",
        "wd_label": "• آخرین بررسی واچ‌داگ: {wd}",
        "wd_never": "هنوز اجرا نشده",
        "health_loop": (
            "• حلقهٔ پیوسته (lease نه‌دقیقه‌ای) فعال است و واچ‌داگ هر ۲ دقیقه "
            "فقط برای بیدار کردن VM خوابیده اجرا می‌شود."
        ),
        "health_paused": "• ⏸ هشدار: پل با `queue/bridge.stop` متوقف است.",
        "no_metrics": "• هنوز آمار تأخیری ثبت نشده.",
        "model_label": "مدل",
        "model_reply_label": "پاسخ مدل",
        "mech_label": "دستورهای فوری",
        "stats_empty": "• {label}: هنوز داده‌ای ثبت نشده",
        "stats_head": "• {label} ({count} پیام): میانه {p50} ثانیه · صدک ۹۵: {p95} ثانیه",
        "stats_ack": "ری‌اکشن: {ack} ثانیه",
        "stats_last": "آخرین پاسخ: {last} ثانیه",
        "stop": (
            "⏹ پاسخ در حال آماده‌سازی متوقف شد.\n"
            "هر وقت خواستی ادامه بدیم، دوباره پیام بده."
        ),
        "decline_system": (
            "🔒 دستورهای مربوط به ترمینال و سرور (VPS/VM) میوز، اجرای کامند، "
            "مدیریت فایل یا پکیج، و تغییر تنظیمات پل از طریق تلگرام اجرا نمی‌شوند.\n"
            "لطفاً این کار را مستقیم از **اپ میوز (چت اصلی)** انجام یا تأیید کنید."
        ),
        "mem_missing": "🧠 هنوز حافظهٔ مشترکی پیدا نشد.",
        "mem_empty": "🧠 هنوز هیچ قانونی از تلگرام ثبت نشده.",
        "mem_header": "🧠 **قانون‌های یادگرفته‌شده از تلگرام** ({n} مورد):",
        "mem_more": "… و {n} مورد قدیمی‌تر.",
        "export_expired_toast": "این خروجی منقضی شده 📄",
        "export_expired_msg": "📄 این خروجی دیگه در دسترس نیست (منقضی شده)؛ اگه لازمش داری دوباره بگو تا بفرستم.",
        "export_caption": "📄 خروجی پاسخ قبلی",
        "unknown": "نامشخص",
        "ago": "{dur} پیش",
        "lang_toast": "زبان: فارسی 🇮🇷",
        "approval_approved": "✅ تأیید شد: {summary}\n(شناسه: `{aid}`)",
        "approval_approved_toast": "تأیید شد ✅",
        "approval_denied": "❌ رد شد: {summary}\n(شناسه: `{aid}`)",
        "approval_denied_toast": "رد شد ❌",
        "approval_expired": "⌛ مهلت این درخواست تأیید تمام شده است (`{aid}`).",
        "approval_expired_toast": "منقضی شده ⌛",
        "approval_already_decided": "ℹ️ این درخواست قبلاً تعیین تکلیف شده است (وضعیت: `{status}`).",
        "approval_not_found": "⚠️ این درخواست تأیید پیدا نشد.",
        "approval_platform_only": (
            "🔒 این اقدام پرریسک یا مربوط به مجوزهای پلتفرم میوز است و با دکمهٔ "
            "تلگرام تأیید نمی‌شود.\nلطفاً آن را مستقیم داخل **اپ میوز (چت اصلی)** "
            "تأیید یا رد کنید."
        ),
        "approval_platform_toast": "نیازمند تأیید داخل اپ میوز 🔒",
        "group_installed": (
            "✅ TeleMuse در این گروه فعال شد (حالت فقط گفتگو).\n"
            "• هر کسی روی پیام‌های من ریپلای کند یا `@{bot}` را منشن کند جواب می‌دهم.\n"
            "• دستورهای سیستمی، حافظه، فایل‌ها و دکمه‌های مالک در گروه غیرفعال‌اند.\n"
            "• نکته: اگر ربات ادمین نیست و می‌خواهید منشن بدون ریپلای هم دریافت شود، "
            "در `@BotFather` گزینهٔ `/setprivacy` را روی Disable بگذارید و ربات را دوباره اضافه کنید.\n"
            "• کنترل مالک: `/disablefor <id|@user>` · `/enablefor <id|@user>` · `/disableall` · `/uninstall`"
        ),
        "group_reenabled": (
            "✅ TeleMuse دوباره در این گروه فعال شد.\n"
            "تنظیمات قبلی مسدودسازی کاربران حفظ شده است."
        ),
        "group_already_installed": "ℹ️ TeleMuse از قبل در این گروه فعال است.\nبرای توقف موقت: `/disableall` · حذف کامل: `/uninstall`",
        "group_disabled_all": (
            "⏸ TeleMuse موقتاً در این گروه غیرفعال شد.\n"
            "تاریخچه و لیست `/disablefor` حفظ شده‌اند؛ برای فعال‌سازی دوباره `/install` بزنید."
        ),
        "group_already_disabled": "ℹ️ TeleMuse از قبل در این گروه موقتاً غیرفعال است.\nبرای فعال‌سازی دوباره: `/install`",
        "group_user_disabled": "🔇 پاسخ‌دهی به `{target}` در این گروه غیرفعال شد.",
        "group_user_already_disabled": "ℹ️ `{target}` از قبل در این گروه غیرفعال است.",
        "group_user_enabled": "🔊 پاسخ‌دهی به `{target}` در این گروه دوباره فعال شد.",
        "group_user_not_disabled": "ℹ️ `{target}` در لیست غیرفعال‌های این گروه نبود.",
        "group_target_invalid": "⚠️ شناسه یا یوزرنیم نامعتبر است.\nمثال: `/{cmd} 123456789` یا `/{cmd} @username`",
        "group_cannot_disable_owner": "⚠️ امکان غیرفعال کردن مالک ربات وجود ندارد.",
        "group_blocklist_full": "⚠️ سقف لیست غیرفعال‌های این گروه ({n} مورد) پر شده است.",
        "group_status_active": "فعال",
        "group_status_paused": "موقتاً غیرفعال",
        "group_uninstalled": "🛑 TeleMuse در این گروه غیرفعال شد و دیگر پاسخ نمی‌دهد.",
        "group_not_installed": "ℹ️ TeleMuse در این گروه فعال نیست.",
        "group_decline_system": (
            "🔒 در گروه فقط برای گفتگو فعالم؛ اجرای دستور سیستمی، مدیریت فایل، "
            "یا تغییر تنظیمات از اینجا انجام نمی‌شود."
        ),
        "groups_empty": (
            "👥 هنوز هیچ گروهی نصب نشده.\n"
            "برای فعال‌سازی حالت فقط گفتگو در یک گروه، ربات را اضافه کن و داخل گروه `/install` بزن."
        ),
        "groups_header": "👥 **گروه‌های نصب‌شده** ({n} گروه — حالت فقط گفتگو):",
        "groups_item": "• **{title}** (`{cid}` · `{ctype}` · {status}{blocked})",
        "groups_footer": "\nبرای غیرفعال‌سازی از همینجا: `/uninstall -100...`",
        "group_remote_uninstalled": "🛑 گروه `{cid}` غیرفعال و تاریخچهٔ موقت آن پاک شد.",
        "group_remote_invalid": "⚠️ شناسه گروه نامعتبر است. نمونه: `/uninstall -1001234567890`",
    },
    "en": {
        "help": (
            "🤖 **Instant Commands** (zero tokens)\n\n"
            "• /start — Welcome & language selector\n"
            "• /lang — Switch language (`fa` / `en`)\n"
            "• /ping — Bridge liveness & inbound latency\n"
            "• /status — Queue, conversation & warm worker status\n"
            "• /health — Full health, watchdog & latency report\n"
            "• /memory — Rules learned from Telegram\n"
            "• /groups — Installed chat-only groups\n"
            "• /stop — Cancel the reply in progress\n"
            "• /help — Show this help\n\n"
            "Send any regular message to chat with Muse.\n"
            "🔒 Muse VPS/VM terminal commands are never run from Telegram — "
            "run them directly in the **Muse app (main chat)**."
        ),
        "start_configured": (
            "👋 **Welcome to TeleMuse!**\n"
            "Current language: **English** 🇬🇧\n"
            "Use the buttons below or `/lang fa` to switch language anytime.\n"
            "Send /help to see instant commands."
        ),
        "lang_prompt": (
            "🌐 **Choose Language / انتخاب زبان**\n"
            "Current language: **English** 🇬🇧\n"
            "Tap a button below or send `/lang fa` / `/lang en`:"
        ),
        "lang_set": "✅ Language set to **English** 🇬🇧.\nSend /help to see commands.",
        "lang_invalid": (
            "⚠️ Invalid language.\n"
            "Please send `/lang fa` or `/lang en`, or pick one below:"
        ),
        "ping_title": "🏓 **Pong! Bridge is online.**",
        "ping_lag": "• Delivery delay: ~{lag}",
        "ping_last_poll": "• Last Telegram check: {hb}",
        "ping_paused": "• ⏸ Bridge is currently paused.",
        "ping_recent_fail": "• Warning: {n} failed message(s) in the last 24h (see /health).",
        "status_title": "📋 **Bridge Status**",
        "health_title": "🩺 **Telegram Bridge Health**",
        "queue_line": "• Queue: {p} pending · {pr} processing · {r} retry",
        "oldest_label": " (oldest: {age})",
        "dl_label": "• Failed archive: {total}{extra}",
        "dl_recent": " ({n} in the last 24h)",
        "dl_old": " (older)",
        "dl_old_clean": " (all older — no new errors)",
        "warm_label": "• Warm worker: {state}",
        "on": "active",
        "off": "off",
        "conv_label": "• Conversation: {n} recent message(s)",
        "session_label": " · session `{sid}`",
        "wd_label": "• Last watchdog check: {wd}",
        "wd_never": "never run yet",
        "health_loop": (
            "• Continuous 9-minute lease loop is active; the 2-minute watchdog "
            "only wakes a sleeping VM."
        ),
        "health_paused": "• ⏸ Warning: bridge is paused via `queue/bridge.stop`.",
        "no_metrics": "• No latency samples recorded yet.",
        "model_label": "Model",
        "model_reply_label": "Model replies",
        "mech_label": "Instant commands",
        "stats_empty": "• {label}: no data yet",
        "stats_head": "• {label} ({count} msg): median {p50}s · p95 {p95}s",
        "stats_ack": "reaction: {ack}s",
        "stats_last": "last: {last}s",
        "stop": (
            "⏹ In-flight reply cancelled.\n"
            "Send a message whenever you want to continue."
        ),
        "decline_system": (
            "🔒 Muse VPS/VM terminal commands, shell execution, file/package "
            "management, and bridge config changes are never performed via Telegram.\n"
            "Please run or confirm this directly in the **Muse app (main chat)**."
        ),
        "mem_missing": "🧠 No shared memory file found yet.",
        "mem_empty": "🧠 No rules have been learned from Telegram yet.",
        "mem_header": "🧠 **Rules learned from Telegram** ({n}):",
        "mem_more": "… and {n} older entries.",
        "export_expired_toast": "This export has expired 📄",
        "export_expired_msg": "📄 This export is no longer available (expired). Ask again if you need a fresh copy.",
        "export_caption": "📄 Exported previous reply",
        "unknown": "unknown",
        "ago": "{dur} ago",
        "lang_toast": "Language: English 🇬🇧",
        "approval_approved": "✅ Approved: {summary}\n(ID: `{aid}`)",
        "approval_approved_toast": "Approved ✅",
        "approval_denied": "❌ Denied: {summary}\n(ID: `{aid}`)",
        "approval_denied_toast": "Denied ❌",
        "approval_expired": "⌛ This approval request has expired (`{aid}`).",
        "approval_expired_toast": "Expired ⌛",
        "approval_already_decided": "ℹ️ This request has already been decided (status: `{status}`).",
        "approval_not_found": "⚠️ Approval request not found.",
        "approval_platform_only": (
            "🔒 This is a high-risk or Muse-platform action and cannot be "
            "approved from Telegram.\nPlease approve or deny it directly inside "
            "the **Muse app (main chat)**."
        ),
        "approval_platform_toast": "Approve inside Muse app 🔒",
        "group_installed": (
            "✅ TeleMuse is now active in this group (chat-only mode).\n"
            "• Anyone can reply to my messages or mention `@{bot}` to chat with me.\n"
            "• System commands, owner memory, files, and owner buttons stay disabled in groups.\n"
            "• Note: if the bot is not an admin and you want plain `@mention` triggers to work, "
            "disable Privacy Mode in `@BotFather` (`/setprivacy` → Disable) and re-add the bot.\n"
            "• Owner controls: `/disablefor <id|@user>` · `/enablefor <id|@user>` · `/disableall` · `/uninstall`"
        ),
        "group_reenabled": (
            "✅ TeleMuse is active again in this group.\n"
            "Previous per-user mute settings were preserved."
        ),
        "group_already_installed": "ℹ️ TeleMuse is already active in this group.\nPause: `/disableall` · Remove: `/uninstall`",
        "group_disabled_all": (
            "⏸ TeleMuse is temporarily paused in this group.\n"
            "History and `/disablefor` list were kept — run `/install` anytime to re-enable."
        ),
        "group_already_disabled": "ℹ️ TeleMuse is already paused in this group.\nSend `/install` to re-enable.",
        "group_user_disabled": "🔇 Replies to `{target}` are now disabled in this group.",
        "group_user_already_disabled": "ℹ️ `{target}` is already disabled in this group.",
        "group_user_enabled": "🔊 Replies to `{target}` are now enabled again in this group.",
        "group_user_not_disabled": "ℹ️ `{target}` was not in this group's disabled list.",
        "group_target_invalid": "⚠️ Invalid user ID or username.\nExample: `/{cmd} 123456789` or `/{cmd} @username`",
        "group_cannot_disable_owner": "⚠️ The bot owner cannot be disabled.",
        "group_blocklist_full": "⚠️ This group's disabled list is full ({n} entries).",
        "group_status_active": "active",
        "group_status_paused": "paused",
        "group_uninstalled": "🛑 TeleMuse has been disabled in this group.",
        "group_not_installed": "ℹ️ TeleMuse is not active in this group.",
        "group_decline_system": (
            "🔒 I am in chat-only mode in groups; system commands, file access, "
            "and config changes are disabled here."
        ),
        "groups_empty": (
            "👥 No groups are installed yet.\n"
            "Add the bot to a group and send `/install` inside that group to enable chat-only mode."
        ),
        "groups_header": "👥 **Installed Groups** ({n} — chat-only mode):",
        "groups_item": "• **{title}** (`{cid}` · `{ctype}` · {status}{blocked})",
        "groups_footer": "\nTo disable remotely: `/uninstall -100...`",
        "group_remote_uninstalled": "🛑 Group `{cid}` has been disabled and its local context purged.",
        "group_remote_invalid": "⚠️ Invalid group ID. Example: `/uninstall -1001234567890`",
    },
}

# Bilingual first-time /start greeting shown before the owner chooses a language.
START_UNSET_TEXT = (
    "👋 **Welcome to TeleMuse / به TeleMuse خوش آمدی!**\n\n"
    "Please choose your preferred language:\n"
    "لطفاً زبان مورد نظرت را انتخاب کن:"
)

COMMANDS_MENU = {
    "fa": [
        {"command": "start", "description": "شروع و انتخاب زبان"},
        {"command": "lang", "description": "تغییر زبان (فارسی / English)"},
        {"command": "ping", "description": "تست زنده‌بودن و سرعت پل"},
        {"command": "status", "description": "وضعیت صف و گفتگو"},
        {"command": "health", "description": "سلامت پل و واچ‌داگ"},
        {"command": "memory", "description": "قانون‌های یادگرفته‌شده"},
        {"command": "groups", "description": "گروه‌های نصب‌شده"},
        {"command": "stop", "description": "توقف پاسخ جاری"},
        {"command": "help", "description": "راهنمای دستورها"},
    ],
    "en": [
        {"command": "start", "description": "Welcome & choose language"},
        {"command": "lang", "description": "Switch language (English / فارسی)"},
        {"command": "ping", "description": "Check bridge liveness & speed"},
        {"command": "status", "description": "Queue & conversation status"},
        {"command": "health", "description": "Bridge health & watchdog"},
        {"command": "memory", "description": "Learned Telegram rules"},
        {"command": "groups", "description": "Installed chat-only groups"},
        {"command": "stop", "description": "Cancel current reply"},
        {"command": "help", "description": "Show command help"},
    ],
}


def normalize_lang(raw):
    if not isinstance(raw, str):
        return None
    return _LANG_ALIASES.get(raw.strip().lower())


def parse_lang_arg(raw):
    """Parse a user-supplied /lang argument into 'fa', 'en', or None."""
    return normalize_lang(raw)


def _prefs_path(base_dir):
    return os.path.join(base_dir, "state", "prefs.json")


def _read_json_nofollow(path, max_bytes=MAX_PREFS_BYTES):
    flags = (os.O_RDONLY
             | getattr(os, "O_NOFOLLOW", 0)
             | getattr(os, "O_NONBLOCK", 0))
    try:
        fd = os.open(path, flags)
    except OSError:
        return None
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode) or st.st_size > max_bytes:
            return None
        data = b""
        while len(data) <= max_bytes:
            chunk = os.read(fd, 4096)
            if not chunk:
                break
            data += chunk
        if len(data) > max_bytes:
            return None
        obj = json.loads(data.decode("utf-8"))
        return obj if isinstance(obj, dict) else None
    except (OSError, ValueError):
        return None
    finally:
        os.close(fd)


@contextmanager
def _prefs_lock(lock_path):
    parent = os.path.dirname(os.path.abspath(lock_path)) or "."
    os.makedirs(parent, exist_ok=True)
    flags = os.O_CREAT | os.O_RDWR | getattr(os, "O_NOFOLLOW", 0)
    fd = os.open(lock_path, flags, 0o600)
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode):
            raise OSError("prefs lock is not a regular file")
        fcntl.flock(fd, fcntl.LOCK_EX)
        try:
            yield
        finally:
            fcntl.flock(fd, fcntl.LOCK_UN)
    finally:
        os.close(fd)


def get_lang_state(base_dir):
    """Return 'fa', 'en', or None (unset) from prefs.json then config.json."""
    prefs = _read_json_nofollow(_prefs_path(base_dir))
    if prefs is not None:
        lang = normalize_lang(prefs.get("language"))
        if lang:
            return lang
    cfg = _read_json_nofollow(os.path.join(base_dir, "config.json"))
    if cfg is not None:
        lang = normalize_lang(cfg.get("language"))
        if lang:
            return lang
    return None


def get_lang(base_dir):
    """Return effective language ('fa' or 'en'), defaulting to DEFAULT_LANG."""
    return get_lang_state(base_dir) or DEFAULT_LANG


def set_lang(base_dir, lang):
    """Persist language preference atomically (mode 0600, flock, O_NOFOLLOW)."""
    chosen = normalize_lang(lang)
    if chosen not in SUPPORTED_LANGS:
        raise ValueError(f"unsupported language: {lang!r}")
    path = _prefs_path(base_dir)
    if os.path.islink(path):
        raise OSError("prefs file symlink refused")
    parent = os.path.dirname(os.path.abspath(path))
    os.makedirs(parent, exist_ok=True)
    with _prefs_lock(path + ".lock"):
        data = _read_json_nofollow(path) or {}
        if os.path.islink(path):
            raise OSError("prefs file symlink refused")
        data["language"] = chosen
        fd, tmp = tempfile.mkstemp(dir=parent, prefix=".prefs-", suffix=".json")
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as fh:
                json.dump(data, fh, ensure_ascii=False, indent=2)
                fh.flush()
                os.fsync(fh.fileno())
            os.chmod(tmp, 0o600)
            os.replace(tmp, path)
        except BaseException:
            try:
                os.unlink(tmp)
            except OSError:
                pass
            raise
    return chosen


def t(key, lang=DEFAULT_LANG, **kwargs):
    lk = lang if lang in MSG else DEFAULT_LANG
    tmpl = MSG[lk][key]
    return tmpl.format(**kwargs) if kwargs else tmpl


def fmt_duration(secs, lang=DEFAULT_LANG):
    s = max(0, int(round(secs)))
    if lang == "en":
        if s < 60:
            return f"{s}s"
        m, rem = divmod(s, 60)
        if m < 60:
            return f"{m}m {rem}s" if rem and m < 5 else f"{m}m"
        h, m_rem = divmod(m, 60)
        return f"{h}h {m_rem}m" if m_rem else f"{h}h"
    if s < 60:
        return f"{s} ثانیه"
    m, rem = divmod(s, 60)
    if m < 60:
        return f"{m} دقیقه و {rem} ثانیه" if rem and m < 5 else f"{m} دقیقه"
    h, m_rem = divmod(m, 60)
    return f"{h} ساعت و {m_rem} دقیقه" if m_rem else f"{h} ساعت"


def fmt_lag(secs, lang=DEFAULT_LANG):
    val = max(0, round(secs, 1))
    return f"{val}s" if lang == "en" else f"{val} ثانیه"


def lang_buttons(current=None):
    """Inline keyboard rows for Persian / English selection (strict text+action)."""
    fa_lbl = "🇮🇷 فارسی ✓" if current == "fa" else "🇮🇷 فارسی"
    en_lbl = "🇬🇧 English ✓" if current == "en" else "🇬🇧 English"
    return [[{"text": fa_lbl, "action": "lang:fa"},
             {"text": en_lbl, "action": "lang:en"}]]


def bot_commands(lang=DEFAULT_LANG):
    return list(COMMANDS_MENU[lang if lang in COMMANDS_MENU else DEFAULT_LANG])


def extract_lang_arg(text):
    """Extract optional argument from '/lang <arg>' safely."""
    m = re.fullmatch(
        r"/lang(?:@[A-Za-z0-9_]+)?(?:\s+([A-Za-z\u0600-\u06FF_-]{1,16}))?",
        (text or "").strip(),
    )
    return m.group(1) if m and m.group(1) else None
