#!/usr/bin/env python3
"""Offline tests for DM-only audit fixes. No network, no token."""
import importlib.util
import io
import json
import os
import subprocess
import tarfile
import tempfile
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
OWNER = 111222333


def run(cmd, inp=None, env=None):
    e = dict(os.environ)
    if env:
        e.update(env)
    return subprocess.run(cmd, input=inp, capture_output=True, text=True, env=e)


def load_module(name, path):
    spec = importlib.util.spec_from_file_location(name, path)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


class RouterDMOnly(unittest.TestCase):
    def route(self, msgs, owner=OWNER):
        with tempfile.TemporaryDirectory() as td:
            cfg = Path(td) / "config.json"
            cfg.write_text(json.dumps({"security": {"owner_id": owner}}))
            r = run(
                ["python3", str(ROOT / "bin/router.py"), "--bot-id", "TestBot",
                 "--base-dir", td, "--config", str(cfg), "--allowlist", f"[{OWNER}]"],
                inp=json.dumps(msgs),
            )
            self.assertEqual(r.returncode, 0, r.stderr)
            return json.loads(r.stdout)

    def msg(self, **kw):
        m = {"chat_id": OWNER, "chat_type": "private", "from_id": OWNER,
             "from_username": "owner", "message_id": 1, "text": "سلام",
             "media_kind": "text", "message_thread_id": None}
        m.update(kw)
        return m

    def test_owner_dm_wakes(self):
        out = self.route([self.msg()])
        self.assertEqual(len(out["wake"]), 1)

    def test_stranger_dropped(self):
        out = self.route([self.msg(chat_id=999, from_id=999)])
        self.assertEqual(out["wake"], [])

    def test_group_dropped_even_owner(self):
        out = self.route([self.msg(chat_id=-100123, chat_type="supergroup")])
        self.assertEqual(out["wake"], [])

    def test_chat_ne_from_dropped(self):
        out = self.route([self.msg(chat_id=OWNER, from_id=999)])
        self.assertEqual(out["wake"], [])

    def test_callback_and_edited_dropped(self):
        out = self.route([self.msg(callback_id="x"), self.msg(is_edited=True, message_id=2)])
        self.assertEqual(out["wake"], [])

    def test_placeholder_owner_fail_closed(self):
        out = self.route([self.msg()], owner=None)
        # Config owner is authoritative; allowlist alone never creates one.
        self.assertEqual(out["wake"], [])


class QueueRestartDedupe(unittest.TestCase):
    def test_enqueue_dedupe_and_reclaim(self):
        with tempfile.TemporaryDirectory() as td:
            batch = [{"batch_id": "b1", "chat_id": OWNER, "message_thread_id": None,
                      "messages": [{"event_id": "tg:TestBot:1:1", "chat_id": OWNER,
                                    "from_id": OWNER, "chat_type": "private"}], "callbacks": []}]
            q = ["python3", str(ROOT / "bin/queue_store.py"), "--queue-dir", td]
            r1 = run(q + ["enqueue", "--now", "1000"], inp=json.dumps(batch))
            r2 = run(q + ["enqueue", "--now", "1001"], inp=json.dumps(batch))
            self.assertEqual(len(json.loads(r1.stdout)), 1)
            self.assertEqual(len(json.loads(r2.stdout)), 0)  # dedupe after crash-before-seen
            run(q + ["mark-processing", "--now", "1000", "b1"])
            r3 = run(q + ["reclaim-and-list", "--now", "2000", "--reclaim-secs", "600",
                          "--owner-id", str(OWNER)])
            # stale PROCESSING -> RETRY with backoff, not lost and not duplicated
            pending = json.loads((Path(td) / "pending.json").read_text())
            self.assertEqual(len(pending), 1)
            self.assertEqual(pending[0]["status"], "RETRY")

    def test_dead_letter_cap(self):
        qs = load_module("queue_store", ROOT / "bin/queue_store.py")
        with tempfile.TemporaryDirectory() as td:
            path = os.path.join(td, "dead_letter.jsonl")
            qs._append_jsonl_fsync(path, [{"i": i} for i in range(250)], cap=qs.DEAD_LETTER_CAP)
            lines = Path(path).read_text().strip().splitlines()
            self.assertEqual(len(lines), 200)
            self.assertEqual(json.loads(lines[-1])["i"], 249)


