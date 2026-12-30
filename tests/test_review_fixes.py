"""Regression tests for the full-review fix pass (2026-12-26).

Offline only: runners/helpers stubbed, temp dirs, no network/credentials.
Covers /stop mute, mechanical JSON-lines, heartbeat honesty, rich+buttons,
reply-not-found fallback, wake stall cap, callback consume-after-enqueue,
tgs detection, doc/export button TTL+expiry, upload idempotency, stdin
JSON + provenance, ack dedupe, queue lease/RETRY/no-rewrite, ledger
eviction, corrupt-file quarantine, media cache/oversize/cp1256/doc
formats, markdown edges, mechanical success-only recording, docs drift.
"""
import argparse
import hashlib
import importlib.util
import io
import json
import os
import pathlib
import subprocess
import sys
import tempfile
import time
import unittest
import zipfile
from contextlib import redirect_stdout
from unittest import mock

ROOT = pathlib.Path(__file__).resolve().parents[1]
OWNER = 111222333
HOOK = (ROOT / "hooks/telegram-bridge.template.sh").read_text()
PROMPT = json.loads((ROOT / "hooks/telegram-bridge.template.json")
                    .read_text())["prompt"]


def load(name, path):
    spec = importlib.util.spec_from_file_location(name, path)
    mod = importlib.util.module_from_spec(spec)
    sys.modules[name] = mod
    spec.loader.exec_module(mod)
    return mod


HELPER = load("tg_helper_review",
              ROOT / "custom-connectors/custom.telegram-bot/bin/telegram_bot.py")
REPLY = load("tg_reply_review", ROOT / "bin/reply.py")
MECH = load("tg_mech_review", ROOT / "bin/mechanical.py")
ROUTER = load("tg_router_review", ROOT / "bin/router.py")
STATUS = load("tg_status_review", ROOT / "bin/status.py")
QS = load("tg_qs_review", ROOT / "bin/queue_store.py")
MF = load("tg_mf_review", ROOT / "bin/media-fetch.py")
DOC = load("tg_doc_review", ROOT / "bin/doc-extract.py")
ARCHIVE = load("tg_arch_review", ROOT / "bin/sent_archive.py")
METRICS = load("tg_metrics_review", ROOT / "bin/metrics.py")
CTX = load("tg_ctx_review", ROOT / "bin/batch_context.py")


def make_base(owner=OWNER):
    td = tempfile.mkdtemp()
    base = pathlib.Path(td)
    (base / "queue").mkdir()
    (base / "state").mkdir()
    (base / "media").mkdir()
    (base / "config.json").write_text(json.dumps(
        {"bot_username": "TestBot",
         "security": {"dm_only": True, "owner_id": owner,
                      "allowed_group_ids": []},
         "polling": {"allowed_updates": ["message", "callback_query"]}}))
    return base


def reply_args(**kw):
    d = dict(chat_id=OWNER, message_id=10, batch_ids="b1", text="پاسخ",
              user_text="", messages_json=None, buttons_json=None,
              callback_id=None, callback_message_id=None, tg_date=None,
              landed_at=None, woken_at=None, rich=False, quote=False,
              export_buttons=False, media_kind=None)
    d.update(kw)
    return argparse.Namespace(**d)


class FakeRunner:
    def __init__(self, send_result=None):
        self.calls = []
        self.send_result = send_result or {
            "ok": True, "result": {"message_id": 900}}

    def __call__(self, argv, timeout=120):
        self.calls.append(list(argv))
        joined = " ".join(argv)
        if "send-message" in argv or "send-rich" in argv:
            return 0, dict(self.send_result), ""
        if "answer-callback" in argv or "remove-keyboard" in argv:
            return 0, {"ok": True}, ""
        return 0, {"ok": True}, ""

    def find(self, needle):
        return [c for c in self.calls if needle in " ".join(c)]


