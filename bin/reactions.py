#!/usr/bin/env python3
"""Contextual Telegram reactions for the DM-only bridge.

the owner: not only 👀 — react with a varied emoji matching the message.
Chosen instantly at ack time with zero-token heuristics (Persian +
English keywords, emoji already in the message, media kind, mechanical
command, callback action). Only Bot API ReactionTypeEmoji values are
ever returned; anything unmapped falls back to 👍/👀. The worker may
refine the reaction later via reply.py --reaction (validated here).
"""
import re

# Bot API ReactionTypeEmoji (73 values, verified 2026-12-26).
ALLOWED_REACTIONS = frozenset([
    "❤", "👍", "👎", "🔥", "🥰", "👏", "😁", "🤔", "🤯", "😱",
    "🤬", "😢", "🎉", "🤩", "🤮", "💩", "🙏", "👌", "🕊", "🤡",
    "🥱", "🥴", "😍", "🐳", "❤‍🔥", "🌚", "🌭", "💯", "🤣", "⚡",
    "🍌", "🏆", "💔", "🤨", "😐", "🍓", "🍾", "💋", "🖕", "😈",
    "😴", "😭", "🤓", "👻", "👨‍💻", "👀", "🎃", "🙈", "😇", "😨",
    "🤝", "✍", "🤗", "🫡", "🎅", "🎄", "☃", "💅", "🤪", "🗿",
    "🆒", "💘", "🙉", "🦄", "😘", "💊", "🙊", "😎", "👾", "🤷‍♂",
    "🤷", "🤷‍♀", "😡",
])

# Emoji the owner may send that map onto an allowed reaction.
_EMOJI_ALIASES = {
    "❤️": "❤", "💖": "❤", "💕": "❤", "😂": "🤣", "😆": "🤣",
    "😀": "😁", "😄": "😁", "🙂": "😁", "😊": "🥰", "☺️": "🥰",
    "👋": "🤗", "✍️": "✍", "🕊️": "🕊", "☃️": "☃", "🤷‍♂️": "🤷‍♂",
    "🤷‍♀️": "🤷‍♀", "💻": "👨‍💻", "📚": "🤓", "📖": "🤓",
    "🎓": "🤓", "📸": "🤩", "📷": "🤩", "🎧": "🔥", "🎵": "🔥",
    "🎶": "🔥", "📄": "✍", "📎": "✍", "🫂": "🤗", "🥳": "🎉",
    "✅": "👌", "✔️": "👌", "⭐": "🤩", "🌟": "🤩", "💪": "🔥",
    "🚀": "⚡", "⚽": "🏆", "🏀": "🏆", "🎮": "👾", "👻": "👻",
    "😴": "😴", "🥱": "🥱", "🤒": "💊", "🤕": "💊", "😷": "💊",
}

# (reaction, keywords) — first match wins, strongest feelings first.
_RULES = [
    ("😡", ["عصبانی", "حرصم", "گند زدی", "مزخرف", "خراب شد", "angry", "furious"]),
    ("😭", ["گریه", "اشکم", "دلم گرفته", "crying", "devastated"]),
    ("😢", ["ناراحتم", "غمگین", "حالم بده", "افسرده", "دلم تنگ", "sad", "depressed", "miss you"]),
    ("😱", ["ترسیدم", "وحشتناک", "شوک", "وااای", "scared", "terrifying", "oh no"]),
    ("🤯", ["باورم نمیشه", "ذهنم ترکید", "mind blown", "unbelievable", "wow wow"]),
    ("💊", ["مریضم", "سرم درد", "تب دارم", "مریض شدم", "sick", "headache", "fever"]),
    ("😴", ["خوابم میاد", "خستم", "خسته‌ام", "خوابم گرفت", "sleepy", "tired", "exhausted"]),
    ("❤", ["مرسی", "ممنون", "تشکر", "دمت گرم", "قربونت", "دوستت دارم", "عاشقتم",
            "thanks", "thank you", "love you", "appreciate"]),
    ("🤣", ["خنده", "ترکیدم", "باحال بود", "جوک", "lol", "haha", "funny", "lmao", "😂"]),
    ("🎉", ["تولدم", "تولدت", "مبارک", "قبول شدم", "برنده شدم", "تموم شد بالاخره",
            "birthday", "congrats", "i won", "passed the exam"]),
    ("🏆", ["قهرمان", "اول شدم", "رکورد", "champion", "first place", "record"]),
    ("🔥", ["خفن", "عالیه", "فوق‌العاده", "بی‌نظیر", "شاهکار", "awesome", "amazing", "fire"]),
    ("👏", ["آفرین", "احسنت", "دست مریزاد", "well done", "bravo", "good job"]),
    ("🤗", ["سلام", "درود", "صبح بخیر", "شب بخیر", "hello", "hi", "hey", "good morning"]),
    ("🤓", ["امتحان", "زیست", "درس", "مشق", "کنکور", "مدرسه", "نمونه سوال",
            "exam", "study", "homework", "biology", "school"]),
    ("👨‍💻", ["کد", "برنامه‌نویسی", "باگ", "پایتون", "سرور", "code", "bug", "python",
              "programming", "deploy", "github"]),
    ("🤔", ["چرا", "چطور", "چجوری", "یعنی چی", "نظرت چیه", "کدوم بهتره",
            "why", "how", "what do you think", "which is better"]),
    ("⚡", ["فوری", "سریع", "زود باش", "عجله", "urgent", "quickly", "asap", "hurry"]),
    ("🫡", ["انجام بده", "درستش کن", "بفرست", "بساز", "حذفش کن", "پیاده کن",
            "do it", "fix it", "send it", "make it", "delete it"]),
    ("👌", ["اوکی", "باشه", "حله", "قبوله", "ok", "okay", "fine", "got it", "sounds good"]),
]

