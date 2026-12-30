"""Regression tests for the simpler, honest bridge model.

Covers: per-chat ordering (no parallel workers), immediate ack +
no placeholder/status text (👀+typing only), every answer
reply_to the originating message, honest mechanical commands
(/status, /ping without getMe), honest /health
(model vs mechanical separated, synthetic/callback rows excluded),
per-message boundaries/metrics, callback tg_date, watch window.
Offline only: runners stubbed, temp dirs, no network/credentials.
"""
import argparse
import importlib.util
import json
import pathlib
import subprocess
import sys
import tempfile
import time
import unittest

ROOT = pathlib.Path(__file__).resolve().parents[1]
OWNER = 111222333
HOOK = (ROOT / "hooks/telegram-bridge.template.sh").read_text()


def load(name, path):
    spec = importlib.util.spec_from_file_location(name, path)
    mod = importlib.util.module_from_spec(spec)
    sys.modules[name] = mod
    spec.loader.exec_module(mod)
    return mod


STATUS = load("tg_status_honest", ROOT / "bin/status.py")
MECH = load("tg_mech_honest", ROOT / "bin/mechanical.py")
REPLY = load("tg_reply_honest", ROOT / "bin/reply.py")
METRICS = load("tg_metrics_honest", ROOT / "bin/metrics.py")


def make_base(owner=OWNER):
    base = pathlib.Path(tempfile.mkdtemp(prefix="tgbridge-honest-"))
    (base / "queue").mkdir()
    (base / "state").mkdir()
    cfg = {"bot_username": "TestBot",
           "security": {"dm_only": True, "owner_id": owner,
                        "allowed_group_ids": []},
           "polling": {"allowed_updates": ["message", "callback_query"]}}
    (base / "config.json").write_text(json.dumps(cfg))
    return base


def batch(bid, mid, status="PENDING", landed=1000):
    return {"batch_id": bid, "chat_id": OWNER, "message_thread_id": None,
            "status": status, "landed_at": landed, "woken_at": None,
            "messages": [{"message_id": mid, "chat_id": OWNER,
                          "from_id": OWNER, "chat_type": "private",
                          "text": f"m{mid}", "tg_date": landed,
                          "event_id": f"tg:TestBot:{OWNER}:{mid}"}],
            "callbacks": []}


def queue_store(base, *argv, stdin=""):
    proc = subprocess.run(
        [sys.executable, "-S", str(ROOT / "bin/queue_store.py"),
         "--queue-dir", str(base / "queue"), *argv],
        input=stdin, capture_output=True, text=True, timeout=30)
    return proc


class PerChatOrdering(unittest.TestCase):
    def test_no_claim_while_processing_same_chat(self):
        base = make_base()
        (base / "queue/pending.json").write_text(json.dumps([
            batch("b1", 1, "PROCESSING"), batch("b2", 2), batch("b3", 3)]))
        # b1 woken recently so it is not reclaimed.
        items = json.loads((base / "queue/pending.json").read_text())
        items[0]["woken_at"] = int(time.time())
        (base / "queue/pending.json").write_text(json.dumps(items))
        proc = queue_store(base, "claim-pending", "--owner-id", str(OWNER),
                           "--limit", "50")
        self.assertEqual(json.loads(proc.stdout), [])

    def test_coalesced_claim_is_one_job_with_boundaries(self):
        base = make_base()
        (base / "queue/pending.json").write_text(json.dumps(
            [batch("b1", 1), batch("b2", 2), batch("b3", 3), batch("b4", 4)]))
        proc = queue_store(base, "claim-pending", "--owner-id", str(OWNER),
                           "--limit", "50")
        claimed = json.loads(proc.stdout)
        self.assertEqual([b["batch_id"] for b in claimed],
                         ["b1", "b2", "b3", "b4"])
        self.assertEqual([b["messages"][0]["message_id"] for b in claimed],
                         [1, 2, 3, 4])
        self.assertTrue(all(b.get("woken_ts") for b in claimed))

    def test_inspect_positions_and_oldest_processing(self):
        base = make_base()
        items = [batch("b1", 1, "PROCESSING"), batch("b2", 2), batch("b3", 3)]
        items[0]["woken_at"] = int(time.time()) - 42
        (base / "queue/pending.json").write_text(json.dumps(items))
        proc = queue_store(base, "inspect")
        out = json.loads(proc.stdout)
        self.assertEqual(out["positions"], {"b1": 0, "b2": 1, "b3": 2})
        self.assertGreaterEqual(out["oldest_processing_age_s"], 40)