class StopMute(unittest.TestCase):
    def setUp(self):
        self.base = make_base()
        self.runner = FakeRunner()

    def marker(self, stopped_at, mid=5, landed=None):
        m = {"stopped_at": stopped_at, "chat_id": OWNER, "message_id": mid}
        if landed is not None:
            m["landed_at"] = landed
        (self.base / "queue/stop.json").write_text(json.dumps(m))

    def test_message_after_stop_sends_with_exact_prompt_args(self):
        # Exact prompt shape: no top-level --tg-date, times only in items.
        self.marker(1000)
        args = reply_args(messages_json=json.dumps([{
            "message_id": 10, "user_text": "سلام", "media_kind": "text",
            "tg_date": 2000, "landed_at": 2001, "woken_at": 2002}]))
        rc, out = REPLY.do_reply(args, base_dir=str(self.base),
                                 runner=self.runner)
        self.assertEqual(rc, 0, out)
        self.assertTrue(out["ok"])
        self.assertFalse((self.base / "queue/stop.json").exists())

    def test_message_before_stop_suppressed(self):
        self.marker(3000)
        args = reply_args(messages_json=json.dumps([{
            "message_id": 10, "user_text": "سلام", "tg_date": 2000,
            "landed_at": 2001, "woken_at": 2002}]))
        rc, out = REPLY.do_reply(args, base_dir=str(self.base),
                                 runner=self.runner)
        self.assertEqual(rc, 3)
        self.assertEqual(self.runner.find("send-message"), [])

    def test_callback_started_before_stop_suppressed_after_sends(self):
        self.marker(1000, landed=1005)
        args = reply_args(
            callback_id="cbq1", callback_message_id=7,
            messages_json=json.dumps([{
                "message_id": 7, "user_text": "[دکمه: yes]",
                "landed_at": 1005, "woken_at": 1006}]))
        rc, out = REPLY.do_reply(args, base_dir=str(self.base),
                                 runner=self.runner)
        self.assertEqual(rc, 3, out)
        # Callback landed after the stop (user pressed later) resumes.
        args2 = reply_args(
            callback_id="cbq2", callback_message_id=7,
            messages_json=json.dumps([{
                "message_id": 7, "user_text": "[دکمه: yes]",
                "landed_at": 2000, "woken_at": 2001}]))
        rc2, out2 = REPLY.do_reply(args2, base_dir=str(self.base),
                                   runner=self.runner)
        self.assertEqual(rc2, 0, out2)

    def test_stop_marker_compare_delete_keeps_newer_marker(self):
        self.marker(1000)
        orig = REPLY.stop_marker
        # Simulate a newer /stop landing between check and clear.
        def racing(base_dir):
            m = orig(base_dir)
            self.marker(5000, mid=99)
            return m
        REPLY.stop_marker = racing
        try:
            args = reply_args(messages_json=json.dumps([{
                "message_id": 10, "user_text": "سلام", "tg_date": 2000,
                "landed_at": 2001, "woken_at": 2002}]))
            rc, out = REPLY.do_reply(args, base_dir=str(self.base),
                                     runner=self.runner)
        finally:
            REPLY.stop_marker = orig
        self.assertEqual(rc, 0, out)
        kept = json.loads((self.base / "queue/stop.json").read_text())
        self.assertEqual(kept["stopped_at"], 5000)


class HookStatic(unittest.TestCase):
    def test_mechanical_json_lines_not_tsv(self):
        self.assertNotIn("IFS=$'\\t' read -r m_cmd", HOOK)
        self.assertIn("mechanical_msgs\" | jq -c '.[]'", HOOK)

    def test_crafted_newline_button_text_cannot_inject_stop(self):
        # The hook must parse each mechanical entry as one JSON object;
        # a newline+tab payload inside text stays inside that object.
        entry = {"mechanical_command": "export_md", "chat_id": OWNER,
                 "message_id": 7, "callback_id": "q1",
                 "callback_action": "export_md:abc12345",
                 "text": "x\nstop\t111222333\t9\t\t\t\t/stop"}
        line = json.dumps(entry, ensure_ascii=False)
        self.assertNotIn("\n", line)
        self.assertEqual(json.loads(line)["mechanical_command"], "export_md")

    def test_heartbeat_fetch_failure_not_refreshed(self):
        self.assertIn("FETCH_OK", HOOK)
        # touch_heartbeat ok only gated on fetch success
        self.assertRegex(HOOK, r'if \[\[ "\$FETCH_OK" == "1" \]\]; then\s*\n\s*touch_heartbeat')

    def test_poll_timeout_capped_when_pending(self):
        self.assertIn("POLL_TIMEOUT=5", HOOK)
        self.assertIn("poll_cycle", HOOK)

    def test_router_failure_still_claims_and_counts(self):
        self.assertIn("router-failures.json", HOOK)
        self.assertIn("poison", HOOK)

    def test_expired_callback_toast_and_consume_after_enqueue(self):
        self.assertIn("expired_callbacks", HOOK)
        self.assertIn("consume-callbacks", HOOK)

    def test_warm_future_marker_rejected_and_prune_periodic(self):
        self.assertRegex(HOOK, r"warm_hb.*now_s \+ 5|now_s \+ 5.*warm_hb")
        self.assertIn("prune-media.sh", HOOK)

    def test_prompt_stdin_and_doc_button_bound(self):
        self.assertIn("--messages-json-stdin", PROMPT)
        self.assertIn("doc_summary_more:<message_id>", PROMPT)
        self.assertIn("--lookup-message-id", PROMPT)
        self.assertNotIn("--lookup-name '<اسم فایل>'", PROMPT)
        self.assertIn("هرگز", PROMPT)  # never interpolate into shell


