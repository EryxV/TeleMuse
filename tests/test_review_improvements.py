"""Regression tests for code-review and security-audit improvements."""
import argparse
import importlib.util
import io
import json
import os
import pathlib
import subprocess
import sys
import tempfile
import unittest
import zipfile
from unittest import mock

ROOT = pathlib.Path(__file__).resolve().parents[1]
OWNER = 111222333


def load(name, path):
    spec = importlib.util.spec_from_file_location(name, path)
    mod = importlib.util.module_from_spec(spec)
    sys.modules[name] = mod
    spec.loader.exec_module(mod)
    return mod


HELPER = load("tg_helper_imp", ROOT / "custom-connectors/custom.telegram-bot/bin/telegram_bot.py")
REPLY = load("tg_reply_imp", ROOT / "bin/reply.py")
MECH = load("tg_mech_imp", ROOT / "bin/mechanical.py")
REACTIONS = load("tg_react_imp", ROOT / "bin/reactions.py")
MB = load("tg_mb_imp", ROOT / "bin/memory_bridge.py")
DOC = load("tg_doc_imp", ROOT / "bin/doc-extract.py")
MF = load("tg_mf_imp", ROOT / "bin/media-fetch.py")
QS = load("tg_qs_imp", ROOT / "bin/queue_store.py")


def make_base(owner=OWNER):
    td = tempfile.mkdtemp(prefix="telemuse-imp-")
    base = pathlib.Path(td)
    (base / "queue").mkdir()
    (base / "state").mkdir()
    (base / "media").mkdir()
    (base / "config.json").write_text(json.dumps({
        "bot_username": "TestBot",
        "security": {"dm_only": True, "owner_id": owner,
                     "allowed_group_ids": []},
        "polling": {"allowed_updates": ["message", "callback_query"]},
    }))
    return base


class LeadingDashArgparse(unittest.TestCase):
    def test_reply_uses_equals_for_leading_dash_text(self):
        base = make_base()
        calls = []

        def runner(argv, timeout=120):
            calls.append(list(argv))
            return 0, {"ok": True, "result": {"message_id": 50}}, ""

        args = argparse.Namespace(
            chat_id=OWNER, message_id=1, batch_ids="b1",
            text="--help", user_text="-v", messages_json=None,
            buttons_json=None, callback_id=None, callback_message_id=None,
            tg_date=1000.0, landed_at=1001.0, woken_at=1002.0,
            rich=False, quote=False, export_buttons=False, media_kind=None,
        )
        rc, out = REPLY.do_reply(args, base_dir=str(base), runner=runner)
        self.assertEqual(rc, 0, out)
        send = [c for c in calls if "send-message" in c][0]
        self.assertIn("--text=--help", send)
        rec_user = [c for c in calls if any("record-state.py" in a for a in c) and "user" in c][0]
        self.assertIn("--text=-v", rec_user)


class CallbackTokenLeak(unittest.TestCase):
    def test_send_rich_fallback_drops_orphaned_tokens(self):
        with tempfile.TemporaryDirectory() as td:
            orig_reg, orig_ledger = HELPER.CALLBACK_REGISTRY, HELPER.LEDGER_PATH
            HELPER.CALLBACK_REGISTRY = os.path.join(td, "cb.json")
            HELPER.LEDGER_PATH = os.path.join(td, "ledger.json")
            try:
                def fake_call(method, payload=None, **kw):
                    if method == "sendRichMessage":
                        return {"ok": False, "error_code": 400, "description": "bad"}
                    return {"ok": True, "result": {"message_id": 77}}

                with mock.patch.object(HELPER, "call", side_effect=fake_call):
                    res = HELPER.send_rich(
                        OWNER, "hello", idempotency_key="rich-fb-1",
                        buttons=[[{"text": "OK", "action": "ok"}]],
                    )
                self.assertTrue(res["ok"])
                reg = json.loads(pathlib.Path(HELPER.CALLBACK_REGISTRY).read_text())
                entries = reg["entries"]
                # Only the fallback's single delivered token should remain bound.
                self.assertEqual(len(entries), 1)
                only = next(iter(entries.values()))
                self.assertEqual(only["message_id"], 77)
            finally:
                HELPER.CALLBACK_REGISTRY = orig_reg
                HELPER.LEDGER_PATH = orig_ledger


class UploadAutoIdempotency(unittest.TestCase):
    def test_outside_root_rejected_before_reading_file(self):
        with tempfile.TemporaryDirectory() as td:
            ws = pathlib.Path(td) / "workspace"
            allowed = ws / "outbox"
            allowed.mkdir(parents=True)
            outside = pathlib.Path(td) / "outside.txt"
            outside.write_text("secret")
            cfg = pathlib.Path(td) / "config.json"
            cfg.write_text(json.dumps({
                "security": {"owner_id": OWNER, "allowed_send_roots": [str(allowed)]}
            }))
            with mock.patch.dict(os.environ, {"HOME": td}):
                orig_cfg = HELPER.BRIDGE_CONFIG
                HELPER.BRIDGE_CONFIG = str(cfg)
                try:
                    with self.assertRaises(SystemExit) as ctx:
                        HELPER.upload_file(
                            "sendDocument", "document", OWNER, str(outside), None,
                            auto_idempotency=True,
                        )
                    self.assertEqual(ctx.exception.code, 2)
                finally:
                    HELPER.BRIDGE_CONFIG = orig_cfg


class StopMarkerAndRecordState(unittest.TestCase):
    def test_mechanical_write_stop_marker_has_landed_at_and_lock(self):
        base = make_base()
        marker = MECH.write_stop_marker(str(base), OWNER, 10, 1000.0, landed_at=1001.5)
        self.assertEqual(marker["landed_at"], 1001.5)
        self.assertTrue((base / "queue" / "stop.json.lock").exists())

    def test_record_state_fails_closed_when_owner_missing(self):
        base = make_base(owner=None)
        proc = subprocess.run(
            [sys.executable, "-S", str(ROOT / "bin/record-state.py"),
             "--record", "--chat-id", str(OWNER), "--message-id", "1",
             "--role", "user", "--text=hi",
             "--state-dir", str(base / "state"),
             "--config", str(base / "config.json")],
            capture_output=True, text=True,
        )
        self.assertNotEqual(proc.returncode, 0)
        self.assertIn("fail-closed", proc.stderr)


class ReactionsWordBoundary(unittest.TestCase):
    def test_no_false_substring_collisions(self):
        self.assertEqual(REACTIONS.choose_reaction({"text": "کدوم بهتره؟"}), "🤔")
        self.assertEqual(REACTIONS.choose_reaction({"text": "درستش کن"}), "🫡")
        self.assertEqual(REACTIONS.choose_reaction({"text": "this book is great"}), "👍")
        self.assertEqual(REACTIONS.choose_reaction({"text": "look at that"}), "👍")
        # Positive matches must still work.
        self.assertEqual(REACTIONS.choose_reaction({"text": "این کد باگ داره"}), "👨‍💻")
        self.assertEqual(REACTIONS.choose_reaction({"text": "تولدمه"}), "🎉")
        self.assertEqual(REACTIONS.choose_reaction({"text": "ok"}), "👌")


class ReactionsParity(unittest.TestCase):
    def test_allowed_reactions_sets_identical(self):
        self.assertEqual(HELPER.ALLOWED_REACTIONS, REACTIONS.ALLOWED_REACTIONS)


class MemoryBridgeHardening(unittest.TestCase):
    def test_digest_keeps_learned_section_in_middle(self):
        with tempfile.TemporaryDirectory() as td:
            mem = pathlib.Path(td) / "MEMORY.md"
            content = (
                "# Top\n" + ("A" * 4000)
                + "\n\n## Learned via Telegram\n- [2026-12-27, Telegram] KEEP_ME_RULE (the owner: «keep»)\n"
                + "\n## Tail\n" + ("Z" * 5000)
            )
            mem.write_text(content, encoding="utf-8")
            d = MB.digest(str(mem), cap=6000)
            self.assertTrue(d["truncated"])
            self.assertIn("KEEP_ME_RULE", d["text"])

    def test_dedupe_does_not_match_unrelated_substring(self):
        base = make_base()
        mem = base / "MEMORY.md"
        mem.write_text("# Memory\n- Never use Persian numerals\n", encoding="utf-8")
        (base / "queue/pending.json").write_text(json.dumps([{
            "messages": [{"message_id": 5, "chat_id": OWNER, "from_id": OWNER,
                          "text": "please use Persian"}],
        }]), encoding="utf-8")
        rc, out = MB.remember(
            {"chat_id": OWNER, "message_id": 5,
             "quote": "use Persian", "note": "use Persian"},
            base_dir=str(base), memory_file=str(mem),
        )
        self.assertEqual(rc, 0)
        self.assertFalse(out["deduped"])

    def test_secret_regex_blocks_api_keys_and_persian(self):
        base = make_base()
        mem = base / "MEMORY.md"
        mem.write_text("# Memory\n", encoding="utf-8")
        for secret in ("sk-abcdefghijklmnopqrstuvwxyz", "رمز: 123456"):
            (base / "queue/pending.json").write_text(json.dumps([{
                "messages": [{"message_id": 9, "chat_id": OWNER, "from_id": OWNER,
                              "text": secret}],
            }]), encoding="utf-8")
            rc, _ = MB.remember(
                {"chat_id": OWNER, "message_id": 9, "quote": secret, "note": secret},
                base_dir=str(base), memory_file=str(mem),
            )
            self.assertEqual(rc, 2)


class DocExtractHardening(unittest.TestCase):
    def test_pptx_natural_slide_order_and_script_strip(self):
        with tempfile.TemporaryDirectory() as td:
            media = pathlib.Path(td) / "media"
            media.mkdir()
            p = media / "deck.pptx"
            with zipfile.ZipFile(p, "w") as zf:
                zf.writestr("ppt/slides/slide10.xml", "<a:t>TEN</a:t>")
                zf.writestr("ppt/slides/slide2.xml", "<a:t>TWO</a:t>")
                zf.writestr("ppt/slides/slide1.xml", "<a:t>ONE</a:t>")
            out = DOC.extract(str(p), media_dir=str(media))
            txt = pathlib.Path(out["text_path"]).read_text(encoding="utf-8")
            self.assertLess(txt.index("ONE"), txt.index("TWO"))
            self.assertLess(txt.index("TWO"), txt.index("TEN"))
            cleaned = DOC._xml_texts(b"<html><style>body{}</style><script>x()</script><p>Hi</p></html>", 100)
            self.assertEqual(cleaned, "Hi")

    def test_zip_member_stream_cap(self):
        with tempfile.TemporaryDirectory() as td:
            media = pathlib.Path(td) / "media"
            media.mkdir()
            p = media / "big.pptx"
            with zipfile.ZipFile(p, "w") as zf:
                zf.writestr("ppt/slides/slide1.xml", "<a:t>ok</a:t>")
            orig_cap = DOC.MAX_ZIP_MEMBER_BYTES
            orig_zipfile = DOC.zipfile.ZipFile

            class OversizeStreamZip(orig_zipfile):
                def open(self, name, mode="r", pwd=None, *, force_zip64=False):
                    return io.BytesIO(b"X" * 500)

            DOC.MAX_ZIP_MEMBER_BYTES = 100
            try:
                with mock.patch.object(DOC.zipfile, "ZipFile", OversizeStreamZip):
                    with self.assertRaisesRegex(ValueError, "over cap"):
                        DOC.extract(str(p), media_dir=str(media))
            finally:
                DOC.MAX_ZIP_MEMBER_BYTES = orig_cap


