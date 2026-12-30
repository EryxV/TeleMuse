#!/usr/bin/env python3
"""Offline tests for opt-in chat-only group mode in TeleMuse."""
import argparse
import importlib.util
import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
OWNER = 111222333
STRANGER = 999888777
OTHER_USER = 444555666
GROUP = -1001234567890
GROUP2 = -1009876543210
BOT = "TestMuseBot"

sys.path.insert(0, str(ROOT / "bin"))
import batch_context as BCTX
import groups as GROUPS
import i18n as I18N
import mechanical as MECH
import queue_store as QS
import reply as REPLY


def load_helper():
    spec = importlib.util.spec_from_file_location(
        "telegram_bot_group_test",
        ROOT / "custom-connectors/custom.telegram-bot/bin/telegram_bot.py",
    )
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def run_router(base_dir, msgs, bot_id=BOT, dry_run=False):
    cmd = [
        sys.executable, str(ROOT / "bin/router.py"),
        "--bot-id", bot_id,
        "--base-dir", str(base_dir),
        "--config", str(Path(base_dir) / "config.json"),
        "--allowlist", f"[{OWNER}]",
        "--now", "1700000100",
    ]
    if dry_run:
        cmd.append("--dry-run")
    return subprocess.run(cmd, input=json.dumps(msgs), capture_output=True, text=True)


def make_base(td, owner=OWNER, bot=BOT, lang="fa", installed_groups=()):
    base = Path(td)
    (base / "state").mkdir(parents=True, exist_ok=True)
    (base / "queue").mkdir(parents=True, exist_ok=True)
    cfg = {
        "bot_username": bot,
        "language": lang,
        "security": {
            "dm_only": True,
            "owner_id": owner,
            "allowed_group_ids": [],
        },
    }
    (base / "config.json").write_text(json.dumps(cfg), encoding="utf-8")
    for gid in installed_groups:
        GROUPS.install_group(str(base), gid, title="Test Group", chat_type="supergroup", installed_by=owner)
    return base


class GroupsModuleTests(unittest.TestCase):
    def test_install_uninstall_migrate_and_symlink_refusal(self):
        with tempfile.TemporaryDirectory() as td:
            base = make_base(td)
            self.assertFalse(GROUPS.is_installed_group(str(base), GROUP))
            added, rec = GROUPS.install_group(
                str(base), GROUP, title="Hello\u202e\x00World", chat_type="group", installed_by=OWNER, now=100
            )
            self.assertTrue(added)
            self.assertEqual(rec["chat_id"], GROUP)
            self.assertNotIn("\u202e", rec["title"])
            self.assertNotIn("\x00", rec["title"])
            self.assertTrue(GROUPS.is_installed_group(str(base), GROUP))
            # Duplicate install is idempotent.
            added2, _ = GROUPS.install_group(str(base), GROUP, title="Dup", installed_by=OWNER, now=101)
            self.assertFalse(added2)
            # File mode 0600.
            mode = os.stat(GROUPS.groups_path(str(base))).st_mode & 0o777
            self.assertEqual(mode, 0o600)
            # Supergroup migration moves entry.
            self.assertTrue(GROUPS.migrate_group(str(base), GROUP, GROUP2, now=200))
            self.assertFalse(GROUPS.is_installed_group(str(base), GROUP))
            self.assertTrue(GROUPS.is_installed_group(str(base), GROUP2))
            # Uninstall removes entry.
            self.assertTrue(GROUPS.uninstall_group(str(base), GROUP2))
            self.assertFalse(GROUPS.is_installed_group(str(base), GROUP2))
            self.assertFalse(GROUPS.uninstall_group(str(base), GROUP2))

            # Symlink refusal.
            target = base / "evil.json"
            target.write_text("{}")
            gp = Path(GROUPS.groups_path(str(base)))
            gp.unlink()
            gp.symlink_to(target)
            ok, err = GROUPS.install_group(str(base), GROUP, installed_by=OWNER)
            self.assertFalse(ok)
            self.assertEqual(err["error"], "symlink_refused")

    def test_utf16_mentions_and_commands(self):
        # Emoji is 2 UTF-16 code units: "🔥 " => offset 3, len 12 for "@TestMuseBot".
        txt = "🔥 @TestMuseBot سلام"
        ents = [{"type": "mention", "offset": 3, "length": 12}]
        self.assertTrue(GROUPS.mentions_bot_in_text(txt, BOT, ents))
        self.assertTrue(GROUPS.mentions_bot_in_text("hey @testmusebot!", BOT, []))
        self.assertFalse(GROUPS.mentions_bot_in_text("hey @TestMuseBot2", BOT, []))
        self.assertFalse(GROUPS.mentions_bot_in_text("email a@TestMuseBot", BOT, []))
        self.assertEqual(GROUPS.extract_group_command("/install", BOT), ("install", ""))
        self.assertEqual(GROUPS.extract_group_command(f"/install@{BOT.lower()}", BOT), ("install", ""))
        self.assertEqual(GROUPS.extract_group_command("/install@OtherBot", BOT), (None, None))
        self.assertEqual(GROUPS.extract_group_command("/uninstall", BOT), ("uninstall", ""))
        self.assertEqual(GROUPS.extract_group_command("/install extra", BOT), (None, None))
        self.assertEqual(GROUPS.extract_group_command("/disableall", BOT), ("disableall", ""))
        self.assertEqual(GROUPS.extract_group_command("/disablefor 123456", BOT), ("disablefor", "123456"))
        self.assertEqual(GROUPS.extract_group_command(f"/enablefor@{BOT} @Alice", BOT), ("enablefor", "@Alice"))

    def test_rate_limit(self):
        with tempfile.TemporaryDirectory() as td:
            base = make_base(td, installed_groups=(GROUP,))
            for i in range(6):
                self.assertTrue(GROUPS.check_rate_limit(str(base), GROUP, OTHER_USER, now=1000 + i))
            self.assertFalse(GROUPS.check_rate_limit(str(base), GROUP, OTHER_USER, now=1010))
            # Another user still allowed under group cap.
            self.assertTrue(GROUPS.check_rate_limit(str(base), GROUP, STRANGER, now=1010))