class HelperSend(unittest.TestCase):
    def setUp(self):
        self.td = tempfile.TemporaryDirectory()
        self.h = load("tg_helper_review2",
                      ROOT / "custom-connectors/custom.telegram-bot/bin/telegram_bot.py")
        self.h.LEDGER_PATH = str(pathlib.Path(self.td.name) / "ledger.json")
        self.h.CALLBACK_REGISTRY = str(pathlib.Path(self.td.name) / "cb.json")

    def tearDown(self):
        self.td.cleanup()

    def test_long_text_with_buttons_last_chunk(self):
        sent = []
        def fake_once(chat_id, payload, key=None, force_retry=False):
            sent.append(payload)
            return {"ok": True, "result": {"message_id": 100 + len(sent)}}
        with mock.patch.object(self.h, "send_message_once", fake_once):
            res = self.h.send_text(
                OWNER, "x" * 9000, reply_to_message_id=5,
                idempotency_key="k-long",
                buttons=[[{"text": "بله", "action": "yes"}]], use_markdown=True)
        self.assertTrue(res["ok"], res)
        self.assertGreater(len(sent), 1)
        self.assertIn("reply_markup", sent[-1])
        self.assertNotIn("reply_markup", sent[0])
        self.assertEqual(sent[0]["reply_to_message_id"], 5)

    def test_reply_not_found_fallback_once(self):
        calls = []
        def fake_call(method, payload):
            calls.append(dict(payload))
            if "reply_to_message_id" in payload:
                return {"ok": False, "error_code": 400,
                        "description": "Bad Request: message to be replied not found"}
            return {"ok": True, "result": {"message_id": 42}}
        with mock.patch.object(self.h, "_call_with_parse_fallback",
                               lambda m, p: fake_call(m, {k: v for k, v in p.items()
                                                          if not k.startswith("_")})):
            res = self.h.send_message_once(
                OWNER, {"chat_id": OWNER, "text": "hi",
                        "reply_to_message_id": 999},
                idempotency_key="k-rnf")
        self.assertTrue(res["ok"], res)
        self.assertEqual(len(calls), 2)
        self.assertNotIn("reply_to_message_id", calls[1])
        self.assertTrue(res.get("reply_fallback"))

    def test_ledger_evicts_oldest_sent_at_cap(self):
        entries = [{"chat_id": str(OWNER), "key": f"old{i}", "status": "SENT",
                    "message_ids": [i], "payload_hash": "", "ts": time.time() - 10000 + i * 10}
                   for i in range(self.h.LEDGER_MAX_ENTRIES)]
        self.h._ledger_save_unlocked(entries)
        self.assertTrue(self.h._ledger_claim(OWNER, "newkey"))
        keys = [e["key"] for e in self.h._ledger_load_unlocked()]
        self.assertIn("newkey", keys)
        self.assertNotIn("old0", keys)

    def test_corrupt_ledger_quarantined_fail_closed(self):
        pathlib.Path(self.h.LEDGER_PATH).write_text("{corrupt")
        self.assertFalse(self.h._ledger_claim(OWNER, "k1"))
        quarantined = list(pathlib.Path(self.td.name).glob("ledger.json.corrupt.*"))
        self.assertTrue(quarantined)

    def test_upload_idempotency_duplicate_one_upload(self):
        td = pathlib.Path(self.td.name)
        f = td / "a.txt"; f.write_text("hello")
        uploads = []
        def fake_mp(method, fields, field, fp, file_bytes=None):
            uploads.append(fields)
            return {"ok": True, "result": {"message_id": 77}}
        with mock.patch.object(self.h, "validate_send_path", lambda p: p), \
             mock.patch.object(self.h, "require_owner_chat", lambda c: None), \
             mock.patch.object(self.h, "call_multipart", fake_mp):
            r1 = self.h.upload_file("sendDocument", "document", OWNER,
                                    str(f), "cap", reply_to_message_id=5,
                                    idempotency_key="up:1")
            r2 = self.h.upload_file("sendDocument", "document", OWNER,
                                    str(f), "cap", reply_to_message_id=5,
                                    idempotency_key="up:1")
        self.assertTrue(r1["ok"] and r2["ok"])
        self.assertTrue(r2.get("duplicate"))
        self.assertEqual(len(uploads), 1)

    def test_upload_reply_not_found_fallback(self):
        td = pathlib.Path(self.td.name)
        f = td / "a.txt"; f.write_text("hello")
        seen = []
        def fake_mp(method, fields, field, fp, file_bytes=None):
            seen.append(dict(fields))
            if "reply_to_message_id" in fields:
                return {"ok": False, "error_code": 400,
                        "description": "message to be replied not found"}
            return {"ok": True, "result": {"message_id": 78}}
        with mock.patch.object(self.h, "validate_send_path", lambda p: p), \
             mock.patch.object(self.h, "require_owner_chat", lambda c: None), \
             mock.patch.object(self.h, "call_multipart", fake_mp):
            res = self.h.upload_file("sendDocument", "document", OWNER,
                                     str(f), None, reply_to_message_id=9,
                                     idempotency_key="up:2")
        self.assertTrue(res["ok"], res)
        self.assertEqual(len(seen), 2)

    def test_callback_ttl_7d_and_origin_binding(self):
        markup, tokens = self.h.build_inline_keyboard(
            OWNER, [[{"text": "📄", "action": "export_md:abc12345"}]],
            ttl_secs=7 * 86400, origin_message_id=123)
        entries = self.h._callback_registry_load()
        e = entries[tokens[0]]
        self.assertGreater(e["expires_at"] - e["created_at"], 6 * 86400)
        self.assertEqual(e["origin_message_id"], 123)

    def test_markdown_edges(self):
        md = self.h.markdown_to_telegram_html
        self.assertIn("<b><i>both</i></b>", md("***both***"))
        self.assertIn('<a href="https://x.test/a.png">alt</a>',
                      md("![alt](https://x.test/a.png)"))
        self.assertIn("<s>line1\nline2</s>", md("~~line1\nline2~~"))
        self.assertIn("<tg-spoiler>a\nb</tg-spoiler>", md("||a\nb||"))


