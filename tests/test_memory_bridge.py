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


class SecurityPolicyLayer(unittest.TestCase):
    def test_install_policy_creates_0600_and_is_idempotent(self):
        import os, shutil
        td = pathlib.Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, td, True)
        mem = td / "MEMORY.md"
        rc, out = MB.install_policy(str(mem))
        self.assertEqual(rc, 0, out)
        self.assertTrue(out["installed"])
        self.assertEqual(oct(os.stat(mem).st_mode & 0o777), "0o600")
        text = mem.read_text(encoding="utf-8")
        self.assertIn(MB.POLICY_SECTION, text)
        self.assertIn("Muse app", text)
        # Re-running is idempotent and never duplicates.
        rc2, out2 = MB.install_policy(str(mem))
        self.assertEqual(rc2, 0, out2)
        self.assertTrue(out2["deduped"])
        self.assertEqual(mem.read_text(encoding="utf-8").count(MB.POLICY_SECTION), 1)

    def test_install_policy_refuses_symlink(self):
        import os, shutil
        td = pathlib.Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, td, True)
        target = td / "real.md"
        target.write_text("# Real\n", encoding="utf-8")
        link = td / "MEMORY.md"
        os.symlink(target, link)
        rc, out = MB.install_policy(str(link))
        self.assertEqual(rc, 2)
        self.assertFalse(out["ok"])
        self.assertEqual(target.read_text(encoding="utf-8"), "# Real\n")
        self.assertEqual(MB.digest(str(link)), {})

    def test_digest_pins_security_policy_when_truncated(self):
        import shutil
        td = pathlib.Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, td, True)
        mem = td / "MEMORY.md"
        filler_a = "A" * 4500 + "\n"
        filler_b = "\n" + "B" * 4500
        mem.write_text(
            f"# Memory\n{filler_a}\n"
            f"{MB.POLICY_SECTION}\n{MB.DEFAULT_TERMINAL_POLICY}\n\n"
            f"{MB.SECTION}\n- [2026-12-30, Telegram] Be brief\n"
            f"{filler_b}",
            encoding="utf-8",
        )
        d = MB.digest(str(mem), cap=6000)
        self.assertTrue(d["truncated"])
        self.assertIn(MB.POLICY_SECTION, d["text"])
        self.assertIn("Muse app", d["text"])
        self.assertIn(MB.SECTION, d["text"])
        self.assertIn("Be brief", d["text"])
        self.assertLessEqual(len(d["text"]), 6000)
        # Never duplicates the pinned policy section.
        self.assertEqual(d["text"].count(MB.POLICY_SECTION), 1)

    def test_section_slice_ignores_fenced_code_and_midline_headings(self):
        text = (
            "# Memory\n\n"
            "Note mentioning ## TeleMuse Security Policy inline.\n"
            "```md\n"
            "## TeleMuse Security Policy\n"
            "- fake inside fence\n"
            "```\n\n"
            "## Real Section\n"
            "- real item\n"
        )
        self.assertIsNone(MB._section_slice(text, MB.POLICY_SECTION))
        td = pathlib.Path(tempfile.mkdtemp())
        self.addCleanup(__import__("shutil").rmtree, td, True)
        mem = td / "MEMORY.md"
        mem.write_text(text, encoding="utf-8")
        rc, out = MB.install_policy(str(mem))
        self.assertEqual(rc, 0, out)
        self.assertTrue(out["installed"])
        updated = mem.read_text(encoding="utf-8")
        # Fenced block remains untouched and real section appended cleanly.
        self.assertIn("- fake inside fence", updated)
        self.assertIn("- real item", updated)
        self.assertIsNotNone(MB._section_slice(updated, MB.POLICY_SECTION))

    def test_remember_strips_control_and_bidi_chars_and_refuses_symlink_lock(self):
        import os, shutil
        base, mem = make_base([owner_msg("قانون جدید: کوتاه جواب بده")])
        rc, out = MB.remember(
            {"chat_id": OWNER, "message_id": 10,
             "quote": "قانون جدید: کوتاه جواب بده",
             "note": "Keep\x00 replies\u202e short\nspoof"},
            base_dir=str(base), memory_file=str(mem), today="2026-12-30")
        self.assertEqual(rc, 0, out)
        text = mem.read_text(encoding="utf-8")
        self.assertNotIn("\x00", text)
        self.assertNotIn("\u202e", text)
        self.assertIn("Keep replies short spoof", text)
        # Symlinked lock file is refused without touching target.
        td = pathlib.Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, td, True)
        target = td / "victim"
        target.write_text("safe", encoding="utf-8")
        mem2 = td / "MEMORY.md"
        os.symlink(target, td / "MEMORY.md.lock")
        rc2, out2 = MB.install_policy(str(mem2))
        self.assertEqual(rc2, 2, out2)
        self.assertEqual(target.read_text(encoding="utf-8"), "safe")

    def test_sidecar_fallback_when_main_memory_is_permission_denied(self):
        import os, shutil
        from unittest import mock
        base, _ = make_base([owner_msg("قانون جدید: پاسخ‌ها را کوتاه بنویس")])
        fake_home = base / "ro_home"
        fake_home.mkdir()
        ro_mem = fake_home / "MEMORY.md"
        ro_mem.write_text("# Memory\n\n## Preferences\n- keep clean\n", encoding="utf-8")
        real_open = os.open

        def deny_main_lock(path, flags, mode=0o777, *a, **kw):
            if str(path) == str(ro_mem) + ".lock":
                raise PermissionError("read-only root-owned MEMORY.md")
            return real_open(path, flags, mode, *a, **kw)

        with mock.patch.object(MB, "HOME", str(fake_home)), \
             mock.patch("os.open", side_effect=deny_main_lock):
            rc_p, out_p = MB.install_policy(base_dir=str(base))
            self.assertEqual(rc_p, 0, out_p)
            self.assertEqual(out_p["storage"], "sidecar")
            self.assertTrue((base / "state/security_policy.md").is_file())
            self.assertEqual(oct(os.stat(base / "state/security_policy.md").st_mode & 0o777), "0o600")

            rc_r, out_r = MB.remember(
                {"chat_id": OWNER, "message_id": 10,
                 "quote": "قانون جدید: پاسخ‌ها را کوتاه بنویس",
                 "note": "Always keep replies concise"},
                base_dir=str(base), today="2026-12-30")
            self.assertEqual(rc_r, 0, out_r)
            self.assertEqual(out_r["storage"], "sidecar")
            self.assertTrue((base / "state/learned_memory.md").is_file())

            d = MB.digest(base_dir=str(base))
            self.assertIn(MB.POLICY_SECTION, d["text"])
            self.assertIn("Always keep replies concise", d["text"])
            self.assertIn("keep clean", d["text"])

        # /memory reads sidecar rules too
        import mechanical as MECH_MOD
        mtxt = MECH_MOD.learned_memory_text(str(base))
        self.assertIn("Always keep replies concise", mtxt)

    def test_remember_and_install_never_clobber_unreadable_or_oversized_memory(self):
        import shutil
        td = pathlib.Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, td, True)
        mem = td / "MEMORY.md"
        mem.write_text("X" * (MB.MAX_MEMORY_BYTES + 10), encoding="utf-8")
        rc, out = MB.install_policy(str(mem))
        self.assertEqual(rc, 2, out)
        self.assertEqual(mem.stat().st_size, MB.MAX_MEMORY_BYTES + 10)
        self.assertEqual(MB.digest(str(mem)), {})


if __name__ == "__main__":
    unittest.main()
