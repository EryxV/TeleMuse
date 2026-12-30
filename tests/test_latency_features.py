"""Offline tests for the latency + feature upgrade.

Covers: one-step reply.py (handled/stop/callback/rich/ack in one call),
batch_context bounds, no-wake mechanical commands, callback short
timeouts, coalescing claim cap, send-rich fallback safety, token
redaction, empty-owner fail-closed, and per-item metric timestamps.
No network, no real credentials: helper/reply/mechanical runners are
stubbed and all state lives in temp dirs.
"""
import argparse
import importlib.util
import json
import os
import pathlib
import subprocess
import sys
import tempfile
import time
import unittest

ROOT = pathlib.Path(__file__).resolve().parents[1]
OWNER = 111222333


def load(name, path):
    spec = importlib.util.spec_from_file_location(name, path)
    mod = importlib.util.module_from_spec(spec)
    sys.modules[name] = mod
    spec.loader.exec_module(mod)
    return mod


HELPER = load("tg_helper_lat", ROOT / "custom-connectors/custom.telegram-bot/bin/telegram_bot.py")
REPLY = load("tg_reply", ROOT / "bin/reply.py")
MECH = load("tg_mechanical", ROOT / "bin/mechanical.py")
CTX = load("tg_batch_context", ROOT / "bin/batch_context.py")
HOOK = (ROOT / "hooks/telegram-bridge.template.sh").read_text()
HELPER_SRC = (ROOT / "custom-connectors/custom.telegram-bot/bin/telegram_bot.py").read_text()


def make_base(owner=OWNER):
    tmp = tempfile.mkdtemp(prefix="tgbridge-test-")
    base = pathlib.Path(tmp)
    (base / "queue").mkdir()
    (base / "state").mkdir()
    cfg = {"bot_username": "TestBot",
           "security": {"dm_only": True, "owner_id": owner,
                        "allowed_group_ids": []},
           "polling": {"allowed_updates": ["message", "callback_query"]}}
    (base / "config.json").write_text(json.dumps(cfg))
    return base


def reply_args(**kw):
    defaults = dict(chat_id=OWNER, message_id=42, batch_ids="b1,b2",
                    text="سلام مالک!", user_text="سلام",
                    buttons_json=None, callback_id=None,
                    callback_message_id=None, tg_date=1000.0,
                    landed_at=1001.0, woken_at=1002.0, rich=False,
                    quote=False)
    defaults.update(kw)
    return argparse.Namespace(**defaults)


class FakeRunner:
    """Records argv lists; answers by matching a token in argv."""

    def __init__(self, send_result=None):
        self.calls = []
        self.send_result = send_result or {
            "ok": True, "result": {"message_id": 99}}

    def __call__(self, argv, timeout=120):
        self.calls.append(list(argv))
        joined = " ".join(argv)
        if ("send-message" in joined or "send-rich" in joined
                or "send-animation-file" in joined):
            return 0, self.send_result, ""
        return 0, {"ok": True}, ""

    def find(self, token):
        return [c for c in self.calls if token in " ".join(c)]


