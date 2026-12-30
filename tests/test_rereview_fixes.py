#!/usr/bin/env python3
"""Regression tests from the full re-review. Offline only, no token/network."""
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
    return subprocess.run(cmd, input=inp, capture_output=True, text=True, env=e, timeout=30)


def load_module(name, path):
    spec = importlib.util.spec_from_file_location(name, path)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


class QueueRobustness(unittest.TestCase):
    def q(self, td, *args, inp=None):
        return run(["python3", str(ROOT / "bin/queue_store.py"), "--queue-dir", td, *args], inp=inp)

    def test_corrupt_pending_not_wiped(self):
        with tempfile.TemporaryDirectory() as td:
            Path(td, "pending.json").write_text("{corrupt")
            r = self.q(td, "enqueue", "--now", "1000", inp=json.dumps(
                [{"batch_id": "b1", "chat_id": OWNER, "messages": [{"event_id": "e1"}]}]))
            self.assertNotEqual(r.returncode, 0)
            self.assertEqual(Path(td, "pending.json").read_text(), "{corrupt")

    def test_non_dict_entries_do_not_poison(self):
        with tempfile.TemporaryDirectory() as td:
            Path(td, "pending.json").write_text(json.dumps(
                ["junk", {"batch_id": "b1", "status": "PENDING",
                          "messages": ["x", {"event_id": "e1", "chat_id": OWNER, "from_id": OWNER,
                                             "chat_type": "private"}]}]))
            r = self.q(td, "reclaim-and-list", "--now", "1000", "--owner-id", str(OWNER))
            self.assertEqual(r.returncode, 0, r.stderr)
            self.assertEqual(len(json.loads(r.stdout)), 1)

    def test_processing_without_woken_at_reclaimed(self):
        with tempfile.TemporaryDirectory() as td:
            Path(td, "pending.json").write_text(json.dumps(
                [{"batch_id": "b1", "status": "PROCESSING", "woken_at": None,
                  "received_at": 0, "messages": [{"event_id": "e1", "chat_id": OWNER,
                                                  "from_id": OWNER, "chat_type": "private"}]}]))
            r = self.q(td, "reclaim-and-list", "--now", "100000", "--reclaim-secs", "600",
                       "--owner-id", str(OWNER))
            self.assertEqual(r.returncode, 0, r.stderr)
            items = json.loads(Path(td, "pending.json").read_text())
            self.assertIn(items[0]["status"], ("RETRY", "PENDING"))

    def test_enqueue_dedupes_against_done_and_partial_overlap(self):
        with tempfile.TemporaryDirectory() as td:
            batch = [{"batch_id": "b1", "chat_id": OWNER,
                      "messages": [{"event_id": "e1"}, {"event_id": "e2"}]}]
            self.q(td, "enqueue", "--now", "1000", inp=json.dumps(batch))
            self.q(td, "mark-done", "--now", "1001", "b1")
            r = self.q(td, "enqueue", "--now", "1002", inp=json.dumps(
                [{"batch_id": "b2", "chat_id": OWNER,
                  "messages": [{"event_id": "e1"}, {"event_id": "e3"}]}]))
            added = json.loads(r.stdout)
            self.assertEqual(len(added), 1)
            self.assertEqual([m["event_id"] for m in added[0]["messages"]], ["e3"])


    def test_claim_quarantines_non_owner_batches(self):
        with tempfile.TemporaryDirectory() as td:
            Path(td, "pending.json").write_text(json.dumps([
                {"batch_id": "g1", "status": "PENDING", "messages": [
                    {"event_id": "g", "chat_id": -100, "from_id": 999, "chat_type": "supergroup"}]},
                {"batch_id": "o1", "status": "PENDING", "messages": [
                    {"event_id": "o", "chat_id": OWNER, "from_id": OWNER, "chat_type": "private"}]},
            ]))
            r = self.q(td, "claim-pending", "--now", "1000", "--owner-id", str(OWNER))
            claimed = json.loads(r.stdout)
            self.assertEqual([b["batch_id"] for b in claimed], ["o1"])
            self.assertTrue(Path(td, "dead_letter.jsonl").exists())