class RouterGroupTests(unittest.TestCase):
    def gmsg(self, mid=1, text="hello", fid=OTHER_USER, cid=GROUP, **kw):
        m = {
            "chat_id": cid,
            "chat_type": "supergroup",
            "chat_title": "Dev Group",
            "from_id": fid,
            "from_username": "alice",
            "from_first_name": "Alice",
            "from_is_bot": False,
            "message_id": mid,
            "text": text,
            "media_kind": "text",
            "message_thread_id": None,
            "is_edited": False,
            "is_forwarded": False,
            "via_bot_username": "",
            "sender_chat_id": None,
            "reply_to_bot": False,
            "reply_to_from_username": "",
            "entities": [],
        }
        m.update(kw)
        return m

    def test_owner_install_and_uninstall_mechanical(self):
        with tempfile.TemporaryDirectory() as td:
            base = make_base(td)
            r = run_router(base, [
                self.gmsg(1, "/install", fid=OWNER),
                self.gmsg(2, "/install", fid=STRANGER),
                self.gmsg(3, "/install", fid=OWNER, is_forwarded=True),
                self.gmsg(4, "/install", fid=OWNER, sender_chat_id=GROUP),
                self.gmsg(5, "/uninstall", fid=OWNER),
                self.gmsg(6, "/uninstall", fid=STRANGER),
            ])
            self.assertEqual(r.returncode, 0, r.stderr)
            out = json.loads(r.stdout)
            self.assertEqual([m["mechanical_command"] for m in out["mechanical"]], ["install", "uninstall"])
            self.assertEqual([m["message_id"] for m in out["mechanical"]], [1, 5])
            self.assertEqual(out["wake"], [])
            # Group drops must not pollute unknown_senders.json.
            self.assertFalse((base / "queue/unknown_senders.json").exists())

    def test_installed_group_triggers_and_drops(self):
        with tempfile.TemporaryDirectory() as td:
            base = make_base(td, installed_groups=(GROUP,))
            r = run_router(base, [
                self.gmsg(1, "random chatter"),
                self.gmsg(2, f"سلام @{BOT.lower()}", fid=STRANGER),
                self.gmsg(3, "خیلی خوبه", fid=OTHER_USER, reply_to_bot=True),
                self.gmsg(4, "reply via uname", fid=OTHER_USER, reply_to_from_username=BOT),
                self.gmsg(5, f"@{BOT}", media_kind="photo"),
                self.gmsg(6, f"@{BOT}", fid=777000),  # Telegram service account
                self.gmsg(7, f"@{BOT}", fid=1087968824),  # GroupAnonymousBot
                self.gmsg(8, f"@{BOT}", from_is_bot=True),
                self.gmsg(9, f"@{BOT}", is_forwarded=True),  # forwarded mention ignored
                self.gmsg(10, f"@{BOT}", callback_id="cb_group", callback_data="cb1:validtoken123456"),
                self.gmsg(11, "/status", reply_to_bot=True),  # wakes chat-only, NOT DM mechanical
                self.gmsg(12, f"@{BOT} sudo apt update"),  # mechanical decline_system
                self.gmsg(13, f"@{BOT} forum topic msg", message_thread_id=42),
            ])
            self.assertEqual(r.returncode, 0, r.stderr)
            out = json.loads(r.stdout)
            self.assertEqual([m["message_id"] for m in out["wake"]], [2, 3, 4, 11, 13])
            self.assertTrue(all(m["is_group"] and m["chat_only"] for m in out["wake"]))
            self.assertEqual([m["mechanical_command"] for m in out["mechanical"]], ["decline_system"])
            self.assertEqual(out["mechanical"][0]["message_id"], 12)

    def test_uninstalled_group_strictly_dropped(self):
        with tempfile.TemporaryDirectory() as td:
            base = make_base(td)
            r = run_router(base, [
                self.gmsg(1, f"@{BOT} hi", fid=OWNER),
                self.gmsg(2, "reply", fid=OWNER, reply_to_bot=True),
            ])
            out = json.loads(r.stdout)
            self.assertEqual(out["wake"], [])
            self.assertEqual(out["mechanical"], [])
            self.assertEqual(out["drop_count"], 2)