class OneStepReply(unittest.TestCase):
    def setUp(self):
        self.base = make_base()
        self.runner = FakeRunner()
        self._orig = REPLY.run_cmd
        REPLY.run_cmd = self.runner

    def tearDown(self):
        REPLY.run_cmd = self._orig

    def test_single_call_sends_records_metrics_acks(self):
        rc, out = REPLY.do_reply(reply_args(), base_dir=str(self.base))
        self.assertEqual(rc, 0)
        self.assertTrue(out["ok"])
        self.assertEqual(out["message_ids"], [99])
        self.assertEqual(len(self.runner.find("send-message")), 1)
        self.assertEqual(len(self.runner.find("record-state.py")), 2)
        self.assertEqual(len(self.runner.find("metrics.py")), 1)
        ack = self.runner.find("mark-done")
        self.assertEqual(len(ack), 1)
        self.assertIn("b1", ack[0]); self.assertIn("b2", ack[0])
        send = self.runner.find("send-message")[0]
        self.assertIn(f"reply:{OWNER}:42", send)
        self.assertIn("--markdown", send)

    def test_animation_only_reply_no_caption_no_text(self):
        # Generic media-only path for standing shared-memory rules:
        # animation reply-threaded, no caption, label never sent.
        anim = self.base / "anim.mp4"
        anim.write_bytes(b"\x00\x00\x00\x18ftypmp42")
        rc, out = REPLY.do_reply(
            reply_args(text="[GIF — بدون کپشن]",
                       animation_file=str(anim)),
            base_dir=str(self.base))
        self.assertEqual(rc, 0, out)
        self.assertTrue(out["ok"])
        sends = self.runner.find("send-animation-file")
        self.assertEqual(len(sends), 1)
        self.assertIn(str(anim), sends[0])
        self.assertIn("--reply-to-message-id", sends[0])
        self.assertNotIn("--caption", sends[0])
        self.assertNotIn("[GIF — بدون کپشن]", sends[0])
        self.assertEqual(self.runner.find("send-message"), [])
        self.assertEqual(len(self.runner.find("mark-done")), 1)

    def test_animation_missing_file_refused(self):
        rc, out = REPLY.do_reply(
            reply_args(text="[GIF]", animation_file="/nope/x.mp4"),
            base_dir=str(self.base))
        self.assertEqual(rc, 2)
        self.assertEqual(self.runner.calls, [])

    def test_duplicate_handled_acks_without_sending(self):
        state = {"handled_message_ids": [f"m:{OWNER}:42"], "recent_turns": []}
        (self.base / "state" / f"{OWNER}.json").write_text(json.dumps(state))
        rc, out = REPLY.do_reply(reply_args(), base_dir=str(self.base))
        self.assertEqual(rc, 0)
        self.assertTrue(out["duplicate"])
        self.assertEqual(self.runner.find("send-message"), [])
        self.assertEqual(len(self.runner.find("mark-done")), 1)

    def test_stop_marker_newer_suppresses_and_acks(self):
        (self.base / "queue" / "stop.json").write_text(json.dumps(
            {"stopped_at": 1500, "chat_id": OWNER, "message_id": 43}))
        rc, out = REPLY.do_reply(reply_args(), base_dir=str(self.base))
        self.assertEqual(rc, 3)
        self.assertTrue(out["stopped"])
        self.assertEqual(self.runner.find("send-message"), [])
        self.assertEqual(len(self.runner.find("mark-done")), 1)

    def test_stop_marker_older_resumes_and_clears(self):
        marker = self.base / "queue" / "stop.json"
        marker.write_text(json.dumps(
            {"stopped_at": 500, "chat_id": OWNER, "message_id": 40}))
        rc, out = REPLY.do_reply(reply_args(), base_dir=str(self.base))
        self.assertEqual(rc, 0)
        self.assertTrue(out["ok"])
        self.assertFalse(marker.exists())

    def test_empty_owner_fails_closed(self):
        base = make_base(owner=None)
        rc, out = REPLY.do_reply(reply_args(), base_dir=str(base))
        self.assertEqual(rc, 2)
        self.assertEqual(self.runner.calls, [])

    def test_non_owner_chat_refused(self):
        rc, out = REPLY.do_reply(reply_args(chat_id=123), base_dir=str(self.base))
        self.assertEqual(rc, 2)
        self.assertEqual(self.runner.calls, [])

    def test_callback_combined_best_effort(self):
        rc, out = REPLY.do_reply(
            reply_args(callback_id="cbq123", callback_message_id=41,
                       user_text="[دکمه: yes]"),
            base_dir=str(self.base))
        self.assertEqual(rc, 0)
        self.assertEqual(len(self.runner.find("answer-callback")), 1)
        self.assertEqual(len(self.runner.find("remove-keyboard")), 1)
        self.assertEqual(len(self.runner.find("send-message")), 1)
        self.assertTrue(out["callback"]["answered"])
        send = self.runner.find("send-message")[0]
        self.assertIn("reply:cb:cbq123", send)
        state = json.loads((self.base / "state" / f"{OWNER}.json").read_text())
        self.assertIn("cb:cbq123", state["handled_message_ids"])

    def test_long_reply_uses_send_rich(self):
        rc, out = REPLY.do_reply(reply_args(text="متن " * 1000),
                                 base_dir=str(self.base))
        self.assertEqual(rc, 0)
        self.assertEqual(len(self.runner.find("send-rich")), 1)
        self.assertEqual(self.runner.find("send-message"), [])

    def test_buttons_passed_through(self):
        rc, out = REPLY.do_reply(
            reply_args(buttons_json='[[{"text":"بله","action":"yes"}]]'),
            base_dir=str(self.base))
        self.assertEqual(rc, 0)
        send = self.runner.find("send-message")[0]
        self.assertIn("--buttons-json", send)

    def test_definitive_failure_keeps_batch(self):
        REPLY.run_cmd = FakeRunner({"ok": False, "error_code": 400,
                                    "description": "bad request"})
        rc, out = REPLY.do_reply(reply_args(), base_dir=str(self.base))
        self.assertEqual(rc, 1)
        self.assertEqual(REPLY.run_cmd.find("mark-done"), [])

    def test_ambiguous_failure_exit_4_keeps_batch(self):
        REPLY.run_cmd = FakeRunner({"ok": False, "ambiguous": True,
                                    "error": "timeout"})
        rc, out = REPLY.do_reply(reply_args(), base_dir=str(self.base))
        self.assertEqual(rc, 4)
        self.assertEqual(REPLY.run_cmd.find("mark-done"), [])