class ReplyFeatures(unittest.TestCase):
    def setUp(self):
        self.base = make_base()
        self.runner = FakeRunner()

    def test_table_goes_rich_even_short(self):
        args = reply_args(text="| a | b |\n|---|---|\n| 1 | 2 |",
                          messages_json=json.dumps([{
                              "message_id": 10, "user_text": "جدول",
                              "tg_date": 1, "landed_at": 2, "woken_at": 3}]))
        rc, out = REPLY.do_reply(args, base_dir=str(self.base),
                                 runner=self.runner)
        self.assertEqual(rc, 0, out)
        self.assertTrue(self.runner.find("send-rich"))

    def test_button_overflow_drops_export_row(self):
        rows = [[{"text": f"b{i}", "action": f"a{i}"}] for i in range(8)]
        args = reply_args(
            text="x" * 100, buttons_json=json.dumps(rows),
            export_buttons=True,
            messages_json=json.dumps([{"message_id": 10, "user_text": "hi",
                                       "tg_date": 1, "landed_at": 2,
                                       "woken_at": 3}]))
        rc, out = REPLY.do_reply(args, base_dir=str(self.base),
                                 runner=self.runner)
        self.assertEqual(rc, 0, out)
        send = self.runner.find("send-message")[0]
        btns = json.loads(send[send.index("--buttons-json") + 1])
        actions = [b["action"] for r in btns for b in r]
        self.assertFalse(any(a.startswith("export_") for a in actions))
        self.assertLessEqual(len(btns), 8)

    def test_messages_json_stdin(self):
        payload = json.dumps([{"message_id": 10, "user_text": "سلام",
                               "tg_date": 1, "landed_at": 2, "woken_at": 3}])
        with mock.patch.object(REPLY, "do_reply",
                               lambda a, base_dir=None: (0, {"items": a.messages_json})):
            import io as _io
            old = sys.stdin
            sys.stdin = _io.StringIO(payload)
            try:
                buf = _io.StringIO()
                with redirect_stdout(buf):
                    REPLY.main(["--chat-id", str(OWNER), "--message-id", "10",
                                "--text", "پاسخ", "--messages-json-stdin"])
            finally:
                sys.stdin = old
        self.assertIn("message_id", buf.getvalue())

    def test_callback_reply_maps_origin(self):
        args = reply_args(callback_id="cbq9", callback_message_id=7,
                          origin_message_id=3,
                          messages_json=json.dumps([{
                              "message_id": 7, "user_text": "[دکمه: yes]",
                              "landed_at": 10, "woken_at": 11}]))
        rc, out = REPLY.do_reply(args, base_dir=str(self.base),
                                 runner=self.runner)
        self.assertEqual(rc, 0, out)
        send = self.runner.find("send-message")[0]
        self.assertEqual(send[send.index("--reply-to-message-id") + 1], "3")


class RouterCallback(unittest.TestCase):
    def setUp(self):
        self.base = make_base()
        now = int(time.time())
        reg = {"entries": {
            "validtoken123456": {"action": "yes", "chat_id": OWNER,
                                 "message_id": 7, "origin_message_id": 3,
                                 "expires_at": now + 600, "used_at": None},
            "expiredtoken1234": {"action": "export_md:abc12345",
                                 "chat_id": OWNER, "message_id": 7,
                                 "expires_at": now - 5, "used_at": None},
        }}
        (self.base / "queue/callback-registry.json").write_text(json.dumps(reg))

    def route(self, msgs):
        r = subprocess.run(
            ["python3", str(ROOT / "bin/router.py"), "--bot-id", "TestBot",
             "--base-dir", str(self.base),
             "--config", str(self.base / "config.json"),
             "--allowlist", f"[{OWNER}]"],
            input=json.dumps(msgs), capture_output=True, text=True)
        self.assertEqual(r.returncode, 0, r.stderr)
        return json.loads(r.stdout)

    def cb(self, data):
        return {"chat_id": OWNER, "chat_type": "private", "from_id": OWNER,
                "message_id": 7, "callback_id": "q1", "callback_data": data,
                "media_kind": "callback", "message_thread_id": None}

    def test_validate_not_consume_until_enqueue_then_exactly_once(self):
        out = self.route([self.cb("cb1:validtoken123456")])
        self.assertEqual(len(out["wake"]), 1)
        self.assertEqual(out["wake"][0].get("origin_message_id"), 3)
        reg = json.loads((self.base / "queue/callback-registry.json").read_text())
        self.assertIsNone(reg["entries"]["validtoken123456"]["used_at"])
        # Simulate hook consume after durable enqueue via helper command.
        helper = load("tg_helper_consume",
                      ROOT / "custom-connectors/custom.telegram-bot/bin/telegram_bot.py")
        helper.CALLBACK_REGISTRY = str(self.base / "queue/callback-registry.json")
        token = out["wake"][0]["callback_token"]
        self.assertTrue(helper.consume_callbacks([token]))
        out2 = self.route([self.cb("cb1:validtoken123456")])
        self.assertEqual(out2["wake"], [])

    def test_expired_callback_visible_outcome(self):
        out = self.route([self.cb("cb1:expiredtoken1234")])
        self.assertEqual(out["wake"], [])
        exp = out.get("expired_callbacks") or []
        self.assertEqual(len(exp), 1)
        self.assertEqual(exp[0]["callback_id"], "q1")
        self.assertTrue(exp[0]["remove_keyboard"])

    def test_poison_types_dropped_not_crash(self):
        msgs = [{"chat_id": OWNER, "chat_type": "private", "from_id": OWNER,
                 "message_id": "x", "text": 123, "media_kind": "text"},
                {"chat_id": OWNER, "chat_type": "private", "from_id": OWNER,
                 "message_id": 11, "text": "سلام", "media_kind": "text",
                 "message_thread_id": None}]
        out = self.route(msgs)
        self.assertEqual(len(out["wake"]), 1)

    def test_shared_registry_lock_file(self):
        src = (ROOT / "bin/router.py").read_text()
        self.assertIn('reg_path + ".lock"', src)


