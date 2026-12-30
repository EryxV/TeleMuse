"""Shared-memory bridge: digest inbound, constrained remember outbound.

Offline only: temp dirs, no network/credentials. Forwarded/via-bot
content must never become memory; quote must be verbatim owner words.
"""
import importlib.util
import json
import pathlib
import sys
import tempfile
import unittest

ROOT = pathlib.Path(__file__).resolve().parents[1]
OWNER = 111222333


def load(name, path):
    spec = importlib.util.spec_from_file_location(name, path)
    mod = importlib.util.module_from_spec(spec)
    sys.modules[name] = mod
    spec.loader.exec_module(mod)
    return mod


MB = load("tg_memory_bridge", ROOT / "bin/memory_bridge.py")
BC = load("tg_batch_context_mem", ROOT / "bin/batch_context.py")
ROUTER = load("tg_router_mem", ROOT / "bin/router.py")


def make_base(messages=None, turns=None):
    base = pathlib.Path(tempfile.mkdtemp(prefix="tg-mem-"))
    (base / "queue").mkdir()
    (base / "state").mkdir()
    (base / "config.json").write_text(
        json.dumps({"security": {"owner_id": OWNER}}))
    (base / "queue" / "pending.json").write_text(json.dumps(
        [{"messages": messages or []}]))
    (base / "state" / f"{OWNER}.json").write_text(json.dumps(
        {"recent_turns": turns or [], "handled_message_ids": []}))
    mem = base / "MEMORY.md"
    mem.write_text("# MEMORY.md\n\n## Preferences\n- Standing rule: send GIF\n")
    return base, mem


def owner_msg(text, mid=10, **kw):
    m = {"chat_id": OWNER, "from_id": OWNER, "message_id": mid,
         "text": text, "is_forwarded": False, "via_bot_username": ""}
    m.update(kw)
    return m


class Digest(unittest.TestCase):
    def test_digest_contains_memory_and_caps(self):
        base, mem = make_base()
        d = MB.digest(str(mem))
        self.assertIn("Standing rule", d["text"])
        self.assertFalse(d["truncated"])
        mem.write_text("x" * 20000)
        d = MB.digest(str(mem))
        self.assertTrue(d["truncated"])
        self.assertLessEqual(len(d["text"]), MB.DIGEST_CAP + 40)

    def test_batch_context_embeds_shared_memory(self):
        base, mem = make_base()
        ctx = BC.build_context(str(base), OWNER, memory_file=str(mem))
        self.assertIn("shared_memory", ctx)
        self.assertIsInstance(ctx["shared_memory"]["text"], str)
        self.assertIn("Standing rule", ctx["shared_memory"]["text"])
        self.assertEqual(BC.build_context(str(base), 999, memory_file=str(mem)), {})

    def test_standing_rule_message_wakes_worker_not_mechanical(self):
        # Memory-only rule: no mechanical trigger in code; the message
        # is normal owner chat that wakes the worker.
        self.assertIsNone(ROUTER._mechanical_command(
            "داداش رفیق قهوه", "TestBot"))
        self.assertIsNone(ROUTER._mechanical_command(
            "قهوه رو بفرست", "TestBot"))
        self.assertEqual(ROUTER._mechanical_command(
            "/ping", "TestBot"), "ping")


class Remember(unittest.TestCase):
    def payload(self, **kw):
        p = {"chat_id": OWNER, "message_id": 10,
             "quote": "هروقت گفتم قهوه، عکس قهوه بفرست",
             "note": "Coffee rule: send coffee photo on «قهوه»"}
        p.update(kw)
        return p

    def test_owner_rule_persisted_with_provenance_and_deduped(self):
        base, mem = make_base([owner_msg("هروقت گفتم قهوه، عکس قهوه بفرست")])
        rc, out = MB.remember(self.payload(), base_dir=str(base),
                              memory_file=str(mem), today="2026-12-26")
        self.assertEqual(rc, 0, out)
        text = mem.read_text()
        self.assertIn("## Learned via Telegram", text)
        self.assertIn("[2026-12-26, Telegram] Coffee rule", text)
        rc, out = MB.remember(self.payload(), base_dir=str(base),
                              memory_file=str(mem), today="2026-12-26")
        self.assertTrue(out["deduped"])
        self.assertEqual(mem.read_text().count("Coffee rule"), 1)

    def test_forwarded_via_bot_and_forged_quote_refused(self):
        for msgs in ([owner_msg("هروقت گفتم قهوه، عکس قهوه بفرست",
                                is_forwarded=True)],
                     [owner_msg("هروقت گفتم قهوه، عکس قهوه بفرست",
                                via_bot_username="xbot")],
                     [owner_msg("سلام")], []):
            base, mem = make_base(msgs)
            before = mem.read_text()
            rc, out = MB.remember(self.payload(), base_dir=str(base),
                                  memory_file=str(mem))
            self.assertEqual(rc, 2, out)
            self.assertEqual(mem.read_text(), before)

    def test_non_owner_secret_and_long_note_refused(self):
        base, mem = make_base([owner_msg("هروقت گفتم قهوه، عکس قهوه بفرست")])
        for p in (self.payload(chat_id=999),
                  self.payload(note="token: 123456:AAAAAAAAAAAAAAAAAAAAAAAAAAAAAAA"),
                  self.payload(note="x" * 301)):
            rc, _ = MB.remember(p, base_dir=str(base), memory_file=str(mem))
            self.assertEqual(rc, 2)
        self.assertNotIn("Learned via Telegram", mem.read_text())

    def test_recorded_turn_also_verifies(self):
        turns = [{"role": "user", "message_id": 10,
                  "text": "هروقت گفتم قهوه، عکس قهوه بفرست",
                  "origin": {"forwarded": False, "via_bot": ""}}]
        base, mem = make_base([], turns)
        rc, out = MB.remember(self.payload(), base_dir=str(base),
                              memory_file=str(mem), today="2026-12-26")
        self.assertEqual(rc, 0, out)


if __name__ == "__main__":
    unittest.main()