class MechanicalCommands(unittest.TestCase):
    def run_router(self, base, msgs, dry=False):
        cmd = [sys.executable, "-S", str(ROOT / "bin/router.py"),
               "--bot-id", "TestBot", "--base-dir", str(base),
               "--config", str(base / "config.json"),
               "--allowlist", json.dumps([OWNER]), "--now", "2000"]
        if dry:
            cmd.append("--dry-run")
        proc = subprocess.run(cmd, input=json.dumps(msgs),
                              capture_output=True, text=True, timeout=30)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        return json.loads(proc.stdout)

    def msg(self, text, mid=1, **kw):
        m = {"chat_id": OWNER, "from_id": OWNER, "chat_type": "private",
             "message_id": mid, "text": text, "media_kind": "text",
             "tg_date": 1990, "from_is_bot": False, "is_edited": False,
             "message_thread_id": None}
        m.update(kw)
        return m

    def test_mechanical_classified_not_woken(self):
        base = make_base()
        out = self.run_router(base, [self.msg("/ping"), self.msg("/help", 2),
                                     self.msg("/health", 3),
                                     self.msg("سلام", 4)])
        self.assertEqual([m["mechanical_command"] for m in out["mechanical"]],
                         ["ping", "help", "health"])
        self.assertEqual([m["text"] for m in out["wake"]], ["سلام"])

    def test_stop_writes_marker_synchronously(self):
        base = make_base()
        out = self.run_router(base, [self.msg("/stop")])
        self.assertEqual(out["wake"], [])
        marker = json.loads((base / "queue" / "stop.json").read_text())
        self.assertEqual(marker["stopped_at"], 1990)

    def test_stop_dry_run_writes_nothing(self):
        base = make_base()
        self.run_router(base, [self.msg("/stop")], dry=True)
        self.assertFalse((base / "queue" / "stop.json").exists())

    def test_command_variants_still_wake(self):
        base = make_base()
        out = self.run_router(base, [
            self.msg("/ping@OtherBot", 1),
            self.msg("/ping لطفاً فکر کن", 2),
            self.msg("/ping", 3, is_forwarded=True),
            self.msg("/ping@TestBot", 4),
        ])
        self.assertEqual(len(out["wake"]), 3)
        self.assertEqual([m["mechanical_command"] for m in out["mechanical"]],
                         ["ping"])

    def test_empty_owner_router_fails_closed(self):
        base = make_base(owner=None)
        out = self.run_router(base, [self.msg("/ping"), self.msg("سلام", 2)])
        self.assertEqual(out["wake"], [])
        self.assertEqual(out["mechanical"], [])

    def test_mechanical_ping_sends_without_model(self):
        base = make_base()
        calls = []

        def runner(argv, timeout=30):
            calls.append(list(argv))
            return 0, {"ok": True, "result": {"message_id": 7}}

        args = argparse.Namespace(command="ping", chat_id=OWNER,
                                  message_id=5, tg_date=time.time() - 1,
                                  landed_at=time.time(), text="/ping")
        rc, out = MECH.do_mechanical(args, base_dir=str(base), runner=runner)
        self.assertEqual(rc, 0)
        self.assertTrue(out["ok"])
        sends = [c for c in calls if "send-message" in " ".join(c)]
        self.assertEqual(len(sends), 1)
        self.assertIn(f"mech:{OWNER}:5", sends[0])

    def test_mechanical_empty_owner_refused(self):
        base = make_base(owner=None)
        args = argparse.Namespace(command="ping", chat_id=OWNER,
                                  message_id=5, tg_date=None,
                                  landed_at=None, text="/ping")
        rc, out = MECH.do_mechanical(
            args, base_dir=str(base),
            runner=lambda a, timeout=30: (0, {"ok": True}))
        self.assertEqual(rc, 2)

    def test_help_lists_commands(self):
        for cmd in ("/ping", "/health", "/stop", "/help", "/status"):
            self.assertIn(cmd, MECH.HELP_TEXT)


