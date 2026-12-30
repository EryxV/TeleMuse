#!/usr/bin/env python3
"""Offline tests: secure inline buttons + full markdown. No network."""
import importlib.util
import json
import subprocess
import tempfile
import time
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
OWNER = 111222333


def load(name, path):
    spec = importlib.util.spec_from_file_location(name, path)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


class Markdown(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.h = load("tg_md", ROOT / "custom-connectors/custom.telegram-bot/bin/telegram_bot.py")

    def md(self, s):
        return self.h.markdown_to_telegram_html(s)

    def test_all_constructs(self):
        out = self.md("**b** *i* _i2_ ++u++ ~~s~~ ||spoiler|| `code`")
        for frag in ("<b>b</b>", "<i>i</i>", "<i>i2</i>", "<u>u</u>",
                     "<s>s</s>", "<tg-spoiler>spoiler</tg-spoiler>",
                     "<code>code</code>"):
            self.assertIn(frag, out)

    def test_pre_link_quote_heading(self):
        out = self.md("# T\n```py\nx<1\n```\n[site](https://example.com)\n> quoted")
        self.assertIn("<b>T</b>", out)
        self.assertIn('<pre><code class="language-py">x&lt;1\n</code></pre>', out)
        self.assertIn('<a href="https://example.com">site</a>', out)
        self.assertIn("<blockquote>quoted</blockquote>", out)

    def test_escaping_and_bad_link(self):
        out = self.md("<script>alert(1)</script> [x](javascript:evil)")
        self.assertNotIn("<script>", out)
        self.assertNotIn('href="javascript:', out)


class Buttons(unittest.TestCase):
    def setUp(self):
        self.td = tempfile.TemporaryDirectory()
        self.h = load("tg_btn", ROOT / "custom-connectors/custom.telegram-bot/bin/telegram_bot.py")
        self.h.CALLBACK_REGISTRY = str(Path(self.td.name) / "cb.json")

    def tearDown(self):
        self.td.cleanup()

    def test_keyboard_tokens_registered(self):
        markup, tokens = self.h.build_inline_keyboard(
            OWNER, [[{"text": "بله", "action": "yes"}, {"text": "نه", "action": "no"}]])
        btns = markup["inline_keyboard"][0]
        self.assertTrue(all(b["callback_data"].startswith("cb1:") for b in btns))
        self.assertEqual(len(tokens), 2)

    def test_oversized_and_url_buttons_rejected(self):
        with self.assertRaises(SystemExit):
            self.h.validate_buttons([[{"text": "x", "action": "a"}] * 5])
        with self.assertRaises(SystemExit):
            self.h.validate_buttons([[{"text": "x", "url": "https://evil"}]])
        with self.assertRaises(SystemExit):
            self.h.validate_buttons([[{"text": "x" * 65, "action": "a"}]])
        with self.assertRaises(SystemExit):
            self.h.validate_buttons([[{"text": "x", "action": "bad action!"}]])


class CallbackRouter(unittest.TestCase):
    def setUp(self):
        self.td = tempfile.TemporaryDirectory()
        base = Path(self.td.name)
        (base / "queue").mkdir()
        self.cfg = base / "config.json"
        self.cfg.write_text(json.dumps({"security": {"owner_id": OWNER}}))
        self.reg = base / "queue" / "callback-registry.json"
        now = int(time.time())
        self.reg.write_text(json.dumps({"entries": {
            "validtoken123456": {"action": "yes", "chat_id": OWNER,
                                 "message_id": 7, "expires_at": now + 600,
                                 "used_at": None},
            "expiredtoken1234": {"action": "yes", "chat_id": OWNER,
                                 "message_id": 7, "expires_at": now - 5,
                                 "used_at": None},
        }}))

    def tearDown(self):
        self.td.cleanup()

    def route(self, msgs):
        r = subprocess.run(
            ["python3", str(ROOT / "bin/router.py"), "--bot-id", "TestBot",
             "--base-dir", self.td.name, "--config", str(self.cfg),
             "--allowlist", f"[{OWNER}]"],
            input=json.dumps(msgs), capture_output=True, text=True)
        self.assertEqual(r.returncode, 0, r.stderr)
        return json.loads(r.stdout)

    def cb(self, data, **kw):
        m = {"chat_id": OWNER, "chat_type": "private", "from_id": OWNER,
             "message_id": 7, "callback_id": "q1", "callback_data": data,
             "media_kind": "callback", "message_thread_id": None}
        m.update(kw)
        return m

    def test_valid_callback_wakes_once(self):
        out = self.route([self.cb("cb1:validtoken123456")])
        self.assertEqual(len(out["wake"]), 1)
        self.assertEqual(out["wake"][0]["callback_action"], "yes")
        # Router validates only; hook consumes after durable enqueue.
        reg = json.loads(self.reg.read_text())
        reg["entries"]["validtoken123456"]["used_at"] = int(time.time())
        self.reg.write_text(json.dumps(reg))
        out2 = self.route([self.cb("cb1:validtoken123456")])  # duplicate
        self.assertEqual(out2["wake"], [])

    def test_forged_expired_stranger_group_dropped(self):
        for m in (self.cb("cb1:forgedtoken12345"),
                  self.cb("cb1:expiredtoken1234"),
                  self.cb("cb1:validtoken123456", chat_id=999, from_id=999),
                  self.cb("cb1:validtoken123456", chat_id=-100, chat_type="supergroup"),
                  self.cb("approve:123")):
            self.assertEqual(self.route([m])["wake"], [])


if __name__ == "__main__":
    unittest.main()