class HelperRestrictions(unittest.TestCase):
    def setUp(self):
        self.td = tempfile.TemporaryDirectory()
        _ws = Path(self.td.name) / "workspace"
        _ws.mkdir(parents=True, exist_ok=True)
        self._home_patch = mock.patch.dict(os.environ, {"HOME": self.td.name})
        self._home_patch.start()
        self._root_td = tempfile.TemporaryDirectory(dir=_ws)
        root = Path(self._root_td.name) / "outbox"
        root.mkdir()
        cfg = Path(self.td.name) / "config.json"
        cfg.write_text(json.dumps({"security": {"owner_id": OWNER,
                                                "allowed_send_roots": [str(root)]}}))
        self.root = root
        self.helper = load_module(
            "telegram_bot_dm", ROOT / "custom-connectors/custom.telegram-bot/bin/telegram_bot.py")
        self.helper.BRIDGE_CONFIG = str(cfg)

    def tearDown(self):
        self._home_patch.stop()
        self.td.cleanup()
        self._root_td.cleanup()

    def test_owner_chat_only(self):
        self.helper.require_owner_chat(OWNER)
        with self.assertRaises(SystemExit):
            self.helper.require_owner_chat(999)

    def test_path_allowlist(self):
        ok = self.root / "report.txt"
        ok.write_text("hi")
        self.assertEqual(self.helper.validate_send_path(str(ok)), str(ok.resolve()))
        outside = Path(self.td.name) / "outside.txt"
        outside.write_text("x")
        with self.assertRaises(SystemExit):
            self.helper.validate_send_path(str(outside))
        secret = self.root / "api_token.txt"
        secret.write_text("x")
        with self.assertRaises(SystemExit):
            self.helper.validate_send_path(str(secret))
        link = self.root / "link.txt"
        link.symlink_to(ok)
        with self.assertRaises(SystemExit):
            self.helper.validate_send_path(str(link))


class MediaMagic(unittest.TestCase):
    def setUp(self):
        self.mf = load_module("media_fetch", ROOT / "bin/media-fetch.py")

    def test_magic(self):
        with tempfile.TemporaryDirectory() as td:
            png = Path(td) / "a.png"
            png.write_bytes(b"\x89PNG\r\n\x1a\n" + b"0" * 32)
            self.assertTrue(self.mf._magic_ok(str(png), ".png"))
            fake = Path(td) / "b.png"
            fake.write_bytes(b"<html>evil</html>")
            self.assertFalse(self.mf._magic_ok(str(fake), ".png"))

    def test_archive_exts_blocked(self):
        for name in ("x.zip", "x.tar", "x.html"):
            safe, _ = self.mf._safe_filename(name, "document", 1)
            self.assertIsNone(safe)


class ApprovalBinding(unittest.TestCase):
    def test_chat_bot_binding(self):
        with tempfile.TemporaryDirectory() as td:
            cfg = Path(td) / "config.json"
            cfg.write_text(json.dumps({"security": {"owner_id": OWNER}}))
            a = ["python3", str(ROOT / "bin/approval-store.py"), "--queue-dir", td,
                 "--config", str(cfg)]
            r = run(a + ["create", "--user-id", str(OWNER), "--chat-id", str(OWNER),
                         "--bot-id", "TestBot", "--summary", "s", "--payload", "{}"])
            aid = json.loads(r.stdout)["approval_id"]
            bad = run(a + ["decide", "--approval-id", aid, "--decision", "approve",
                           "--actor-id", str(OWNER), "--chat-id", "-100", "--bot-id", "TestBot"])
            self.assertEqual(bad.returncode, 1)
            good = run(a + ["decide", "--approval-id", aid, "--decision", "approve",
                            "--actor-id", str(OWNER), "--chat-id", str(OWNER), "--bot-id", "TestBot"])
            self.assertEqual(good.returncode, 0, good.stdout)
            badv = run(a + ["verify", "--approval-id", aid, "--payload", "{}",
                            "--actor-id", str(OWNER), "--chat-id", str(OWNER), "--bot-id", "OtherBot"])
            self.assertEqual(badv.returncode, 1)


class BackupSafety(unittest.TestCase):
    def test_unsafe_tar_rejected(self):
        with tempfile.TemporaryDirectory() as td:
            arc = Path(td) / "evil.tar.gz"
            with tarfile.open(arc, "w:gz") as tf:
                data = b"evil"
                info = tarfile.TarInfo("../evil.txt")
                info.size = len(data)
                tf.addfile(info, io.BytesIO(data))
            r = run(["bash", str(ROOT / "bin/backup-restore.sh"), "restore",
                     "--in", str(arc), "--base-dir", str(Path(td) / "base")])
            self.assertNotEqual(r.returncode, 0)
            self.assertFalse((Path(td) / "evil.txt").exists())


class HookStatic(unittest.TestCase):
    def test_dm_only_invariants(self):
        sh = (ROOT / "hooks/telegram-bridge.template.sh").read_text()
        self.assertIn('ALLOWED_UPDATES="message,callback_query"', sh)
        self.assertIn("dry run: no network", sh)
        self.assertIn("Record seen only after successful enqueue", sh)
        # Callbacks are owner-DM single-use tokens; the hook may only
        # answer them in the background (best-effort spinner stop).
        self.assertIn('nohup python3 -S "$HELPER" answer-callback', sh)
        self.assertNotIn("send-approval", sh)
        cfg_path = ROOT / "config.json"
        if not cfg_path.exists():
            cfg_path = ROOT / "config.template.json"
        cfg = json.loads(cfg_path.read_text())
        self.assertTrue(cfg["security"]["owner_id"] is None or isinstance(cfg["security"]["owner_id"], int))
        self.assertEqual(cfg["polling"]["allowed_updates"], ["message", "callback_query"])
        self.assertNotIn("groups", cfg)  # dead group config removed
        tpl = json.loads((ROOT / "hooks/telegram-bridge.template.json").read_text())
        self.assertFalse(tpl["enabled"])
        self.assertEqual(tpl["presentation_locale"], "fa-IR")


if __name__ == "__main__":
    unittest.main()
