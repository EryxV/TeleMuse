"""Contextual reactions: mapping, allowed set, album, reply refine."""
import importlib.util
import json
import pathlib
import sys
import tempfile
import unittest
from unittest import mock

ROOT = pathlib.Path(__file__).resolve().parent.parent
OWNER = 111222333


def load(name, path):
    spec = importlib.util.spec_from_file_location(name, path)
    mod = importlib.util.module_from_spec(spec)
    sys.modules[name] = mod
    spec.loader.exec_module(mod)
    return mod


REACTIONS = load("tg_reactions", ROOT / "bin/reactions.py")
STATUS = load("tg_status_reactions", ROOT / "bin/status.py")
REPLY = load("tg_reply_reactions", ROOT / "bin/reply.py")


def make_base():
    tmp = tempfile.mkdtemp()
    base = pathlib.Path(tmp)
    (base / "queue").mkdir()
    (base / "state").mkdir()
    cfg = {"bot_username": "TestBot",
           "security": {"dm_only": True, "owner_id": OWNER}}
    (base / "config.json").write_text(json.dumps(cfg))
    return base


class Mapping(unittest.TestCase):
    def check(self, msg, expected):
        got = REACTIONS.choose_reaction(msg)
        self.assertEqual(got, expected, msg)
        self.assertIn(got, REACTIONS.ALLOWED_REACTIONS)

    def test_persian_keywords(self):
        self.check({"text": "سلام دوست من"}, "🤗")
        self.check({"text": "مرسی دمت گرم"}, "❤")
        self.check({"text": "ترکیدم از خنده"}, "🤣")
        self.check({"text": "خیلی ناراحتم امروز"}, "😢")
        self.check({"text": "فردا امتحان زیست دارم"}, "🤓")
        self.check({"text": "این کد باگ داره"}, "👨‍💻")
        self.check({"text": "چرا اینطوری شد؟"}, "🤔")
        self.check({"text": "تولدم مبارک شد"}, "🎉")
        self.check({"text": "انجام بده لطفا"}, "🫡")
        self.check({"text": "خوابم میاد"}, "😴")
        self.check({"text": "مریضم سرم درد میکنه"}, "💊")
        self.check({"text": "خفن بود"}, "🔥")
        self.check({"text": "اوکی حله"}, "👌")
        self.check({"text": "یه چیزی بگم"}, "👍")

    def test_english_and_emoji_mirror(self):
        self.check({"text": "thank you so much"}, "❤")
        self.check({"text": "lol that was funny"}, "🤣")
        self.check({"text": "😂😂😂"}, "🤣")
        self.check({"text": "عاشقشم ❤️"}, "❤")
        self.check({"text": "📚 درس"}, "🤓")

    def test_media_kinds(self):
        self.check({"media_kind": "photo"}, "🤩")
        self.check({"media_kind": "animation"}, "🔥")
        self.check({"media_kind": "document"}, "✍")
        self.check({"media_kind": "voice"}, "✍")
        self.check({"media_kind": "audio"}, "🔥")
        self.check({"media_kind": "video_note"}, "🤗")
        self.check({"media_kind": "sticker", "sticker_emoji": "😂"}, "🤣")
        self.check({"media_kind": "sticker", "sticker_emoji": "🦄"}, "🦄")
        self.check({"media_kind": "sticker"}, "😁")
        self.check({"media_kind": "photo", "caption": "مرسی"}, "❤")
        self.check({"dice": {"emoji": "🎲", "value": 6}}, "🏆")

    def test_mechanical_and_callback(self):
        self.check({"mechanical_command": "ping"}, "⚡")
        self.check({"mechanical_command": "health"}, "💯")
        self.check({"mechanical_command": "stop"}, "🫡")
        self.check({"callback_action": "doc_translate:5"}, "✍")
        self.check({"callback_action": "doc_summary_more:5"}, "🤓")
        self.check({"callback_action": "yes"}, "👌")

    def test_allowed_set_is_bot_api_73(self):
        self.assertEqual(len(REACTIONS.ALLOWED_REACTIONS), 73)
        for banned in ("📸", "📚", "💻", "🎧", "📄", "👋", "🫂", "😂"):
            self.assertNotIn(banned, REACTIONS.ALLOWED_REACTIONS)
        self.assertEqual(REACTIONS.valid_reaction("📸"), "🤩")
        self.assertIsNone(REACTIONS.valid_reaction("🦖"))
        self.assertEqual(REACTIONS.valid_reaction("❤️"), "❤")
        self.assertEqual(REACTIONS.valid_reaction("🔥"), "🔥")

    def test_helper_allowed_set_matches(self):
        src = (ROOT / "custom-connectors/custom.telegram-bot/bin/"
               "telegram_bot.py").read_text()
        self.assertIn("ALLOWED_REACTIONS", src)
        self.assertIn("reaction emoji not in Bot API allowed set", src)