class BatchContext(unittest.TestCase):
    def test_bounded_context(self):
        base = make_base()
        state = {
            "recent_turns": [
                {"role": "user", "at": "t", "message_id": i,
                 "text": "x" * 1000} for i in range(30)],
            "handled_message_ids": [f"m:{OWNER}:{i}" for i in range(200)],
            "summary": "s" * 2000, "carryover_summary": "c" * 2000,
        }
        (base / "state" / f"{OWNER}.json").write_text(json.dumps(state))
        ctx = CTX.build_context(str(base), OWNER, limit=8)
        self.assertEqual(len(ctx["recent_turns"]), 8)
        self.assertTrue(all(len(t["text"]) <= 300 for t in ctx["recent_turns"]))
        self.assertEqual(len(ctx["handled_message_ids"]), 50)
        self.assertLessEqual(len(ctx["summary"]), 500)

    def test_context_fail_closed(self):
        self.assertEqual(CTX.build_context(str(make_base(owner=None)), OWNER), {})
        self.assertEqual(CTX.build_context(str(make_base()), 123), {})


class RichAndHardening(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="tg-rich-")
        self._ledger = HELPER.LEDGER_PATH
        HELPER.LEDGER_PATH = os.path.join(self.tmp, "ledger.json")

    def tearDown(self):
        HELPER.LEDGER_PATH = self._ledger

    def test_detect_rtl(self):
        self.assertTrue(HELPER.detect_rtl("سلام مالک، این یک متن فارسی است"))
        self.assertFalse(HELPER.detect_rtl("hello world, plain english"))
        self.assertFalse(HELPER.detect_rtl(""))

    def test_redact_token_shapes(self):
        fake = "123456789:" + "A" * 35
        out = HELPER._redact(f"POST https://api.telegram.org/bot{fake}/sendMessage hsurr:abc123")
        self.assertNotIn(fake, out)
        self.assertNotIn("hsurr:abc123", out)
        self.assertIn("[redacted", out)

    def test_send_rich_success_records_ledger(self):
        seen = {}

        def fake_call(method, payload=None, **kw):
            seen["method"] = method
            seen["payload"] = payload
            return {"ok": True, "result": {"message_id": 55}}

        orig = HELPER.call
        HELPER.call = fake_call
        try:
            res = HELPER.send_rich(OWNER, "سلام دنیا", idempotency_key="k1")
        finally:
            HELPER.call = orig
        self.assertTrue(res["ok"])
        self.assertTrue(res["rich"]["used"])
        self.assertEqual(seen["method"], "sendRichMessage")
        self.assertTrue(seen["payload"]["rich_message"]["is_rtl"])

    def test_send_rich_rejection_falls_back_seamlessly(self):
        orig_call, orig_send = HELPER.call, HELPER.send_text
        HELPER.call = lambda m, p=None, **kw: {
            "ok": False, "error_code": 400, "description": "rich not supported"}
        HELPER.send_text = lambda *a, **kw: {
            "ok": True, "result": {"message_id": 56}}
        try:
            res = HELPER.send_rich(OWNER, "متن بلند", idempotency_key="k2")
        finally:
            HELPER.call, HELPER.send_text = orig_call, orig_send
        self.assertTrue(res["ok"])
        self.assertTrue(res["rich"]["fallback"])
        self.assertFalse(res["rich"]["used"])

    def test_send_rich_ambiguous_never_falls_back(self):
        orig_call, orig_send = HELPER.call, HELPER.send_text
        called = []
        def boom(m, p=None, **kw):
            raise TimeoutError("network gone")
        HELPER.call = boom
        HELPER.send_text = lambda *a, **kw: called.append(1) or {"ok": True}
        try:
            res = HELPER.send_rich(OWNER, "متن", idempotency_key="k3")
        finally:
            HELPER.call, HELPER.send_text = orig_call, orig_send
        self.assertFalse(res["ok"])
        self.assertTrue(res["ambiguous"])
        self.assertEqual(called, [])

    def test_callback_short_timeouts_static(self):
        self.assertIn('"answerCallbackQuery", payload, retries=0, http_timeout=4, rate_retries=0',
                      HELPER_SRC)
        self.assertIn("http_timeout=5, rate_retries=0", HELPER_SRC)

    def test_command_menu_static(self):
        for cmd in ("ping", "help", "health", "stop", "status"):
            self.assertIn(f'"command": "{cmd}"', HELPER_SRC)
        self.assertNotIn('"command": "new"', HELPER_SRC)