class QueueFixes(unittest.TestCase):
    def batch(self, bid, mid, status="PENDING", **kw):
        b = {"batch_id": bid, "chat_id": OWNER, "message_thread_id": None,
             "status": status, "landed_at": 100, "landed_ts": 100.0,
             "woken_at": None, "retry_count": 0, "max_retries": 3,
             "messages": [{"message_id": mid, "chat_id": OWNER,
                           "from_id": OWNER, "chat_type": "private",
                           "event_id": f"e{mid}"}],
             "callbacks": []}
        b.update(kw)
        return b

    def qdir(self, batches):
        td = tempfile.mkdtemp()
        pathlib.Path(td, "pending.json").write_text(json.dumps(batches))
        return td

    def claim(self, td, now=1000):
        buf = io.StringIO()
        with redirect_stdout(buf):
            rc = QS.cmd_claim_pending(td, now, 600, owner_id=OWNER)
        return rc, json.loads(buf.getvalue() or "[]")

    def test_retry_head_blocks_later_same_chat(self):
        td = self.qdir([
            self.batch("b1", 1, status="RETRY", next_retry_at=99999),
            self.batch("b2", 2)])
        rc, claimed = self.claim(td)
        self.assertEqual(claimed, [])

    def test_lease_epoch_stale_done_rejected(self):
        td = self.qdir([self.batch("b1", 1)])
        rc, claimed = self.claim(td)
        epoch = claimed[0]["lease_epoch"]
        self.assertEqual(QS.cmd_mark_done(td, ["b1"], 1001,
                                          lease_epochs={"b1": epoch + 9}), 1)
        # still present, correct epoch succeeds
        self.assertEqual(QS.cmd_mark_done(td, ["b1"], 1002,
                                          lease_epochs={"b1": epoch}), 0)

    def test_claim_no_rewrite_when_unchanged(self):
        td = self.qdir([self.batch("b1", 1, status="PROCESSING",
                                   woken_at=999),
                        self.batch("b2", 2)])
        p = pathlib.Path(td, "pending.json")
        old = time.time() - 10000
        os.utime(p, (old, old))
        before = p.read_bytes()
        rc, claimed = self.claim(td, now=1000)
        self.assertEqual(claimed, [])
        self.assertEqual(p.read_bytes(), before)
        self.assertLess(p.stat().st_mtime, old + 60)

    def test_successor_claimed_immediately_after_done(self):
        td = self.qdir([self.batch("b1", 1), self.batch("b2", 2)])
        rc, claimed = self.claim(td)
        self.assertEqual(len(claimed), 2)  # coalesced same claim
        td2 = self.qdir([self.batch("b1", 1, status="PROCESSING", woken_at=999),
                         self.batch("b2", 2)])
        rc, claimed = self.claim(td2)
        self.assertEqual(claimed, [])
        QS.cmd_mark_done(td2, ["b1"], 1001)
        t0 = time.time()
        rc, claimed = self.claim(td2, now=1002)
        self.assertEqual([c["batch_id"] for c in claimed], ["b2"])
        self.assertLess(time.time() - t0, 6)

    def test_incomplete_album_debounced(self):
        b = self.batch("b1", 1, landed_at=999, landed_ts=999.0)
        b["messages"][0].update(media_group_id="g1", is_album=True,
                                album_size=3)
        td = self.qdir([b])
        rc, claimed = self.claim(td, now=1000)
        self.assertEqual(claimed, [])
        rc, claimed = self.claim(td, now=1010)
        self.assertEqual(len(claimed), 1)


class AckFixes(unittest.TestCase):
    def test_ack_at_first_write_and_success_only(self):
        base = make_base()
        STATUS.record_ack(str(base), "m:1:2", ack_at=100.0)
        STATUS.record_ack(str(base), "m:1:2", ack_at=200.0)
        self.assertEqual(STATUS.read_ack(str(base), "m:1:2"), 100.0)
        # failed ack does not record
        STATUS.do_ack(str(base), OWNER, 42,
                      runner=lambda argv: {"ok": False})
        self.assertIsNone(STATUS.read_ack(str(base), f"m:{OWNER}:42"))

    def test_spawn_dedupes_and_single_eyes_per_album(self):
        base = make_base()
        batch = {"batch_id": "b1", "chat_id": OWNER, "status": "PROCESSING",
                 "messages": [
                     {"message_id": 1, "media_group_id": "g", "is_album": True},
                     {"message_id": 2, "media_group_id": "g", "is_album": True},
                     {"message_id": 3}],
                 "callbacks": [{"callback_id": "q1", "message_id": 9}]}
        (base / "queue/pending.json").write_text(json.dumps([batch]))
        calls = []
        orig_ack, orig_popen = STATUS.do_ack, STATUS.subprocess.Popen
        STATUS.do_ack = lambda b, c, mid, cb=None, **kw: calls.append((mid, cb))
        STATUS.subprocess.Popen = lambda *a, **kw: mock.Mock()
        try:
            n = STATUS.do_spawn(str(base), OWNER, ["b1", "b1"])
        finally:
            STATUS.do_ack, STATUS.subprocess.Popen = orig_ack, orig_popen
        self.assertEqual(sorted(calls, key=lambda x: str(x)),
                         [(2, None), (3, None), (9, "q1")])
        self.assertEqual(n, 3)

    def test_corrupt_acks_quarantined(self):
        base = make_base()
        (base / "queue/acks.json").write_text("{bad")
        STATUS.record_ack(str(base), "m:1:2", ack_at=100.0)
        self.assertTrue(list((base / "queue").glob("acks.json.corrupt.*")))
        self.assertEqual(STATUS.read_ack(str(base), "m:1:2"), 100.0)