class NoPlaceholderAckOnly(unittest.TestCase):
    def test_status_module_has_no_placeholder_api_or_text(self):
        src = (ROOT / "bin/status.py").read_text()
        for banned in ("do_watch", "do_set", "TEXT_WORKING", "TEXT_MEDIA",
                       "⏳ رسید", "📎 رسید", "تو صفیه", "send-message"):
            self.assertNotIn(banned, src)
        self.assertIn('"react"', src)
        self.assertIn('"typing"', src)

    def test_ack_is_reaction_and_typing_only(self):
        base = make_base()
        calls = []
        STATUS.do_ack(str(base), OWNER, 42,
                      runner=lambda argv: calls.append(list(argv)) or {"ok": True})
        kinds = [c[0] for c in calls]
        self.assertEqual(sorted(kinds), ["react", "send-chat-action"])
        self.assertTrue(any("👀" in c for c in calls))

class ReplyToPath(unittest.TestCase):
    def setUp(self):
        self.base = make_base()
        self.calls = []
        self._orig = REPLY.run_cmd
        REPLY.run_cmd = self._runner

    def tearDown(self):
        REPLY.run_cmd = self._orig

    def _runner(self, argv, timeout=120):
        self.calls.append(list(argv))
        return 0, {"ok": True, "result": {"message_id": 99}}, ""

    def args(self, **kw):
        d = dict(chat_id=OWNER, message_id=42, batch_ids="b1",
                 text="جواب نهایی", user_text="سلام", messages_json=None,
                 buttons_json=None, callback_id=None,
                 callback_message_id=None, tg_date=1000.0,
                 landed_at=1001.0, woken_at=1002.0, rich=False, quote=False)
        d.update(kw)
        return argparse.Namespace(**d)

    def find(self, token):
        return [c for c in self.calls if token in " ".join(c)]

    def test_reply_always_reply_to_user_message(self):
        rc, out = REPLY.do_reply(self.args(), base_dir=str(self.base))
        self.assertEqual(rc, 0)
        send = self.find("send-message")[0]
        self.assertEqual(send[send.index("--reply-to-message-id") + 1], "42")
        self.assertEqual(self.find("edit-message"), [])
        self.assertEqual(self.find("delete-message"), [])

    def test_rich_reply_also_reply_to(self):
        rc, out = REPLY.do_reply(self.args(text="متن " * 1000),
                                 base_dir=str(self.base))
        self.assertEqual(rc, 0)
        send = self.find("send-rich")[0]
        self.assertEqual(send[send.index("--reply-to-message-id") + 1], "42")
        self.assertEqual(self.find("delete-message"), [])

    def test_buttons_reply_to(self):
        rc, out = REPLY.do_reply(
            self.args(buttons_json='[[{"text":"بله","action":"yes"}]]'),
            base_dir=str(self.base))
        self.assertEqual(rc, 0)
        send = self.find("send-message")[0]
        self.assertIn("--buttons-json", send)
        self.assertEqual(send[send.index("--reply-to-message-id") + 1], "42")

    def test_no_placeholder_text_anywhere_in_bridge(self):
        for rel in ("bin/status.py", "bin/reply.py", "bin/mechanical.py",
                    "hooks/telegram-bridge.template.sh",
                    "hooks/telegram-bridge.template.json"):
            src = (ROOT / rel).read_text()
            for banned in ("⏳ رسید", "📎 رسید", "تو صفیه"):
                self.assertNotIn(banned, src, rel)

    def test_mechanical_reply_to_and_spontaneous_no_reply(self):
        mech_src = (ROOT / "bin/mechanical.py").read_text()
        self.assertGreaterEqual(mech_src.count("--reply-to-message-id"), 3)
        notify_src = (ROOT / "bin/notify.py").read_text()
        self.assertNotIn("--reply-to-message-id", notify_src)

    def test_per_message_boundaries_and_metrics(self):
        items = [{"message_id": i, "user_text": f"پیام {i}",
                  "tg_date": 1000 + i, "landed_at": 1001 + i,
                  "woken_at": 1005} for i in (40, 41, 42)]
        rc, out = REPLY.do_reply(
            self.args(messages_json=json.dumps(items, ensure_ascii=False)),
            base_dir=str(self.base))
        self.assertEqual(rc, 0)
        records = self.find("record-state.py")
        user_records = [c for c in records if "user" in c]
        self.assertEqual(len(user_records), 3)
        for i in (40, 41, 42):
            self.assertTrue(any(f"پیام {i}" in " ".join(c)
                                for c in user_records))
        self.assertEqual(len(self.find("metrics.py")), 3)