class HookAndMetrics(unittest.TestCase):
    def test_coalesce_claim_cap_and_context(self):
        self.assertIn("--limit 50", HOOK)
        self.assertIn("batch_context", HOOK)
        self.assertIn("mechanical.py", HOOK)
        self.assertIn("answer-callback --callback-query-id", HOOK)
        self.assertIn('POLL_TIMEOUT="${TG_POLL_TIMEOUT:-50}"', HOOK)  # long-poll kept, capped at 5s when queue non-empty

    def test_metrics_per_item_timestamps_and_last(self):
        with tempfile.TemporaryDirectory() as tmp:
            mf = os.path.join(tmp, "metrics.jsonl")
            proc = subprocess.run(
                [sys.executable, "-S", str(ROOT / "bin/metrics.py"),
                 "--metrics-file", mf, "record", "--chat-id", str(OWNER),
                 "--message-id", "9", "--mode", "mechanical",
                 "--tg-date", "100", "--landed-at", "101",
                 "--woken-at", "101", "--replied-at", "102.5"],
                capture_output=True, text=True, timeout=30)
            self.assertEqual(proc.returncode, 0, proc.stderr)
            entry = json.loads(proc.stdout)
            self.assertEqual(entry["tg_date"], 100)
            self.assertEqual(entry["replied_at"], 102.5)
            self.assertEqual(entry["e2e_s"], 2.5)
            proc = subprocess.run(
                [sys.executable, "-S", str(ROOT / "bin/metrics.py"),
                 "--metrics-file", mf, "summary"],
                capture_output=True, text=True, timeout=30)
            summary = json.loads(proc.stdout)
            # Mechanical and model stats are never mixed again.
            self.assertEqual(summary["mechanical"]["last"]["mode"], "mechanical")
            self.assertEqual(summary["mechanical"]["last"]["e2e_s"], 2.5)
            self.assertEqual(summary["model"]["count"], 0)


if __name__ == "__main__":
    unittest.main()