class MechanicalFixes(unittest.TestCase):
    def setUp(self):
        self.base = make_base()

    def args(self, **kw):
        d = dict(command="ping", chat_id=OWNER, message_id=10, tg_date=1000,
                 landed_at=1001, text="/ping", callback_id=None, action="")
        d.update(kw)
        return argparse.Namespace(**d)

    def test_turns_metrics_only_on_success(self):
        calls = []
        def runner(argv, timeout=30):
            calls.append(argv)
            if "send-message" in argv:
                return 1, {"ok": False, "description": "boom"}
            return 0, {"ok": True}
        rc, out = MECH.do_mechanical(self.args(), base_dir=str(self.base),
                                     runner=runner)
        self.assertEqual(rc, 1)
        joined = [" ".join(c) for c in calls]
        self.assertFalse(any("record-state" in j for j in joined))
        self.assertFalse(any("metrics.py" in j for j in joined))

    def test_export_expired_closes_callback_and_keyboard(self):
        calls = []
        def runner(argv, timeout=30):
            calls.append(argv)
            return 0, {"ok": True, "result": {"message_id": 1}}
        rc, out = MECH.do_mechanical(
            self.args(command="export_file", callback_id="q9",
                      action="export_file:doesnotexist1", text=""),
            base_dir=str(self.base), runner=runner)
        self.assertEqual(rc, 1)
        joined = [" ".join(c) for c in calls]
        self.assertTrue(any("answer-callback" in j for j in joined))
        self.assertTrue(any("remove-keyboard" in j for j in joined))

    def test_export_uses_idempotency_key(self):
        eid = ARCHIVE.create(str(self.base), OWNER, "متن")
        calls = []
        def runner(argv, timeout=30):
            calls.append(argv)
            return 0, {"ok": True, "result": {"message_id": 5}}
        rc, out = MECH.do_mechanical(
            self.args(command="export_md", callback_id="q10",
                      action=f"export_md:{eid}", text=""),
            base_dir=str(self.base), runner=runner)
        self.assertEqual(rc, 0, out)
        send = [c for c in calls if "send-file" in c][0]
        self.assertIn("--idempotency-key", send)


class MediaFixes(unittest.TestCase):
    def test_tgs_remote_ext_and_animated_flag(self):
        self.assertTrue(MF.is_tgs_sticker("sticker", "", "",
                                          remote_path="stickers/x.tgs"))
        self.assertTrue(MF.is_tgs_sticker("sticker", "", "",
                                          is_animated=True))
        self.assertFalse(MF.is_tgs_sticker("sticker", "s.webp", ""))

    def test_cp1256_text_magic_and_extract(self):
        with tempfile.TemporaryDirectory() as td:
            media = pathlib.Path(td) / "media"; media.mkdir()
            p = media / "a.txt"
            p.write_bytes("مرحبا بالعالم هذا ملف نصي طويل".encode("cp1256"))
            self.assertTrue(MF._magic_ok(str(p), ".txt"))
            out = DOC.extract(str(p), media_dir=str(media))
            self.assertIn("مرحبا", out["preview"])

    def _zip_doc(self, media, name, members):
        p = media / name
        with zipfile.ZipFile(p, "w") as zf:
            for arc, data in members.items():
                zf.writestr(arc, data)
        return p

    def test_pptx_odt_epub_extract(self):
        with tempfile.TemporaryDirectory() as td:
            media = pathlib.Path(td) / "media"; media.mkdir()
            pptx = self._zip_doc(media, "a.pptx", {
                "ppt/slides/slide1.xml":
                '<p:sld xmlns:p="x" xmlns:a="y"><a:t>عنوان اسلاید</a:t></p:sld>'})
            self.assertIn("عنوان", DOC.extract(str(pptx),
                                               media_dir=str(media))["preview"])
            odt = self._zip_doc(media, "a.odt", {
                "content.xml": "<office><text:p>متن سند</text:p></office>"})
            self.assertIn("متن سند", DOC.extract(str(odt),
                                                 media_dir=str(media))["preview"])
            epub = self._zip_doc(media, "a.epub", {
                "OEBPS/ch1.xhtml": "<html><body><p>فصل اول</p></body></html>"})
            self.assertIn("فصل اول", DOC.extract(str(epub),
                                                 media_dir=str(media))["preview"])

    def test_scanned_pdf_empty_hint(self):
        with tempfile.TemporaryDirectory() as td:
            media = pathlib.Path(td) / "media"; media.mkdir()
            p = media / "scan.pdf"; p.write_bytes(b"%PDF-1.4 fake")
            with mock.patch.dict(DOC.EXTRACTORS,
                                 {".pdf": lambda path, cap: "  \n"}):
                out = DOC.extract(str(p), media_dir=str(media))
            self.assertTrue(out.get("empty_text"))
            self.assertIn("hint", out)

    def test_cache_bind_and_symlink_reject(self):
        with tempfile.TemporaryDirectory() as td:
            media = pathlib.Path(td) / "media"; media.mkdir()
            f = media / "1_a.txt"; f.write_text("hello")
            digest = hashlib.sha256(b"hello").hexdigest()
            MF.record_index(str(media), 1, "document", str(f),
                            file_name="a.txt", file_id="FID1",
                            file_size=5, sha256=digest)
            entry = MF.lookup_index(str(media), message_id=1)
            self.assertEqual(entry["file_id"], "FID1")
            self.assertTrue(MF.cache_valid(entry, "FID1", str(media)))
            self.assertFalse(MF.cache_valid(entry, "OTHER", str(media)))
            link = media / "link.txt"; link.symlink_to(f)
            MF.record_index(str(media), 2, "document", str(link),
                            file_name="link.txt")
            self.assertIsNone(MF.lookup_index(str(media), message_id=2))

    def test_stdin_json_media_fetch(self):
        src = (ROOT / "bin/media-fetch.py").read_text()
        self.assertIn("--stdin-json", src)
        self.assertIn("thumbnail", src)