class RouterRobustness(unittest.TestCase):
    def route(self, payload):
        with tempfile.TemporaryDirectory() as td:
            cfg = Path(td, "config.json")
            cfg.write_text(json.dumps({"security": {"owner_id": OWNER}}))
            return run(["python3", str(ROOT / "bin/router.py"), "--bot-id", "TestBot",
                        "--base-dir", td, "--config", str(cfg), "--allowlist", f"[{OWNER}]"],
                       inp=payload)

    def test_malformed_messages_do_not_crash(self):
        good = {"chat_id": OWNER, "chat_type": "private", "from_id": OWNER,
                "message_id": 1, "message_thread_id": None}
        r = self.route(json.dumps(["junk", {"chat_id": OWNER, "from_id": OWNER,
                                            "message_thread_id": "abc"}, good]))
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(len(json.loads(r.stdout)["wake"]), 1)

    def test_non_list_input_rejected_cleanly(self):
        r = self.route('{"chat_id": 1}')
        self.assertNotEqual(r.returncode, 0)
        self.assertNotIn("Traceback", r.stderr)


class HelperSafety(unittest.TestCase):
    def setUp(self):
        self.td = tempfile.TemporaryDirectory()
        _ws = Path(self.td.name) / "workspace"
        _ws.mkdir(parents=True, exist_ok=True)
        self._home_patch = mock.patch.dict(os.environ, {"HOME": self.td.name})
        self._home_patch.start()
        self._root_td = tempfile.TemporaryDirectory(dir=_ws)
        root = Path(self._root_td.name) / "outbox"
        root.mkdir()
        self.media = Path(self._root_td.name) / "media"
        self.media.mkdir()
        cfg = Path(self.td.name) / "config.json"
        cfg.write_text(json.dumps({"security": {"owner_id": OWNER,
                                                "allowed_send_roots": [str(root)],
                                                "allowed_download_roots": [str(self.media)]}}))
        self.root = root
        self.helper = load_module(
            "telegram_bot_rr", ROOT / "custom-connectors/custom.telegram-bot/bin/telegram_bot.py")
        self.helper.BRIDGE_CONFIG = str(cfg)
        self.helper.LEDGER_PATH = str(Path(self.td.name) / "ledger.json")
        self.cfg = cfg

    def tearDown(self):
        self._home_patch.stop()
        self.td.cleanup()
        self._root_td.cleanup()

    def test_download_outside_roots_rejected(self):
        with mock.patch.object(self.helper, "call",
                               return_value={"ok": True, "result": {"file_path": "x.jpg", "file_size": 1}}):
            with self.assertRaises((SystemExit, RuntimeError, ValueError)):
                self.helper.download_file("fid", str(Path(self.td.name) / "config.json"))

    def test_sensitive_directory_rejected(self):
        d = self.root / "credentials"
        d.mkdir()
        f = d / "data.txt"
        f.write_text("x")
        with self.assertRaises(SystemExit):
            self.helper.validate_send_path(str(f))

    def test_bool_owner_id_rejected(self):
        cfg = self.cfg
        cfg.write_text(json.dumps({"security": {"owner_id": True}}))
        self.assertIsNone(self.helper.owner_id())

    def test_ledger_claim_blocks_concurrent_duplicate(self):
        # A claimed (in-flight) key must not be sendable again.
        self.assertTrue(self.helper._ledger_claim(OWNER, "k1"))
        self.assertFalse(self.helper._ledger_claim(OWNER, "k1"))

    def test_split_text_utf16_bound(self):
        chunks = self.helper.split_text("😀" * 3000)
        for c in chunks:
            self.assertLessEqual(len(c.encode("utf-16-le")) // 2, 4096)

    def test_multipart_filename_crlf_sanitized(self):
        f = self.root / "a\r\nInjected: x.txt"
        f.write_text("hi")
        captured = {}

        class Resp:
            def __enter__(self): return self
            def __exit__(self, *a): return False

        def fake_open(req, timeout=None):
            captured["data"] = req.data
            return Resp()

        with mock.patch.object(self.helper, "build_url", return_value="https://api.telegram.org/botX/sendDocument"), \
             mock.patch.object(self.helper.urllib.request, "build_opener") as bo, \
             mock.patch.object(self.helper, "read_json_response", return_value={"ok": True}):
            bo.return_value.open.side_effect = fake_open
            self.helper.upload_file("sendDocument", "document", OWNER, str(f), None)
        self.assertNotIn(b"\r\nInjected:", captured["data"])


class MediaFetch(unittest.TestCase):
    def setUp(self):
        self.mf = load_module("media_fetch_rr", ROOT / "bin/media-fetch.py")

    def test_text_magic_utf8_boundary(self):
        with tempfile.TemporaryDirectory() as td:
            p = Path(td, "a.txt")
            p.write_bytes(("سلام" * 3000).encode("utf-8"))
            self.assertTrue(self.mf._magic_ok(str(p), ".txt"))

    def test_long_filename_keeps_extension(self):
        name, ext = self.mf._safe_filename("a" * 100 + ".pdf", "document", 1)
        self.assertIsNotNone(name)
        self.assertTrue(name.endswith(".pdf"))


class ApprovalOwner(unittest.TestCase):
    def test_create_requires_configured_owner(self):
        with tempfile.TemporaryDirectory() as td:
            cfg = Path(td, "config.json")
            cfg.write_text(json.dumps({"security": {"owner_id": OWNER}}))
            r = run(["python3", str(ROOT / "bin/approval-store.py"), "--queue-dir", td,
                     "--config", str(cfg), "create", "--user-id", "999", "--chat-id", "999",
                     "--bot-id", "TestBot", "--summary", "s", "--payload", "{}"])
            self.assertNotEqual(r.returncode, 0)

    def test_ttl_bounded(self):
        with tempfile.TemporaryDirectory() as td:
            cfg = Path(td, "config.json")
            cfg.write_text(json.dumps({"security": {"owner_id": OWNER}}))
            r = run(["python3", str(ROOT / "bin/approval-store.py"), "--queue-dir", td,
                     "--config", str(cfg), "create", "--user-id", str(OWNER),
                     "--chat-id", str(OWNER), "--bot-id", "TestBot",
                     "--summary", "s", "--payload", "{}", "--ttl", "999999999"])
            if r.returncode == 0:
                rec = json.loads(r.stdout)
                self.assertLessEqual(rec["expires_at"] - rec["created_at"], 86400)


class RecordStateSafety(unittest.TestCase):
    def test_archive_session_id_traversal_blocked(self):
        with tempfile.TemporaryDirectory() as td:
            state = Path(td, "state")
            state.mkdir()
            Path(state, f"{OWNER}.json").write_text(json.dumps(
                {"session_id": "../../evil", "recent_turns": [], "handled_message_ids": []}))
            cfg = Path(td, "config.json")
            cfg.write_text(json.dumps({"security": {"owner_id": OWNER}}))
            r = run(["python3", str(ROOT / "bin/record-state.py"), "--archive-reset",
                     "--chat-id", str(OWNER), "--state-dir", str(state),
                     "--config", str(cfg)])
            self.assertEqual(r.returncode, 0, r.stderr)
            self.assertFalse(Path(td, "evil.json").exists())
            self.assertFalse(Path(td).parent.joinpath("evil.json").exists())


class BackupSymlink(unittest.TestCase):
    def test_restore_does_not_follow_existing_symlink(self):
        with tempfile.TemporaryDirectory() as td:
            outside = Path(td, "outside")
            outside.mkdir()
            base = Path(td, "base")
            base.mkdir()
            (base / "state").symlink_to(outside, target_is_directory=True)
            arc = Path(td, "b.tar.gz")
            with tarfile.open(arc, "w:gz") as tf:
                data = b"evil"
                info = tarfile.TarInfo("state/evil.json")
                info.size = len(data)
                tf.addfile(info, io.BytesIO(data))
            r = run(["bash", str(ROOT / "bin/backup-restore.sh"), "restore",
                     "--in", str(arc), "--base-dir", str(base), "--overwrite"])
            self.assertNotEqual(r.returncode, 0)
            self.assertFalse((outside / "evil.json").exists())


class MiscGuards(unittest.TestCase):
    def test_prune_media_refuses_home(self):
        r = run(["bash", str(ROOT / "bin/prune-media.sh"), "--days", "0",
                 "--media-dir", os.path.expanduser("~"), "--dry-run"])
        self.assertNotEqual(r.returncode, 0)

    def test_metrics_window_zero_and_junk_rows(self):
        m = load_module("metrics_rr", ROOT / "bin/metrics.py")
        with tempfile.TemporaryDirectory() as td:
            p = Path(td, "m.jsonl")
            p.write_text('"junk"\n{"message_id": "5", "mode": "direct", "poll_lag_s": 1}\n{"message_id": "0", "mode": "direct", "poll_lag_s": 9}\n')
            self.assertEqual(m.summarize(str(p), 0)["count"], 0)
            self.assertEqual(m.summarize(str(p), 10)["count"], 1)


if __name__ == "__main__":
    unittest.main()