class AckIntegration(unittest.TestCase):
    def test_ack_reacts_contextually_not_only_eyes(self):
        base = make_base()
        calls = []
        STATUS.do_ack(str(base), OWNER, 42,
                      msg={"text": "مرسی دمت گرم"},
                      runner=lambda argv: calls.append(list(argv))
                      or {"ok": True})
        react = [c for c in calls if c[0] == "react"][0]
        self.assertIn("❤", react)
        self.assertNotIn("send-message", [c[0] for c in calls])

    def test_album_single_reaction_with_caption(self):
        base = make_base()
        batch = {"batch_id": "b1", "chat_id": OWNER, "status": "PROCESSING",
                 "messages": [
                     {"message_id": 1, "media_group_id": "g",
                      "is_album": True, "media_kind": "photo"},
                     {"message_id": 2, "media_group_id": "g",
                      "is_album": True, "media_kind": "photo",
                      "album_caption": "تولدمه"}],
                 "callbacks": []}
        (base / "queue/pending.json").write_text(json.dumps([batch]))
        calls = []
        orig_ack, orig_popen = STATUS.do_ack, STATUS.subprocess.Popen
        STATUS.do_ack = lambda b, c, mid, cb=None, **kw: calls.append(
            (mid, kw.get("msg")))
        STATUS.subprocess.Popen = lambda *a, **kw: mock.Mock()
        try:
            n = STATUS.do_spawn(str(base), OWNER, ["b1"])
        finally:
            STATUS.do_ack, STATUS.subprocess.Popen = orig_ack, orig_popen
        self.assertEqual(n, 1)
        self.assertEqual(calls[0][0], 2)
        self.assertEqual(REACTIONS.choose_reaction(calls[0][1]), "🎉")


class ReplyRefine(unittest.TestCase):
    def _args(self, base, **kw):
        import argparse
        defaults = dict(chat_id=OWNER, message_id=42, batch_ids="",
                        text="جواب", user_text="سلام", messages_json=None,
                        messages_json_stdin=False, origin_message_id=None,
                        lease_epochs=None, buttons_json=None,
                        callback_id=None, callback_message_id=None,
                        tg_date=None, landed_at=None, woken_at=None,
                        rich=False, quote=False, export_buttons=False,
                        media_kind=None, reaction=None)
        defaults.update(kw)
        return argparse.Namespace(**defaults)

    def test_reply_reaction_refine_piggybacks(self):
        base = make_base()
        calls = []

        def runner(argv, timeout=120):
            calls.append(list(argv))
            return 0, {"ok": True, "result": {"message_id": 99}}, ""

        rc, out = REPLY.do_reply(self._args(base, reaction="🔥"),
                                 base_dir=str(base), runner=runner)
        self.assertEqual(rc, 0)
        react = [c for c in calls if "react" in c]
        self.assertEqual(len(react), 1)
        self.assertIn("🔥", react[0])
        self.assertIn("42", react[0])

    def test_reply_reaction_invalid_ignored(self):
        base = make_base()
        calls = []

        def runner(argv, timeout=120):
            calls.append(list(argv))
            return 0, {"ok": True, "result": {"message_id": 99}}, ""

        rc, out = REPLY.do_reply(self._args(base, reaction="🦖"),
                                 base_dir=str(base), runner=runner)
        self.assertEqual(rc, 0)
        self.assertEqual([c for c in calls if "react" in c], [])
        self.assertIn("reaction_ignored", out)


if __name__ == "__main__":
    unittest.main()