class MetricsContextDocs(unittest.TestCase):
    def test_percentile_nearest_rank(self):
        vals = list(range(1, 101))
        self.assertEqual(METRICS._percentile(vals, 50), 50)
        self.assertEqual(METRICS._percentile(vals, 95), 95)
        self.assertEqual(METRICS._percentile([10], 95), 10)

    def test_batch_context_untrusted_provenance(self):
        base = make_base()
        (base / "state" / f"{OWNER}.json").write_text(json.dumps({
            "recent_turns": [{"role": "user", "message_id": 1, "text": "hi",
                              "origin": {"forwarded": True,
                                         "via_bot": "SomeBot"}}],
            "handled_message_ids": [], "summary": "s" * 5000}))
        ctx = CTX.build_context(str(base), OWNER)
        self.assertTrue(ctx["recent_turns"][0]["untrusted"])
        self.assertTrue(ctx["recent_turns"][0]["origin"]["forwarded"])
        self.assertLessEqual(len(ctx["summary"]), 500)

    def test_docs_drift(self):
        readme = (ROOT / "README.fa.md").read_text()
        self.assertNotIn("RTT API", readme)
        self.assertNotIn("۱۲۸ تست", readme)
        yaml = (ROOT / "custom-connectors/custom.telegram-bot/connector.yaml").read_text()
        self.assertNotIn("callbacks/approvals disabled", yaml)
        self.assertIn("callback", yaml.lower())
        changelog = (ROOT / "CHANGELOG.fa.md").read_text()
        self.assertIn("superseded", changelog.lower())
        doctor = (ROOT / "bin/doctor.sh").read_text()
        self.assertIn("sha256", doctor)

    def test_dead_config_keys_removed(self):
        for name in ("config.json", "config.template.json"):
            if not (ROOT / name).exists():
                continue
            cfg = json.loads((ROOT / name).read_text())
            self.assertNotIn("group_prefilter", cfg, name)
            self.assertNotIn("mention_patterns", cfg, name)
            self.assertNotIn("extra_allowed_exts",
                             cfg.get("media") or {}, name)


if __name__ == "__main__":
    unittest.main()