class MediaFetchHardening(unittest.TestCase):
    def test_truncated_utf8_rejected(self):
        with tempfile.TemporaryDirectory() as td:
            p = pathlib.Path(td) / "bad.txt"
            # Invalid UTF-8 and unprintable in cp1256 (fails both paths).
            p.write_bytes(b"hello \x01\x02\x03\x04\x05\xff")
            self.assertFalse(MF._magic_ok(str(p), ".txt"))


class LatencyOptimizations(unittest.TestCase):
    def test_enqueue_and_claim_atomic(self):
        base = make_base()
        batch = {
            "batch_id": "b1", "chat_id": OWNER, "message_thread_id": None,
            "landed_at": 1000, "messages": [{
                "message_id": 1, "chat_id": OWNER, "from_id": OWNER,
                "chat_type": "private", "text": "hi", "tg_date": 1000,
                "event_id": f"tg:TestBot:{OWNER}:1",
            }], "callbacks": [],
        }
        proc = subprocess.run(
            [sys.executable, "-S", str(ROOT / "bin/queue_store.py"),
             "--queue-dir", str(base / "queue"), "enqueue-and-claim",
             "--now", "1001", "--owner-id", str(OWNER)],
            input=json.dumps([batch]), capture_output=True, text=True,
        )
        self.assertEqual(proc.returncode, 0, proc.stderr)
        claimed = json.loads(proc.stdout)
        self.assertEqual(len(claimed), 1)
        self.assertEqual(claimed[0]["status"], "PROCESSING")
        self.assertEqual(claimed[0]["lease_epoch"], 1)

    def test_keepalive_rejects_foreign_host_and_redirects(self):
        with self.assertRaisesRegex(RuntimeError, "disallowed endpoint"):
            HELPER._https_request("https://evil.example/botX/getMe", None, {}, 5)
        with self.assertRaisesRegex(RuntimeError, "disallowed endpoint"):
            HELPER._https_request("http://api.telegram.org/botX/getMe", None, {}, 5)

        class FakeResp:
            status = 302
            will_close = False
            def read(self, n=-1): return b""

        class FakeConn:
            def request(self, *a, **kw): pass
            def getresponse(self): return FakeResp()
            def close(self): pass

        with mock.patch.object(HELPER, "_keepalive_conn", return_value=FakeConn()):
            with self.assertRaisesRegex(RuntimeError, "redirect refused"):
                HELPER._https_request("https://api.telegram.org/botX/getMe", None, {}, 5)

    def test_status_passes_initial_delay_to_typing_keeper(self):
        src = (ROOT / "bin/status.py").read_text(encoding="utf-8")
        self.assertIn('"--initial-delay"', src)
        tk_src = (ROOT / "bin/typing_keeper.py").read_text(encoding="utf-8")
        self.assertIn("inproc_call", tk_src)

    def test_warm_wait_respects_disabled_config(self):
        base = make_base()
        cfg = json.loads((base / "config.json").read_text())
        cfg["companions"] = {"warm_enabled": False}
        (base / "config.json").write_text(json.dumps(cfg))
        proc = subprocess.run(
            ["bash", str(ROOT / "bin/warm-wait.sh"),
             "--worker-id", "w1", "--queue-dir", str(base / "queue")],
            capture_output=True, text=True, timeout=10,
        )
        self.assertEqual(proc.returncode, 4)
        self.assertFalse((base / "queue/warm.json").exists())

    def test_warm_wait_claims_compact_batch_and_cleans_marker(self):
        base = make_base()
        cfg = json.loads((base / "config.json").read_text())
        cfg["companions"] = {"warm_enabled": True, "warm_idle_secs": 3, "warm_total_secs": 5}
        (base / "config.json").write_text(json.dumps(cfg))
        batch = {
            "batch_id": "bw1", "chat_id": OWNER, "message_thread_id": None,
            "status": "PENDING", "landed_at": 1000,
            "messages": [{
                "message_id": 1, "chat_id": OWNER, "from_id": OWNER,
                "chat_type": "private", "text": "سلام", "media_kind": "text",
                "tg_date": 1000, "is_forwarded": False, "is_album": False,
                "photo_file_id": "", "sticker_file_id": "", "new_chat_members": [],
                "event_id": f"tg:TestBot:{OWNER}:1",
            }], "callbacks": [],
        }
        (base / "queue/pending.json").write_text(json.dumps([batch]))
        proc = subprocess.run(
            ["bash", str(ROOT / "bin/warm-wait.sh"),
             "--worker-id", "w1", "--queue-dir", str(base / "queue")],
            capture_output=True, text=True, timeout=10,
        )
        self.assertEqual(proc.returncode, 0, proc.stderr)
        claimed = json.loads(proc.stdout)
        self.assertEqual(len(claimed), 1)
        self.assertNotIn("photo_file_id", claimed[0]["messages"][0])
        self.assertNotIn("new_chat_members", claimed[0]["messages"][0])
        self.assertFalse((base / "queue/warm.json").exists())

    def test_prompt_slimmed_and_media_recipes_exists(self):
        tpl = json.loads((ROOT / "hooks/telegram-bridge.template.json").read_text(encoding="utf-8"))
        prompt = tpl["prompt"]
        self.assertLess(len(prompt), 3500)
        self.assertIn("MEDIA_RECIPES.md", prompt)
        self.assertIn("warm-wait.sh", prompt)
        self.assertTrue((ROOT / "MEDIA_RECIPES.md").is_file())