class HonestCommands(unittest.TestCase):
    def router(self, base, msgs):
        proc = subprocess.run(
            [sys.executable, "-S", str(ROOT / "bin/router.py"),
             "--bot-id", "TestBot", "--base-dir", str(base),
             "--config", str(base / "config.json"),
             "--allowlist", json.dumps([OWNER]), "--now", "2000"],
            input=json.dumps(msgs), capture_output=True, text=True,
            timeout=30)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        return json.loads(proc.stdout)

    def msg(self, text, mid=1):
        return {"chat_id": OWNER, "from_id": OWNER, "chat_type": "private",
                "message_id": mid, "text": text, "media_kind": "text",
                "tg_date": 1990, "from_is_bot": False, "is_edited": False,
                "message_thread_id": None}

    def test_status_mechanical_new_is_regular_text(self):
        base = make_base()
        out = self.router(base, [self.msg("/status"), self.msg("/new", 2)])
        self.assertEqual([m["mechanical_command"] for m in out["mechanical"]],
                         ["status"])
        self.assertEqual([m["text"] for m in out["wake"]], ["/new"])

    def test_help_lists_only_instant(self):
        for cmd in ("/ping", "/status", "/health", "/stop", "/help"):
            self.assertIn(cmd, MECH.HELP_TEXT)
        self.assertIn("بدون مصرف توکن", MECH.HELP_TEXT)
        self.assertIn("اپ میوز", MECH.HELP_TEXT)
        self.assertNotIn("/new", MECH.HELP_TEXT)

    def test_ping_no_get_me_no_fake_zero(self):
        base = make_base()
        calls = []

        def runner(argv, timeout=30):
            calls.append(list(argv))
            return 0, {"ok": True, "result": {"message_id": 7}}

        args = argparse.Namespace(command="ping", chat_id=OWNER,
                                  message_id=5, tg_date=time.time() - 2,
                                  landed_at=time.time(), text="/ping",
                                  callback_id=None)
        rc, out = MECH.do_mechanical(args, base_dir=str(base), runner=runner)
        self.assertEqual(rc, 0)
        self.assertFalse(any("get-me" in " ".join(c) for c in calls))
        send = [c for c in calls if "send-message" in " ".join(c)][0]
        self.assertIn("حدود", " ".join(send))
        metric = [c for c in calls if "metrics.py" in " ".join(c)][0]
        self.assertNotIn("--woken-at", metric)

    def test_health_separates_model_mechanical(self):
        base = make_base()
        mf = base / "queue/metrics.jsonl"
        rows = [
            {"message_id": "1", "mode": "direct", "e2e_s": 10,
             "reply_lag_s": 9},
            {"message_id": "2", "mode": "mechanical", "e2e_s": 2,
             "reply_lag_s": 2},
            {"message_id": "0", "mode": "direct", "e2e_s": 999},
            {"message_id": "3", "mode": "direct", "e2e_s": 304,
             "valid": False},
        ]
        mf.write_text("\n".join(json.dumps(r) for r in rows) + "\n")
        summary = METRICS.summarize(str(mf), 20)
        self.assertEqual(summary["model"]["count"], 1)
        self.assertEqual(summary["mechanical"]["count"], 1)
        self.assertEqual(summary["model"]["e2e_s"]["p50"], 10)
        text = MECH.build_text(
            "health", str(base), now=time.time(),
            runner=lambda argv, timeout=30: (0, summary))
        self.assertIn("مدل (1 پیام)", text)
        self.assertIn("دستورهای فوری (1 پیام)", text)


class HookHonesty(unittest.TestCase):
    def test_watch_window_and_no_long_silence(self):
        self.assertIn('LEASE_SECS', HOOK)  # always-active lease loop
        self.assertIn('bin/status.py" spawn', HOOK)
        self.assertIn('bin/status.py" ack', HOOK)
        self.assertNotIn("STUCK_THRESHOLD_SECS=240", HOOK)
        self.assertNotIn("TYPING_MAX_SECS=300", HOOK)

    def test_callback_tg_date_null_in_hook(self):
        self.assertIn("tg_date: null", HOOK)


if __name__ == "__main__":
    unittest.main()