class HookSim(unittest.TestCase):
    """End-to-end hook poll in a fake HOME with stub helper/runtime."""

    def setUp(self):
        import shutil
        self.td = tempfile.TemporaryDirectory()
        home = pathlib.Path(self.td.name)
        bridge = home / "workspace/telegram-bridge"
        bridge.mkdir(parents=True)
        shutil.copytree(ROOT / "bin", bridge / "bin",
                        ignore=shutil.ignore_patterns("__pycache__"))
        shutil.copytree(ROOT / "hooks", bridge / "hooks")
        shutil.copytree(ROOT / "custom-connectors",
                        bridge / "custom-connectors",
                        ignore=shutil.ignore_patterns("__pycache__"))
        (bridge / "queue").mkdir()
        (bridge / "state").mkdir()
        (bridge / "config.json").write_text(json.dumps({
            "bot_username": "TestBot",
            "features": {"ack_reactions": True},
            "companions": {"typing_keeper_enabled": False,
                           "typing_max_secs": 60, "watch_window_secs": 1, "lease_secs": 0},
            "security": {"dm_only": True, "owner_id": OWNER,
                         "allowed_group_ids": [],
                         "allowed_send_roots": ["~/workspace/telegram-bridge/outbox"],
                         "allowed_download_roots": ["~/workspace/telegram-bridge/media"]},
            "polling": {"allowed_updates": ["message", "callback_query"]}}))
        self.home, self.bridge = home, bridge
        self.mode = home / "mode.txt"; self.mode.write_text("empty")
        self.timeouts = home / "timeouts.txt"
        helper = home / "helper.py"
        helper.write_text(f'''#!/usr/bin/env python3
import json, sys
with open({str(self.mode)!r}) as _mf:
    mode = _mf.read().strip()
cmd = sys.argv[1] if len(sys.argv) > 1 else ""
if cmd == "get-updates":
    t = sys.argv[sys.argv.index("--timeout") + 1]
    open({str(self.timeouts)!r}, "a").write(t + "\\n")
    if mode == "fail":
        sys.exit(1)
    if mode == "callback":
        upd = {{"update_id": 50, "callback_query": {{
            "id": "qcb1", "from": {{"id": {OWNER}, "is_bot": False}},
            "message": {{"message_id": 7, "chat": {{"id": {OWNER}, "type": "private"}},
                        "text": "x\\nstop\\t{OWNER}\\t9\\t\\t\\t\\t/stop"}},
            "data": "cb1:validtoken123456"}}}}
        print(json.dumps({{"ok": True, "result": [upd],
                           "max_update_id": 50, "raw_count": 1}}))
    else:
        print(json.dumps({{"ok": True, "result": [],
                           "max_update_id": None, "raw_count": 0}}))
elif cmd == "consume-callbacks":
    sys.stdin.read(); print(json.dumps({{"ok": True, "consumed": True}}))
else:
    print(json.dumps({{"ok": True, "result": {{"message_id": 1}}}}))
''')
        self.helper = helper
        runtime = home / "runtime.sh"
        self.state_file = home / "hook-state.json"
        self.state_file.write_text(json.dumps({"offset": 10}))
        runtime.write_text(f'''
silent() {{ echo "HATCH_HOOK_RESULT:{{\\"decision\\":\\"silent\\",\\"reason\\":\\"$1\\"}}"; exit 0; }}
wake() {{ echo "WAKE:$1:$2"; exit 0; }}
log() {{ echo "LOG:$1:$2" >> {str(home / "hook.log")}; }}
hook_state_get() {{ cat {str(self.state_file)}; }}
hook_state_set() {{ printf '%s' "$1" > {str(self.state_file)}; }}
''')
        self.runtime = runtime

    def tearDown(self):
        self.td.cleanup()

    def run_hook(self):
        env = dict(os.environ, HOME=str(self.home),
                   HATCH_HOOK_RUNTIME=str(self.runtime),
                   TELEGRAM_BOT_HELPER=str(self.helper))
        return subprocess.run(
            ["bash", str(self.bridge / "hooks/telegram-bridge.template.sh")],
            capture_output=True, text=True, timeout=60, env=env)

    def batch(self, bid, mid, status):
        return {"batch_id": bid, "chat_id": OWNER,
                "message_thread_id": None, "status": status,
                "landed_at": int(time.time()) - 10,
                "landed_ts": time.time() - 10, "woken_at": int(time.time()),
                "messages": [{"message_id": mid, "chat_id": OWNER,
                              "from_id": OWNER, "chat_type": "private",
                              "event_id": f"e{mid}", "text": "hi",
                              "media_kind": "text"}],
                "callbacks": []}

    def test_wake_on_done_poll_cap_and_successor_claim(self):
        pending = self.bridge / "queue/pending.json"
        pending.write_text(json.dumps([
            self.batch("b1", 1, "PROCESSING"),
            self.batch("b2", 2, "PENDING")]))
        r = self.run_hook()
        self.assertNotIn("WAKE:", r.stdout, r.stdout + r.stderr)
        timeouts = self.timeouts.read_text().split()
        self.assertTrue(timeouts and all(t == "5" or t == "1"
                                         for t in timeouts), timeouts)
        # Predecessor done -> successor claimed on next poll, fast.
        subprocess.run([sys.executable, str(self.bridge / "bin/queue_store.py"),
                        "--queue-dir", str(self.bridge / "queue"),
                        "mark-done", "--", "b1"], check=True,
                       capture_output=True)
        t0 = time.time()
        r = self.run_hook()
        self.assertIn("WAKE:", r.stdout, r.stdout + r.stderr)
        self.assertIn("b2", r.stdout)
        self.assertLess(time.time() - t0, 6)

    def test_fetch_failure_heartbeat_not_refreshed(self):
        hb = self.bridge / "queue/heartbeat.json"
        hb.write_text(json.dumps({"ts": 111, "beat_at": 111,
                                  "last_ok_at": 111}))
        self.mode.write_text("fail")
        self.run_hook()
        data = json.loads(hb.read_text())
        self.assertEqual(data["last_ok_at"], 111)
        self.assertGreater(data["beat_at"], 111)

    def test_crafted_button_text_no_stop_injection(self):
        reg = {"entries": {"validtoken123456": {
            "action": "export_md:doesnotexist1", "chat_id": OWNER,
            "message_id": 7, "expires_at": time.time() + 600,
            "used_at": None}}}
        (self.bridge / "queue/callback-registry.json").write_text(
            json.dumps(reg))
        self.mode.write_text("callback")
        r = self.run_hook()
        time.sleep(1.5)  # mechanical runs in background
        self.assertFalse((self.bridge / "queue/stop.json").exists(),
                         r.stdout + r.stderr)