class NewBridgeFeatures(unittest.TestCase):
    def test_memory_mechanical_command_and_redaction(self):
        base = make_base()
        mem = base / "MEMORY.md"
        mem.write_text(
            "# Memory\n\n## Learned via Telegram\n"
            "- [2026-12-27, Telegram] Always reply concise (the owner: «کوتاه بگو»)\n"
            "- [2026-12-26, Telegram] bad 123456:ABCDEFGHIJKLMNOPQRSTUVWXYZ123456\n",
            encoding="utf-8",
        )
        txt = MECH.learned_memory_text(str(base), memory_file=str(mem))
        self.assertIn("Always reply concise", txt)
        self.assertNotIn("ABCDEFGHIJKLMNOPQRSTUVWXYZ123456", txt)
        self.assertIn("[redacted-token]", txt)
        proc = subprocess.run(
            [sys.executable, "-S", str(ROOT / "bin/router.py"),
             "--bot-id", "TestBot", "--base-dir", str(base),
             "--config", str(base / "config.json"), "--now", "2000"],
            input=json.dumps([{
                "chat_id": OWNER, "from_id": OWNER, "chat_type": "private",
                "message_id": 55, "text": "/memory", "media_kind": "text",
                "tg_date": 1999, "from_is_bot": False, "is_edited": False,
                "message_thread_id": None,
            }]), capture_output=True, text=True,
        )
        self.assertEqual(proc.returncode, 0, proc.stderr)
        out = json.loads(proc.stdout)
        self.assertEqual([m["mechanical_command"] for m in out["mechanical"]], ["memory"])

    def test_queue_info_reports_dead_letter_paused_and_warm(self):
        base = make_base()
        (base / "queue/dead_letter.jsonl").write_text('{"batch_id":"d1"}\n{"batch_id":"d2"}\n')
        (base / "queue/bridge.stop").write_text("paused")
        (base / "queue/warm.json").write_text(json.dumps({"last_heartbeat": 1995}))
        info = MECH.queue_info(str(base), now=2000)
        self.assertEqual(info["DEAD_LETTER"], 2)
        self.assertTrue(info["paused"])
        self.assertTrue(info["warm_active"])
        status_txt = MECH.build_text("status", str(base), now=2000,
                                     runner=lambda *a, **kw: (0, None))
        self.assertIn("بایگانی ناموفق: 2", status_txt)
        self.assertIn("bridge.stop", status_txt)
        self.assertIn("فعال", status_txt)
        ping_txt = MECH.build_text("ping", str(base), tg_date=1999, now=2000,
                                   runner=lambda *a, **kw: (0, None))
        self.assertNotIn("dead-letter", ping_txt)
        self.assertIn("پینگ", ping_txt)

    def test_inbound_text_burst_debounce_and_bypasses(self):
        base = make_base()
        b_text = {
            "batch_id": "bt1", "chat_id": OWNER, "message_thread_id": None,
            "landed_at": 1000, "landed_ts": 1000.0,
            "messages": [{"message_id": 1, "chat_id": OWNER, "from_id": OWNER,
                          "chat_type": "private", "text": "سلام", "media_kind": "text",
                          "event_id": f"tg:TestBot:{OWNER}:1"}], "callbacks": [],
        }
        # Within debounce window (1.0s < 2.0s): held back.
        r1 = subprocess.run(
            [sys.executable, "-S", str(ROOT / "bin/queue_store.py"),
             "--queue-dir", str(base / "queue"), "enqueue-and-claim",
             "--now", "1001", "--owner-id", str(OWNER), "--debounce-secs", "2"],
            input=json.dumps([b_text]), capture_output=True, text=True,
        )
        self.assertEqual(r1.returncode, 1)
        self.assertEqual(json.loads(r1.stdout), [])
        # Once debounce elapses (1003 - 1000 >= 2): claimed.
        r2 = subprocess.run(
            [sys.executable, "-S", str(ROOT / "bin/queue_store.py"),
             "--queue-dir", str(base / "queue"), "claim-pending",
             "--now", "1003", "--owner-id", str(OWNER), "--debounce-secs", "2"],
            capture_output=True, text=True,
        )
        self.assertEqual(r2.returncode, 0, r2.stderr)
        self.assertEqual(len(json.loads(r2.stdout)), 1)
        # Finish bt1 so per-chat ordering allows bc1 through.
        subprocess.run(
            [sys.executable, "-S", str(ROOT / "bin/queue_store.py"),
             "--queue-dir", str(base / "queue"), "mark-done", "bt1"],
            capture_output=True, text=True, check=True,
        )
        # Command bypasses debounce immediately.
        b_cmd = {
            "batch_id": "bc1", "chat_id": OWNER, "message_thread_id": None,
            "landed_at": 2000, "landed_ts": 2000.0,
            "messages": [{"message_id": 2, "chat_id": OWNER, "from_id": OWNER,
                          "chat_type": "private", "text": "/custom", "media_kind": "text",
                          "event_id": f"tg:TestBot:{OWNER}:2"}], "callbacks": [],
        }
        r3 = subprocess.run(
            [sys.executable, "-S", str(ROOT / "bin/queue_store.py"),
             "--queue-dir", str(base / "queue"), "enqueue-and-claim",
             "--now", "2000", "--owner-id", str(OWNER), "--debounce-secs", "5"],
            input=json.dumps([b_cmd]), capture_output=True, text=True,
        )
        self.assertEqual(r3.returncode, 0, r3.stderr)
        self.assertEqual(len(json.loads(r3.stdout)), 1)

    def test_send_draft_rejects_zero_draft_id(self):
        base = make_base()
        env = dict(os.environ, HOME=str(base))
        # Place config at expected BRIDGE_CONFIG inside fake HOME.
        tb = base / "workspace/telegram-bridge"
        tb.mkdir(parents=True)
        (tb / "config.json").write_text((base / "config.json").read_text())
        proc = subprocess.run(
            [sys.executable, "-S",
             str(ROOT / "custom-connectors/custom.telegram-bot/bin/telegram_bot.py"),
             "send-draft", "--chat-id", str(OWNER), "--draft-id", "0", "--text=hi"],
            capture_output=True, text=True, env=env,
        )
        self.assertEqual(proc.returncode, 2)
        self.assertIn("non-zero", proc.stderr)

    def test_hook_polling_hardening(self):
        hook = (ROOT / "hooks/telegram-bridge.template.sh").read_text(encoding="utf-8")
        # 1. Lease loop caps poll timeout so it never overruns script_timeout_secs=600.
        self.assertIn("TG_LEASE_REMAINING", hook)
        self.assertIn("_lease_elapsed < 565", hook)
        # 2. Outage backoff (sleep 3) applies only on actual fetch failure.
        self.assertIn("#TM_FETCH_FAIL", hook)
        self.assertIn("if (( _fetch_failed == 1 )); then", hook)
        # 3. Corrupt queue exits lease loop immediately instead of spinning 9 min.
        self.assertIn('!= *"queue claim failed"*', hook)
        # 4. Warm check also runs on count == 0 polls (prevents batch stealing).
        self.assertIn("WARM_CHECKED", hook)

    def test_keepalive_replaces_idle_socket(self):
        fake1 = mock.Mock()
        fake2 = mock.Mock()
        with mock.patch.object(HELPER.http.client, "HTTPSConnection", side_effect=[fake1, fake2]):
            HELPER._reset_keepalive_conn()
            c1 = HELPER._keepalive_conn(10)
            self.assertIs(c1, fake1)
            # Within idle window: reused.
            c1b = HELPER._keepalive_conn(10)
            self.assertIs(c1b, fake1)
            # Past KEEPALIVE_IDLE_SECS: closed and replaced proactively.
            HELPER._TLS_LOCAL.last_used -= HELPER.KEEPALIVE_IDLE_SECS + 1.0
            c2 = HELPER._keepalive_conn(10)
            self.assertIs(c2, fake2)
            fake1.close.assert_called_once()
            HELPER._reset_keepalive_conn()

    def test_keepalive_uses_https_proxy_tunnel(self):
        def _clean_env(**extra):
            env = {k: v for k, v in os.environ.items()
                   if k.lower() not in ("https_proxy", "http_proxy", "no_proxy", "all_proxy")}
            env.update(extra)
            return env

        # Direct when no https_proxy is set.
        with mock.patch.dict(os.environ, _clean_env(), clear=True), \
             mock.patch.object(HELPER.http.client, "HTTPSConnection") as hc:
            HELPER._reset_keepalive_conn()
            conn = HELPER._keepalive_conn(15)
            hc.assert_called_once_with("api.telegram.org", 443, timeout=15)
            conn.set_tunnel.assert_not_called()
            HELPER._reset_keepalive_conn()

        # Routes through HTTP CONNECT proxy with percent-encoded creds.
        with mock.patch.dict(
            os.environ,
            _clean_env(https_proxy="http://user%40a:p%3Ass@127.0.0.1:8888"),
            clear=True,
        ), mock.patch.object(HELPER.http.client, "HTTPSConnection") as hc:
            HELPER._reset_keepalive_conn()
            conn = HELPER._keepalive_conn(15)
            hc.assert_called_once_with("127.0.0.1", 8888, timeout=15)
            import base64
            expected_auth = "Basic " + base64.b64encode(b"user@a:p:ss").decode("ascii")
            conn.set_tunnel.assert_called_once_with(
                "api.telegram.org", 443,
                headers={"Proxy-Authorization": expected_auth},
            )
            HELPER._reset_keepalive_conn()

        # Uppercase HTTPS_PROXY respected; lowercase https_proxy takes precedence.
        with mock.patch.dict(
            os.environ,
            _clean_env(HTTPS_PROXY="http://upper-proxy:3128"),
            clear=True,
        ), mock.patch.object(HELPER.http.client, "HTTPSConnection") as hc:
            HELPER._reset_keepalive_conn()
            conn = HELPER._keepalive_conn(15)
            hc.assert_called_once_with("upper-proxy", 3128, timeout=15)
            conn.set_tunnel.assert_called_once_with("api.telegram.org", 443, headers={})
            HELPER._reset_keepalive_conn()

        with mock.patch.dict(
            os.environ,
            _clean_env(HTTPS_PROXY="http://upper-proxy:3128", https_proxy="http://lower-proxy:3129"),
            clear=True,
        ), mock.patch.object(HELPER.http.client, "HTTPSConnection") as hc:
            HELPER._reset_keepalive_conn()
            conn = HELPER._keepalive_conn(15)
            hc.assert_called_once_with("lower-proxy", 3129, timeout=15)
            conn.set_tunnel.assert_called_once_with("api.telegram.org", 443, headers={})
            HELPER._reset_keepalive_conn()

        # Rotating proxy URL closes and replaces the cached keep-alive socket.
        fake1, fake2 = mock.Mock(), mock.Mock()
        with mock.patch.object(HELPER.http.client, "HTTPSConnection", side_effect=[fake1, fake2]) as hc:
            HELPER._reset_keepalive_conn()
            with mock.patch.dict(os.environ, _clean_env(https_proxy="http://proxy-a:3128"), clear=True):
                c1 = HELPER._keepalive_conn(15)
            with mock.patch.dict(os.environ, _clean_env(https_proxy="http://proxy-b:3128"), clear=True):
                c2 = HELPER._keepalive_conn(15)
            self.assertIs(c1, fake1)
            self.assertIs(c2, fake2)
            fake1.close.assert_called_once()
            self.assertEqual(hc.call_count, 2)
            HELPER._reset_keepalive_conn()

        # Bare host:port, IPv6 proxy, and no_proxy bypass.
        with mock.patch.dict(os.environ, _clean_env(https_proxy="127.0.0.1:8081"), clear=True), \
             mock.patch.object(HELPER.http.client, "HTTPSConnection") as hc:
            HELPER._reset_keepalive_conn()
            conn = HELPER._keepalive_conn(15)
            hc.assert_called_once_with("127.0.0.1", 8081, timeout=15)
            conn.set_tunnel.assert_called_once_with("api.telegram.org", 443, headers={})
            HELPER._reset_keepalive_conn()

        with mock.patch.dict(os.environ, _clean_env(https_proxy="http://[::1]:8082"), clear=True), \
             mock.patch.object(HELPER.http.client, "HTTPSConnection") as hc:
            HELPER._reset_keepalive_conn()
            conn = HELPER._keepalive_conn(15)
            hc.assert_called_once_with("::1", 8082, timeout=15)
            conn.set_tunnel.assert_called_once_with("api.telegram.org", 443, headers={})
            HELPER._reset_keepalive_conn()

        with mock.patch.dict(
            os.environ,
            _clean_env(https_proxy="http://127.0.0.1:8888", NO_PROXY="api.telegram.org"),
            clear=True,
        ), mock.patch.object(HELPER.http.client, "HTTPSConnection") as hc:
            HELPER._reset_keepalive_conn()
            conn = HELPER._keepalive_conn(15)
            hc.assert_called_once_with("api.telegram.org", 443, timeout=15)
            conn.set_tunnel.assert_not_called()
            HELPER._reset_keepalive_conn()

        # Unsupported or malformed proxy URL fails closed (never connects directly).
        for bad in ("socks5://127.0.0.1:1080", "http://127.0.0.1:notaport"):
            with mock.patch.dict(os.environ, _clean_env(https_proxy=bad), clear=True), \
                 mock.patch.object(HELPER.http.client, "HTTPSConnection") as hc:
                HELPER._reset_keepalive_conn()
                with self.assertRaises(RuntimeError):
                    HELPER._keepalive_conn(15)
                hc.assert_not_called()

    def test_keepalive_proxy_tunnel_end_to_end_reuse(self):
        import base64
        import shutil
        import socket
        import ssl
        import threading
        if not shutil.which("openssl"):
            self.skipTest("openssl not installed")

        tmp = tempfile.mkdtemp(prefix="tm-proxy-")
        self.addCleanup(shutil.rmtree, tmp, True)
        cert = os.path.join(tmp, "cert.pem")
        key = os.path.join(tmp, "key.pem")
        subprocess.run(
            [
                "openssl", "req", "-x509", "-newkey", "rsa:2048", "-nodes",
                "-keyout", key, "-out", cert, "-days", "1",
                "-subj", "/CN=api.telegram.org",
                "-addext", "subjectAltName=DNS:api.telegram.org",
            ],
            check=True, capture_output=True,
        )
        server_ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        server_ctx.load_cert_chain(cert, key)
        seen_connects = []
        seen_requests = []
        stop_evt = threading.Event()
        srv = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        srv.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        srv.bind(("127.0.0.1", 0))
        srv.listen(4)
        srv.settimeout(0.5)
        proxy_port = srv.getsockname()[1]

        def handle(client):
            tls_sock = None
            try:
                head = b""
                while b"\r\n\r\n" not in head:
                    chunk = client.recv(4096)
                    if not chunk:
                        return
                    head += chunk
                seen_connects.append(head.decode("latin-1"))
                client.sendall(b"HTTP/1.1 200 Connection Established\r\n\r\n")
                tls_sock = server_ctx.wrap_socket(client, server_side=True)
                while not stop_evt.is_set():
                    req_buf = b""
                    while b"\r\n\r\n" not in req_buf:
                        chunk = tls_sock.recv(4096)
                        if not chunk:
                            return
                        req_buf += chunk
                    seen_requests.append(req_buf.decode("latin-1"))
                    body = b'{"ok":true,"result":{"username":"proxy_bot"}}'
                    resp = (
                        b"HTTP/1.1 200 OK\r\n"
                        b"Content-Type: application/json\r\n"
                        b"Connection: keep-alive\r\n"
                        + f"Content-Length: {len(body)}\r\n\r\n".encode("ascii")
                        + body
                    )
                    tls_sock.sendall(resp)
            except OSError:
                pass
            finally:
                if tls_sock is not None:
                    try:
                        tls_sock.close()
                    except OSError:
                        pass
                try:
                    client.close()
                except OSError:
                    pass

        threads = []

        def accept_loop():
            while not stop_evt.is_set():
                try:
                    cli, _ = srv.accept()
                except socket.timeout:
                    continue
                except OSError:
                    break
                t = threading.Thread(target=handle, args=(cli,), daemon=True)
                t.start()
                threads.append(t)

        acceptor = threading.Thread(target=accept_loop, daemon=True)
        acceptor.start()
        try:
            env = {k: v for k, v in os.environ.items()
                   if k.lower() not in ("https_proxy", "http_proxy", "no_proxy", "all_proxy")}
            env["https_proxy"] = f"http://muse:s3cr3t@127.0.0.1:{proxy_port}"
            env["SSL_CERT_FILE"] = cert
            HELPER._reset_keepalive_conn()
            with mock.patch.dict(os.environ, env, clear=True), \
                 mock.patch.object(
                     HELPER, "dynamic_credential_entry",
                     return_value={"surrogate": "hsurr:abc123"},
                 ):
                r1 = HELPER.call("getMe", http_timeout=5)
                r2 = HELPER.call("getMe", http_timeout=5)
                # After idle expiry, opens a fresh tunnel through the proxy.
                HELPER._TLS_LOCAL.last_used -= HELPER.KEEPALIVE_IDLE_SECS + 1.0
                r3 = HELPER.call("getMe", http_timeout=5)
            HELPER._reset_keepalive_conn()
        finally:
            stop_evt.set()
            srv.close()
            for t in threads:
                t.join(timeout=1)
            acceptor.join(timeout=1)

        expected_auth = "Basic " + base64.b64encode(b"muse:s3cr3t").decode("ascii")
        self.assertTrue(r1["ok"] and r2["ok"] and r3["ok"])
        self.assertEqual(len(seen_connects), 2)
        for ch in seen_connects:
            self.assertTrue(ch.startswith("CONNECT api.telegram.org:443 HTTP/1.1\r\n"))
            self.assertIn(f"Proxy-Authorization: {expected_auth}\r\n", ch)
        self.assertEqual(len(seen_requests), 3)
        for req in seen_requests:
            self.assertTrue(req.startswith("GET /bothsurr:abc123/getMe HTTP/1.1\r\n"))
            self.assertIn("Host: api.telegram.org\r\n", req)
            self.assertNotIn("Proxy-Authorization", req)

    def test_morinohikari_borrowed_hardening(self):
        # 1. Bounded API response size protects against oversized responses.
        class HugeResp:
            status = 200
            will_close = False
            def read(self, n=-1):
                return b"x" * (HELPER.MAX_RESPONSE_BYTES + 1)

        class HugeConn:
            def request(self, *a, **kw): pass
            def getresponse(self): return HugeResp()
            def close(self): pass

        with mock.patch.object(HELPER, "_keepalive_conn", return_value=HugeConn()):
            with self.assertRaisesRegex(RuntimeError, "response too large"):
                HELPER._https_request("https://api.telegram.org/botX/getMe", None, {}, 5)

        # 2. 409 Conflict returns immediately without retrying.
        calls = []
        def fake_409(*a, **kw):
            calls.append(1)
            return 409, b'{"ok":false,"error_code":409,"description":"Conflict"}'

        with mock.patch.object(HELPER, "dynamic_credential_entry", return_value={"surrogate": "hsurr:abc"}), \
             mock.patch.object(HELPER, "_https_request", side_effect=fake_409), \
             mock.patch.object(HELPER.time, "sleep") as slp:
            res = HELPER.call("getMe", retries=3)
        self.assertEqual(res.get("error_code"), 409)
        self.assertEqual(len(calls), 1)
        slp.assert_not_called()

        # 3. Float retry_after rounds up with cushion; 5xx backoff includes jitter.
        seq = iter([
            (429, b'{"ok":false,"error_code":429,"parameters":{"retry_after":1.2}}'),
            (502, b'{"ok":false,"error_code":502,"description":"Bad Gateway"}'),
            (200, b'{"ok":true,"result":{}}'),
        ])
        sleeps = []
        with mock.patch.object(HELPER, "dynamic_credential_entry", return_value={"surrogate": "hsurr:abc"}), \
             mock.patch.object(HELPER, "_https_request", side_effect=lambda *a, **kw: next(seq)), \
             mock.patch.object(HELPER.random, "uniform", return_value=0.4), \
             mock.patch.object(HELPER.time, "sleep", side_effect=sleeps.append):
            res = HELPER.call("getMe", retries=2, rate_retries=2)
        self.assertTrue(res["ok"])
        self.assertEqual(sleeps[0], 2.0)  # ceil(1.2 + 0.5)
        self.assertEqual(sleeps[1], 2.4)  # 2**1 + jitter(0.4)

        # 4. Richer _redact strips auth headers, proxy creds, and key=val secrets,
        # without mangling ordinary prose like "token expired".
        sample = (
            "Authorization: Bearer eyJhbGciOiJIUzI1NiJ9 "
            "http://muse:s3cr3t@127.0.0.1:8080 "
            "api_key=sk-123456 password: mypass token expired"
        )
        red = HELPER._redact(sample)
        self.assertNotIn("eyJhbGciOiJIUzI1NiJ9", red)
        self.assertNotIn("s3cr3t", red)
        self.assertNotIn("sk-123456", red)
        self.assertNotIn("mypass", red)
        self.assertIn("token expired", red)

        # 5. Code-fence-safe rtl_wrap prefixes mixed RTL lines and preserves code/Latin.
        raw = "API: سلام دنیا\nEnglish only\n```python\n# کامنت فارسی\nx = 1\n```\n\u200fقبلاً دارای نشانه"
        wrapped = HELPER.rtl_wrap(raw)
        lines = wrapped.split("\n")
        self.assertEqual(lines[0], "\u200fAPI: سلام دنیا")
        self.assertEqual(lines[1], "English only")
        self.assertEqual(lines[3], "# کامنت فارسی")
        self.assertEqual(lines[6], "\u200fقبلاً دارای نشانه")

    def test_multi_reply_orders_targets_and_partial_retry(self):
        base = make_base()
        # Enqueue one batch with two back-to-back messages in unsorted order.
        qdir = base / "queue"
        enq = subprocess.run(
            [sys.executable, "-S", str(ROOT / "bin/queue_store.py"),
             "--queue-dir", str(qdir), "enqueue-and-claim",
             "--now", "1000", "--owner-id", str(OWNER), "--limit", "10"],
            input=json.dumps([{
                "batch_id": "b_multi", "chat_id": OWNER,
                "messages": [
                    {"message_id": 103, "chat_id": OWNER, "from_id": OWNER, "text": "q3", "media_kind": "text", "tg_date": 1003},
                    {"message_id": 101, "chat_id": OWNER, "from_id": OWNER, "text": "q1", "media_kind": "text", "tg_date": 1001},
                    {"message_id": 102, "chat_id": OWNER, "from_id": OWNER, "text": "q2", "media_kind": "text", "tg_date": 1002},
                ],
                "callbacks": [],
            }]),
            capture_output=True, text=True, check=True,
        )
        claimed = json.loads(enq.stdout)
        self.assertEqual([m["message_id"] for m in claimed[0]["messages"]], [101, 102, 103])
        epoch = claimed[0]["lease_epoch"]

        # Attempt 1: 101 succeeds, 102 fails, 103 succeeds -> batch NOT acked!
        sent_order = []
        recorded = []
        acked_batches = []
        state_handled = set()

        def fake_runner_fail_102(argv, timeout=120):
            cmd = " ".join(argv)
            if "send-message" in argv:
                mid = argv[argv.index("--reply-to-message-id") + 1]
                sent_order.append(int(mid))
                if mid == "102":
                    return 1, {"ok": False, "error": "temp failure"}, ""
                return 0, {"ok": True, "message_ids": [900 + int(mid)]}, ""
            if "record-state.py" in cmd:
                mid = argv[argv.index("--message-id") + 1]
                role = argv[argv.index("--role") + 1]
                recorded.append((role, int(mid)))
                state_handled.add(f"m:{OWNER}:{mid}")
                return 0, {"ok": True}, ""
            if "queue_store.py" in cmd and "mark-done" in argv:
                acked_batches.append(argv)
                return 0, {"ok": True}, ""
            return 0, {"ok": True}, ""

        args = argparse.Namespace(
            chat_id=OWNER,
            batch_ids="b_multi",
            lease_epochs=f"b_multi:{epoch}",
            replies_json=json.dumps([
                {"message_id": 103, "text": "a3", "user_text": "q3", "tg_date": 1003},
                {"message_id": 101, "text": "a1", "user_text": "q1", "tg_date": 1001},
                {"message_id": 102, "text": "a2", "user_text": "q2", "tg_date": 1002},
            ]),
        )
        with mock.patch.object(
            REPLY, "load_state",
            side_effect=lambda *a, **kw: {"handled_message_ids": list(state_handled)},
        ):
            rc, out = REPLY.do_multi_reply(args, base_dir=str(base), runner=fake_runner_fail_102)
        self.assertEqual(rc, 1)
        self.assertFalse(out["acked"])
        self.assertEqual(sent_order, [101, 102, 103])  # strictly ascending
        self.assertEqual(acked_batches, [])  # batch NOT acked on partial failure!

        # Attempt 2 (retry): 101 & 103 are skipped as duplicates; only 102 is sent; batch acked!
        sent_retry = []
        def fake_runner_retry(argv, timeout=120):
            cmd = " ".join(argv)
            if "send-message" in argv:
                mid = int(argv[argv.index("--reply-to-message-id") + 1])
                sent_retry.append(mid)
                return 0, {"ok": True, "message_ids": [900 + mid]}, ""
            if "record-state.py" in cmd:
                mid = argv[argv.index("--message-id") + 1]
                state_handled.add(f"m:{OWNER}:{mid}")
                return 0, {"ok": True}, ""
            if "queue_store.py" in cmd and "mark-done" in argv:
                acked_batches.append(argv)
                return 0, {"ok": True}, ""
            return 0, {"ok": True}, ""

        with mock.patch.object(
            REPLY, "load_state",
            side_effect=lambda *a, **kw: {"handled_message_ids": list(state_handled)},
        ):
            rc2, out2 = REPLY.do_multi_reply(args, base_dir=str(base), runner=fake_runner_retry)
        self.assertEqual(rc2, 0)
        self.assertTrue(out2["ok"])
        self.assertTrue(out2["acked"])
        self.assertEqual(sent_retry, [102])  # never duplicates 101 or 103!
        self.assertEqual(len(acked_batches), 1)

    def test_single_reply_dup_guard_does_not_drop_unhandled_peer(self):
        base = make_base()
        sent = []
        def fake_runner(argv, timeout=120):
            if "send-message" in argv:
                sent.append(int(argv[argv.index("--reply-to-message-id") + 1]))
                return 0, {"ok": True, "message_ids": [777]}, ""
            return 0, {"ok": True}, ""

        args = argparse.Namespace(
            chat_id=OWNER, message_id=101, batch_ids="b1",
            text="merged", animation_file=None, user_text="q1",
            messages_json=json.dumps([
                {"message_id": 101, "user_text": "q1"},
                {"message_id": 102, "user_text": "q2"},
            ]),
            buttons_json=None, callback_id=None, callback_message_id=None,
            origin_message_id=None, lease_epochs=None,
            tg_date=100, landed_at=100, woken_at=100,
            rich=False, quote=False, export_buttons=False, reaction=None, media_kind="text",
        )
        # 101 was handled earlier, 102 was NOT: must NOT short-circuit as duplicate.
        with mock.patch.object(
            REPLY, "load_state",
            return_value={"handled_message_ids": [f"m:{OWNER}:101"]},
        ):
            rc, out = REPLY.do_reply(args, base_dir=str(base), runner=fake_runner)
        self.assertEqual(rc, 0)
        self.assertFalse(out["duplicate"])
        self.assertEqual(sent, [101])

    def test_debounce_integer_now_and_hook_multi_reply_hints(self):
        # Integer `now` slightly behind float `landed_ts` must use `landed_at`
        # instead of creating a negative age that doubles debounce latency.
        pending = [{
            "batch_id": "b1", "chat_id": OWNER, "status": "PENDING",
            "landed_at": 1000, "landed_ts": 1000.8,
            "messages": [{"message_id": 1, "media_kind": "text", "text": "hi"}],
            "callbacks": [],
        }]
        self.assertFalse(QS._text_burst_debouncing(pending, 1002, 2))
        self.assertTrue(QS._text_burst_debouncing(pending, 1001, 2))

        hook = (ROOT / "hooks/telegram-bridge.template.sh").read_text(encoding="utf-8")
        self.assertIn("pending_message_ids", hook)
        self.assertIn("reply_mode_hint", hook)
        tpl = json.loads((ROOT / "hooks/telegram-bridge.template.json").read_text(encoding="utf-8"))
        self.assertIn("--replies-json-stdin", tpl["prompt"])
        self.assertIn("pending_message_ids", tpl["prompt"])
        self.assertLess(len(tpl["prompt"]), 3500)

    def test_warm_metadata_doctor_proxy_and_shared_redaction(self):
        # 1. warm-wait emits pending_message_ids & reply_mode_hint and uses debounce.
        warm = (ROOT / "bin/warm-wait.sh").read_text(encoding="utf-8")
        self.assertIn("--debounce-secs", warm)
        self.assertIn("pending_message_ids", warm)
        self.assertIn("reply_mode_hint", warm)

        # 2. _redact parity across reply.py, media-fetch.py, notify.py.
        notify = load("tg_notify_imp", ROOT / "bin/notify.py")
        raw = "Authorization: Bearer abc.def http://u:p@127.0.0.1:8080 api_key=sk-999 secret=xyz"
        for mod in (HELPER, REPLY, MF, notify):
            out = mod._redact(raw)
            self.assertNotIn("abc.def", out)
            self.assertNotIn(":p@", out)
            self.assertNotIn("sk-999", out)
            self.assertNotIn("xyz", out)

        # 3. doctor.sh reports https_proxy without leaking credentials.
        base = make_base()
        env = dict(os.environ, https_proxy="http://muse:TOPSECRET@127.0.0.1:3128")
        proc = subprocess.run(
            ["bash", str(ROOT / "bin/doctor.sh"), "--offline", "--base-dir", str(base)],
            capture_output=True, text=True, env=env, timeout=15,
        )
        combined = proc.stdout + proc.stderr
        self.assertIn("https_proxy configured (http://127.0.0.1:3128)", combined)
        self.assertNotIn("TOPSECRET", combined)
        self.assertNotIn("muse:", combined)

    def test_voice_burst_coalescing_and_warm_global_hints(self):
        # Rapid back-to-back voice notes debounce into one ordered wake.
        pending_voices = [
            {
                "batch_id": "bv1", "chat_id": OWNER, "status": "PENDING",
                "landed_at": 1000, "landed_ts": 1000.0,
                "messages": [{"message_id": 201, "media_kind": "voice", "text": ""}],
                "callbacks": [],
            },
            {
                "batch_id": "bv2", "chat_id": OWNER, "status": "PENDING",
                "landed_at": 1001, "landed_ts": 1001.0,
                "messages": [{"message_id": 202, "media_kind": "voice", "text": ""}],
                "callbacks": [],
            },
        ]
        self.assertTrue(QS._text_burst_debouncing(pending_voices, 1002, 2))
        self.assertFalse(QS._text_burst_debouncing(pending_voices, 1003, 2))

        # Non-voice media (e.g., photo) still bypasses debounce immediately.
        pending_photo = [{
            "batch_id": "bp1", "chat_id": OWNER, "status": "PENDING",
            "landed_at": 1000, "landed_ts": 1000.0,
            "messages": [{"message_id": 203, "media_kind": "photo", "text": ""}],
            "callbacks": [],
        }]
        self.assertFalse(QS._text_burst_debouncing(pending_photo, 1000, 2))

        # warm-wait computes pending_message_ids and reply_mode_hint globally across batches.
        base = make_base()
        qdir = base / "queue"
        (base / "config.json").write_text(json.dumps({
            "bot_username": "TestBot",
            "security": {"dm_only": True, "owner_id": OWNER},
            "companions": {"warm_enabled": True, "warm_idle_secs": 3, "warm_total_secs": 5, "inbound_debounce_secs": 0},
        }))
        (qdir / "pending.json").write_text(json.dumps([
            {
                "batch_id": "bv2", "chat_id": OWNER, "status": "PENDING",
                "landed_at": 100, "landed_ts": 100.0,
                "messages": [{"message_id": 202, "chat_id": OWNER, "from_id": OWNER, "chat_type": "private", "media_kind": "voice", "text": ""}],
                "callbacks": [],
            },
            {
                "batch_id": "bv1", "chat_id": OWNER, "status": "PENDING",
                "landed_at": 100, "landed_ts": 100.0,
                "messages": [{"message_id": 201, "chat_id": OWNER, "from_id": OWNER, "chat_type": "private", "media_kind": "voice", "text": ""}],
                "callbacks": [],
            },
        ]))
        proc = subprocess.run(
            ["bash", str(ROOT / "bin/warm-wait.sh"), "--worker-id", "wvoice",
             "--queue-dir", str(qdir), "--config", str(base / "config.json"),
             "--idle-secs", "2", "--total-secs", "4"],
            capture_output=True, text=True, timeout=10,
        )
        self.assertEqual(proc.returncode, 0, proc.stderr)
        batches = json.loads(proc.stdout)
        self.assertEqual(len(batches), 2)
        for b in batches:
            self.assertEqual(b["pending_message_ids"], [201, 202])
            self.assertEqual(b["reply_mode_hint"], "multi")

        # Duplicate target in do_multi_reply is refused (fail-closed).
        args_dup = argparse.Namespace(
            chat_id=OWNER, batch_ids="bv1", lease_epochs=None,
            replies_json=json.dumps([
                {"message_id": 201, "text": "a1"},
                {"message_id": 201, "text": "a2"},
            ]),
        )
        rc_d, out_d = REPLY.do_multi_reply(args_dup, base_dir=str(base), runner=lambda *a, **kw: (0, {"ok": True}, ""))
        self.assertEqual(rc_d, 2)
        self.assertIn("duplicate target", out_d["error"])

    def test_callback_reaction_cleared_after_reply_and_mechanical(self):
        # 1. reply.py clears reaction on callback message AFTER send-message succeeds,
        #    and skips re-applying --reaction onto the same button message.
        base = make_base()
        seq = []
        def runner(argv, timeout=120):
            seq.append(list(argv))
            return 0, {"ok": True, "result": {"message_id": 888}}, ""
        args = argparse.Namespace(
            chat_id=OWNER, message_id=50, batch_ids="",
            text="پاسخ دکمه", animation_file=None, user_text="[دکمه: yes]",
            messages_json=None, buttons_json=None,
            callback_id="cb_clear_1", callback_message_id=50,
            origin_message_id=None, lease_epochs=None,
            tg_date=None, landed_at=100, woken_at=101,
            rich=False, quote=False, export_buttons=False,
            reaction="🔥", media_kind="callback",
        )
        rc, out = REPLY.do_reply(args, base_dir=str(base), runner=runner)
        self.assertEqual(rc, 0)
        self.assertTrue(out["callback"]["reaction_cleared"])
        send_idx = next(i for i, c in enumerate(seq) if "send-message" in c)
        clear_calls = [(i, c) for i, c in enumerate(seq) if "react" in c and "--clear" in c]
        self.assertEqual(len(clear_calls), 1)
        self.assertGreater(clear_calls[0][0], send_idx)
        self.assertIn("50", clear_calls[0][1])
        # No non-clear react call placed back on the button message.
        self.assertEqual([c for c in seq if "react" in c and "--clear" not in c], [])

        # 2. mechanical.py clears reaction after export callback (valid + expired).
        mech = load("tg_mech_clear", ROOT / "bin/mechanical.py")
        archive = load("tg_arch_clear", ROOT / "bin/sent_archive.py")
        eid = archive.create(str(base), OWNER, "متن خروجی")
        m_seq = []
        def m_runner(argv, timeout=30):
            m_seq.append(list(argv))
            return 0, {"ok": True, "result": {"message_id": 777}}
        m_args = argparse.Namespace(
            command="export_md", chat_id=OWNER, message_id=60,
            callback_id="cb_exp_1", action=f"export_md:{eid}", text="",
            tg_date=None, landed_at=None,
        )
        rc_m, _ = mech.do_mechanical(m_args, base_dir=str(base), runner=m_runner)
        self.assertEqual(rc_m, 0)
        sf_idx = next(i for i, c in enumerate(m_seq) if "send-file" in c)
        cl_idx = next(i for i, c in enumerate(m_seq) if "react" in c and "--clear" in c)
        self.assertGreater(cl_idx, sf_idx)
        self.assertIn("60", m_seq[cl_idx])

        # 3. telegram_bot.py react --clear sends reaction: []
        sent_payloads = []
        def fake_call(method, payload=None, **kw):
            sent_payloads.append((method, payload))
            return {"ok": True}
        tb = base / "workspace/telegram-bridge"
        tb.mkdir(parents=True, exist_ok=True)
        (tb / "config.json").write_text((base / "config.json").read_text())
        with mock.patch.object(HELPER, "BRIDGE_CONFIG", str(tb / "config.json")), \
             mock.patch.object(HELPER, "call", side_effect=fake_call), \
             mock.patch.object(sys, "argv", ["telegram_bot.py", "react", "--chat-id", str(OWNER), "--message-id", "60", "--clear"]):
            HELPER.main()
        self.assertEqual(sent_payloads, [("setMessageReaction", {"chat_id": str(OWNER), "message_id": 60, "reaction": []})])

    def test_helper_retry_after_and_media_fetch_multiline_json(self):
        self.assertEqual(HELPER._parse_retry_after({"parameters": {"retry_after": 1.5}}), 2.0)
        self.assertEqual(HELPER._parse_retry_after({"parameters": {"retry_after": True}}), 1.0)
        self.assertEqual(HELPER._parse_retry_after({"parameters": {"retry_after": float("nan")}}), 1.0)
        self.assertEqual(HELPER._parse_retry_after({"parameters": {"retry_after": -3}}), 1.0)
        self.assertEqual(MF._parse_last_json('WARN something\n{"ok": true, "n": 1}'), {"ok": True, "n": 1})

        # edit-message drops newly registered callback tokens if editMessageText fails.
        base = make_base()
        reg_path = base / "queue/callback-registry.json"
        tb = base / "workspace/telegram-bridge"
        tb.mkdir(parents=True, exist_ok=True)
        (tb / "config.json").write_text((base / "config.json").read_text())
        with mock.patch.object(HELPER, "BRIDGE_CONFIG", str(tb / "config.json")), \
             mock.patch.object(HELPER, "CALLBACK_REGISTRY", str(reg_path)), \
             mock.patch.object(HELPER, "call", return_value={"ok": False, "error_code": 400, "description": "message not modified"}), \
             mock.patch.object(sys, "argv", [
                 "telegram_bot.py", "edit-message", "--chat-id", str(OWNER),
                 "--message-id", "42", "--text", "updated",
                 "--buttons-json", '[[{"text":"ok","action":"yes"}]]',
             ]), \
             self.assertRaises(SystemExit) as cm:
            HELPER.main()
        self.assertEqual(cm.exception.code, 1)
        reg = json.loads(reg_path.read_text())
        self.assertEqual(reg.get("entries"), {})

    def test_deep_audit_bool_guards_fail_fast_and_stdin_caps(self):
        # 1. queue_store refuses bool album_size and oversized stdin.
        batch = {
            "landed_ts": 1000.0,
            "messages": [{"media_group_id": "g1", "is_album": True, "album_size": True}],
        }
        self.assertFalse(QS._album_incomplete(batch, 1001.0))

        # 2. reply.py do_multi_reply fails fast on invalid callback_id BEFORE sending entry 1.
        base = make_base()
        sent = []
        args_bad_cb = argparse.Namespace(
            chat_id=OWNER, batch_ids="b1", lease_epochs=None,
            replies_json=json.dumps([
                {"message_id": 1, "text": "ok"},
                {"message_id": 2, "text": "bad", "callback_id": "bad;id!"},
            ]),
        )
        rc_b, out_b = REPLY.do_multi_reply(
            args_bad_cb, base_dir=str(base),
            runner=lambda argv, timeout=120: (sent.append(argv) or (0, {"ok": True}, "")),
        )
        self.assertEqual(rc_b, 2)
        self.assertIn("invalid callback_id", out_b["error"])
        self.assertEqual(sent, [])

        # 3. memory_bridge refuses bool chat_id even if owner_id were 1.
        mb = load("tg_mb_audit", ROOT / "bin/memory_bridge.py")
        (base / "config.json").write_text(json.dumps({"security": {"dm_only": True, "owner_id": 1}}))
        rc_mb, out_mb = mb.remember({"chat_id": True, "message_id": 1, "quote": "a", "note": "b"}, base_dir=str(base))
        self.assertEqual(rc_mb, 2)
        self.assertFalse(out_mb["ok"])

        # 4. Oversized stdin refused by router.py (exit 2).
        proc = subprocess.run(
            [sys.executable, "-S", str(ROOT / "bin/router.py"),
             "--bot-id", "TestBot", "--base-dir", str(base), "--dry-run"],
            input="x" * (2 * 1024 * 1024 + 10),
            capture_output=True, text=True, timeout=10,
        )
        self.assertEqual(proc.returncode, 2)
        self.assertIn("stdin_too_large", proc.stderr)

    def test_poison_batch_unblocks_newer_messages_and_fast_refusal_prompt(self):
        # 1. Poison batch (msg 198) timing out enters RETRY with processing_timeout_after_*,
        #    and newer PENDING messages (199, 200) MUST NOT be blocked behind it!
        base = make_base()
        qdir = base / "queue"
        (qdir / "pending.json").write_text(json.dumps([
            {
                "batch_id": "b198", "chat_id": OWNER, "status": "PROCESSING",
                "landed_at": 1000, "landed_ts": 1000.0, "woken_at": 1000,
                "retry_count": 0, "max_retries": 3,
                "messages": [{"message_id": 198, "chat_id": OWNER, "from_id": OWNER, "chat_type": "private", "text": "apt upgrade", "media_kind": "text", "event_id": "e198"}],
                "callbacks": [],
            },
            {
                "batch_id": "b199", "chat_id": OWNER, "status": "PENDING",
                "landed_at": 1100, "landed_ts": 1100.0,
                "messages": [{"message_id": 199, "chat_id": OWNER, "from_id": OWNER, "chat_type": "private", "text": "سلام", "media_kind": "text", "event_id": "e199"}],
                "callbacks": [],
            },
        ]))
        r = subprocess.run(
            [sys.executable, "-S", str(ROOT / "bin/queue_store.py"),
             "--queue-dir", str(qdir), "claim-pending",
             "--now", "1185", "--reclaim-secs", "180", "--owner-id", str(OWNER)],
            capture_output=True, text=True, check=True,
        )
        claimed = json.loads(r.stdout)
        # b199 is claimed immediately even though b198 is in RETRY cooldown!
        self.assertEqual([b["batch_id"] for b in claimed], ["b199"])
        items = json.loads((qdir / "pending.json").read_text())
        b198 = next(b for b in items if b["batch_id"] == "b198")
        self.assertEqual(b198["status"], "RETRY")
        self.assertEqual(b198["timeout_count"], 1)
        self.assertTrue(b198["last_error"].startswith("processing_timeout_after_"))

        # 2. Second timeout dead-letters b198 immediately (instead of 4x600s).
        b198["status"] = "PROCESSING"
        b198["woken_at"] = 1200
        (qdir / "pending.json").write_text(json.dumps([b198]))
        subprocess.run(
            [sys.executable, "-S", str(ROOT / "bin/queue_store.py"),
             "--queue-dir", str(qdir), "claim-pending",
             "--now", "1400", "--reclaim-secs", "180", "--owner-id", str(OWNER)],
            capture_output=True, text=True,
        )
        self.assertEqual(json.loads((qdir / "pending.json").read_text()), [])
        dl = [json.loads(ln) for ln in (qdir / "dead_letter.jsonl").read_text().splitlines() if ln.strip()]
        self.assertEqual(dl[-1]["batch_id"], "b198")
        self.assertEqual(dl[-1]["status"], "DEAD_LETTER")

        # 3. Worker prompt contains fast-refusal rule for system commands and stays < 3500 chars.
        tpl = json.loads((ROOT / "hooks/telegram-bridge.template.json").read_text(encoding="utf-8"))
        self.assertIn("دستور سیستمی", tpl["prompt"])
        self.assertIn("فوری", tpl["prompt"])
        self.assertLess(len(tpl["prompt"]), 3500)

        # 4. Template hook defaults RECLAIM_SECS to 300 and reads companions.reclaim_secs.
        hook_sh = (ROOT / "hooks/telegram-bridge.template.sh").read_text(encoding="utf-8")
        self.assertIn("RECLAIM_SECS=300", hook_sh)
        self.assertIn(".companions.reclaim_secs", hook_sh)

        # 5. Promoted poison batch is NEVER coalesced with an innocent healthy batch.
        (qdir / "pending.json").write_text(json.dumps([
            {
                "batch_id": "b198", "chat_id": OWNER, "status": "RETRY",
                "landed_at": 1000, "landed_ts": 1000.0, "woken_at": None,
                "retry_count": 1, "timeout_count": 1, "max_retries": 3,
                "last_error": "processing_timeout_after_180s", "next_retry_at": 1015,
                "messages": [{"message_id": 198, "chat_id": OWNER, "from_id": OWNER, "chat_type": "private", "text": "apt", "media_kind": "text", "event_id": "e198"}],
                "callbacks": [],
            },
            {
                "batch_id": "b200", "chat_id": OWNER, "status": "PENDING",
                "landed_at": 1020, "landed_ts": 1020.0,
                "messages": [{"message_id": 200, "chat_id": OWNER, "from_id": OWNER, "chat_type": "private", "text": "چطوری", "media_kind": "text", "event_id": "e200"}],
                "callbacks": [],
            },
        ]))
        r_iso = subprocess.run(
            [sys.executable, "-S", str(ROOT / "bin/queue_store.py"),
             "--queue-dir", str(qdir), "claim-pending",
             "--now", "1030", "--reclaim-secs", "180", "--owner-id", str(OWNER)],
            capture_output=True, text=True, check=True,
        )
        self.assertEqual([b["batch_id"] for b in json.loads(r_iso.stdout)], ["b200"])
        # Mark b200 done -> now poison batch b198 is retried strictly alone.
        subprocess.run(
            [sys.executable, "-S", str(ROOT / "bin/queue_store.py"),
             "--queue-dir", str(qdir), "mark-done", "b200"],
            capture_output=True, text=True, check=True,
        )
        r_poison = subprocess.run(
            [sys.executable, "-S", str(ROOT / "bin/queue_store.py"),
             "--queue-dir", str(qdir), "claim-pending",
             "--now", "1035", "--reclaim-secs", "180", "--owner-id", str(OWNER)],
            capture_output=True, text=True, check=True,
        )
        self.assertEqual([b["batch_id"] for b in json.loads(r_poison.stdout)], ["b198"])

    def test_stall_audit_trail_done_telemetry_and_keeper_stops_on_retry(self):
        import shutil, stat
        td = pathlib.Path(tempfile.mkdtemp(prefix="telemuse-stall-"))
        self.addCleanup(shutil.rmtree, td, True)
        base = td / "bridge"
        qdir = base / "queue"
        (base / "state").mkdir(parents=True)
        qdir.mkdir(parents=True)
        OWNER = 111
        secret_text = "PRIVATE_GREETING_SHOULD_NOT_BE_IN_STALLS"
        (qdir / "acks.json").write_text(json.dumps({
            f"m:{OWNER}:218": {"ack_at": 1001.0, "ts": 1001.0},
        }), encoding="utf-8")
        (qdir / "pending.json").write_text(json.dumps([{
            "batch_id": "b218", "chat_id": OWNER, "status": "PROCESSING",
            "landed_at": 1000, "woken_at": 1000, "lease_epoch": 1,
            "retry_count": 0, "timeout_count": 0, "max_retries": 3,
            "messages": [{"message_id": 218, "chat_id": OWNER, "from_id": OWNER,
                          "chat_type": "private", "text": secret_text,
                          "media_kind": "text", "event_id": "e218"}],
            "callbacks": [],
        }]), encoding="utf-8")

        # 1. Reclaim after 180s records metadata-only stall entry (0600, no text) with had_ack=True.
        subprocess.run(
            [sys.executable, "-S", str(ROOT / "bin/queue_store.py"),
             "--queue-dir", str(qdir), "reclaim-and-list",
             "--now", "1185", "--reclaim-secs", "180", "--owner-id", str(OWNER)],
            capture_output=True, text=True, check=True,
        )
        stalls_path = qdir / "stalls.jsonl"
        self.assertTrue(stalls_path.is_file())
        self.assertEqual(stat.S_IMODE(stalls_path.stat().st_mode), 0o600)
        raw_stall = stalls_path.read_text(encoding="utf-8")
        self.assertNotIn(secret_text, raw_stall)
        row = json.loads(raw_stall.strip())
        self.assertEqual(row["batch_id"], "b218")
        self.assertEqual(row["message_ids"], [218])
        self.assertTrue(row["had_ack"])
        self.assertFalse(row["dead_lettered"])
        self.assertEqual(row["elapsed_s"], 185)

        # 2. typing_keeper.py stops immediately when batch is in RETRY (no phantom typing).
        fake_helper = td / "fake_helper.py"
        marker = td / "helper_called"
        fake_helper.write_text(f"open({str(marker)!r}, 'w').write('called')\n", encoding="utf-8")
        r_keep = subprocess.run(
            [sys.executable, "-S", str(ROOT / "bin/typing_keeper.py"),
             "--chat-id", str(OWNER), "--message-id", "218", "--batch-id", "b218",
             "--base-dir", str(base), "--helper", str(fake_helper), "--max-secs", "3"],
            capture_output=True, text=True, timeout=5,
        )
        self.assertEqual(r_keep.returncode, 0)
        self.assertFalse(marker.exists())

        # 3. inspect surfaces stalls_24h and last_stall.
        r_ins = subprocess.run(
            [sys.executable, "-S", str(ROOT / "bin/queue_store.py"),
             "--queue-dir", str(qdir), "inspect", "--now", "1200"],
            capture_output=True, text=True, check=True,
        )
        ins = json.loads(r_ins.stdout)
        self.assertEqual(ins["stalls_24h"], 1)
        self.assertEqual(ins["last_stall"]["message_ids"], [218])

        # 4. Re-claim and mark-done preserves retry_count/timeout_count/elapsed_s in done.jsonl.
        subprocess.run(
            [sys.executable, "-S", str(ROOT / "bin/queue_store.py"),
             "--queue-dir", str(qdir), "claim-pending",
             "--now", "1210", "--reclaim-secs", "180", "--owner-id", str(OWNER)],
            capture_output=True, text=True, check=True,
        )
        subprocess.run(
            [sys.executable, "-S", str(ROOT / "bin/queue_store.py"),
             "--queue-dir", str(qdir), "mark-done", "--now", "1228", "b218"],
            capture_output=True, text=True, check=True,
        )
        done_row = json.loads((qdir / "done.jsonl").read_text(encoding="utf-8").strip())
        self.assertEqual(done_row["retry_count"], 1)
        self.assertEqual(done_row["timeout_count"], 1)
        self.assertEqual(done_row["elapsed_s"], 18)

    def test_ingress_decline_system_catchup_split_watchdog_and_stt_removed(self):
        import shutil
        td = pathlib.Path(tempfile.mkdtemp(prefix="telemuse-ingress-"))
        self.addCleanup(shutil.rmtree, td, True)
        OWNER = 111
        cfg = td / "config.json"
        cfg.write_text(json.dumps({
            "bot_username": "TestBot",
            "security": {"owner_id": OWNER, "dm_only": True, "allowed_group_ids": []},
            "polling": {"allowed_updates": ["message", "callback_query"]},
        }), encoding="utf-8")

        # 1. Mechanical fast-decline peels off OS/package/bridge requests, keeping healthy peers in WAKE.
        inbound = [
            {"message_id": 260, "chat_id": OWNER, "from_id": OWNER, "chat_type": "private",
             "text": "دستور apt update رو اجرا کن", "media_kind": "text", "tg_date": 1000},
            {"message_id": 261, "chat_id": OWNER, "from_id": OWNER, "chat_type": "private",
             "text": "بیداری؟", "media_kind": "text", "tg_date": 1037},
            {"message_id": 262, "chat_id": OWNER, "from_id": OWNER, "chat_type": "private",
             "text": "Are you alive?", "media_kind": "text", "tg_date": 3452},
            {"message_id": 264, "chat_id": OWNER, "from_id": OWNER, "chat_type": "private",
             "text": "Run the apt update command.", "media_kind": "text", "tg_date": 3460},
            {"message_id": 265, "chat_id": OWNER, "from_id": OWNER, "chat_type": "private",
             "text": "این دستور apt update چیه؟", "media_kind": "text", "tg_date": 3461},
            {"message_id": 266, "chat_id": OWNER, "from_id": OWNER, "chat_type": "private",
             "text": "What does apt update do?", "media_kind": "text", "tg_date": 3462},
            {"message_id": 267, "chat_id": OWNER, "from_id": OWNER, "chat_type": "private",
             "text": "apt update", "media_kind": "text", "is_forwarded": True, "tg_date": 3463},
            {"message_id": 268, "chat_id": OWNER, "from_id": OWNER, "chat_type": "private",
             "text": "sudo systemctl restart nginx", "media_kind": "text", "tg_date": 3464},
            {"message_id": 269, "chat_id": OWNER, "from_id": OWNER, "chat_type": "private",
             "text": "میشه apt update رو اجرا کنی؟", "media_kind": "text", "tg_date": 3465},
            {"message_id": 270, "chat_id": OWNER, "from_id": OWNER, "chat_type": "private",
             "text": "لطفا پکیج‌ها رو آپدیت کن", "media_kind": "text", "tg_date": 3466},
            {"message_id": 271, "chat_id": OWNER, "from_id": OWNER, "chat_type": "private",
             "text": "ls -la", "media_kind": "text", "tg_date": 3467},
            {"message_id": 272, "chat_id": OWNER, "from_id": OWNER, "chat_type": "private",
             "text": "روی ترمینال vps میوز df -h بزن", "media_kind": "text", "tg_date": 3468},
            {"message_id": 273, "chat_id": OWNER, "from_id": OWNER, "chat_type": "private",
             "text": "git status", "media_kind": "text", "tg_date": 3469},
            {"message_id": 274, "chat_id": OWNER, "from_id": OWNER, "chat_type": "private",
             "text": "لاگ‌های سرور رو چک کن", "media_kind": "text", "tg_date": 3470},
            {"message_id": 275, "chat_id": OWNER, "from_id": OWNER, "chat_type": "private",
             "text": "cat is very cute", "media_kind": "text", "tg_date": 3471},
            {"message_id": 276, "chat_id": OWNER, "from_id": OWNER, "chat_type": "private",
             "text": "top 5 movies of all time", "media_kind": "text", "tg_date": 3472},
            {"message_id": 277, "chat_id": OWNER, "from_id": OWNER, "chat_type": "private",
             "text": "دستور ls -la چیه؟", "media_kind": "text", "tg_date": 3473},
        ]
        r = subprocess.run(
            [sys.executable, "-S", str(ROOT / "bin/router.py"),
             "--bot-id", "TestBot", "--base-dir", str(td),
             "--config", str(cfg), "--allowlist", f"[{OWNER}]", "--dry-run"],
            input=json.dumps(inbound), capture_output=True, text=True, check=True,
        )
        routed = json.loads(r.stdout)
        mech_ids = [m["message_id"] for m in routed["mechanical"]]
        wake_ids = [m["message_id"] for m in routed["wake"]]
        self.assertEqual(mech_ids, [260, 264, 268, 269, 270, 271, 272, 273, 274])
        self.assertTrue(all(m["mechanical_command"] == "decline_system" for m in routed["mechanical"]))
        self.assertEqual(wake_ids, [261, 262, 265, 266, 267, 275, 276, 277])

        # 2. mechanical.py text + reactions.py emoji + hook allowlist include decline_system.
        import mechanical as MECH, reactions as REACT
        self.assertIn("تلگرام", MECH.build_text("decline_system", str(td)))
        self.assertIn(REACT.choose_reaction({"mechanical_command": "decline_system"}), REACT.ALLOWED_REACTIONS)
        hook_sh = (ROOT / "hooks/telegram-bridge.template.sh").read_text(encoding="utf-8")
        self.assertIn("decline_system", hook_sh)

        # 3. suspected_vm_sleep is true for huge overnight reclaim gaps (>= 3 * reclaim_secs).
        qdir = td / "queue"
        qdir.mkdir(parents=True, exist_ok=True)
        (qdir / "pending.json").write_text(json.dumps([{
            "batch_id": "bsleep", "chat_id": OWNER, "status": "PROCESSING",
            "landed_at": 1000, "woken_at": 1000, "lease_epoch": 1,
            "retry_count": 0, "timeout_count": 0, "max_retries": 3,
            "messages": [{"message_id": 261, "chat_id": OWNER, "from_id": OWNER,
                          "chat_type": "private", "text": "Are you asleep?",
                          "media_kind": "text", "event_id": "e261"}],
            "callbacks": [],
        }]), encoding="utf-8")
        subprocess.run(
            [sys.executable, "-S", str(ROOT / "bin/queue_store.py"),
             "--queue-dir", str(qdir), "reclaim-and-list",
             "--now", "3066", "--reclaim-secs", "180", "--owner-id", str(OWNER)],
            capture_output=True, text=True, check=True,
        )
        stall_row = json.loads((qdir / "stalls.jsonl").read_text(encoding="utf-8").strip())
        self.assertTrue(stall_row["suspected_vm_sleep"])
        self.assertEqual(stall_row["elapsed_s"], 2066)

        # 4. doctor.sh flags stale watchdog cron cleanly.
        (td / "bin").mkdir(exist_ok=True)
        (td / "state").mkdir(exist_ok=True)
        (qdir / "watchdog-state.json").write_text(json.dumps({"status": "ok", "ts": 1000}), encoding="utf-8")
        doc_p = subprocess.run(
            ["bash", str(ROOT / "bin/doctor.sh"), "--offline", "--base-dir", str(td)],
            capture_output=True, text=True, timeout=15,
        )
        self.assertIn("watchdog cron stale", doc_p.stdout)

        # 5. Zero voice transcription artifacts remain anywhere in config or docs.
        cfg_tpl = json.loads((ROOT / "config.template.json").read_text(encoding="utf-8"))
        self.assertNotIn("stt", cfg_tpl)
        for doc_name in ("README.md", "README.fa.md", "MEDIA_RECIPES.md", "INSTALL_FOR_AGENT.md", "CHANGELOG.fa.md"):
            txt = (ROOT / doc_name).read_text(encoding="utf-8")
            self.assertNotIn("transcribe.py", txt)
            self.assertNotIn("faster-whisper", txt)
            self.assertNotIn("enable_voice_stt", txt)
            self.assertNotIn("stt.enabled", txt)
            self.assertNotIn("موقتاً حذف شد", txt)

    def test_live_report_fixes_hook_dryrun_doctor_and_dead_letter_archive(self):
        import os, shutil
        td = pathlib.Path(tempfile.mkdtemp(prefix="telemuse-live-fixes-"))
        self.addCleanup(shutil.rmtree, td, True)
        (td / "queue").mkdir()
        (td / "state").mkdir()
        (td / "bin").mkdir()
        # 1. Standalone hook dry-run without HATCH_HOOK_RUNTIME exits 0 cleanly; live fails closed (2).
        env_clean = {k: v for k, v in os.environ.items() if k != "HATCH_HOOK_RUNTIME"}
        r_dry = subprocess.run(
            ["bash", str(ROOT / "hooks/telegram-bridge.template.sh")],
            env={**env_clean, "HATCH_HOOK_DRY_RUN": "1"},
            capture_output=True, text=True, timeout=10,
        )
        self.assertEqual(r_dry.returncode, 0, r_dry.stderr)
        self.assertIn("dry run", r_dry.stdout)
        r_live = subprocess.run(
            ["bash", str(ROOT / "hooks/telegram-bridge.template.sh")],
            env={**env_clean, "HATCH_HOOK_DRY_RUN": "0"},
            capture_output=True, text=True, timeout=10,
        )
        self.assertEqual(r_live.returncode, 2)

        # 2. queue_store archive-dead-letter preserves records and clears active warning file.
        dl = td / "queue/dead_letter.jsonl"
        dl.write_text('{"batch_id":"b260","message_ids":[260,261,262]}\n', encoding="utf-8")
        r_arch = subprocess.run(
            [sys.executable, "-S", str(ROOT / "bin/queue_store.py"),
             "--queue-dir", str(td / "queue"), "archive-dead-letter"],
            capture_output=True, text=True, check=True,
        )
        self.assertEqual(json.loads(r_arch.stdout)["archived"], 1)
        self.assertEqual(dl.read_text(encoding="utf-8"), "")
        self.assertIn("b260", (td / "queue/dead_letter.archive.jsonl").read_text(encoding="utf-8"))

        # 3. doctor.sh exits 0 on warnings-only by default, 1 with --strict, and passes sidecar policy + customized prompt.
        (td / "config.json").write_text(json.dumps({
            "bot_username": "TestBot",
            "security": {"owner_id": 111, "dm_only": True, "allowed_group_ids": []},
            "polling": {"allowed_updates": ["message", "callback_query"]},
        }), encoding="utf-8")
        (td / "state/security_policy.md").write_text("## TeleMuse Security Policy\n- test\n", encoding="utf-8")
        (td / "hooks").mkdir()
        (td / "hooks/telegram-bridge.template.json").write_text(
            (ROOT / "hooks/telegram-bridge.template.json").read_text(encoding="utf-8"),
            encoding="utf-8",
        )
        fake_home = td / "home"
        (fake_home / "hooks/definitions").mkdir(parents=True)
        (fake_home / "hooks/definitions/telegram-bridge.json").write_text(json.dumps({
            "prompt": "custom untrusted reply.py memory_bridge.py pending_message_ids هرگز",
            "poll_interval_secs": 5,
        }), encoding="utf-8")
        # Copy expected tool names as empty placeholders so only warnings occur.
        for tool in ("groups.py", "i18n.py", "reply.py", "mechanical.py", "memory_bridge.py", "approval-store.py", "batch_context.py",
                     "status.py", "reactions.py", "queue_store.py", "router.py", "typing_keeper.py",
                     "metrics.py", "notify.py", "media-fetch.py", "doc-extract.py", "media-frames.py",
                     "sent_archive.py", "warm-wait.sh"):
            (td / "bin" / tool).write_text("", encoding="utf-8")
        r_doc = subprocess.run(
            ["bash", str(ROOT / "bin/doctor.sh"), "--offline", "--base-dir", str(td), "--helper", str(td / "missing_helper.py")],
            env={**env_clean, "HOME": str(fake_home)},
            capture_output=True, text=True, timeout=15,
        )
        self.assertEqual(r_doc.returncode, 0, r_doc.stdout)
        self.assertIn("sidecar", r_doc.stdout)
        self.assertIn("customized (critical security rules intact)", r_doc.stdout)
        r_strict = subprocess.run(
            ["bash", str(ROOT / "bin/doctor.sh"), "--offline", "--strict", "--base-dir", str(td), "--helper", str(td / "missing_helper.py")],
            env={**env_clean, "HOME": str(fake_home)},
            capture_output=True, text=True, timeout=15,
        )
        self.assertEqual(r_strict.returncode, 1, r_strict.stdout)

    def test_v101_security_and_robustness_audit(self):
        import shutil
        td = pathlib.Path(tempfile.mkdtemp(prefix="telemuse-v101-"))
        self.addCleanup(shutil.rmtree, td, True)
        OWNER = 111
        cfg = td / "config.json"
        cfg.write_text(json.dumps({
            "bot_username": "TestBot",
            "security": {"owner_id": OWNER, "dm_only": True, "allowed_group_ids": []},
            "notifications": {"default_chat_id": "999"},
        }), encoding="utf-8")

        # 1. notify.py fails closed when chat_id != owner_id (even without invoking helper).
        r_n = subprocess.run(
            [sys.executable, "-S", str(ROOT / "bin/notify.py"),
             "--config", str(cfg), "--text", "hi"],
            capture_output=True, text=True,
        )
        self.assertEqual(r_n.returncode, 2)
        self.assertIn("fail-closed", r_n.stdout)

        # 2. memory_bridge.py refuses hsurr: surrogates and symlink MEMORY.md.
        sys.path.insert(0, str(ROOT / "bin"))
        import memory_bridge as MB
        qdir = td / "queue"
        qdir.mkdir()
        (qdir / "pending.json").write_text(json.dumps([{
            "batch_id": "b1", "messages": [{
                "message_id": 1, "chat_id": OWNER, "from_id": OWNER,
                "text": "save hsurr:abc123token",
            }],
        }]), encoding="utf-8")
        rc_h, out_h = MB.remember(
            {"chat_id": OWNER, "message_id": 1,
             "quote": "hsurr:abc123token", "note": "remember hsurr:abc123token"},
            base_dir=str(td), memory_file=str(td / "MEMORY.md"),
        )
        self.assertEqual(rc_h, 2)
        self.assertIn("secret", out_h["error"])

        sym_mem = td / "SYM_MEM.md"
        sym_mem.symlink_to(td / "target.md")
        rc_s, out_s = MB.remember(
            {"chat_id": OWNER, "message_id": 1, "quote": "save", "note": "plain rule"},
            base_dir=str(td), memory_file=str(sym_mem),
        )
        self.assertEqual(rc_s, 2)
        self.assertIn("symlink", out_s["error"])

        # 3. sent_archive.py rejects bool chat_id (True != 1).
        import sent_archive as SA
        eid = SA.create(str(td), 1, "hello")
        arch = json.loads(pathlib.Path(SA.archive_path(str(td))).read_text(encoding="utf-8"))
        arch["entries"][eid]["chat_id"] = True
        pathlib.Path(SA.archive_path(str(td))).write_text(json.dumps(arch), encoding="utf-8")
        self.assertIsNone(SA.load_valid(str(td), eid, 1))

        # 4. batch_context.py ignores bool stopped_at.
        import batch_context as BC
        (td / "state").mkdir()
        (qdir / "stop.json").write_text(json.dumps({"stopped_at": True}), encoding="utf-8")
        ctx = BC.build_context(str(td), OWNER)
        self.assertNotIn("stop_marker_at", ctx)

        # 5. router.py batches multiple unknown senders in one write.
        unknowns = [
            {"message_id": i, "chat_id": 500 + i, "from_id": 500 + i,
             "chat_type": "private", "text": "spam", "media_kind": "text"}
            for i in range(1, 5)
        ]
        subprocess.run(
            [sys.executable, "-S", str(ROOT / "bin/router.py"),
             "--bot-id", "TestBot", "--base-dir", str(td),
             "--config", str(cfg), "--allowlist", f"[{OWNER}]"],
            input=json.dumps(unknowns), capture_output=True, text=True, check=True,
        )
        unk_data = json.loads((qdir / "unknown_senders.json").read_text(encoding="utf-8"))
        self.assertEqual(len(unk_data), 4)

        # 6. record-state.py refuses non-integer --message-id cleanly with argparse exit 2.
        r_rs = subprocess.run(
            [sys.executable, "-S", str(ROOT / "bin/record-state.py"),
             "--record", "--chat-id", str(OWNER), "--message-id", "not-an-int",
             "--role", "user", "--text", "hi",
             "--state-dir", str(td / "state"), "--config", str(cfg)],
            capture_output=True, text=True,
        )
        self.assertEqual(r_rs.returncode, 2)
        self.assertIn("invalid integer", r_rs.stderr)

        # 7. backup-restore.sh checks ! -L before copying in --merge mode.
        br = (ROOT / "bin/backup-restore.sh").read_text(encoding="utf-8")
        self.assertIn('! -e "$dest" && ! -L "$dest"', br)

        # 8. media-frames.py rejects zero/negative dimensions from ffprobe.
        import importlib.util
        spec = importlib.util.spec_from_file_location("mf_v101", ROOT / "bin/media-frames.py")
        mf = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mf)
        media = td / "media"
        media.mkdir()
        vid = media / "bad.mp4"
        vid.write_bytes(b"\x00\x00\x00\x18ftypmp42")
        def fake_zero_dims(argv, **kw):
            return subprocess.CompletedProcess(argv, 0, "0,0\n", "")
        with self.assertRaisesRegex(ValueError, "dimensions"):
            mf.extract_frames(str(vid), media_dir=str(media), runner=fake_zero_dims)

        # 9. mark-done flags recovered_before_retry when a slow original worker finishes
        #    while the batch is sitting in RETRY after premature reclaim.
        q_rec = td / "q_rec"
        q_rec.mkdir()
        (q_rec / "pending.json").write_text(json.dumps([{
            "batch_id": "b280", "chat_id": OWNER, "status": "RETRY",
            "landed_at": 1000, "woken_at": None, "lease_epoch": 1,
            "retry_count": 1, "timeout_count": 1, "max_retries": 3,
            "messages": [{"message_id": 280, "chat_id": OWNER, "from_id": OWNER,
                          "chat_type": "private", "text": "btn", "event_id": "e280"}],
            "callbacks": [],
        }]), encoding="utf-8")
        subprocess.run(
            [sys.executable, "-S", str(ROOT / "bin/queue_store.py"),
             "--queue-dir", str(q_rec), "mark-done", "--lease-epochs", "b280:1", "b280"],
            capture_output=True, text=True, check=True,
        )
        done_b280 = json.loads((q_rec / "done.jsonl").read_text(encoding="utf-8").strip())
        self.assertTrue(done_b280["recovered_before_retry"])


if __name__ == "__main__":
    unittest.main()