_MEDIA_REACTIONS = {
    "photo": "🤩",
    "animation": "🔥",
    "video": "🤩",
    "video_note": "🤗",
    "voice": "✍",
    "audio": "🔥",
    "document": "✍",
    "location": "👀",
    "venue": "👀",
    "contact": "🤝",
    "poll": "🤔",
    "story": "🤩",
}

_MECHANICAL_REACTIONS = {
    "ping": "⚡", "help": "🤓", "health": "💯",
    "status": "👀", "memory": "🤓", "groups": "👀", "stop": "🫡",
    "start": "🤗", "lang": "👌",
    "approve": "👌", "deny": "🫡",
    "install": "👌", "uninstall": "🫡",
    "disablefor": "🫡", "enablefor": "👌", "disableall": "🫡",
    "decline_system": "🫡",
    "export_md": "✍", "export_file": "✍",
}


def _normalize(text):
    t = str(text or "").lower()
    t = t.replace("ي", "ی").replace("ك", "ک").replace("‌", " ")
    return re.sub(r"\s+", " ", t).strip()


def _emoji_from_text(text):
    """Mirror an allowed (or aliased) emoji already in the message."""
    for emoji, mapped in sorted(_EMOJI_ALIASES.items(),
                                key=lambda kv: -len(kv[0])):
        if emoji in text:
            return mapped
    for emoji in sorted(ALLOWED_REACTIONS, key=len, reverse=True):
        if emoji in text:
            return emoji
    return None


def _keyword_matches(norm_kw, norm_text):
    """Match keywords without false substring hits (e.g. کد/کدوم, درس/درست, ok/book)."""
    if not norm_kw or norm_kw not in norm_text:
        return False
    # ASCII keywords require strict alphanumeric word boundaries.
    if norm_kw.isascii():
        return re.search(rf"(?<![a-z0-9]){re.escape(norm_kw)}(?![a-z0-9])",
                         norm_text) is not None
    # Short Persian words prone to collisions inside unrelated words.
    if norm_kw == "کد":
        return re.search(r"(?<![\u0600-\u06FF\w])کد(?:م|ت|ش|ها|های|نویسی)?(?![\u0600-\u06FF\w])",
                         norm_text) is not None
    if norm_kw == "درس":
        return re.search(r"(?<![\u0600-\u06FF\w])درس(?:م|ها|های|ی)?(?![\u0600-\u06FF\w])",
                         norm_text) is not None
    # Multi-word phrases or unambiguous words match directly (supports suffixes like تولدم -> تولدمه).
    if " " in norm_kw or len(norm_kw) >= 4:
        return True
    return re.search(rf"(?<![\u0600-\u06FF\w]){re.escape(norm_kw)}", norm_text) is not None


def choose_reaction(msg):
    """Pick an allowed reaction for one inbound message dict.

    msg keys used: text/caption/album_caption, media_kind,
    sticker_emoji, mechanical_command, callback_action, dice.
    Always returns a member of ALLOWED_REACTIONS.
    """
    if not isinstance(msg, dict):
        return "👀"
    mech = msg.get("mechanical_command")
    if mech in _MECHANICAL_REACTIONS:
        return _MECHANICAL_REACTIONS[mech]
    action = str(msg.get("callback_action") or "").lower()
    if action:
        if action.startswith(("export_md", "export_file", "doc_translate")):
            return "✍"
        if "summary" in action or "summarize" in action:
            return "🤓"
        return "👌"
    kind = str(msg.get("media_kind") or "text").lower()
    if kind == "sticker":
        sticker_emoji = str(msg.get("sticker_emoji") or "")
        mirrored = _emoji_from_text(sticker_emoji)
        return mirrored or "😁"
    dice = msg.get("dice")
    if isinstance(dice, dict) and dice:
        return "🏆" if dice.get("value") == 6 else "🤔"
    raw = " ".join(str(msg.get(k) or "") for k in
                   ("text", "caption", "album_caption"))
    mirrored = _emoji_from_text(raw)
    if mirrored:
        return mirrored
    text = _normalize(raw)
    if text:
        for reaction, keywords in _RULES:
            for kw in keywords:
                if _keyword_matches(_normalize(kw), text):
                    return reaction
        if "?" in text or "؟" in text:
            return "🤔"
    if kind in _MEDIA_REACTIONS:
        return _MEDIA_REACTIONS[kind]
    if kind not in ("text", ""):
        return "👀"
    return "👍" if text else "👀"


def valid_reaction(emoji):
    """Normalize a worker-chosen reaction; None if not allowed."""
    e = str(emoji or "").strip()
    e = _EMOJI_ALIASES.get(e, e)
    return e if e in ALLOWED_REACTIONS else None