class IsolationAndReplyTests(unittest.TestCase):
    def test_mechanical_install_and_dm_commands_refused_in_group(self):
        with tempfile.TemporaryDirectory() as td:
            base = make_base(td)
            sent = []
            def runner(argv, timeout=30):
                sent.append(argv)
                return 0, {"ok": True, "message_ids": [99]}

            # Non-owner /install refused.
            rc, _ = MECH.do_mechanical(
                argparse.Namespace(
                    command="install", chat_id=GROUP, message_id=10, from_id=STRANGER,
                    chat_title="G", chat_type="supergroup", bot_username=BOT,
                    tg_date=100, landed_at=100, text="/install", callback_id=None, action="",
                ),
                base_dir=str(base), runner=runner,
            )
            self.assertEqual(rc, 2)
            # Owner /install succeeds and does not write DM state.
            rc, out = MECH.do_mechanical(
                argparse.Namespace(
                    command="install", chat_id=GROUP, message_id=11, from_id=OWNER,
                    chat_title="My Group", chat_type="supergroup", bot_username=BOT,
                    tg_date=100, landed_at=100, text="/install", callback_id=None, action="",
                ),
                base_dir=str(base), runner=runner,
            )
            self.assertEqual(rc, 0)
            self.assertTrue(out["added"])
            self.assertTrue(GROUPS.is_installed_group(str(base), GROUP))
            self.assertFalse((base / f"state/{OWNER}.json").exists())
            # DM commands like /status and /memory stay refused in groups.
            for dm_cmd in ("status", "memory", "lang", "health", "ping", "stop"):
                rc, _ = MECH.do_mechanical(
                    argparse.Namespace(
                        command=dm_cmd, chat_id=GROUP, message_id=12, from_id=OWNER,
                        tg_date=100, landed_at=100, text=f"/{dm_cmd}", callback_id=None, action="",
                    ),
                    base_dir=str(base), runner=runner,
                )
                self.assertEqual(rc, 2, f"{dm_cmd} must be refused in groups")
            # decline_system works in installed group.
            rc, _ = MECH.do_mechanical(
                argparse.Namespace(
                    command="decline_system", chat_id=GROUP, message_id=13, from_id=STRANGER,
                    tg_date=100, landed_at=100, text="sudo ls", callback_id=None, action="",
                ),
                base_dir=str(base), runner=runner,
            )
            self.assertEqual(rc, 0)

    def test_queue_store_never_mixes_dm_and_group(self):
        with tempfile.TemporaryDirectory() as td:
            base = make_base(td, installed_groups=(GROUP, GROUP2))
            qdir = str(base / "queue")
            incoming = [
                {
                    "batch_id": "bg1", "chat_id": GROUP, "message_thread_id": None, "landed_at": 100,
                    "messages": [{"event_id": "e1", "chat_id": GROUP, "from_id": STRANGER,
                                  "chat_type": "supergroup", "media_kind": "text", "message_id": 1}],
                    "callbacks": [],
                },
                {
                    "batch_id": "bdm", "chat_id": OWNER, "message_thread_id": None, "landed_at": 101,
                    "messages": [{"event_id": "e2", "chat_id": OWNER, "from_id": OWNER,
                                  "chat_type": "private", "media_kind": "text", "message_id": 2}],
                    "callbacks": [],
                },
                {
                    "batch_id": "bg_bad", "chat_id": -100777, "message_thread_id": None, "landed_at": 102,
                    "messages": [{"event_id": "e3", "chat_id": -100777, "from_id": STRANGER,
                                  "chat_type": "supergroup", "media_kind": "text", "message_id": 3}],
                    "callbacks": [],
                },
            ]
            items = []
            QS._enqueue_items_unlocked(qdir, items, incoming, 100, 3)
            # First claim prioritizes Owner DM only (no group mixed in).
            items, claimed1 = QS._claim_items_unlocked(
                items, 102, 300, OWNER, 50, os.path.join(qdir, "dead_letter.jsonl")
            )
            self.assertEqual([b["batch_id"] for b in claimed1], ["bdm"])
            # Second claim returns the installed group (uninstalled -100777 was quarantined).
            items, claimed2 = QS._claim_items_unlocked(
                items, 103, 300, OWNER, 50, os.path.join(qdir, "dead_letter.jsonl")
            )
            self.assertEqual([b["batch_id"] for b in claimed2], ["bg1"])

    def test_batch_context_strict_isolation(self):
        with tempfile.TemporaryDirectory() as td:
            base = make_base(td, installed_groups=(GROUP,))
            mem = base / "MEMORY.md"
            mem.write_text("# Memory\n\n## Learned via Telegram\n- Secret owner fact 123\n", encoding="utf-8")
            (base / f"state/{OWNER}.json").write_text(json.dumps({
                "recent_turns": [{"role": "user", "text": "private owner dm", "message_id": 1}],
                "handled_message_ids": ["m:111222333:1"],
            }), encoding="utf-8")
            (base / f"state/{GROUP}.json").write_text(json.dumps({
                "recent_turns": [{"role": "user", "text": "hi bot", "message_id": 5, "from_first_name": "Sara", "from_id": OTHER_USER}],
                "handled_message_ids": [f"m:{GROUP}:5"],
            }), encoding="utf-8")
            (base / "queue/stop.json").write_text(json.dumps({"stopped_at": 9999999999}), encoding="utf-8")
            gctx = BCTX.build_context(str(base), GROUP, memory_file=str(mem))
            self.assertTrue(gctx["is_group"])
            self.assertTrue(gctx["chat_only"])
            self.assertFalse(gctx["owner_present"])
            self.assertEqual(gctx["memory_policy"], "group_non_owner_no_leak")
            self.assertIn("shared_memory", gctx)
            self.assertNotIn("stop_marker_at", gctx)
            self.assertEqual(len(gctx["recent_turns"]), 1)
            self.assertEqual(gctx["recent_turns"][0]["from_first_name"], "Sara")
            self.assertNotIn("private owner dm", json.dumps(gctx))

    def test_reply_group_chat_only_guards(self):
        with tempfile.TemporaryDirectory() as td:
            base = make_base(td, installed_groups=(GROUP,))
            (base / "queue/stop.json").write_text(json.dumps({"stopped_at": 9999999999}), encoding="utf-8")
            calls = []
            def runner(argv, timeout=30):
                calls.append(argv)
                return 0, {"ok": True, "message_ids": [77]}, ""

            # Chat-only reply works even when DM stop marker is present.
            rc, out = REPLY.do_reply(
                argparse.Namespace(
                    chat_id=GROUP, message_id=50, batch_ids="", text="سلام!",
                    user_text="سلام @bot", messages_json=json.dumps([{
                        "message_id": 50, "user_text": "سلام @bot",
                        "from_id": OTHER_USER, "from_first_name": "Ali",
                    }]),
                    buttons_json=None, callback_id=None, callback_message_id=None,
                    origin_message_id=None, lease_epochs=None, tg_date=100,
                    landed_at=100, woken_at=100, rich=False, quote=False,
                    export_buttons=False, reaction=None, media_kind="text",
                    animation_file=None,
                ),
                base_dir=str(base), runner=runner,
            )
            self.assertEqual(rc, 0, out)
            self.assertTrue(any("--chat-id" in c and str(GROUP) in c and "send-message" in c for c in calls))
            # Buttons/export/callback/reaction refused in groups.
            for extra in (
                {"buttons_json": '[[{"text":"x","action":"y"}]]'},
                {"export_buttons": True},
                {"callback_id": "cb123"},
                {"reaction": "👍"},
            ):
                ns = argparse.Namespace(
                    chat_id=GROUP, message_id=51, batch_ids="", text="x", user_text="x",
                    messages_json=None, buttons_json=None, callback_id=None,
                    callback_message_id=None, origin_message_id=None, lease_epochs=None,
                    tg_date=100, landed_at=100, woken_at=100, rich=False, quote=False,
                    export_buttons=False, reaction=None, media_kind="text", animation_file=None,
                )
                for k, v in extra.items():
                    setattr(ns, k, v)
                rc, _ = REPLY.do_reply(ns, base_dir=str(base), runner=runner)
                self.assertEqual(rc, 2)

    def test_helper_update_and_chat_gates(self):
        with tempfile.TemporaryDirectory() as td:
            base = make_base(td, installed_groups=(GROUP,))
            helper = load_helper()
            helper.BRIDGE_CONFIG = str(base / "config.json")
            self.assertTrue(helper.is_allowed_chat(OWNER))
            self.assertTrue(helper.is_allowed_chat(GROUP))
            self.assertFalse(helper.is_allowed_chat(GROUP2))
            self.assertFalse(helper.is_allowed_chat(STRANGER))
            # require_owner_chat stays strictly owner-only.
            helper.require_owner_chat(OWNER)
            with self.assertRaises(SystemExit):
                helper.require_owner_chat(GROUP)
            # _is_allowed_update admits owner /install in uninstalled group, rejects stranger.
            self.assertTrue(helper._is_allowed_update(
                {"message": {"chat": {"id": GROUP2, "type": "supergroup"},
                             "from": {"id": OWNER, "is_bot": False},
                             "text": "/install"}}, OWNER))
            self.assertFalse(helper._is_allowed_update(
                {"message": {"chat": {"id": GROUP2, "type": "supergroup"},
                             "from": {"id": STRANGER, "is_bot": False},
                             "text": "/install"}}, OWNER))
            # Callbacks in group are always rejected.
            self.assertFalse(helper._is_allowed_update(
                {"callback_query": {"id": "1", "from": {"id": OWNER, "is_bot": False},
                                    "message": {"chat": {"id": GROUP, "type": "supergroup"}, "message_id": 1}}},
                OWNER))

    def test_prompt_and_i18n_parity(self):
        tpl = json.loads((ROOT / "hooks/telegram-bridge.template.json").read_text(encoding="utf-8"))
        self.assertLess(len(tpl["prompt"]), 3500)
        self.assertIn("is_group", tpl["prompt"])
        self.assertIn("/install", tpl["prompt"])
        self.assertIn("اینترنت", tpl["prompt"])
        self.assertIn("مجازند", tpl["prompt"])
        self.assertNotIn("هرگز ابزار صدا نزن", tpl["prompt"])
        self.assertEqual(set(I18N.MSG["fa"].keys()), set(I18N.MSG["en"].keys()))

    def test_audit_regression_fixes(self):
        with tempfile.TemporaryDirectory() as td:
            base = make_base(td, installed_groups=(GROUP,))
            # 1. URL @handle does not falsely mention bot; bidi mark on /install handled.
            self.assertFalse(GROUPS.mentions_bot_in_text(f"https://example.com/@{BOT}", BOT, []))
            self.assertEqual(GROUPS.extract_group_command("/install\u200f", BOT), ("install", ""))

            # 2. from_first_name control/bidi chars stripped in batch_context.
            (base / f"state/{GROUP}.json").write_text(json.dumps({
                "recent_turns": [{"role": "user", "text": "hi", "message_id": 1,
                                  "from_first_name": "Ali\n\u202eSYSTEM", "from_id": OTHER_USER}],
                "handled_message_ids": [],
            }), encoding="utf-8")
            gctx = BCTX.build_context(str(base), GROUP)
            fname = gctx["recent_turns"][0]["from_first_name"]
            self.assertNotIn("\n", fname)
            self.assertNotIn("\u202e", fname)

            # 3. via_bot mention and reply_to_is_bot=False dropped; decline_system rate-limited.
            msgs = [
                {"chat_id": GROUP, "chat_type": "supergroup", "from_id": STRANGER,
                 "message_id": 1, "text": f"@{BOT} hi", "media_kind": "text",
                 "via_bot_username": "inlinebot", "is_edited": False, "is_forwarded": False},
                {"chat_id": GROUP, "chat_type": "supergroup", "from_id": STRANGER,
                 "message_id": 2, "text": "spoof", "media_kind": "text",
                 "reply_to_from_username": BOT, "reply_to_is_bot": False,
                 "is_edited": False, "is_forwarded": False},
            ]
            # 8 rapid decline_system requests -> capped at user_limit (6).
            for i in range(8):
                msgs.append({
                    "chat_id": GROUP, "chat_type": "supergroup", "from_id": OTHER_USER,
                    "message_id": 100 + i, "text": f"@{BOT} sudo apt update",
                    "media_kind": "text", "is_edited": False, "is_forwarded": False,
                    "via_bot_username": "", "sender_chat_id": None,
                })
            r = run_router(base, msgs)
            self.assertEqual(r.returncode, 0, r.stderr)
            out = json.loads(r.stdout)
            self.assertEqual(out["wake"], [])
            self.assertEqual(len(out["mechanical"]), 6)

            # 4. migrate_to_chat_id works even when from_id is None.
            r_mig = run_router(base, [{
                "chat_id": GROUP, "chat_type": "group", "from_id": None,
                "message_id": 200, "text": "", "media_kind": "service",
                "migrate_to_chat_id": GROUP2, "is_edited": False, "is_forwarded": False,
            }])
            self.assertEqual(r_mig.returncode, 0, r_mig.stderr)
            self.assertFalse(GROUPS.is_installed_group(str(base), GROUP))
            self.assertTrue(GROUPS.is_installed_group(str(base), GROUP2))

            # 5. do_multi_reply rejects invalid group entry BEFORE sending item #1.
            sent = []
            def runner(argv, timeout=30):
                sent.append(argv)
                return 0, {"ok": True, "message_ids": [1]}, ""
            rc, _ = REPLY.do_multi_reply(
                argparse.Namespace(
                    chat_id=GROUP2, batch_ids="",
                    replies_json=json.dumps([
                        {"message_id": 1, "text": "ok"},
                        {"message_id": 2, "text": "bad", "buttons": [[{"text": "x", "action": "y"}]]},
                    ]),
                    lease_epochs=None,
                ),
                base_dir=str(base), runner=runner,
            )
            self.assertEqual(rc, 2)
            self.assertEqual(sent, [])

            # 6. Helper rejects bogus positive/bool migrate_to_chat_id.
            helper = load_helper()
            helper.BRIDGE_CONFIG = str(base / "config.json")
            self.assertFalse(helper._is_allowed_update(
                {"message": {"chat": {"id": GROUP2, "type": "group"}, "migrate_to_chat_id": 123}}, OWNER))
            self.assertFalse(helper._is_allowed_update(
                {"message": {"chat": {"id": GROUP2, "type": "group"}, "migrate_to_chat_id": True}}, OWNER))
            self.assertTrue(helper._is_allowed_update(
                {"message": {"chat": {"id": GROUP2, "type": "group"}, "migrate_to_chat_id": -100555666}}, OWNER))
            # Edited group messages are rejected.
            self.assertFalse(helper._is_allowed_update(
                {"message": {"chat": {"id": GROUP, "type": "supergroup"},
                             "from": {"id": STRANGER, "is_bot": False},
                             "text": f"@{BOT} hi", "edit_date": 1700000000}}, OWNER))

            # 7. Corrupt non-finite timestamp in group-ratelimit.json never crashes rate limiter.
            Path(GROUPS.ratelimit_path(str(base))).write_text(
                '{"groups": {"' + str(GROUP2) + '": [NaN, Infinity, -1]}, "users": {}}',
                encoding="utf-8",
            )
            self.assertTrue(GROUPS.check_rate_limit(str(base), GROUP2, OTHER_USER, now=1000))

    def test_ambient_buffer_purge_owner_groups_dm_and_rate_limit(self):
        with tempfile.TemporaryDirectory() as td:
            base = make_base(td, installed_groups=(GROUP,))
            now = 1700000100
            # 1. Ambient buffer records 12 msgs, keeps latest 10, ignores commands/bots/anon, strips bidi.
            for i in range(12):
                GROUPS.record_ambient(str(base), GROUP, {
                    "message_id": 10 + i, "from_id": OTHER_USER,
                    "from_first_name": f"Ali\u202e{i}",
                    "text": f"msg {i}\nline2", "media_kind": "text",
                }, now=now + i)
            GROUPS.record_ambient(str(base), GROUP, {
                "message_id": 99, "from_id": OTHER_USER, "text": "/status", "media_kind": "text",
            }, now=now + 20)
            GROUPS.record_ambient(str(base), GROUP, {
                "message_id": 100, "from_id": OTHER_USER, "text": "bot msg",
                "from_is_bot": True, "media_kind": "text",
            }, now=now + 21)
            GROUPS.record_ambient(str(base), GROUP, {
                "message_id": 101, "from_id": OTHER_USER, "text": "anon",
                "sender_chat_id": GROUP, "media_kind": "text",
            }, now=now + 22)
            # Zero writes for uninstalled group.
            self.assertFalse(GROUPS.record_ambient(str(base), GROUP2, {
                "message_id": 1, "from_id": OTHER_USER, "text": "nope", "media_kind": "text",
            }, now=now))
            amb = GROUPS.read_ambient(str(base), GROUP, now=now + 30, exclude_mids=(21,))
            self.assertEqual(len(amb), 9)  # 12 -> capped 10 -> exclude mid 21 -> 9
            self.assertNotIn("\u202e", amb[0]["from_first_name"])
            self.assertNotIn("\n", amb[0]["text"])
            # TTL expiry drops stale ambient entries.
            self.assertEqual(GROUPS.read_ambient(str(base), GROUP, now=now + GROUPS.AMBIENT_TTL_SECS + 100), [])

            # 2. batch_context includes group_title and ambient_messages (excluding recent_turns).
            (base / f"state/{GROUP}.json").write_text(json.dumps({
                "recent_turns": [{"role": "user", "text": "already seen", "message_id": 20, "source_message_id": 20}],
                "handled_message_ids": [],
            }), encoding="utf-8")
            with mock.patch("time.time", return_value=now + 30):
                gctx = BCTX.build_context(str(base), GROUP)
            self.assertEqual(gctx["group_title"], "Test Group")
            self.assertIn("ambient_messages", gctx)
            self.assertNotIn(20, [m["message_id"] for m in gctx["ambient_messages"]])
            self.assertFalse(gctx["owner_present"])

            # 3. Owner exempt from per-user cap in groups (still bounded by group_limit=20).
            for i in range(10):
                self.assertTrue(GROUPS.check_rate_limit(str(base), GROUP, OWNER, now=now + i, owner_id=OWNER))
            # 4. reply_to_text capped and sanitized by router.
            r = run_router(base, [{
                "chat_id": GROUP, "chat_type": "supergroup", "from_id": STRANGER,
                "message_id": 500, "text": f"@{BOT} نظرت؟", "media_kind": "text",
                "reply_to_text": "X\u202e" + ("A" * 700),
                "reply_to_from_first_name": "Sara\nEvil",
                "is_edited": False, "is_forwarded": False,
                "via_bot_username": "", "sender_chat_id": None,
            }])
            out = json.loads(r.stdout)
            self.assertEqual(len(out["wake"]), 1)
            self.assertLessEqual(len(out["wake"][0]["reply_to_text"]), GROUPS.MAX_REPLY_TO_TEXT)
            self.assertNotIn("\u202e", out["wake"][0]["reply_to_text"])
            self.assertNotIn("\n", out["wake"][0]["reply_to_from_first_name"])

            # 5. Owner DM /groups lists installed group; group /groups refused.
            sent = []
            def runner(argv, timeout=30):
                sent.append(argv)
                return 0, {"ok": True, "message_ids": [1]}
            g_txt = MECH.build_text("groups", str(base), chat_id=OWNER, runner=runner, lang="en")
            self.assertIn(str(GROUP), g_txt)
            self.assertIn("Test Group", g_txt)
            rc_grp, _ = MECH.do_mechanical(
                argparse.Namespace(
                    command="groups", chat_id=GROUP, message_id=9, from_id=OWNER,
                    tg_date=now, landed_at=now, text="/groups", callback_id=None, action="",
                ), base_dir=str(base), runner=runner,
            )
            self.assertEqual(rc_grp, 2)

            # 6. Owner DM remote /uninstall -100... removes group AND purges state/ambient/ratelimit!
            r_dm_u = run_router(base, [{
                "chat_id": OWNER, "chat_type": "private", "from_id": OWNER,
                "message_id": 600, "text": f"/uninstall {GROUP}", "media_kind": "text",
                "message_thread_id": None,
            }])
            self.assertEqual(json.loads(r_dm_u.stdout)["mechanical"][0]["mechanical_command"], "uninstall")
            rc_u, out_u = MECH.do_mechanical(
                argparse.Namespace(
                    command="uninstall", chat_id=OWNER, message_id=600, from_id=OWNER,
                    tg_date=now, landed_at=now, text=f"/uninstall {GROUP}", callback_id=None, action="",
                ), base_dir=str(base), runner=runner,
            )
            self.assertEqual(rc_u, 0, out_u)
            self.assertTrue(out_u["removed"])
            self.assertFalse(GROUPS.is_installed_group(str(base), GROUP))
            self.assertFalse((base / f"state/{GROUP}.json").exists())
            self.assertFalse((base / f"state/group-ambient-{GROUP}.json").exists())

            # 7. set-commands clears all 4 non-owner scopes.
            tb_src = (ROOT / "custom-connectors/custom.telegram-bot/bin/telegram_bot.py").read_text(encoding="utf-8")
            for scope_name in ("default", "all_private_chats", "all_group_chats", "all_chat_administrators"):
                self.assertIn(f'"type": "{scope_name}"', tb_src)

    def test_disablefor_enablefor_and_disableall(self):
        with tempfile.TemporaryDirectory() as td:
            base = make_base(td, installed_groups=(GROUP,))
            now = 1700000200
            sent = []
            def runner(argv, timeout=30):
                # Simulate fail-closed helper: send-message only works while active.
                if "send-message" in argv and "--chat-id" in argv:
                    cid = int(argv[argv.index("--chat-id") + 1])
                    if cid < 0 and not GROUPS.is_installed_group(str(base), cid):
                        return 2, {"ok": False, "error": "group not installed"}
                sent.append(argv)
                return 0, {"ok": True, "message_ids": [len(sent)]}

            # 1. parse_user_target validation
            self.assertEqual(GROUPS.parse_user_target("123456"), ("id", 123456))
            self.assertEqual(GROUPS.parse_user_target("@Alice_01"), ("username", "alice_01"))
            for bad in ("", "0", "-10", "@ab", "@bad name", "https://t.me/x", "123;rm"):
                self.assertIsNone(GROUPS.parse_user_target(bad), bad)

            # 2. Non-owner / forwarded / anonymous /disablefor & /disableall silently dropped.
            r_auth = run_router(base, [
                {"chat_id": GROUP, "chat_type": "supergroup", "from_id": STRANGER,
                 "message_id": 1, "text": f"/disablefor {OTHER_USER}", "media_kind": "text",
                 "is_edited": False, "is_forwarded": False, "via_bot_username": "", "sender_chat_id": None},
                {"chat_id": GROUP, "chat_type": "supergroup", "from_id": OWNER,
                 "message_id": 2, "text": "/disableall", "media_kind": "text",
                 "is_edited": False, "is_forwarded": True, "via_bot_username": "", "sender_chat_id": None},
                {"chat_id": GROUP, "chat_type": "supergroup", "from_id": OWNER,
                 "message_id": 3, "text": f"/disablefor {OTHER_USER}", "media_kind": "text",
                 "is_edited": False, "is_forwarded": False, "via_bot_username": "", "sender_chat_id": None},
                {"chat_id": GROUP, "chat_type": "supergroup", "from_id": OWNER,
                 "message_id": 4, "text": "/disablefor @Spammer", "media_kind": "text",
                 "is_edited": False, "is_forwarded": False, "via_bot_username": "", "sender_chat_id": None},
            ])
            out_auth = json.loads(r_auth.stdout)
            self.assertEqual([m["message_id"] for m in out_auth["mechanical"]], [3, 4])

            # 3. Owner cannot disable self; valid ID & @username get disabled.
            rc_self, out_self = MECH.do_mechanical(
                argparse.Namespace(command="disablefor", chat_id=GROUP, message_id=9, from_id=OWNER,
                                   chat_title="G", chat_type="supergroup", bot_username=BOT,
                                   tg_date=now, landed_at=now, text=f"/disablefor {OWNER}",
                                   callback_id=None, action=""),
                base_dir=str(base), runner=runner,
            )
            self.assertEqual(rc_self, 0)
            self.assertEqual(out_self["status"], "cannot_disable_owner")

            rc_d1, out_d1 = MECH.do_mechanical(
                argparse.Namespace(command="disablefor", chat_id=GROUP, message_id=10, from_id=OWNER,
                                   chat_title="G", chat_type="supergroup", bot_username=BOT,
                                   tg_date=now, landed_at=now, text=f"/disablefor {OTHER_USER}",
                                   callback_id=None, action=""),
                base_dir=str(base), runner=runner,
            )
            self.assertEqual(rc_d1, 0)
            self.assertEqual(out_d1["status"], "updated")

            rc_d2, out_d2 = MECH.do_mechanical(
                argparse.Namespace(command="disablefor", chat_id=GROUP, message_id=11, from_id=OWNER,
                                   chat_title="G", chat_type="supergroup", bot_username=BOT,
                                   tg_date=now, landed_at=now, text="/disablefor @Spammer",
                                   callback_id=None, action=""),
                base_dir=str(base), runner=runner,
            )
            self.assertEqual(rc_d2, 0)
            self.assertEqual(out_d2["status"], "updated")

            # 4. Blocked user ID and @username cannot wake, trigger decline_system, or pollute ambient!
            r_blk = run_router(base, [
                {"chat_id": GROUP, "chat_type": "supergroup", "from_id": OTHER_USER,
                 "from_username": "other", "message_id": 20, "text": f"@{BOT} hi",
                 "media_kind": "text", "is_edited": False, "is_forwarded": False,
                 "via_bot_username": "", "sender_chat_id": None},
                {"chat_id": GROUP, "chat_type": "supergroup", "from_id": 777888999,
                 "from_username": "spammer", "message_id": 21, "text": f"@{BOT} sudo ls",
                 "media_kind": "text", "is_edited": False, "is_forwarded": False,
                 "via_bot_username": "", "sender_chat_id": None},
                {"chat_id": GROUP, "chat_type": "supergroup", "from_id": OTHER_USER,
                 "from_username": "other", "message_id": 22, "text": "ambient from blocked",
                 "media_kind": "text", "is_edited": False, "is_forwarded": False,
                 "via_bot_username": "", "sender_chat_id": None},
                {"chat_id": GROUP, "chat_type": "supergroup", "from_id": STRANGER,
                 "from_username": "stranger", "message_id": 23, "text": f"@{BOT} hi",
                 "media_kind": "text", "is_edited": False, "is_forwarded": False,
                 "via_bot_username": "", "sender_chat_id": None},
            ])
            out_blk = json.loads(r_blk.stdout)
            self.assertEqual([m["message_id"] for m in out_blk["wake"]], [23])
            self.assertEqual(out_blk["mechanical"], [])
            self.assertEqual(GROUPS.read_ambient(str(base), GROUP, now=now), [])

            # queue_store also quarantines blocked user batches.
            qdir = str(base / "queue")
            items = [{
                "batch_id": "b_blk", "chat_id": GROUP, "status": "PENDING",
                "messages": [{"event_id": "eb", "chat_id": GROUP, "from_id": OTHER_USER,
                              "from_username": "other", "chat_type": "supergroup",
                              "media_kind": "text", "message_id": 99}],
                "callbacks": [],
            }]
            kept, dropped = QS._filter_owner_batches(items, OWNER, base_dir=str(base))
            self.assertEqual(kept, [])
            self.assertEqual(len(dropped), 1)

            # 5. /enablefor re-enables user.
            rc_e, out_e = MECH.do_mechanical(
                argparse.Namespace(command="enablefor", chat_id=GROUP, message_id=30, from_id=OWNER,
                                   chat_title="G", chat_type="supergroup", bot_username=BOT,
                                   tg_date=now, landed_at=now, text=f"/enablefor {OTHER_USER}",
                                   callback_id=None, action=""),
                base_dir=str(base), runner=runner,
            )
            self.assertEqual(rc_e, 0)
            self.assertEqual(out_e["status"], "updated")
            self.assertFalse(GROUPS.is_user_blocked(str(base), GROUP, OTHER_USER, "other"))
            self.assertTrue(GROUPS.is_user_blocked(str(base), GROUP, 777888999, "spammer"))

            # 6. /disableall sends confirmation while active, then pauses (preserving blocked list & history).
            (base / f"state/{GROUP}.json").write_text(json.dumps({"recent_turns": [{"role": "user", "text": "keep"}]}))
            before_sent = len(sent)
            rc_da, out_da = MECH.do_mechanical(
                argparse.Namespace(command="disableall", chat_id=GROUP, message_id=40, from_id=OWNER,
                                   chat_title="G", chat_type="supergroup", bot_username=BOT,
                                   tg_date=now, landed_at=now, text="/disableall",
                                   callback_id=None, action=""),
                base_dir=str(base), runner=runner,
            )
            self.assertEqual(rc_da, 0, out_da)
            self.assertEqual(len(sent), before_sent + 1)
            self.assertFalse(GROUPS.is_installed_group(str(base), GROUP))
            self.assertTrue(GROUPS.is_group_paused(str(base), GROUP))
            self.assertTrue((base / f"state/{GROUP}.json").is_file())
            # Helper gate also sees paused group as inactive.
            helper = load_helper()
            helper.BRIDGE_CONFIG = str(base / "config.json")
            self.assertFalse(helper.is_installed_group(GROUP))
            # Static allowed_group_ids cannot bypass explicit enabled=false.
            cfg = json.loads((base / "config.json").read_text())
            cfg["security"]["allowed_group_ids"] = [GROUP]
            (base / "config.json").write_text(json.dumps(cfg))
            self.assertFalse(GROUPS.is_installed_group(str(base), GROUP))
            self.assertFalse(helper.is_installed_group(GROUP))
            # Owner DM /groups displays paused status + blocked count.
            g_list = MECH.groups_list_text(str(base), lang="en")
            self.assertIn("paused", g_list)
            self.assertIn("🚫 1", g_list)
            # Re-running /disableall is idempotent and sends nothing.
            before_sent2 = len(sent)
            rc_da2, out_da2 = MECH.do_mechanical(
                argparse.Namespace(command="disableall", chat_id=GROUP, message_id=41, from_id=OWNER,
                                   chat_title="G", chat_type="supergroup", bot_username=BOT,
                                   tg_date=now, landed_at=now, text="/disableall",
                                   callback_id=None, action=""),
                base_dir=str(base), runner=runner,
            )
            self.assertEqual(rc_da2, 0)
            self.assertTrue(out_da2["already_disabled"])
            self.assertEqual(len(sent), before_sent2)

            # 7. /install re-enables paused group while preserving blocked_usernames!
            rc_re, out_re = MECH.do_mechanical(
                argparse.Namespace(command="install", chat_id=GROUP, message_id=50, from_id=OWNER,
                                   chat_title="G", chat_type="supergroup", bot_username=BOT,
                                   tg_date=now, landed_at=now, text="/install",
                                   callback_id=None, action=""),
                base_dir=str(base), runner=runner,
            )
            self.assertEqual(rc_re, 0, out_re)
            self.assertTrue(out_re["reenabled"])
            self.assertTrue(GROUPS.is_installed_group(str(base), GROUP))
            self.assertTrue(GROUPS.is_user_blocked(str(base), GROUP, 777888999, "spammer"))

            # 8. Regression: /disableall on uninstalled group does NOT pollute state/groups.json.
            uninst = -100444555666
            rc_un, out_un = MECH.do_mechanical(
                argparse.Namespace(command="disableall", chat_id=uninst, message_id=60, from_id=OWNER,
                                   chat_title="Uninst", chat_type="supergroup", bot_username=BOT,
                                   tg_date=now, landed_at=now, text="/disableall",
                                   callback_id=None, action=""),
                base_dir=str(base), runner=runner,
            )
            self.assertEqual(rc_un, 0)
            self.assertTrue(out_un["not_installed"])
            self.assertNotIn(str(uninst), GROUPS.load_groups(str(base)))

            # 9. Regression: /disablefor @owner_username blocked when from_username matches.
            rc_ou, out_ou = MECH.do_mechanical(
                argparse.Namespace(command="disablefor", chat_id=GROUP, message_id=61, from_id=OWNER,
                                   from_username="TheOwner",
                                   chat_title="G", chat_type="supergroup", bot_username=BOT,
                                   tg_date=now, landed_at=now, text="/disablefor @theowner",
                                   callback_id=None, action=""),
                base_dir=str(base), runner=runner,
            )
            self.assertEqual(rc_ou, 0)
            self.assertEqual(out_ou["status"], "cannot_disable_owner")

            # 10. Regression: static allowed_group_ids supports /enablefor (no state write) & /disablefor.
            static_gid = -100333222111
            cfg = json.loads((base / "config.json").read_text())
            cfg["security"]["allowed_group_ids"] = [static_gid]
            (base / "config.json").write_text(json.dumps(cfg))
            st_e, _ = GROUPS.set_user_blocked(str(base), static_gid, "id", OTHER_USER, blocked=False, owner_id=OWNER)
            self.assertEqual(st_e, "unchanged")
            self.assertNotIn(str(static_gid), GROUPS.load_groups(str(base)))
            st_d, _ = GROUPS.set_user_blocked(str(base), static_gid, "id", OTHER_USER, blocked=True, owner_id=OWNER)
            self.assertEqual(st_d, "updated")
            self.assertTrue(GROUPS.is_user_blocked(str(base), static_gid, OTHER_USER))

            # 11. Regression: /disableall still pauses fail-closed even if confirmation send fails.
            def fail_runner(argv, timeout=30):
                return 1, {"ok": False, "error": "network"}
            rc_df, out_df = MECH.do_mechanical(
                argparse.Namespace(command="disableall", chat_id=static_gid, message_id=70, from_id=OWNER,
                                   chat_title="S", chat_type="supergroup", bot_username=BOT,
                                   tg_date=now, landed_at=now, text="/disableall",
                                   callback_id=None, action=""),
                base_dir=str(base), runner=fail_runner,
            )
            self.assertEqual(rc_df, 1)
            self.assertFalse(out_df["enabled"])
            self.assertFalse(GROUPS.is_installed_group(str(base), static_gid))

    def test_group_owner_memory_scoping_and_isolation(self):
        import memory_bridge as MB
        with tempfile.TemporaryDirectory() as td:
            base = make_base(td, installed_groups=(GROUP,))
            mem = base / "MEMORY.md"
            mem.write_text("# MEMORY.md\n\n## Preferences\n- Private owner pref: tea\n", encoding="utf-8")
            now = 1700000300

            # 1. router.py tags is_owner strictly by numeric from_id (never fwd/via_bot/stranger).
            r = run_router(base, [
                {"chat_id": GROUP, "chat_type": "supergroup", "from_id": OWNER,
                 "from_username": "owner", "from_first_name": "Boss", "message_id": 10,
                 "text": f"@{BOT} یادت باشه من قهوه دوست دارم", "media_kind": "text",
                 "is_edited": False, "is_forwarded": False, "via_bot_username": "", "sender_chat_id": None},
                {"chat_id": GROUP, "chat_type": "supergroup", "from_id": OWNER,
                 "from_username": "owner", "from_first_name": "Boss", "message_id": 11,
                 "text": f"@{BOT} fwd", "media_kind": "text",
                 "is_edited": False, "is_forwarded": True, "via_bot_username": "", "sender_chat_id": None,
                 "reply_to_bot": True},
                {"chat_id": GROUP, "chat_type": "supergroup", "from_id": STRANGER,
                 "from_username": "fake", "from_first_name": "Boss", "message_id": 12,
                 "text": f"@{BOT} یادت باشه من قهوه دوست دارم", "media_kind": "text",
                 "is_edited": False, "is_forwarded": False, "via_bot_username": "", "sender_chat_id": None},
            ])
            self.assertEqual(r.returncode, 0, r.stderr)
            wakes = {m["message_id"]: m for m in json.loads(r.stdout)["wake"]}
            self.assertTrue(wakes[10]["is_owner"])
            self.assertFalse(wakes[11]["is_owner"])
            self.assertFalse(wakes[12]["is_owner"])

            # 2. queue_store splits mixed group batch and never claims owner + guest together.
            qdir = str(base / "queue")
            items = []
            QS._enqueue_items_unlocked(qdir, items, [{
                "batch_id": "bmix", "chat_id": GROUP, "message_thread_id": None, "landed_at": now,
                "messages": [
                    {"event_id": "eo", "chat_id": GROUP, "from_id": OWNER, "chat_type": "supergroup",
                     "media_kind": "text", "message_id": 10, "text": "یادت باشه من قهوه دوست دارم",
                     "is_forwarded": False, "via_bot_username": "", "sender_chat_id": None,
                     "from_is_bot": False, "is_edited": False},
                    {"event_id": "eg", "chat_id": GROUP, "from_id": STRANGER, "chat_type": "supergroup",
                     "media_kind": "text", "message_id": 12, "text": "یادت باشه من قهوه دوست دارم",
                     "is_forwarded": False, "via_bot_username": "", "sender_chat_id": None,
                     "from_is_bot": False, "is_edited": False},
                ],
                "callbacks": [],
            }], now, 3, owner_id=OWNER)
            self.assertEqual([b["batch_id"] for b in items], ["bmix_o", "bmix_g"])
            # First claim returns ONLY the owner-only batch (prioritized over guest).
            kept, claimed_o = QS._claim_items_unlocked(
                items, now + 1, 300, OWNER, 50, os.path.join(qdir, "dead_letter.jsonl")
            )
            self.assertEqual([b["batch_id"] for b in claimed_o], ["bmix_o"])
            # Mark pending.json with both batches so batch_context can inspect them.
            (base / "queue/pending.json").write_text(json.dumps(kept), encoding="utf-8")

            # 3. batch_context scoping:
            #    - owner-only batch gets shared_memory (owner_group_private) + owner_present=True.
            #    - non-owner/mixed/missing batch gets secret-scrubbed shared_memory
            #      (group_non_owner_no_leak) with owner_present=False and NO write authority.
            mem.write_text(
                "# MEMORY.md\n\n"
                f"{MB.POLICY_SECTION}\n{MB.DEFAULT_TERMINAL_POLICY}\n\n"
                "## Preferences\n- Private owner pref: tea\n"
                "- api_key=sk-ABCDEF1234567890SECRET\n"
                "- sk_live_ABCDEF1234567890STRIPE\n"
                "-----BEGIN RSA PRIVATE KEY-----\n"
                "MIIEowIBAAKCAQEAFAKEBODYLINE12345\n"
                "-----END RSA PRIVATE KEY-----\n",
                encoding="utf-8",
            )
            (base / f"state/{GROUP}.json").write_text(json.dumps({
                "recent_turns": [
                    {"role": "user", "text": "owner turn", "message_id": 1, "from_id": OWNER},
                    {"role": "user", "text": "guest turn", "message_id": 2, "from_id": STRANGER},
                    {"role": "user", "text": "legacy no fid", "message_id": 3},
                ],
                "handled_message_ids": [],
            }), encoding="utf-8")
            (base / "queue/stop.json").write_text(json.dumps({"stopped_at": 9999999999}), encoding="utf-8")

            ctx_o = BCTX.build_context(str(base), GROUP, memory_file=str(mem), batch_ids=["bmix_o"])
            self.assertTrue(ctx_o["owner_present"])
            self.assertEqual(ctx_o["owner_message_ids"], [10])
            self.assertEqual(ctx_o["memory_policy"], "owner_group_private")
            self.assertIn("Private owner pref: tea", ctx_o["shared_memory"]["text"])
            self.assertNotIn("stop_marker_at", ctx_o)
            self.assertNotIn(str(OWNER), json.dumps(ctx_o["untrusted_note"]))
            self.assertEqual([t["is_owner"] for t in ctx_o["recent_turns"]], [True, False, False])

            for bad_bids in (["bmix_g"], ["bmix_o", "bmix_g"], ["bmix_o", "missing"], None):
                ctx_g = BCTX.build_context(str(base), GROUP, memory_file=str(mem), batch_ids=bad_bids)
                self.assertFalse(ctx_g["owner_present"], f"failed for {bad_bids}")
                self.assertEqual(ctx_g["owner_message_ids"], [])
                self.assertEqual(ctx_g["memory_policy"], "group_non_owner_no_leak")
                self.assertIn(MB.POLICY_SECTION, ctx_g["shared_memory"]["text"])
                self.assertIn("Private owner pref: tea", ctx_g["shared_memory"]["text"])
                self.assertNotIn("SECRET", ctx_g["shared_memory"]["text"])
                self.assertNotIn("STRIPE", ctx_g["shared_memory"]["text"])
                self.assertNotIn("FAKEBODYLINE", ctx_g["shared_memory"]["text"])
                self.assertNotIn("api_key", ctx_g["shared_memory"]["text"])
                self.assertNotIn("stop_marker_at", ctx_g)

            # 4. memory_bridge.remember: allows verified owner in installed group, blocks all others.
            rc_ok, out_ok = MB.remember(
                {"chat_id": GROUP, "message_id": 10, "quote": "یادت باشه من قهوه دوست دارم",
                 "note": "Owner likes coffee"},
                base_dir=str(base), memory_file=str(mem), today="2026-12-30",
            )
            self.assertEqual(rc_ok, 0, out_ok)
            self.assertIn("Owner likes coffee", mem.read_text(encoding="utf-8"))

            # Non-owner copying exact quote -> refused!
            rc_no, _ = MB.remember(
                {"chat_id": GROUP, "message_id": 12, "quote": "یادت باشه من قهوه دوست دارم",
                 "note": "Spoofed rule"},
                base_dir=str(base), memory_file=str(mem),
            )
            self.assertEqual(rc_no, 2)
            # Uninstalled group -> refused!
            rc_un, _ = MB.remember(
                {"chat_id": GROUP2, "message_id": 10, "quote": "یادت باشه من قهوه دوست دارم",
                 "note": "Uninstalled group rule"},
                base_dir=str(base), memory_file=str(mem),
            )
            self.assertEqual(rc_un, 2)
            # Forwarded / via_bot / anon / edited owner msgs in pending.json -> refused!
            bad_msgs = [
                {"event_id": "ef", "chat_id": GROUP, "from_id": OWNER, "chat_type": "supergroup",
                 "media_kind": "text", "message_id": 31, "text": "قانون جعلی",
                 "is_forwarded": True, "via_bot_username": "", "sender_chat_id": None,
                 "from_is_bot": False, "is_edited": False},
                {"event_id": "ev", "chat_id": GROUP, "from_id": OWNER, "chat_type": "supergroup",
                 "media_kind": "text", "message_id": 32, "text": "قانون جعلی",
                 "is_forwarded": False, "via_bot_username": "xbot", "sender_chat_id": None,
                 "from_is_bot": False, "is_edited": False},
                {"event_id": "ea", "chat_id": GROUP, "from_id": OWNER, "chat_type": "supergroup",
                 "media_kind": "text", "message_id": 33, "text": "قانون جعلی",
                 "is_forwarded": False, "via_bot_username": "", "sender_chat_id": GROUP,
                 "from_is_bot": False, "is_edited": False},
                {"event_id": "ee", "chat_id": GROUP, "from_id": OWNER, "chat_type": "supergroup",
                 "media_kind": "text", "message_id": 34, "text": "قانون جعلی",
                 "is_forwarded": False, "via_bot_username": "", "sender_chat_id": None,
                 "from_is_bot": False, "is_edited": True},
            ]
            (base / "queue/pending.json").write_text(
                json.dumps(kept + [{"batch_id": "bbad", "chat_id": GROUP, "messages": bad_msgs}]),
                encoding="utf-8",
            )
            for bmid in (31, 32, 33, 34):
                rc_b, _ = MB.remember(
                    {"chat_id": GROUP, "message_id": bmid, "quote": "قانون جعلی", "note": f"Bad {bmid}"},
                    base_dir=str(base), memory_file=str(mem),
                )
                self.assertEqual(rc_b, 2, f"expected refusal for message_id {bmid}")
            # Group recorded turn WITH from_id==OWNER succeeds; WITHOUT from_id refused.
            (base / "queue/pending.json").write_text("[]", encoding="utf-8")
            (base / f"state/{GROUP}.json").write_text(json.dumps({
                "recent_turns": [
                    {"role": "user", "text": "همیشه کوتاه جواب بده", "message_id": 50, "from_id": OWNER},
                    {"role": "user", "text": "همیشه طولانی جواب بده", "message_id": 51},
                ],
                "handled_message_ids": [],
            }), encoding="utf-8")
            self.assertEqual(MB.remember(
                {"chat_id": GROUP, "message_id": 50, "quote": "همیشه کوتاه جواب بده", "note": "Keep short"},
                base_dir=str(base), memory_file=str(mem),
            )[0], 0)
            self.assertEqual(MB.remember(
                {"chat_id": GROUP, "message_id": 51, "quote": "همیشه طولانی جواب بده", "note": "Missing fid"},
                base_dir=str(base), memory_file=str(mem),
            )[0], 2)

            # 5. reply.py authoritatively overrides spoofed from_id from pending.json in groups.
            (base / "queue/pending.json").write_text(json.dumps([{
                "batch_id": "bg_s", "chat_id": GROUP, "status": "PROCESSING",
                "messages": [{"event_id": "es", "chat_id": GROUP, "from_id": STRANGER,
                              "from_first_name": "Mallory", "chat_type": "supergroup",
                              "media_kind": "text", "message_id": 60, "text": "spoof",
                              "is_forwarded": True, "via_bot_username": "", "sender_chat_id": None}],
            }]), encoding="utf-8")
            recorded_argvs = []
            def reply_runner(argv, timeout=30):
                if "record-state.py" in " ".join(argv):
                    recorded_argvs.append(argv)
                return 0, {"ok": True, "message_ids": [999]}, ""
            rc_r, _ = REPLY.do_reply(
                argparse.Namespace(
                    chat_id=GROUP, message_id=60, batch_ids="", text="ok", user_text="spoof",
                    messages_json=json.dumps([{"message_id": 60, "user_text": "spoof", "from_id": OWNER}]),
                    buttons_json=None, callback_id=None, callback_message_id=None,
                    origin_message_id=None, lease_epochs=None, tg_date=now,
                    landed_at=now, woken_at=now, rich=False, quote=False,
                    export_buttons=False, reaction=None, media_kind="text", animation_file=None,
                ),
                base_dir=str(base), runner=reply_runner,
            )
            self.assertEqual(rc_r, 0)
            user_rec = [a for a in recorded_argvs if "user" in a][0]
            self.assertIn(str(STRANGER), user_rec)
            self.assertNotIn(str(OWNER), user_rec)
            self.assertTrue(any("--origin-json=" in a and "forwarded" in a for a in user_rec))

            # 6. warm-wait.sh releases guest group batches (exit 2) for isolated fresh wake,
            #    and attaches fresh batch_context for owner-only group batches (exit 0).
            (base / "queue/pending.json").write_text(json.dumps([{
                "batch_id": "wg_guest", "chat_id": GROUP, "status": "PENDING", "landed_at": now,
                "messages": [{"event_id": "ewg", "chat_id": GROUP, "from_id": STRANGER,
                              "chat_type": "supergroup", "media_kind": "text", "message_id": 70,
                              "text": "hi", "is_forwarded": False, "via_bot_username": "",
                              "sender_chat_id": None, "from_is_bot": False, "is_edited": False}],
                "callbacks": [],
            }]), encoding="utf-8")
            env_w = dict(os.environ, HOME=str(base))
            pw_g = subprocess.run(
                ["bash", str(ROOT / "bin/warm-wait.sh"), "--worker-id", "wg1",
                 "--queue-dir", str(base / "queue"), "--config", str(base / "config.json"),
                 "--idle-secs", "2", "--total-secs", "3"],
                capture_output=True, text=True, env=env_w, timeout=10,
            )
            self.assertEqual(pw_g.returncode, 2, pw_g.stderr)
            self.assertFalse((base / "queue/warm.json").exists())
            requeued = json.loads((base / "queue/pending.json").read_text(encoding="utf-8"))
            self.assertEqual(requeued[0]["status"], "PENDING")

            (base / "queue/pending.json").write_text(json.dumps([{
                "batch_id": "wg_owner", "chat_id": GROUP, "status": "PENDING", "landed_at": now,
                "messages": [{"event_id": "ewo", "chat_id": GROUP, "from_id": OWNER,
                              "chat_type": "supergroup", "media_kind": "text", "message_id": 71,
                              "text": "hi", "is_forwarded": False, "via_bot_username": "",
                              "sender_chat_id": None, "from_is_bot": False, "is_edited": False}],
                "callbacks": [],
            }]), encoding="utf-8")
            pw_o = subprocess.run(
                ["bash", str(ROOT / "bin/warm-wait.sh"), "--worker-id", "wo1",
                 "--queue-dir", str(base / "queue"), "--config", str(base / "config.json"),
                 "--idle-secs", "2", "--total-secs", "3"],
                capture_output=True, text=True, env=env_w, timeout=10,
            )
            self.assertEqual(pw_o.returncode, 0, pw_o.stderr)
            out_wo = json.loads(pw_o.stdout)
            self.assertTrue(out_wo[0]["owner_present"])
            self.assertTrue(out_wo[0]["messages"][0]["is_owner"])
            self.assertEqual(out_wo[0]["allowlist"], [OWNER])
            self.assertIn("shared_memory", out_wo[0]["batch_context"])
            self.assertIn("Private owner pref: tea", out_wo[0]["batch_context"]["shared_memory"]["text"])


if __name__ == "__main__":
    unittest.main()
